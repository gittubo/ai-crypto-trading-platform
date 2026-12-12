"""Strategy registry and lifecycle endpoints (ADR 0006 §4-5).

Two lifecycle requirements are proved here, for one move, and passed to the registry
(ADR 0011 §9): paper evidence, judged by the paper evidence policy in the same
transaction, and the owner's re-authentication, from a password and a fresh TOTP code in
the request. The credentials are unconstrained optional strings, so a validation error can
never echo them; ``authenticate_owner`` does the checking."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncEngine

from app.api.risk import Keys, _reauthenticate
from app.auth.deps import get_engine, require_scope, utcnow
from app.auth.service import Principal, PrincipalKind, Scope
from app.monitoring import evidence
from app.research import registry
from app.research.lifecycle import EXPLANATIONS, RULES, Refusal, Requirement, State, rule_for
from app.strategies.spec import StrategySpec

router = APIRouter(prefix="/strategies", tags=["strategies"])

Reader = Annotated[Principal, Depends(require_scope(Scope.STRATEGIES_READ))]
Writer = Annotated[Principal, Depends(require_scope(Scope.STRATEGIES_WRITE))]
Engine = Annotated[AsyncEngine, Depends(get_engine)]

Rationale = Annotated[str, Field(min_length=1, max_length=registry.MAX_RATIONALE)]


class StrategyIn(BaseModel):
    name: Annotated[str, Field(min_length=1, max_length=120)]
    spec: StrategySpec
    rationale: Rationale


class VersionIn(BaseModel):
    spec: StrategySpec
    rationale: Rationale
    parent_number: Annotated[int | None, Field(ge=1)] = None


class TransitionIn(BaseModel):
    from_state: State
    to_state: State
    reason: Annotated[str, Field(min_length=1, max_length=registry.MAX_REASON)]
    # Only for a step that needs the owner's re-authentication; ignored otherwise.
    password: str | None = None
    totp_code: str | None = None


class StrategyOut(BaseModel):
    id: int
    name: str
    created_by: str
    created_at: datetime
    latest_number: int
    latest_state: State


class VersionOut(BaseModel):
    strategy_id: int
    number: int
    parent_number: int | None
    state: State
    state_changed_at: datetime
    spec: dict[str, Any]
    spec_hash: str
    executable: bool
    warmup_bars: int
    rationale: str
    diff: list[dict[str, Any]]
    created_by: str
    created_at: datetime


class TransitionOut(BaseModel):
    from_state: State
    to_state: State
    reason: str
    created_by: str
    created_at: datetime


class RuleOut(BaseModel):
    from_state: State
    to_state: State
    actors: list[str]
    requires: list[str]
    reduces_exposure: bool


def _out(v: registry.Version) -> VersionOut:
    return VersionOut(
        strategy_id=v.strategy_id,
        number=v.number,
        parent_number=v.parent_number,
        state=v.state,
        state_changed_at=v.state_changed_at,
        spec=v.spec.model_dump(mode="json"),
        spec_hash=v.spec_hash,
        executable=v.spec.is_executable,
        warmup_bars=v.spec.warmup_bars,
        rationale=v.rationale,
        diff=v.diff,
        created_by=v.created_by,
        created_at=v.created_at,
    )


def _summary(s: registry.StrategySummary) -> StrategyOut:
    return StrategyOut(
        id=s.id,
        name=s.name,
        created_by=s.created_by,
        created_at=s.created_at,
        latest_number=s.latest_number,
        latest_state=s.latest_state,
    )


def _http(exc: registry.RegistryError | ValueError) -> HTTPException:
    if isinstance(exc, registry.NotFoundError):
        return HTTPException(status.HTTP_404_NOT_FOUND, str(exc))
    if isinstance(exc, registry.ConflictError):
        return HTTPException(status.HTTP_409_CONFLICT, str(exc))
    return HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc))


@router.get("/lifecycle", response_model=list[RuleOut])
async def lifecycle(_: Reader) -> list[RuleOut]:
    """The transition table, so clients can show what is possible and why not."""
    return [
        RuleOut(
            from_state=r.source,
            to_state=r.target,
            actors=sorted(a.value for a in r.actors),
            requires=sorted(q.value for q in r.requires),
            reduces_exposure=r.reduces_exposure,
        )
        for r in RULES
    ]


@router.post("", response_model=VersionOut, status_code=status.HTTP_201_CREATED)
async def create_strategy(body: StrategyIn, principal: Writer, engine: Engine) -> VersionOut:
    try:
        async with engine.begin() as conn:
            version = await registry.create_strategy(
                conn, principal, name=body.name, spec=body.spec, rationale=body.rationale
            )
    except (registry.RegistryError, ValueError) as exc:
        raise _http(exc) from exc
    return _out(version)


@router.get("", response_model=list[StrategyOut])
async def list_strategies(_: Reader, engine: Engine) -> list[StrategyOut]:
    async with engine.connect() as conn:
        return [_summary(s) for s in await registry.list_strategies(conn)]


@router.get("/{strategy_id}", response_model=StrategyOut)
async def get_strategy(strategy_id: int, _: Reader, engine: Engine) -> StrategyOut:
    try:
        async with engine.connect() as conn:
            return _summary(await registry.get_strategy(conn, strategy_id))
    except registry.RegistryError as exc:
        raise _http(exc) from exc


@router.post(
    "/{strategy_id}/versions", response_model=VersionOut, status_code=status.HTTP_201_CREATED
)
async def create_version(
    strategy_id: int, body: VersionIn, principal: Writer, engine: Engine
) -> VersionOut:
    try:
        async with engine.begin() as conn:
            version = await registry.create_version(
                conn,
                principal,
                strategy_id=strategy_id,
                spec=body.spec,
                rationale=body.rationale,
                parent_number=body.parent_number,
            )
    except (registry.RegistryError, ValueError) as exc:
        raise _http(exc) from exc
    return _out(version)


@router.get("/{strategy_id}/versions", response_model=list[VersionOut])
async def list_versions(strategy_id: int, _: Reader, engine: Engine) -> list[VersionOut]:
    try:
        async with engine.connect() as conn:
            await registry.get_strategy(conn, strategy_id)
            return [_out(v) for v in await registry.list_versions(conn, strategy_id)]
    except registry.RegistryError as exc:
        raise _http(exc) from exc


@router.get("/{strategy_id}/versions/{number}", response_model=VersionOut)
async def get_version(strategy_id: int, number: int, _: Reader, engine: Engine) -> VersionOut:
    try:
        async with engine.connect() as conn:
            return _out(await registry.get_version(conn, strategy_id, number))
    except registry.RegistryError as exc:
        raise _http(exc) from exc


@router.post("/{strategy_id}/versions/{number}/transitions", response_model=VersionOut)
async def transition(
    strategy_id: int,
    number: int,
    body: TransitionIn,
    principal: Writer,
    request: Request,
    engine: Engine,
    keys: Keys,
) -> VersionOut:
    rule = rule_for(body.from_state, body.to_state)
    needs = rule.requires if rule is not None else frozenset()
    granted: set[Requirement] = set()
    if (
        Requirement.OWNER_REAUTHENTICATION in needs
        and principal.kind is PrincipalKind.OWNER
        and body.password is not None
        and body.totp_code is not None
    ):
        await _reauthenticate(principal, body.password, body.totp_code, request, engine, keys)
        granted.add(Requirement.OWNER_REAUTHENTICATION)
    paper: evidence.PaperVerdict | None = None
    try:
        # A refusal is committed (its audit event) before it is reported.
        async with engine.begin() as conn:
            if Requirement.PAPER_EVIDENCE in needs:
                version = await registry.get_version(conn, strategy_id, number)
                paper = await evidence.paper_evidence(conn, version.id, now=utcnow())
                if paper.met:
                    granted.add(Requirement.PAPER_EVIDENCE)
            outcome = await registry.transition(
                conn,
                principal,
                strategy_id=strategy_id,
                number=number,
                from_state=body.from_state,
                to_state=body.to_state,
                reason=body.reason,
                granted=frozenset(granted),
            )
    except (registry.RegistryError, ValueError) as exc:
        raise _http(exc) from exc
    decision = outcome.decision
    if decision.allowed:
        return _out(outcome.version)
    code = (
        status.HTTP_403_FORBIDDEN
        if decision.refusal is Refusal.ACTOR_NOT_ALLOWED
        else status.HTTP_409_CONFLICT
    )
    detail: dict[str, Any] = {
        "refusal": decision.refusal.value if decision.refusal else None,
        "message": decision.reason,
        "unmet": [{"requirement": r.value, "explanation": EXPLANATIONS[r]} for r in decision.unmet],
    }
    if paper is not None and Requirement.PAPER_EVIDENCE in decision.unmet:
        detail["paper_evidence"] = evidence.as_dict(paper)
    raise HTTPException(code, detail)


@router.get("/{strategy_id}/versions/{number}/paper-evidence")
async def paper_evidence(
    strategy_id: int, number: int, _: Reader, engine: Engine
) -> dict[str, Any]:
    """The paper evidence verdict for a version now (simulated paper results, not live)."""
    try:
        async with engine.connect() as conn:
            version = await registry.get_version(conn, strategy_id, number)
            verdict = await evidence.paper_evidence(conn, version.id, now=utcnow())
    except registry.RegistryError as exc:
        raise _http(exc) from exc
    return evidence.as_dict(verdict)


@router.get("/{strategy_id}/versions/{number}/transitions", response_model=list[TransitionOut])
async def list_transitions(
    strategy_id: int, number: int, _: Reader, engine: Engine
) -> list[TransitionOut]:
    try:
        async with engine.connect() as conn:
            rows = await registry.list_transitions(conn, strategy_id, number)
    except registry.RegistryError as exc:
        raise _http(exc) from exc
    return [
        TransitionOut(
            from_state=t.from_state,
            to_state=t.to_state,
            reason=t.reason,
            created_by=t.created_by,
            created_at=t.created_at,
        )
        for t in rows
    ]
