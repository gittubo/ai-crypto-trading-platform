"""The strategy monitor (ADR 0011 §5): holds a version that reaches a condition of the
owner's monitoring policy.

One pass, run by the execution cycle before it executes approvals, so a breach found in a
pass stops the version's entries in that same pass:

- With a verified policy, every monitored version that is not held is measured (slice B's
  health) and, if it has reached any condition, held by the system principal with the
  first condition named. Each new hold raises a ``strategy_held`` warning, which the cycle
  then delivers like any alert. A version already held is left alone.
- With no policy, or one that fails verification, nothing is held, and one
  ``monitoring_unconfigured`` warning says so. It is raised once per cause (no policy, or
  that version failing): acknowledging it is final until the cause changes, so the owner
  is not told the same thing every minute.
- Each new hold also records a finding (``app.monitoring.findings``) in the same
  transaction, which queues the research job that opens a hypothesis for the owner.
- If the database cannot be read, the pass fails and the cycle does not execute approvals.

The monitor only ever holds. Releasing is the owner's (ADR 0011 §2), and a release starts
the measurement afresh (``app.monitoring.health``).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Final

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.auth.service import Principal, PrincipalKind
from app.core.logging import get_logger
from app.monitoring.findings import record_finding
from app.monitoring.health import Breach, VersionHealth, breaches
from app.monitoring.service import version_health
from app.monitoring.store import MonitoringUnavailableError, load_active_policy
from app.risk import holds
from app.risk.alerts import raise_alert

ENVIRONMENT: Final = "paper"
MAX_REASON: Final = 2000
log = get_logger(__name__)


@dataclass
class MonitorReport:
    policy_version: int | None = None
    unconfigured: str | None = None  # why nothing was evaluated
    evaluated: int = 0  # versions measured against the policy
    held: list[int] = field(default_factory=list)  # versions held by this pass


def unconfigured_key(exc: MonitoringUnavailableError) -> str:
    """One alert per cause: no policy at all, or the newest version failing verification
    (``exc.detail`` names it)."""
    return f"monitoring_unconfigured:{ENVIRONMENT}:{exc.reason}:{exc.detail}"[:300]


def hold_reason(health: VersionHealth, found: list[Breach]) -> str:
    conditions = "; ".join(f"{b.condition}: {b.detail} (threshold {b.threshold})" for b in found)
    return f"monitoring policy breached ({health.basis}): {conditions}"[:MAX_REASON]


async def _acknowledged(conn: AsyncConnection, key: str) -> bool:
    row = await conn.execute(
        text("SELECT 1 FROM alerts WHERE dedupe_key = :k AND acknowledged_at IS NOT NULL"),
        {"k": key},
    )
    return row.first() is not None


async def _unconfigured(
    engine: AsyncEngine, principal: Principal, exc: MonitoringUnavailableError, now: datetime
) -> None:
    key = unconfigured_key(exc)
    async with engine.begin() as conn:
        if await _acknowledged(conn, key):
            return
        await raise_alert(
            conn,
            principal,
            kind="monitoring_unconfigured",
            subject="No monitoring policy is in force: no strategy is held automatically",
            detail=f"{exc.detail}. Publish a monitoring policy to have the monitor hold "
            "strategy versions that reach its conditions.",
            dedupe_key=key,
            now=now,
        )


async def _hold(
    engine: AsyncEngine,
    principal: Principal,
    health: VersionHealth,
    found: list[Breach],
    now: datetime,
) -> bool:
    async with engine.begin() as conn:
        event, changed = await holds.hold(
            conn,
            principal,
            health.version_id,
            reason=hold_reason(health, found),
            condition=found[0].condition,
            measured_since=health.measured_since,
        )
        if not changed or event is None:
            return False
        await record_finding(conn, principal, hold_id=event.id, health=health, found=found)
        name = f"strategy {health.strategy_id} version {health.version_number}"
        await raise_alert(
            conn,
            principal,
            kind="strategy_held",
            subject=f"The monitor held {name}: {found[0].condition}",
            detail=f"{event.reason}. Its entries are refused until you release it; exits "
            "and protective orders continue.",
            dedupe_key=f"strategy_held:{event.id}",
            now=now,
        )
    log.warning(
        "strategy_held_by_monitor",
        version_id=health.version_id,
        conditions=[b.condition for b in found],
    )
    return True


async def run_monitor(engine: AsyncEngine, principal: Principal, *, now: datetime) -> MonitorReport:
    """One pass. ``principal`` is the system principal the holds and alerts are made by."""
    if principal.kind is not PrincipalKind.SYSTEM:
        raise PermissionError("only the system monitor holds on a policy condition")
    report = MonitorReport()
    try:
        stored = await load_active_policy(engine, ENVIRONMENT)
    except MonitoringUnavailableError as exc:
        if exc.reason == "database_unavailable":
            raise
        report.unconfigured = exc.reason
        await _unconfigured(engine, principal, exc, now)
        return report
    policy = stored.policy
    if policy is None:  # pragma: no cover - load_active_policy returns verified policies
        raise RuntimeError("an unverified policy was loaded")
    report.policy_version = stored.version
    async with engine.connect() as conn:
        measured = await version_health(conn, now=now)
    for health in measured:
        if health.held:
            continue
        report.evaluated += 1
        found = breaches(policy, health)
        if found and await _hold(engine, principal, health, found, now):
            report.held.append(health.version_id)
    return report
