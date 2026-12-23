"""The execution cycle (ADR 0010 §13, slice E): one pass of paper execution, run by the
execution worker once a minute.

In order:

1. the paper venue matches open orders against closed bars;
2. reconciliation syncs working orders and raises alerts for anything that disagrees;
3. recorded fills are applied to the paper account;
4. what is held and not offered by a working sell gets a stop (the first one with its take
   profit), and protection still unsent is sent; during a stale-price halt stops still go
   out (ADR 0010 §10a);
5. the strategy monitor holds versions that reached a condition of the owner's monitoring
   policy (ADR 0011 §5);
6. approved, unexpired risk checks with no order yet are executed;
7. open positions are marked at the newest closed bar;
8. open alerts are delivered, when a notifier is configured.

Steps 4 and 6 place orders. A halt (kill switch, or an alert awaiting the owner) skips what
it does not allow for this pass, and it is not an error. If the monitor fails, step 6 is
skipped (no entry goes ahead without a completed monitor pass) but marking still runs,
and the error is raised at the end. Any other failure stops the pass where it is: later
steps do not run, alerts are still delivered, and the error is raised for the job record.
Each step is idempotent, so the next pass takes up where this one stopped.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Final

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core import accounts
from app.core.logging import get_logger
from app.execution.accounting import apply_fills, mark, system_principal
from app.execution.adapter import require_paper
from app.execution.executor import ConcurrentOrderUpdateError, Executor, NotExecutableError
from app.execution.notify import Notifier, deliver_pending
from app.execution.paper import PaperVenue
from app.execution.reconcile import Reconciler
from app.monitoring.monitor import run_monitor
from app.risk.kill_switch import TradingHaltedError

KIND: Final = "execution.cycle"
APPLY_BATCH: Final = 100
log = get_logger(__name__)

# The newest entry per instrument that has filled, even in part, while what is held is not
# all offered by working sells, or while it has protection still unsent (ADR 0010 §10a).
# Only the newest: an older entry's position was closed before this one opened.
_TO_PROTECT: Final = (
    "SELECT e.client_order_id FROM (SELECT DISTINCT ON (instrument) id, client_order_id, "
    "instrument FROM orders WHERE venue = :venue AND purpose = 'decision' AND side = 'buy' "
    "AND filled_quantity > 0 ORDER BY instrument, id DESC) e "
    "WHERE (SELECT coalesce(sum(CASE WHEN o.side = 'buy' THEN f.quantity ELSE -f.quantity END), "
    "0) FROM fills f JOIN orders o ON o.id = f.order_id WHERE o.instrument = e.instrument) "
    "> (SELECT coalesce(sum(s.quantity - s.filled_quantity), 0) FROM orders s "
    "WHERE s.instrument = e.instrument AND s.side = 'sell' "
    "AND s.state NOT IN ('filled', 'cancelled', 'rejected', 'expired')) "
    "OR EXISTS (SELECT 1 FROM orders c WHERE c.parent_order_id = e.id "
    "AND c.state = 'pending_submit' AND c.submit_attempts = 0) ORDER BY e.id"
)
_TO_EXECUTE: Final = (
    "SELECT r.id FROM risk_checks r WHERE r.outcome = 'approved' AND r.expires_at > :now "
    "AND NOT EXISTS (SELECT 1 FROM orders o WHERE o.risk_check_id = r.id) ORDER BY r.id"
)


@dataclass
class CycleReport:
    matched: int = 0
    synced: int = 0
    findings: int = 0
    applied: int = 0
    protected: int = 0  # protective orders sent, or found still to send
    executed: int = 0  # orders made from approvals
    skipped: list[str] = field(default_factory=list)  # why an order was not placed
    monitored: bool = False  # the monitor pass completed
    unconfigured: str | None = None  # why the monitor evaluated nothing
    held: list[int] = field(default_factory=list)  # versions the monitor held
    marked: bool = False
    delivered: int = 0
    halted: str | None = None


class ExecutionCycle:
    def __init__(
        self,
        executor: Executor,
        venue: PaperVenue,
        *,
        notifier: Notifier | None = None,
    ) -> None:
        self.executor = executor
        self.venue = venue
        self.notifier = notifier

    @property
    def _engine(self) -> AsyncEngine:
        return self.executor.engine

    async def run(self) -> CycleReport:
        require_paper(self.executor.adapter, self.executor.mode)
        report = CycleReport()
        error: Exception | None = None
        try:
            report.matched = await self.venue.match()
            reconciled = await Reconciler(self.executor).run()
            report.synced, report.findings = reconciled.synced, len(reconciled.findings)
            report.applied = await self._apply()
            await self._placing(report, self._protect)
            try:
                await self._monitor(report)
            except Exception as exc:
                error = exc
                log.error("monitor_failed", error=type(exc).__name__)
            else:
                await self._placing(report, self._execute)
            report.marked = await self._mark()
        except Exception as exc:
            error = exc
        if self.notifier is not None:
            report.delivered = await deliver_pending(
                self._engine, self.notifier, now=self.executor.now
            )
        log.info(
            "execution_cycle",
            matched=report.matched,
            synced=report.synced,
            findings=report.findings,
            applied=report.applied,
            protected=report.protected,
            executed=report.executed,
            monitored=report.monitored,
            held=len(report.held),
            marked=report.marked,
            delivered=report.delivered,
            halted=report.halted is not None,
            failed=None if error is None else type(error).__name__,
        )
        if error is not None:
            raise error
        return report

    async def _placing(
        self, report: CycleReport, step: Callable[[CycleReport], Awaitable[None]]
    ) -> None:
        if report.halted is not None:
            return
        try:
            await step(report)
        except TradingHaltedError as exc:
            report.halted = str(exc)
            log.warning("execution_halted", reason=str(exc))

    async def _apply(self) -> int:
        total = 0
        while True:
            async with self._engine.begin() as conn:
                n = await apply_fills(conn, accounts.LEGACY, limit=APPLY_BATCH)
            total += n
            if n < APPLY_BATCH:
                return total

    async def _protect(self, report: CycleReport) -> None:
        async with self._engine.connect() as conn:
            rows = await conn.execute(text(_TO_PROTECT), {"venue": self.executor.adapter.name})
            entries = [r.client_order_id for r in rows]
        for cid in entries:
            try:
                report.protected += len(await self.executor.protect(cid))
            except (NotExecutableError, ConcurrentOrderUpdateError) as exc:
                report.skipped.append(f"protect {cid}: {exc}")
                log.warning("protection_skipped", client_order_id=cid, reason=str(exc))

    async def _monitor(self, report: CycleReport) -> None:
        async with self._engine.connect() as conn:
            principal = await system_principal(conn)
        result = await run_monitor(self._engine, principal, now=self.executor.now())
        report.monitored = True
        report.unconfigured, report.held = result.unconfigured, result.held

    async def _execute(self, report: CycleReport) -> None:
        async with self._engine.connect() as conn:
            rows = await conn.execute(text(_TO_EXECUTE), {"now": self.executor.now()})
            checks = [r.id for r in rows]
        halted: str | None = None
        for check_id in checks:
            try:
                await self.executor.execute(check_id)
                report.executed += 1
            except (NotExecutableError, ConcurrentOrderUpdateError) as exc:
                report.skipped.append(f"risk check {check_id}: {exc}")
                log.warning("approval_skipped", risk_check_id=check_id, reason=str(exc))
            except TradingHaltedError as exc:
                # An entry the halt stops must not stop an exit the halt allows (§10a).
                halted = halted or str(exc)
        if halted is not None:
            raise TradingHaltedError(halted)

    async def _mark(self) -> bool:
        async with self._engine.begin() as conn:
            return await mark(conn, accounts.LEGACY, now=self.executor.now()) is not None


def minute_key(now: datetime) -> str:
    """The idempotency key of the cycle job for ``now``'s minute: one cycle per minute."""
    return f"{KIND}:{now.astimezone(UTC).replace(second=0, microsecond=0).isoformat()}"
