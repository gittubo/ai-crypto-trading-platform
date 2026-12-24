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
5. the asset ledger of a ``protective_halt`` account is compared with every balance the
   venue reports (``app.execution.asset_ledger``). What it finds becomes a freeze of the
   asset or of the account, not a finding here: a halting alert would stop every account;
6. a pass that cannot finish is a ``reconciliation_failed``, and the error still propagates.

Each finding is raised as an alert (``app.risk.alerts``). The halting kinds stop every new
order until the owner acknowledges them.

A venue holds assets, not instruments, so on a ``protective_halt`` account step 3 is judged
per asset: a venue that assigns one asset's balance to another of its instruments than our
fills do holds the same (T3a). The legacy account keeps the comparison it always had.

Nothing here cancels, sells or changes a
position: reconciliation reports, the owner decides.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from typing import Final

from sqlalchemy import text

from app.core import accounts
from app.core.logging import get_logger
from app.execution.accounting import system_principal
from app.execution.adapter import require_paper
from app.execution.asset_ledger import Checked, check
from app.execution.executor import ConcurrentOrderUpdateError, Executor
from app.execution.orders import ReconciliationMismatchError
from app.execution.types import OrderState
from app.execution.venue_reads import VenueReads
from app.risk import alerts
from app.risk.kill_switch import TradingHaltedError

UNPROTECTED_GRACE: Final = timedelta(minutes=10)
log = get_logger(__name__)

_WORKING: Final = (
    "SELECT client_order_id FROM orders WHERE venue = :venue AND account_id = :account "
    "AND (state NOT IN ('filled', 'cancelled', 'rejected', 'expired') "
    # Closed while its last fills were not reported yet. The legacy account keeps the pass it
    # always had.
    "OR (CAST(:unsettled AS boolean) AND filled_quantity > (SELECT coalesce(sum(f.quantity), 0) "
    "FROM fills f WHERE f.order_id = orders.id))) "
    # One never sent is the executor's to send, unless it is a buy of a paused account: no
    # pass sends it any more, so syncing it withdraws it, and the drain can end (plan M3).
    "AND NOT (state = 'pending_submit' AND submit_attempts = 0 AND NOT (side = 'buy' "
    "AND (SELECT a.entries_state FROM paper_accounts a WHERE a.account_id = orders.account_id) "
    "IN ('engaged', 'draining', 'in_force'))) "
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


def _base(instrument: str) -> str:
    return instrument.split("-")[0]


def _per_asset(held: Mapping[str, Decimal]) -> dict[str, Decimal]:
    totals: dict[str, Decimal] = {}
    for instrument, quantity in held.items():
        totals[_base(instrument)] = totals.get(_base(instrument), Decimal(0)) + quantity
    return totals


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
    ledger: Checked | None = None  # None: the account has no asset ledger, or it failed
    unchecked: Exception | None = None  # why the ledger could not be checked


class Reconciler:
    def __init__(
        self,
        executor: Executor,
        reads: VenueReads | None = None,
        *,
        grace: timedelta = UNPROTECTED_GRACE,
    ) -> None:
        """``reads`` is what the asset ledger is checked against. An account that has a ledger
        cannot be reconciled without it."""
        self.executor = executor
        self.reads = reads
        self.grace = grace
        self._by_asset = False
        self._unsent: set[str] = set()  # buys that wait for the ledger to be checked

    @property
    def _venue(self) -> str:
        return self.executor.adapter.name

    @property
    def _account(self) -> str:
        return self.executor.adapter.account_id

    async def run(self) -> Report:
        """One reconciliation pass. Raises what stopped it, after recording an alert. A ledger
        that could not be checked is reported in ``unchecked`` instead: the pass itself is good,
        so stops may still be placed, and the caller opens nothing new in the account."""
        require_paper(self.executor.adapter, self.executor.mode)
        self._unsent.clear()
        try:
            async with self.executor.engine.connect() as conn:
                model = await accounts.accounting_model(conn, self._account)
            self._by_asset = model != accounts.LEGACY_MODEL
            synced, found = await self._pass()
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
        ledger, unchecked = await self._check_ledger() if self._by_asset else (None, None)
        if unchecked is None and self._unsent:
            late: list[Finding] = []
            await self._sync_each(sorted(self._unsent), late, resend_buys=True)
            findings += late
            ids += await self._raise(late)
        log.info("reconciled", synced=synced, findings=len(findings))
        return Report(synced, tuple(findings), ids, ledger, unchecked)

    async def _check_ledger(self) -> tuple[Checked | None, Exception | None]:
        """A failure has an alert of its own, which does not halt: a halting one would stop the
        legacy account, which has no ledger."""
        try:
            if self.reads is None:
                raise RuntimeError(f"account {self._account} cannot be checked without reads")
            now = self.executor.now()
            return await check(self.executor.engine, self.reads, self._account, now=now), None
        except Exception as exc:
            failed = Finding(
                "ledger_unchecked",
                "the asset ledger could not be checked",
                f"the check stopped with {type(exc).__name__}",
                "ledger:unchecked",
            )
            await self._raise([failed])
            return None, exc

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
                        "unsettled": self._by_asset,
                    },
                )
            ]
        await self._sync_each(cids, findings, resend_buys=not self._by_asset)
        return len(cids)

    async def _sync_each(
        self, cids: list[str], findings: list[Finding], *, resend_buys: bool
    ) -> None:
        """An account with a ledger sends no buy again before its ledger has been checked: it
        would open something in a pass that opens nothing."""
        for cid in cids:
            try:
                order = await self.executor.sync(cid, resend_buys=resend_buys)
                if not resend_buys and order.state in (
                    OrderState.UNKNOWN,
                    OrderState.PENDING_SUBMIT,
                ):
                    self._unsent.add(cid)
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
            except TradingHaltedError:
                pass  # a re-send after a confirmed lookup waits for trading to resume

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
        differing = {
            i: (local.get(i, zero), venue.get(i, zero))
            for i in sorted(set(local) | set(venue))
            if local.get(i, zero) != venue.get(i, zero)
        }
        if self._by_asset:
            ours, theirs = _per_asset(local), _per_asset(venue)
            differing = {
                i: held
                for i, held in differing.items()
                if ours.get(_base(i), zero) != theirs.get(_base(i), zero)
            }
        return differing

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
