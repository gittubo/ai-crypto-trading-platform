"""The owner's monitoring policy and strategy version health (ADR 0011 §4).

Owner only: agent tokens are never the owner and no scope grants access. Publishing a
policy re-authenticates with the owner's password and a fresh TOTP code, as for the risk
policy. The health view is read only and labelled ``simulated (paper)``; it shows which
conditions of the active policy each version has reached, but nothing here holds a
version (the monitor does, ADR 0011 §5; the owner can at ``/risk/holds``).
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from app.api.risk import Engine, EnvironmentQ, Keys, _reauthenticate
from app.auth.deps import OwnerPrincipal, utcnow
from app.monitoring.health import BASIS, Breach, VersionHealth, breaches
from app.monitoring.policy import MonitoringPolicy
from app.monitoring.service import version_health
from app.monitoring.store import (
    MAX_RATIONALE,
    MonitoringPolicyConflictError,
    MonitoringUnavailableError,
    StoredMonitoringPolicy,
    active_policy,
    list_policies,
    load_active_policy,
    publish_policy,
)

router = APIRouter(prefix="/monitoring", tags=["monitoring"])


class PolicyOut(BaseModel):
    id: int
    environment: str
    version: int
    verified: bool
    content_sha256: str
    policy: dict[str, Any] | None
    rationale: str
    created_by: str
    created_at: datetime


class ActivePolicyOut(BaseModel):
    environment: str
    available: bool  # False: the monitor holds nothing on a condition
    unavailable_reason: str | None
    detail: str | None
    active: PolicyOut | None


class PublishIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    policy: MonitoringPolicy
    rationale: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_RATIONALE)
    ]
    expected_version: Annotated[int, Field(ge=1)] | None  # null for the first policy
    password: str
    totp_code: str


class BreachOut(BaseModel):
    condition: str
    measured: str
    threshold: str
    detail: str


class VersionHealthOut(BaseModel):
    version_id: int
    strategy_id: int
    version_number: int
    state: str
    timeframe: str
    held: bool
    closed_trades: int
    wins: int
    losses: int
    consecutive_losses: int
    realised: Decimal
    fees: Decimal
    unrealised: Decimal | None
    net: Decimal | None
    peak_net: Decimal | None
    drawdown: Decimal | None
    open_instruments: list[str]
    decisions: int
    last_decided_bar: datetime | None
    decision_gap_bars: int
    consecutive_data_no_trades: int
    # Streaks, gap and drawdown are measured from the owner's newest release, if any.
    measured_since: datetime | None
    # None when no verified policy is active: nothing was evaluated.
    breaches: list[BreachOut] | None


class HealthOut(BaseModel):
    basis: str = BASIS
    as_of: datetime
    policy_version: int | None
    policy_unavailable_reason: str | None
    versions: list[VersionHealthOut]


def _out(s: StoredMonitoringPolicy) -> PolicyOut:
    return PolicyOut(
        id=s.id,
        environment=s.environment,
        version=s.version,
        verified=s.verified,
        content_sha256=s.content_sha256,
        policy=s.policy.model_dump(mode="json") if s.policy else None,
        rationale=s.rationale,
        created_by=s.created_by,
        created_at=s.created_at,
    )


def _breach(b: Breach) -> BreachOut:
    return BreachOut(**b.__dict__)


def _health(h: VersionHealth, found: list[Breach] | None) -> VersionHealthOut:
    fields = {k: v for k, v in h.__dict__.items() if k not in ("as_of", "basis")}
    return VersionHealthOut(
        **fields | {"open_instruments": list(h.open_instruments)},
        breaches=None if found is None else [_breach(b) for b in found],
    )


@router.get("/policy", response_model=ActivePolicyOut)
async def active(_: OwnerPrincipal, engine: Engine, environment: EnvironmentQ = "paper") -> Any:
    """The policy the monitor would use now, or why there is none."""
    try:
        stored = await load_active_policy(engine, environment)
    except MonitoringUnavailableError as exc:
        return ActivePolicyOut(
            environment=environment,
            available=False,
            unavailable_reason=exc.reason,
            detail=exc.detail,
            active=None,
        )
    return ActivePolicyOut(
        environment=environment,
        available=True,
        unavailable_reason=None,
        detail=None,
        active=_out(stored),
    )


@router.get("/policies", response_model=list[PolicyOut])
async def history(_: OwnerPrincipal, engine: Engine, environment: EnvironmentQ = "paper") -> Any:
    """Every published version, newest first."""
    async with engine.connect() as conn:
        return [_out(s) for s in await list_policies(conn, environment)]


@router.post("/policies", response_model=PolicyOut, status_code=status.HTTP_201_CREATED)
async def publish(
    body: PublishIn,
    principal: OwnerPrincipal,
    request: Request,
    engine: Engine,
    keys: Keys,
) -> Any:
    await _reauthenticate(principal, body.password, body.totp_code, request, engine, keys)
    try:
        async with engine.begin() as conn:
            stored = await publish_policy(
                conn,
                principal,
                body.policy,
                rationale=body.rationale,
                expected_version=body.expected_version,
            )
    except MonitoringPolicyConflictError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    return _out(stored)


@router.get("/health", response_model=HealthOut)
async def health(_: OwnerPrincipal, engine: Engine) -> Any:
    """Every monitored version's paper health, and the conditions of the active policy it
    has reached. Simulated (paper) figures only."""
    now = utcnow()
    async with engine.connect() as conn:
        found = await version_health(conn, now=now)
        try:
            policy: StoredMonitoringPolicy | None = await active_policy(conn, "paper")
            reason = None
        except MonitoringUnavailableError as exc:
            policy, reason = None, exc.reason
    rules = policy.policy if policy is not None else None
    return HealthOut(
        as_of=now,
        policy_version=policy.version if policy is not None else None,
        policy_unavailable_reason=reason,
        versions=[_health(h, None if rules is None else breaches(rules, h)) for h in found],
    )
