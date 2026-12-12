"""Paper evidence: whether a version's forward paper trading counts as evidence for review
(ADR 0011 §9, M8 slice G).

The lifecycle's PAPER_TRADING -> ELIGIBLE_FOR_REVIEW step needs ``paper_evidence``. This
module decides it from the same paper health the monitor reads, under a versioned policy
fixed before any result is seen (blueprint §13). These are research thresholds, like the
validation policy (D7), not trading risk limits, which stay the owner's.

The window is the drift window: from the version's first entry into paper trading, or from
the owner's newest release of a hold if later. A met verdict promotes nothing by itself: it
only lets the owner or the pipeline take the step. Approval for live still needs the owner,
re-authenticated, and live trading still cannot start in this build.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from typing import Any, Final

from sqlalchemy.ext.asyncio import AsyncConnection

from app.monitoring.health import BASIS, VersionHealth
from app.monitoring.service import version_health
from app.risk import alerts


@dataclass(frozen=True, slots=True)
class PaperEvidencePolicy:
    """Fixed per version: a change is a new version, and every verdict names its version."""

    version: str = "1"
    min_days: int = 30  # about 180 bars at 4h, so more than a few weeks of one market
    min_closed_trades: int = 15  # the out-of-sample floor of validation policy v1


DEFAULT_PAPER_POLICY: Final = PaperEvidencePolicy()


@dataclass(frozen=True, slots=True)
class PaperVerdict:
    met: bool
    reasons: tuple[str, ...]  # why it is not met; empty when met
    policy_version: str
    since: datetime | None
    days: int | None
    closed_trades: int | None
    net: str | None  # quote currency, after fees, as a string to keep it exact
    held: bool
    halting_alert: bool
    basis: str = BASIS


def assess(
    health: VersionHealth | None,
    *,
    halting_alert: bool,
    now: datetime,
    policy: PaperEvidencePolicy = DEFAULT_PAPER_POLICY,
) -> PaperVerdict:
    """A pure judgement of one version's paper record. Every unmet condition is listed."""
    reasons: list[str] = []
    if health is None:
        reasons.append("the version has no paper-trading record")
        if halting_alert:
            reasons.append("an open alert halts trading; resolve it first")
        return PaperVerdict(
            met=False,
            reasons=tuple(reasons),
            policy_version=policy.version,
            since=None,
            days=None,
            closed_trades=None,
            net=None,
            held=False,
            halting_alert=halting_alert,
        )
    drift = health.drift
    since = drift.since if drift is not None else None
    days: int | None = None
    trades: int | None = None
    if drift is None or since is None:
        reasons.append("the version never entered paper trading")
    else:
        days = (now - since) // timedelta(days=1)
        if days < policy.min_days:
            reasons.append(
                f"{days} days of paper trading since {since:%Y-%m-%d}; {policy.min_days} are needed"
            )
        trades = drift.paper_trades
        if trades < policy.min_closed_trades:
            reasons.append(
                f"{trades} closed paper trades in that window; "
                f"{policy.min_closed_trades} are needed"
            )
    if health.net is None:
        reasons.append("the paper result could not be valued (an open position has no mark)")
    elif health.net <= 0:
        reasons.append("the paper result is not positive after fees")
    if health.held:
        reasons.append("monitoring holds the version")
    if halting_alert:
        reasons.append("an open alert halts trading; resolve it first")
    return PaperVerdict(
        met=not reasons,
        reasons=tuple(reasons),
        policy_version=policy.version,
        since=since,
        days=days,
        closed_trades=trades,
        net=None if health.net is None else str(health.net),
        held=health.held,
        halting_alert=halting_alert,
    )


async def paper_evidence_all(
    conn: AsyncConnection,
    version_ids: list[int],
    *,
    now: datetime,
    policy: PaperEvidencePolicy = DEFAULT_PAPER_POLICY,
) -> dict[int, PaperVerdict]:
    """Verdicts for several versions from one health read, in the caller's transaction."""
    if not version_ids:
        return {}
    by_id = {h.version_id: h for h in await version_health(conn, now=now)}
    halting = await alerts.first_halting(conn) is not None
    return {
        v: assess(by_id.get(v), halting_alert=halting, now=now, policy=policy) for v in version_ids
    }


async def paper_evidence(
    conn: AsyncConnection,
    version_id: int,
    *,
    now: datetime,
    policy: PaperEvidencePolicy = DEFAULT_PAPER_POLICY,
) -> PaperVerdict:
    return (await paper_evidence_all(conn, [version_id], now=now, policy=policy))[version_id]


def as_dict(verdict: PaperVerdict) -> dict[str, Any]:
    """JSON-ready: an error detail is not passed through FastAPI's encoder."""
    out = asdict(verdict)
    out["reasons"] = list(verdict.reasons)
    out["since"] = None if verdict.since is None else verdict.since.isoformat()
    return out
