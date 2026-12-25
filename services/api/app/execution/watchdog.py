"""The watchdog for a pass that hangs (ADR 0010 §13, plan revision 1.47).

A pass that hangs keeps its account's lock, so nothing runs for that account, stops
included. The worker runs one pass at a time, so the hung pass cannot report itself and no
later one starts to. This runs beside it, in a task of its own: once a minute it reads which
passes hold a lock and since when, whatever process they run in, raises ``pass_stuck`` for
one that has run too long, and delivers the alert itself.

It only tells the owner. It places nothing, ends no pass and takes no account's lock. It
cannot see a worker that has stopped, or one whose event loop is blocked.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Final

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core import accounts
from app.core.logging import get_logger
from app.execution.accounting import system_principal
from app.execution.notify import Notifier, deliver_pending
from app.risk.alerts import raise_alert

# A pass takes seconds, and one is due every minute.
STUCK_AFTER: Final = timedelta(minutes=5)
EVERY: Final = 60.0
TIMEOUT: Final = 45.0  # a watchdog that hangs with the pass would say nothing
log = get_logger(__name__)

# ``pass_locks`` names its session after the time the pass began, by the database's clock.
_HELD: Final = (
    "SELECT p.account_id FROM paper_accounts p "
    "JOIN pg_locks l ON l.locktype = 'advisory' AND l.granted AND l.objsubid = 1 "
    "AND l.database = (SELECT oid FROM pg_database WHERE datname = current_database()) "
    "AND (CAST(CAST(l.classid AS bigint) << 32 AS bigint) | CAST(l.objid AS bigint)) "
    "= CAST(hashtext('execution_cycle:' || p.account_id) AS bigint) "
    "JOIN pg_stat_activity a ON a.pid = l.pid "
    "WHERE CASE WHEN a.application_name ~ '^execution_pass:[0-9]+$' "
    "THEN extract(epoch FROM clock_timestamp()) "
    "- CAST(split_part(a.application_name, ':', 2) AS bigint) >= :after ELSE false END "
    "ORDER BY p.account_id"
)


def _utcnow() -> datetime:
    return datetime.now(UTC)


async def check(
    engine: AsyncEngine, notifier: Notifier | None, *, after: timedelta = STUCK_AFTER
) -> list[str]:
    """Raise and deliver an alert for each account whose pass has run ``after`` or longer.
    Returns those accounts."""
    async with engine.connect() as conn:
        rows = await conn.execute(text(_HELD), {"after": after.total_seconds()})
        stuck = [str(r.account_id) for r in rows]
    if not stuck:
        return []
    minutes = int(after.total_seconds() // 60)
    async with engine.begin() as conn:
        principal = await system_principal(conn)
        for account in stuck:
            log.error("account_pass_stuck", account=account)
            await raise_alert(
                conn,
                principal,
                kind="pass_stuck",
                subject=f"The paper trading pass for account {account} is stuck",
                detail=(
                    f"It has run for {minutes} minutes or more and normally takes seconds. "
                    "Until it ends, nothing runs for this account: no fills are recorded, no "
                    "stops are placed and no orders go out. Other accounts may be waiting for "
                    "it too. Restart the execution worker; the reconciliation runbook, "
                    "'Passes that overlap', says what to do if that does not help."
                ),
                dedupe_key=accounts.scoped(account, "pass_stuck"),
                now=_utcnow(),
            )
    if notifier is not None:
        await deliver_pending(engine, notifier)
    return stuck


async def watch(engine: AsyncEngine, notifier: Notifier | None, *, every: float = EVERY) -> None:
    """Check until cancelled. A check that fails is logged and the next one tries again."""
    while True:
        await asyncio.sleep(every)
        try:
            async with asyncio.timeout(TIMEOUT):
                await check(engine, notifier)
        except Exception as exc:
            log.error("pass_watchdog_failed", error=type(exc).__name__)
