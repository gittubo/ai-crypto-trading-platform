"""Loading the health of every monitored strategy version (ADR 0011 §4).

A version is monitored while it is in a paper state, and also afterwards for as long as it
has orders: a version moved back to research may still hold a position. Reading only; the
monitor that acts on a breach is slice C.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from decimal import Decimal
from typing import Final

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.monitoring.health import DecisionRow, FillRow, VersionHealth, summarise
from app.risk import holds
from app.risk.account import account_state
from app.risk.checks import PAPER_STATES
from app.risk.service import RiskUnavailableError

# The newest decisions read per version. A threshold above this could never be reached,
# so the policy's bound on hold_at_consecutive_data_no_trades is the same number.
DECISION_WINDOW: Final = 1000

_VERSIONS = """
    SELECT v.id, v.strategy_id, v.number, v.state, v.state_changed_at,
           v.spec -> 'market' ->> 'timeframe' AS timeframe
    FROM strategy_versions v
    WHERE v.state = ANY(:states) OR EXISTS (SELECT 1 FROM orders o WHERE o.version_id = v.id)
    ORDER BY v.id
"""
_FILLS = """
    SELECT o.version_id, o.instrument, o.side, f.quantity, f.price, f.fee, f.filled_at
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
_DECISION_COUNTS = """
    SELECT version_id, count(*) AS n FROM trade_decisions
    WHERE mode = 'paper' AND version_id = ANY(:ids) GROUP BY version_id
"""


async def _marks(conn: AsyncConnection) -> dict[str, Decimal]:
    try:
        state = await account_state(conn)
    except RiskUnavailableError:
        return {}  # no readable account: open positions are left unmeasured
    return {p.instrument: p.mark_price for p in state.positions}


async def version_health(conn: AsyncConnection, *, now: datetime) -> list[VersionHealth]:
    """The health of every monitored version at ``now``, ordered by version id."""
    versions = list(await conn.execute(text(_VERSIONS), {"states": sorted(PAPER_STATES)}))
    if not versions:
        return []
    ids = [v.id for v in versions]
    fills: dict[int, list[FillRow]] = defaultdict(list)
    for r in await conn.execute(text(_FILLS), {"ids": ids}):
        fills[r.version_id].append(
            FillRow(r.instrument, r.side, r.quantity, r.price, r.fee, r.filled_at)
        )
    decisions: dict[int, list[DecisionRow]] = defaultdict(list)
    rows = await conn.execute(text(_DECISIONS), {"ids": ids, "window": DECISION_WINDOW})
    for r in rows:
        decisions[r.version_id].append(DecisionRow(r.kind, r.reason, r.bar_open_time))
    counts = {
        r.version_id: int(r.n) for r in await conn.execute(text(_DECISION_COUNTS), {"ids": ids})
    }
    marks = await _marks(conn)
    held = {h.version_id for h in await holds.active_holds(conn)}
    return [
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
            marks=marks,
            active_since=v.state_changed_at,
            now=now,
        )
        for v in versions
    ]
