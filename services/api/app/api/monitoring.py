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
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from app.api.risk import Engine, EnvironmentQ, Keys, _reauthenticate
from app.auth.deps import OwnerPrincipal, utcnow
from app.monitoring.health import (
    BASIS,
    MAX_VALUATION_AGE,
    PERSISTENT_STALENESS,
    PNL_DRAWDOWN_METHOD,
    Breach,
    VersionHealth,
    breaches,
    staleness_breach,
    unmeasured,
)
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


class BaselineOut(BaseModel):
    run_id: int
    finished_at: datetime
    test_bars: int
    test_trades: int
    expectancy_pct: Decimal | None
    round_trip_cost_bps: Decimal


class DriftOut(BaseModel):
    """Paper results since the version entered paper trading (or the newest release),
    against the walk-forward test windows of the backtest it was promoted on."""

    basis: str
    baseline: BaselineOut | None
    no_baseline: str | None
    since: datetime | None
    paper_bars: int
    paper_trades: int
    expected_trades: Decimal | None
    trades_per_100_bars: Decimal
    expected_per_100_bars: Decimal | None
    expectancy_pct: Decimal | None
    expected_expectancy_pct: Decimal | None
    cost_bps: Decimal | None
    modelled_cost_bps: Decimal | None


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
    # How the open positions behind ``unrealised`` and ``net`` were valued: from the
    # account's marks as of ``valued_at``. Only "fresh" and "not_needed" make them current.
    valued_at: datetime | None
    valuation: Literal["not_needed", "fresh", "stale", "unavailable"]
    valuation_source: str
    drift: DriftOut | None
    # None when no verified policy is active: nothing was evaluated. A stale valuation
    # that has lasted is listed (``stale_valuation``) whatever the policy.
    breaches: list[BreachOut] | None
    # Conditions that need current prices and could not be judged on these: not met, not
    # passed (ADR 0011 §5a).
    unmeasured: list[str]
    account_id: str
    accounting_model: str
    venue_profile: str


class HealthOut(BaseModel):
    basis: str = BASIS
    drawdown_method: str = PNL_DRAWDOWN_METHOD
    max_valuation_age_seconds: int = int(MAX_VALUATION_AGE.total_seconds())
    persistent_staleness_seconds: int = int(PERSISTENT_STALENESS.total_seconds())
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
        policy=s.policy.body() if s.policy else None,
        rationale=s.rationale,
        created_by=s.created_by,
        created_at=s.created_at,
    )


def _breach(b: Breach) -> BreachOut:
    return BreachOut(**b.__dict__)


def _found(policy: MonitoringPolicy | None, h: VersionHealth, now: datetime) -> list[Breach] | None:
    stale = staleness_breach(h, now)
    if policy is None:
        return None if stale is None else [stale]
    return ([] if stale is None else [stale]) + breaches(policy, h)


def _health(h: VersionHealth, found: list[Breach] | None) -> VersionHealthOut:
    fields = {k: v for k, v in h.__dict__.items() if k not in ("as_of", "basis", "drift")}
    drift = None
    if h.drift is not None:
        d = h.drift
        baseline = None if d.baseline is None else BaselineOut(**d.baseline.__dict__)
        drift = DriftOut(**(d.__dict__ | {"baseline": baseline}))
    return VersionHealthOut(
        **fields | {"open_instruments": list(h.open_instruments), "drift": drift},
        breaches=None if found is None else [_breach(b) for b in found],
        unmeasured=list(unmeasured(h)),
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
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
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
        versions=[_health(h, _found(rules, h, now)) for h in found],
    )
