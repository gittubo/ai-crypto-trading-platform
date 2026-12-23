"""Loading the health of every monitored strategy version (ADR 0011 §4).

A version is monitored while it is in a paper state, and also afterwards for as long as it
has orders: a version moved back to research may still hold a position. Reading only; the
monitor that acts on a breach is ``app.monitoring.monitor``.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Final

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.monitoring.drift import Baseline, baseline_from_run
from app.monitoring.health import (
    MAX_VALUATION_AGE,
    DecisionRow,
    FillRow,
    VersionHealth,
    summarise,
    valuation_status,
)
from app.risk import holds
from app.risk.account import account_state
from app.risk.checks import PAPER_STATES
from app.risk.service import RiskUnavailableError

# The newest decisions read per version. A threshold above this could never be reached,
# so the policy's bound on hold_at_consecutive_data_no_trades is the same number.
DECISION_WINDOW: Final = 1000

_VERSIONS = """
    SELECT v.id, v.account_id, a.accounting_model, v.venue_profile, v.strategy_id,
           v.number, v.state, v.state_changed_at,
           v.spec -> 'market' ->> 'timeframe' AS timeframe
    FROM strategy_versions v JOIN paper_accounts a USING (account_id)
    WHERE v.state = ANY(:states) OR EXISTS (SELECT 1 FROM orders o WHERE o.version_id = v.id)
    ORDER BY v.id
"""
_FILLS = """
    SELECT o.version_id, o.instrument, o.side, o.order_type, o.costs, f.quantity, f.price,
           f.fee, f.filled_at
    FROM fills f JOIN orders o ON o.id = f.order_id
    WHERE o.version_id = ANY(:ids)
    ORDER BY f.id
"""
_DECISIONS = """
    SELECT version_id, kind, reason, bar_open_time FROM (
        SELECT version_id, kind, reason, bar_open_time,
               row_number() OVER (PARTITION BY version_id ORDER BY bar_open_time DESC, id DESC)
                 AS newest
        FROM trade_decisions WHERE mode = 'paper' AND version_id = ANY(:ids)
    ) d WHERE newest <= :window
"""
# The owner's newest release per version, and the account's marks at that moment.
_RELEASES = """
    SELECT DISTINCT ON (version_id) version_id, created_at FROM strategy_holds
    WHERE action = 'release' AND version_id = ANY(:ids)
    ORDER BY version_id, id DESC
"""
_MARKS_AT = """
    SELECT positions FROM paper_account_snapshots WHERE account_id = :a AND as_of <= :t
    ORDER BY as_of DESC, id DESC LIMIT 1
"""
# When each version first entered paper trading, and the newest successful backtest that
# had finished by then: the run whose walk-forward evidence the promotion rested on.
_BASELINES = """
    SELECT t.version_id, t.created_at AS entered, r.id AS run_id, r.finished_at, r.result,
           r.costs, r.verdicts
    FROM (
        SELECT DISTINCT ON (version_id) version_id, created_at FROM strategy_transitions
        WHERE to_state = 'paper_trading' AND version_id = ANY(:ids)
        ORDER BY version_id, id
    ) t
    LEFT JOIN LATERAL (
        SELECT id, finished_at, result, costs, verdicts FROM backtest_runs
        WHERE version_id = t.version_id AND status = 'succeeded'
          AND finished_at <= t.created_at
        ORDER BY id DESC LIMIT 1
    ) r ON true
"""
_DECISION_COUNTS = """
    SELECT version_id, count(*) AS n FROM trade_decisions
    WHERE mode = 'paper' AND version_id = ANY(:ids) GROUP BY version_id
"""


async def _marks(
    conn: AsyncConnection, account_id: str
) -> tuple[dict[str, Decimal], datetime | None]:
    """The account's newest marks and the time they are as of."""
    try:
        state = await account_state(conn, account_id)
    except RiskUnavailableError:
        return {}, None  # no readable account: open positions are left unmeasured
    return {p.instrument: p.mark_price for p in state.positions}, state.as_of


async def _marks_at(conn: AsyncConnection, account_id: str, at: datetime) -> dict[str, Decimal]:
    """The marks of the account's newest snapshot at or before ``at``. An instrument missing
    here leaves a drawdown since a release unmeasured."""
    row = (await conn.execute(text(_MARKS_AT), {"a": account_id, "t": at})).one_or_none()
    if row is None:
        return {}
    return {p["instrument"]: Decimal(str(p["mark_price"])) for p in row.positions}


def _crossing_bps(order_type: str, costs: dict[str, str]) -> Decimal:
    """A limit fill is never crossed; market and stop fills pay half the spread and the
    slippage of the order's cost model."""
    if order_type == "limit":
        return Decimal(0)
    return Decimal(str(costs["half_spread_bps"])) + Decimal(str(costs["slippage_bps"]))


def _baseline(row: Any) -> tuple[Baseline | None, str | None]:
    if row.run_id is None:
        return None, "no successful backtest had finished when it entered paper trading"
    shown = any(
        v["requirement"] == "walk_forward_evidence" and v["satisfied"] for v in row.verdicts
    )
    if not shown:
        return None, f"backtest run {row.run_id} did not show walk-forward evidence"
    return baseline_from_run(row.run_id, row.finished_at, row.result, row.costs), None


async def version_health(
    conn: AsyncConnection, *, now: datetime, max_valuation_age: timedelta = MAX_VALUATION_AGE
) -> list[VersionHealth]:
    """The health of every monitored version at ``now``, ordered by version id. Each says
    how old the marks valuing its open positions are (``valuation``): a stale or missing
    valuation is labelled, never shown as current. Holds are still judged on the newest
    marks there are, so a stale price never lifts a hold; the risk gateway separately
    refuses entries on a stale account (ADR 0009 §5)."""
    versions = list(await conn.execute(text(_VERSIONS), {"states": sorted(PAPER_STATES)}))
    if not versions:
        return []
    ids = [v.id for v in versions]
    fills: dict[int, list[FillRow]] = defaultdict(list)
    for r in await conn.execute(text(_FILLS), {"ids": ids}):
        fills[r.version_id].append(
            FillRow(
                r.instrument,
                r.side,
                r.quantity,
                r.price,
                r.fee,
                r.filled_at,
                _crossing_bps(r.order_type, r.costs),
            )
        )
    decisions: dict[int, list[DecisionRow]] = defaultdict(list)
    rows = await conn.execute(text(_DECISIONS), {"ids": ids, "window": DECISION_WINDOW})
    for r in rows:
        decisions[r.version_id].append(DecisionRow(r.kind, r.reason, r.bar_open_time))
    counts = {
        r.version_id: int(r.n) for r in await conn.execute(text(_DECISION_COUNTS), {"ids": ids})
    }
    # A version is valued at its own account's marks only.
    account_of = {v.id: v.account_id for v in versions}
    row_of = {v.id: v for v in versions}
    valued = {a: await _marks(conn, a) for a in sorted(set(account_of.values()))}
    held = {h.version_id for h in await holds.active_holds(conn)}
    released = {
        r.version_id: r.created_at for r in await conn.execute(text(_RELEASES), {"ids": ids})
    }
    marks_then = {vid: await _marks_at(conn, account_of[vid], at) for vid, at in released.items()}
    entered: dict[int, datetime] = {}
    baselines: dict[int, tuple[Baseline | None, str | None]] = {}
    for r in await conn.execute(text(_BASELINES), {"ids": ids}):
        entered[r.version_id] = r.entered
        baselines[r.version_id] = _baseline(r)
    never = (None, "it never entered paper trading")
    found = [
        summarise(
            version_id=v.id,
            strategy_id=v.strategy_id,
            version_number=v.number,
            state=v.state,
            timeframe=v.timeframe,
            held=v.id in held,
            fills=fills[v.id],
            decisions=decisions[v.id],
            decision_count=counts.get(v.id, 0),
            marks=valued[v.account_id][0],
            active_since=v.state_changed_at,
            now=now,
            since=released.get(v.id),
            since_marks=marks_then.get(v.id),
            paper_since=entered.get(v.id),
            baseline=baselines.get(v.id, never)[0],
            no_baseline=baselines.get(v.id, never)[1],
        )
        for v in versions
    ]
    return [
        replace(
            h,
            valued_at=valued[account_of[h.version_id]][1] if h.open_instruments else None,
            valuation=valuation_status(
                h.open_instruments,
                h.net,
                valued[account_of[h.version_id]][1],
                now,
                max_valuation_age,
            ),
            account_id=account_of[h.version_id],
            accounting_model=row_of[h.version_id].accounting_model,
            venue_profile=row_of[h.version_id].venue_profile,
        )
        for h in found
    ]
