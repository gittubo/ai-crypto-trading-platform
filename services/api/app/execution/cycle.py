"""The execution cycle (ADR 0010 §13, slice E): one pass of paper execution, run by the
execution worker once a minute.

Steps 1 to 4 run for each paper account in turn, then step 5 once for all versions, then
steps 6 and 7 for each account (D-A8). What fails in one account's steps ends that account's
pass only. The kill switch and a halting alert stop both, whichever account raised it (G9).
An account another pass is already running for is skipped, and it is not an error
(``app.execution.pass_lock``).

In order:

1. the paper venue matches open orders against closed bars;
2. reconciliation syncs working orders and raises alerts for anything that disagrees;
3. recorded fills are applied to the paper account;
4. an exit an earlier pass recorded but did not send is sent; then what is held and not
   offered by a working sell gets a stop (the first one with its take profit), and
   protection still unsent is sent; during a stale-price halt stops still go out
   (ADR 0010 §10a);
5. the strategy monitor holds versions that reached a condition of the owner's monitoring
   policy (ADR 0011 §5);
6. buys an earlier pass recorded but did not send are sent or withdrawn, then approved,
   unexpired risk checks with no order yet are executed;
7. open positions are marked at the newest closed bar;
8. open alerts are delivered, when a notifier is configured.

Steps 4 and 6 place orders. A halt (kill switch, or an alert awaiting the owner) skips what
it does not allow for this pass, and it is not an error. If the monitor fails, step 6 is
skipped (no entry goes ahead without a completed monitor pass) but marking still runs,
and the error is raised at the end. Any other failure stops the account's pass where it is:
its later steps do not run, alerts are still delivered, and the first error is raised for
the job record.
Each step is idempotent, so the next pass takes up where this one stopped.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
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
from app.execution.pass_lock import PassLocks, pass_locks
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
    "instrument FROM orders WHERE venue = :venue AND account_id = :account "
    "AND purpose = 'decision' AND side = 'buy' AND filled_quantity > 0 "
    "ORDER BY instrument, id DESC) e "
    "WHERE (SELECT coalesce(sum(CASE WHEN o.side = 'buy' THEN f.quantity ELSE -f.quantity END), "
    "0) FROM fills f JOIN orders o ON o.id = f.order_id WHERE o.instrument = e.instrument "
    "AND o.account_id = :account) "
    "> (SELECT coalesce(sum(s.quantity - s.filled_quantity), 0) FROM orders s "
    "WHERE s.instrument = e.instrument AND s.account_id = :account AND s.side = 'sell' "
    "AND s.state NOT IN ('filled', 'cancelled', 'rejected', 'expired')) "
    "OR EXISTS (SELECT 1 FROM orders c WHERE c.parent_order_id = e.id "
    "AND c.state = 'pending_submit' AND c.submit_attempts = 0) ORDER BY e.id"
)
_UNSENT: Final = (
    "SELECT client_order_id FROM orders WHERE venue = :venue AND account_id = :account "
    "AND purpose = 'decision' AND side = :side AND state = 'pending_submit' "
    "AND submit_attempts = 0 ORDER BY id"
)
_TO_EXECUTE: Final = (
    "SELECT r.id FROM risk_checks r WHERE r.account_id = :account "
    "AND r.outcome = 'approved' AND r.expires_at > :now "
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
    overlapped: list[str] = field(default_factory=list)  # accounts another pass was running


@dataclass
class Desk:
    """One account's executor and the venue it trades on. ``stopped`` is set for the rest of
    a pass once a step failed or another pass has the account, ``halted`` once a halt stopped
    one."""

    executor: Executor
    venue: PaperVenue
    stopped: bool = False
    halted: bool = False

    @property
    def account_id(self) -> str:
        return self.executor.adapter.account_id


class ExecutionCycle:
    def __init__(self, desks: Sequence[Desk], *, notifier: Notifier | None = None) -> None:
        """``desks`` holds one desk per paper account, in the order their passes run."""
        if not desks:
            raise ValueError("a cycle needs at least one account")
        self.desks = desks
        self.notifier = notifier

    @property
    def _engine(self) -> AsyncEngine:
        return self.desks[0].executor.engine

    async def run(self) -> CycleReport:
        for desk in self.desks:
            require_paper(desk.executor.adapter, desk.executor.mode)
            desk.stopped = desk.halted = False
        report = CycleReport()
        errors: list[Exception] = []
        async with pass_locks(self._engine) as locks:
            try:
                await self._passes(locks, report, errors)
            finally:
                for desk in self.desks:
                    desk.executor.guard = None
        if self.notifier is not None:
            report.delivered = await deliver_pending(
                self._engine, self.notifier, now=self.desks[0].executor.now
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
            overlapped=report.overlapped or None,
            failed=[type(e).__name__ for e in errors] or None,
        )
        if errors:
            raise errors[0]
        return report

    async def _passes(self, locks: PassLocks, report: CycleReport, errors: list[Exception]) -> None:
        for desk in self.desks:
            desk.executor.guard = locks.require
            await self._step(desk, errors, self._settle(desk, locks, report))
        if all(d.stopped for d in self.desks):
            return
        try:
            await self._monitor(report)
        except Exception as exc:
            errors.append(exc)
            log.error("monitor_failed", error=type(exc).__name__)
        for desk in self.desks:
            if not desk.stopped:
                await self._step(desk, errors, self._trade(desk, locks, report))

    async def _step(self, desk: Desk, errors: list[Exception], step: Awaitable[None]) -> None:
        """Run part of one account's pass; a failure ends that pass and no other."""
        try:
            await step
        except Exception as exc:
            desk.stopped = True
            errors.append(exc)
            log.error("account_pass_failed", account=desk.account_id, error=type(exc).__name__)

    async def _settle(self, desk: Desk, locks: PassLocks, report: CycleReport) -> None:
        """Steps 1 to 4: what the venue did, booked, and what is held, protected."""
        # Only now: a pass held up on one account must not keep the others from another pass.
        if not await locks.take(desk.account_id):
            desk.stopped = True
            report.overlapped.append(desk.account_id)
            log.warning("account_pass_overlapped", account=desk.account_id)
            return
        report.matched += await desk.venue.match()
        reconciled = await Reconciler(desk.executor).run()
        report.synced += reconciled.synced
        report.findings += len(reconciled.findings)
        report.applied += await self._apply(desk)
        await self._placing(desk, locks, report, self._exits)
        await self._placing(desk, locks, report, self._protect)

    async def _trade(self, desk: Desk, locks: PassLocks, report: CycleReport) -> None:
        """Steps 6 and 7: new orders, only after a completed monitor pass, and the mark."""
        if report.monitored:
            await self._placing(desk, locks, report, self._execute)
        if await self._mark(desk):
            report.marked = True

    async def _placing(
        self,
        desk: Desk,
        locks: PassLocks,
        report: CycleReport,
        step: Callable[[Desk, CycleReport], Awaitable[None]],
    ) -> None:
        if desk.halted:
            return
        await locks.require()
        try:
            await step(desk, report)
        except TradingHaltedError as exc:
            desk.halted = True
            report.halted = report.halted or str(exc)
            log.warning("execution_halted", account=desk.account_id, reason=str(exc))

    async def _apply(self, desk: Desk) -> int:
        total = 0
        while True:
            async with self._engine.begin() as conn:
                n = await apply_fills(conn, desk.account_id, limit=APPLY_BATCH)
            total += n
            if n < APPLY_BATCH:
                return total

    async def _exits(self, desk: Desk, report: CycleReport) -> None:
        await self._send_unsent(desk, report, "sell")

    async def _send_unsent(self, desk: Desk, report: CycleReport, side: str) -> None:
        """Send, or withdraw, the decisions' orders an earlier pass recorded and never sent."""
        async with self._engine.connect() as conn:
            rows = await conn.execute(
                text(_UNSENT),
                {"venue": desk.executor.adapter.name, "account": desk.account_id, "side": side},
            )
            cids = [r.client_order_id for r in rows]
        for cid in cids:
            try:
                await desk.executor.sync(cid)
            except (NotExecutableError, ConcurrentOrderUpdateError) as exc:
                report.skipped.append(f"order {cid}: {exc}")
                log.warning("unsent_order_skipped", client_order_id=cid, reason=str(exc))

    async def _protect(self, desk: Desk, report: CycleReport) -> None:
        async with self._engine.connect() as conn:
            rows = await conn.execute(
                text(_TO_PROTECT),
                {"venue": desk.executor.adapter.name, "account": desk.account_id},
            )
            entries = [r.client_order_id for r in rows]
        for cid in entries:
            try:
                report.protected += len(await desk.executor.protect(cid))
            except (NotExecutableError, ConcurrentOrderUpdateError) as exc:
                report.skipped.append(f"protect {cid}: {exc}")
                log.warning("protection_skipped", client_order_id=cid, reason=str(exc))

    async def _monitor(self, report: CycleReport) -> None:
        async with self._engine.connect() as conn:
            principal = await system_principal(conn)
        result = await run_monitor(self._engine, principal, now=self.desks[0].executor.now())
        report.monitored = True
        report.unconfigured, report.held = result.unconfigured, result.held

    async def _execute(self, desk: Desk, report: CycleReport) -> None:
        await self._send_unsent(desk, report, "buy")
        async with self._engine.connect() as conn:
            rows = await conn.execute(
                text(_TO_EXECUTE), {"now": desk.executor.now(), "account": desk.account_id}
            )
            checks = [r.id for r in rows]
        halted: str | None = None
        for check_id in checks:
            try:
                await desk.executor.execute(check_id)
                report.executed += 1
            except (NotExecutableError, ConcurrentOrderUpdateError) as exc:
                report.skipped.append(f"risk check {check_id}: {exc}")
                log.warning("approval_skipped", risk_check_id=check_id, reason=str(exc))
            except TradingHaltedError as exc:
                # An entry the halt stops must not stop an exit the halt allows (§10a).
                halted = halted or str(exc)
        if halted is not None:
            raise TradingHaltedError(halted)

    async def _mark(self, desk: Desk) -> bool:
        async with self._engine.begin() as conn:
            if await accounts.entries_state(conn, desk.account_id) == accounts.INERT:
                return False  # no balance until it is enabled: nothing to value
            return await mark(conn, desk.account_id, now=desk.executor.now()) is not None


def minute_key(now: datetime) -> str:
    """The idempotency key of the cycle job for ``now``'s minute: one cycle per minute."""
    return f"{KIND}:{now.astimezone(UTC).replace(second=0, microsecond=0).isoformat()}"
