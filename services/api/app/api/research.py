"""Hypotheses, evidence and the experiment ledger (ADR 0006 §6).

There is deliberately no endpoint that records a trial's result: a client may request a
backtest, but its results come only from the quant pipeline (ADR 0007 §5), so no client
can type in performance.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncEngine

from app.api.strategies import Reader, Writer
from app.auth.deps import get_engine, utcnow
from app.auth.service import Principal, Scope
from app.monitoring import evidence
from app.research import backtests, ledger, registry, report
from app.research.ledger import Outcome, Stance
from app.research.lifecycle import State

router = APIRouter(prefix="/strategies/{strategy_id}", tags=["research"])
Engine = Annotated[AsyncEngine, Depends(get_engine)]
Text2000 = Annotated[str, Field(min_length=1, max_length=2000)]


class HypothesisIn(BaseModel):
    statement: Text2000
    falsification: Annotated[
        str,
        Field(
            min_length=1,
            max_length=2000,
            description="The result that would refute the hypothesis, stated before testing",
        ),
    ]


class EvidenceIn(BaseModel):
    claim_id: int
    stance: Stance
    note: Annotated[str | None, Field(max_length=1000)] = None


class ExperimentIn(BaseModel):
    purpose: Text2000
    search_space: dict[str, Any]
    trial_budget: Annotated[int, Field(ge=1, le=10_000)]
    hypothesis_id: int | None = None


class TrialIn(BaseModel):
    version_number: Annotated[int, Field(ge=1)]
    parameters: dict[str, Any] = Field(default_factory=dict)


class ReasonIn(BaseModel):
    reason: Text2000


Bps = Annotated[float, Field(ge=0, le=500)]


class CostsIn(BaseModel):
    """Per-side costs in basis points. None may be below the default model."""

    fee_bps: Bps
    half_spread_bps: Bps
    slippage_bps: Bps


class BacktestIn(BaseModel):
    version_number: Annotated[int, Field(ge=1)]
    snapshot: Annotated[str, Field(min_length=1, max_length=200)]
    costs: CostsIn | None = None


class EvidenceOut(BaseModel):
    id: int
    claim_id: int | None
    stance: Stance
    note: str | None
    # Knowledge-base text: withheld (null) from readers without knowledge:read.
    claim_statement: str | None
    claim_kind: str
    quote: str | None
    source_id: int
    source_title: str
    page_start: int | None
    line_start: int
    line_end: int
    created_by: str
    created_at: datetime


class HypothesisOut(BaseModel):
    id: int
    strategy_id: int
    statement: str
    falsification: str
    created_by: str
    created_at: datetime
    evidence: list[EvidenceOut]


class ExperimentOut(BaseModel):
    id: int
    strategy_id: int
    hypothesis_id: int | None
    purpose: str
    search_space: dict[str, Any]
    trial_budget: int
    trials_used: int
    trials: dict[str, int]
    status: str
    close_reason: str | None
    closed_at: datetime | None
    created_by: str
    created_at: datetime


class TrialOut(BaseModel):
    experiment_id: int
    ordinal: int
    version_number: int
    parameters: dict[str, Any]
    outcome: Outcome
    result: dict[str, Any] | None
    note: str | None
    finished_at: datetime | None
    created_by: str
    created_at: datetime


class LedgerOut(BaseModel):
    strategy_id: int
    experiments: int
    trials_total: int
    trials: dict[str, int]


def _evidence(e: ledger.Evidence, may_read_knowledge: bool = True) -> EvidenceOut:
    out = EvidenceOut(**{f: getattr(e, f) for f in EvidenceOut.model_fields})
    if not may_read_knowledge:
        out.claim_statement = out.quote = None
    return out


def _hypothesis(h: ledger.Hypothesis, may_read_knowledge: bool = True) -> HypothesisOut:
    return HypothesisOut(
        id=h.id,
        strategy_id=h.strategy_id,
        statement=h.statement,
        falsification=h.falsification,
        created_by=h.created_by,
        created_at=h.created_at,
        evidence=[_evidence(e, may_read_knowledge) for e in h.evidence],
    )


def _experiment(x: ledger.Experiment) -> ExperimentOut:
    return ExperimentOut(
        **{f: getattr(x, f) for f in ExperimentOut.model_fields if f != "trials_used"},
        trials_used=x.trials_used,
    )


def _trial(t: ledger.Trial) -> TrialOut:
    return TrialOut(**{f: getattr(t, f) for f in TrialOut.model_fields})


def _http(exc: Exception) -> HTTPException:
    if isinstance(exc, registry.NotFoundError):
        return HTTPException(status.HTTP_404_NOT_FOUND, str(exc))
    if isinstance(exc, registry.ConflictError):
        return HTTPException(status.HTTP_409_CONFLICT, str(exc))
    if isinstance(exc, ledger.ForbiddenError):
        return HTTPException(status.HTTP_403_FORBIDDEN, str(exc))
    return HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc))


ERRORS = (registry.RegistryError, ValueError)


@router.post("/hypotheses", response_model=HypothesisOut, status_code=status.HTTP_201_CREATED)
async def create_hypothesis(
    strategy_id: int, body: HypothesisIn, principal: Writer, engine: Engine
) -> HypothesisOut:
    try:
        async with engine.begin() as conn:
            h = await ledger.create_hypothesis(
                conn,
                principal,
                strategy_id=strategy_id,
                statement=body.statement,
                falsification=body.falsification,
            )
    except ERRORS as exc:
        raise _http(exc) from exc
    return _hypothesis(h)


@router.get("/hypotheses", response_model=list[HypothesisOut])
async def list_hypotheses(
    strategy_id: int, principal: Reader, engine: Engine
) -> list[HypothesisOut]:
    may_read = principal.has_scope(Scope.KNOWLEDGE_READ)
    try:
        async with engine.connect() as conn:
            hypotheses = await ledger.list_hypotheses(conn, strategy_id)
            return [_hypothesis(h, may_read) for h in hypotheses]
    except ERRORS as exc:
        raise _http(exc) from exc


@router.post(
    "/hypotheses/{hypothesis_id}/evidence",
    response_model=EvidenceOut,
    status_code=status.HTTP_201_CREATED,
)
async def cite_claim(
    strategy_id: int, hypothesis_id: int, body: EvidenceIn, principal: Writer, engine: Engine
) -> EvidenceOut:
    # Citing copies a quote out of the knowledge base, so it needs read access there too.
    if not principal.has_scope(Scope.KNOWLEDGE_READ):
        raise HTTPException(status.HTTP_403_FORBIDDEN, f"missing scope {Scope.KNOWLEDGE_READ}")
    try:
        async with engine.begin() as conn:
            e = await ledger.cite_claim(
                conn,
                principal,
                strategy_id=strategy_id,
                hypothesis_id=hypothesis_id,
                claim_id=body.claim_id,
                stance=body.stance,
                note=body.note,
            )
    except ERRORS as exc:
        raise _http(exc) from exc
    return _evidence(e)


@router.post("/experiments", response_model=ExperimentOut, status_code=status.HTTP_201_CREATED)
async def declare_experiment(
    strategy_id: int, body: ExperimentIn, principal: Writer, engine: Engine
) -> ExperimentOut:
    try:
        async with engine.begin() as conn:
            x = await ledger.declare_experiment(
                conn,
                principal,
                strategy_id=strategy_id,
                purpose=body.purpose,
                search_space=body.search_space,
                trial_budget=body.trial_budget,
                hypothesis_id=body.hypothesis_id,
            )
    except ERRORS as exc:
        raise _http(exc) from exc
    return _experiment(x)


@router.get("/experiments", response_model=list[ExperimentOut])
async def list_experiments(strategy_id: int, _: Reader, engine: Engine) -> list[ExperimentOut]:
    try:
        async with engine.connect() as conn:
            return [_experiment(x) for x in await ledger.list_experiments(conn, strategy_id)]
    except ERRORS as exc:
        raise _http(exc) from exc


@router.post("/experiments/{experiment_id}/close", response_model=ExperimentOut)
async def close_experiment(
    strategy_id: int, experiment_id: int, body: ReasonIn, principal: Writer, engine: Engine
) -> ExperimentOut:
    try:
        async with engine.begin() as conn:
            x = await ledger.close_experiment(
                conn,
                principal,
                strategy_id=strategy_id,
                experiment_id=experiment_id,
                reason=body.reason,
            )
    except ERRORS as exc:
        raise _http(exc) from exc
    return _experiment(x)


@router.post(
    "/experiments/{experiment_id}/trials",
    response_model=TrialOut,
    status_code=status.HTTP_201_CREATED,
)
async def register_trial(
    strategy_id: int, experiment_id: int, body: TrialIn, principal: Writer, engine: Engine
) -> TrialOut:
    try:
        async with engine.begin() as conn:
            t = await ledger.register_trial(
                conn,
                principal,
                strategy_id=strategy_id,
                experiment_id=experiment_id,
                version_number=body.version_number,
                parameters=body.parameters,
            )
    except ERRORS as exc:
        raise _http(exc) from exc
    return _trial(t)


@router.get("/experiments/{experiment_id}/trials", response_model=list[TrialOut])
async def list_trials(
    strategy_id: int, experiment_id: int, _: Reader, engine: Engine
) -> list[TrialOut]:
    try:
        async with engine.connect() as conn:
            return [_trial(t) for t in await ledger.list_trials(conn, strategy_id, experiment_id)]
    except ERRORS as exc:
        raise _http(exc) from exc


@router.post("/experiments/{experiment_id}/trials/{ordinal}/abandon", response_model=TrialOut)
async def abandon_trial(
    strategy_id: int,
    experiment_id: int,
    ordinal: int,
    body: ReasonIn,
    principal: Writer,
    engine: Engine,
) -> TrialOut:
    try:
        async with engine.begin() as conn:
            t = await ledger.abandon_trial(
                conn,
                principal,
                strategy_id=strategy_id,
                experiment_id=experiment_id,
                ordinal=ordinal,
                reason=body.reason,
            )
    except ERRORS as exc:
        raise _http(exc) from exc
    return _trial(t)


@router.post("/experiments/{experiment_id}/backtests", status_code=status.HTTP_201_CREATED)
async def request_backtest(
    strategy_id: int,
    experiment_id: int,
    body: BacktestIn,
    principal: Writer,
    engine: Engine,
    request: Request,
) -> dict[str, Any]:
    """Queue a backtest of a version on a snapshot. Every backtest it will make is counted
    as a trial of the experiment now, before it runs; results come only from the pipeline."""
    try:
        async with engine.begin() as conn:
            return await backtests.request_backtest(
                conn,
                principal,
                strategy_id=strategy_id,
                experiment_id=experiment_id,
                version_number=body.version_number,
                snapshot_name=body.snapshot,
                costs=body.costs.model_dump() if body.costs else None,
                code_revision=request.app.state.settings.code_revision,
            )
    except ERRORS as exc:
        raise _http(exc) from exc


@router.get("/backtests")
async def list_backtests(strategy_id: int, _: Reader, engine: Engine) -> list[dict[str, Any]]:
    try:
        async with engine.connect() as conn:
            return await backtests.list_runs(conn, strategy_id)
    except ERRORS as exc:
        raise _http(exc) from exc


@router.get("/backtests/{run_id}")
async def get_backtest(strategy_id: int, run_id: int, _: Reader, engine: Engine) -> dict[str, Any]:
    try:
        async with engine.connect() as conn:
            return await backtests.get_run(conn, strategy_id, run_id)
    except ERRORS as exc:
        raise _http(exc) from exc


@router.get("/ledger", response_model=LedgerOut)
async def ledger_summary(strategy_id: int, _: Reader, engine: Engine) -> LedgerOut:
    try:
        async with engine.connect() as conn:
            s = await ledger.ledger_summary(conn, strategy_id)
    except ERRORS as exc:
        raise _http(exc) from exc
    return LedgerOut(
        strategy_id=s.strategy_id,
        experiments=s.experiments,
        trials_total=s.trials_total,
        trials=s.trials,
    )


async def _report(strategy_id: int, principal: Principal, engine: AsyncEngine) -> dict[str, Any]:
    try:
        async with engine.connect() as conn:
            versions = await registry.list_versions(conn, strategy_id)
            # Both steps that need paper evidence: into review and into approval (v2).
            judged = (State.PAPER_TRADING, State.ELIGIBLE_FOR_REVIEW)
            in_paper = [v.id for v in versions if v.state in judged]
            verdicts = await evidence.paper_evidence_all(conn, in_paper, now=utcnow())
            paper = {vid: evidence.as_dict(v) for vid, v in verdicts.items()}
            return await report.build_report(conn, principal, strategy_id, paper=paper)
    except ERRORS as exc:
        raise _http(exc) from exc


@router.get("/report")
async def research_report(strategy_id: int, principal: Reader, engine: Engine) -> dict[str, Any]:
    """Everything known about the strategy, including what has not been shown."""
    return await _report(strategy_id, principal, engine)


@router.get("/report.md", response_class=Response)
async def research_report_markdown(strategy_id: int, principal: Reader, engine: Engine) -> Response:
    body = report.render_markdown(await _report(strategy_id, principal, engine))
    return Response(
        body,
        media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="strategy-{strategy_id}-report.md"'},
    )
