"""Reconciliation (ADR 0010 §11, slice D2): local state against the venue's, which is
authoritative for orders, fills and holdings, for the one account its adapter trades for
(D-A8).

One pass:

1. every working order is synced by its client order id (``Executor.sync``), which looks
   the order up before anything is sent again and adopts the venue's fills. An order the
   venue disagrees about is an ``order_mismatch``;
2. every order the venue is working that we never recorded is an ``unknown_venue_order``.
   The executor writes every order ahead of sending it, so there is no race here;
3. what our fills hold per instrument is compared with what the venue holds. A difference
   is synced once more and compared again before it becomes a ``holdings_mismatch``, since
   the venue may have filled something between the two reads;
4. a position held longer than the grace period with no working stop is an
   ``unprotected_position``, a warning;
5. a pass that cannot finish is a ``reconciliation_failed``, and the error still propagates.

Each finding is raised as an alert (``app.risk.alerts``). The halting kinds stop every new
order until the owner acknowledges them. Nothing here cancels, sells or changes a
position: reconciliation reports, the owner decides.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from typing import Final

from sqlalchemy import text

from app.core import accounts
from app.core.logging import get_logger
from app.execution.accounting import system_principal
from app.execution.adapter import require_paper
from app.execution.executor import ConcurrentOrderUpdateError, Executor, NotExecutableError
from app.execution.orders import ReconciliationMismatchError
from app.execution.pass_lock import PassLockLostError
from app.risk import alerts
from app.risk.kill_switch import TradingHaltedError

UNPROTECTED_GRACE: Final = timedelta(minutes=10)
log = get_logger(__name__)

_WORKING: Final = (
    "SELECT client_order_id FROM orders WHERE venue = :venue AND account_id = :account "
    "AND state NOT IN ('filled', 'cancelled', 'rejected', 'expired') "
    # One never sent is a later step's to send, once this pass has found the account sound
    # (cycle steps 4 and 6). Only what may no longer go out is synced here, which withdraws
    # it: a decision's order whose approval has expired, or a buy of a paused account (plan
    # M3, 1.46).
    "AND NOT (state = 'pending_submit' AND submit_attempts = 0 AND NOT (purpose = 'decision' "
    "AND (expires_at <= :now OR (side = 'buy' AND (SELECT a.entries_state FROM paper_accounts a "
    "WHERE a.account_id = orders.account_id) IN ('engaged', 'draining', 'in_force'))))) "
    "AND (CAST(:instrument AS text) IS NULL OR instrument = :instrument) ORDER BY id"
)
_HELD: Final = (
    "SELECT o.instrument, sum(CASE WHEN o.side = 'buy' THEN f.quantity ELSE -f.quantity END) "
    "AS held FROM fills f JOIN orders o ON o.id = f.order_id WHERE o.venue = :venue "
    "AND o.account_id = :account GROUP BY o.instrument"
)
_UNPROTECTED: Final = (
    "SELECT o.instrument, max(f.filled_at) AS since FROM fills f "
    "JOIN orders o ON o.id = f.order_id WHERE o.venue = :venue AND o.side = 'buy' "
    "AND o.account_id = :account AND o.instrument = ANY(:held) "
    "AND NOT EXISTS (SELECT 1 FROM orders s WHERE s.venue = :venue "
    "AND s.account_id = :account AND s.instrument = o.instrument AND s.purpose = 'stop' "
    "AND s.state NOT IN ('filled', 'cancelled', 'rejected', 'expired')) "
    "GROUP BY o.instrument HAVING max(f.filled_at) <= :cutoff ORDER BY o.instrument"
)


@dataclass(frozen=True)
class Finding:
    kind: alerts.Kind
    subject: str
    detail: str
    dedupe_key: str


@dataclass(frozen=True)
class Report:
    synced: int
    findings: tuple[Finding, ...]
    alert_ids: tuple[int, ...]


class Reconciler:
    def __init__(self, executor: Executor, *, grace: timedelta = UNPROTECTED_GRACE) -> None:
        self.executor = executor
        self.grace = grace

    @property
    def _venue(self) -> str:
        return self.executor.adapter.name

    @property
    def _account(self) -> str:
        return self.executor.adapter.account_id

    async def run(self) -> Report:
        """One reconciliation pass. Raises what stopped it, after recording an alert."""
        require_paper(self.executor.adapter, self.executor.mode)
        try:
            synced, found = await self._pass()
        except PassLockLostError:
            raise  # nothing was found wrong with the account; the next pass reconciles it
        except Exception as exc:
            failed = Finding(
                "reconciliation_failed",
                "a reconciliation pass could not finish",
                # The type only: an exchange's message may carry account details.
                f"the pass stopped with {type(exc).__name__}",
                f"reconcile:{self._venue}",
            )
            await self._raise([failed])
            raise
        findings = list({f.dedupe_key: f for f in found}.values())
        ids = await self._raise(findings)
        log.info("reconciled", synced=synced, findings=len(findings))
        return Report(synced, tuple(findings), ids)

    async def _pass(self) -> tuple[int, list[Finding]]:
        findings: list[Finding] = []
        synced = await self._sync_working(None, findings)
        findings += await self._unknown_venue_orders()
        differing = await self._differing_holdings()
        for instrument in sorted(differing):
            synced += await self._sync_working(instrument, findings)
        again = await self._differing_holdings() if differing else {}
        for instrument in sorted(set(differing) & set(again)):
            local, venue = again[instrument]
            findings.append(
                Finding(
                    "holdings_mismatch",
                    f"{instrument} holdings differ from the venue",
                    f"our fills hold {local}; the venue holds {venue}",
                    f"holdings:{self._venue}:{instrument}",
                )
            )
        findings += await self._unprotected()
        return synced, findings

    async def _sync_working(self, instrument: str | None, findings: list[Finding]) -> int:
        async with self.executor.engine.connect() as conn:
            cids = [
                r.client_order_id
                for r in await conn.execute(
                    text(_WORKING),
                    {
                        "venue": self._venue,
                        "account": self._account,
                        "instrument": instrument,
                        "now": self.executor.now(),
                    },
                )
            ]
        for cid in cids:
            try:
                await self.executor.sync(cid)
            except ReconciliationMismatchError as exc:
                findings.append(
                    Finding(
                        "order_mismatch",
                        f"order {cid} disagrees with the venue",
                        str(exc) or type(exc).__name__,
                        f"order:{cid}",
                    )
                )
            except ConcurrentOrderUpdateError:
                pass  # another worker moved it; the next pass sees where it went
            except NotExecutableError as exc:  # whether it may go out again cannot be told
                log.warning("order_waits", client_order_id=cid, reason=str(exc))
            except TradingHaltedError:
                pass  # a re-send after a confirmed lookup waits for trading to resume
        return len(cids)

    async def _unknown_venue_orders(self) -> list[Finding]:
        working = await self.executor.adapter.open_orders()
        async with self.executor.engine.connect() as conn:
            known = {
                r.client_order_id
                for r in await conn.execute(
                    text(
                        "SELECT client_order_id FROM orders WHERE venue = :venue "
                        "AND account_id = :account AND client_order_id = ANY(:ids)"
                    ),
                    {
                        "venue": self._venue,
                        "account": self._account,
                        "ids": [v.client_order_id for v in working],
                    },
                )
            }
        return [
            Finding(
                "unknown_venue_order",
                f"the venue is working an order we never placed: {v.client_order_id}",
                f"venue order {v.venue_order_id}, {v.status}, {v.filled_quantity} of "
                f"{v.quantity} filled",
                f"venue_order:{self._venue}:{v.client_order_id}",
            )
            for v in working
            if v.client_order_id not in known
        ]

    async def _differing_holdings(self) -> dict[str, tuple[Decimal, Decimal]]:
        """Fills first, then the venue: a fill the venue makes in between shows as a
        difference, which the caller syncs and compares again."""
        async with self.executor.engine.connect() as conn:
            rows = await conn.execute(text(_HELD), {"venue": self._venue, "account": self._account})
            local = {r.instrument: Decimal(r.held) for r in rows}
        venue = await self.executor.adapter.holdings()
        zero = Decimal(0)
        return {
            i: (local.get(i, zero), venue.get(i, zero))
            for i in sorted(set(local) | set(venue))
            if local.get(i, zero) != venue.get(i, zero)
        }

    async def _unprotected(self) -> list[Finding]:
        async with self.executor.engine.connect() as conn:
            rows = await conn.execute(text(_HELD), {"venue": self._venue, "account": self._account})
            held = [r.instrument for r in rows if r.held > 0]
            if not held:
                return []
            rows = await conn.execute(
                text(_UNPROTECTED),
                {
                    "venue": self._venue,
                    "account": self._account,
                    "held": held,
                    "cutoff": self.executor.now() - self.grace,
                },
            )
            return [
                Finding(
                    "unprotected_position",
                    f"{r.instrument} is held without a working stop",
                    f"bought until {r.since.isoformat()}; no stop is working",
                    f"unprotected:{self._venue}:{r.instrument}",
                )
                for r in rows
            ]

    async def _raise(self, findings: list[Finding]) -> tuple[int, ...]:
        if not findings:
            return ()
        now = self.executor.now()
        async with self.executor.engine.begin() as conn:
            principal = await system_principal(conn)
            ids = []
            for f in findings:
                raised = await alerts.raise_alert(
                    conn,
                    principal,
                    kind=f.kind,
                    subject=accounts.about(self._account, f.subject)[: alerts.MAX_SUBJECT],
                    detail=f.detail[: alerts.MAX_DETAIL],
                    dedupe_key=accounts.scoped(self._account, f.dedupe_key)[: alerts.MAX_KEY],
                    now=now,
                )
                ids.append(raised.alert.id)
        for f in findings:
            log.warning(
                "reconciliation_finding", kind=f.kind, account=self._account, key=f.dedupe_key
            )
        return tuple(ids)
