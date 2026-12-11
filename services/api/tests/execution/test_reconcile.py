"""Reconciliation (ADR 0010 §11, slice D2) against the paper venue in PostgreSQL.

The entry of ``tests/execution/test_executor`` fills at 10:15 and is applied to the
account. A venue that disagrees is the paper venue behind ``Lying``, which changes what
the venue reports, as a real exchange that diverged from our records would.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest

from app.execution.executor import Executor
from app.execution.paper import PaperVenue
from app.execution.reconcile import Reconciler, Report
from app.execution.types import OrderRequest, VenueOrder
from tests.conftest import requires_db
from tests.execution.test_accounting import apply, filled
from tests.execution.test_executor import (
    EXPIRES,
    FIRST_BAR,
    Clock,
    Flaky,
    approved,
    bars,
    execute,
    m5,
    run,
)
from tests.execution.test_protection import protect
from tests.research.conftest import REnv
from tests.risk.test_checks import CHECK_AT
from tests.risk.test_kill_switch import _halted

pytestmark = requires_db

FILLED_AT = FIRST_BAR + timedelta(minutes=5)  # 10:20, when the 10:15 bar's fill is synced
LATER = FIRST_BAR + timedelta(minutes=16)  # 10:31: the 10:15 fill is past the 10-minute grace


@dataclass
class Lying(Flaky):
    """The paper venue, with chosen answers changed."""

    statuses: dict[str, tuple[str, Decimal]] = field(default_factory=dict)
    extra_open: list[VenueOrder] = field(default_factory=list)
    extra_held: dict[str, Decimal] = field(default_factory=dict)
    broken: bool = False

    async def lookup(self, client_order_id: str) -> VenueOrder | None:
        found = await self.inner.lookup(client_order_id)
        if found is not None and client_order_id in self.statuses:
            status, filled_quantity = self.statuses[client_order_id]
            found = replace(found, status=status, filled_quantity=filled_quantity)  # type: ignore[arg-type]
        return found

    async def open_orders(self) -> list[VenueOrder]:
        return [*await self.inner.open_orders(), *self.extra_open]

    async def holdings(self) -> dict[str, Decimal]:
        if self.broken:
            raise OSError("connection reset by 10.0.0.1 for account 12345")
        held = await self.inner.holdings()
        for instrument, extra in self.extra_held.items():
            held[instrument] = held.get(instrument, Decimal(0)) + extra
        return held


def lying(**kw: Any) -> Lying:
    return Lying(None, **kw)  # type: ignore[arg-type]  # the venue is set per run


def reconcile(env: REnv, at: Any = LATER, liar: Lying | None = None) -> Report:
    async def step(ex: Executor, _: PaperVenue) -> Report:
        return await Reconciler(ex).run()

    def wrap(venue: PaperVenue) -> Lying:
        adapter = liar or Lying(venue)
        adapter.inner = venue
        return adapter

    report: Report = run(env, step, Clock(at), wrap=wrap)
    return report


def stranger(n: int) -> VenueOrder:
    return VenueOrder(
        client_order_id=f"00000000-0000-4000-8000-00000000000{n}",
        venue_order_id=f"manual-{n}",
        status="open",
        quantity=Decimal("1"),
        filled_quantity=Decimal("0"),
        reason=None,
        updated_at=CHECK_AT,
    )


def open_alerts(env: REnv) -> list[Any]:
    return list(
        env.sql(
            "SELECT kind, halts, dedupe_key, occurrences, detail FROM alerts "
            "WHERE acknowledged_at IS NULL ORDER BY id"
        )
    )


def orders_and_fills(env: REnv) -> tuple[int, int]:
    return (
        int(env.sql("SELECT count(*) FROM orders").scalar()),
        int(env.sql("SELECT count(*) FROM fills").scalar()),
    )


def test_a_protected_position_reconciles_cleanly(ready: REnv) -> None:
    entry = filled(ready)
    apply(ready)
    protect(ready, entry.client_order_id)
    report = reconcile(ready)
    assert report.findings == () and report.alert_ids == ()
    assert report.synced == 1  # the working stop
    assert open_alerts(ready) == []
    assert _halted(ready.url) is None


def test_a_working_order_is_synced_from_the_venue(ready: REnv) -> None:
    order = execute(ready, approved(ready))
    bars(ready, m5(FIRST_BAR))

    async def step(ex: Executor, venue: PaperVenue) -> Report:
        await venue.match()  # the venue fills it; we have not looked yet
        return await Reconciler(ex).run()

    report: Report = run(ready, step, Clock(FILLED_AT))
    assert report.synced == 1 and report.findings == ()
    assert ready.sql("SELECT state FROM orders WHERE id = :i", i=order.id).scalar() == "filled"
    assert orders_and_fills(ready) == (1, 1)


def test_a_position_without_a_stop_is_a_warning_after_the_grace(ready: REnv) -> None:
    filled(ready)
    apply(ready)
    assert reconcile(ready, at=FIRST_BAR + timedelta(minutes=9)).findings == ()
    (finding,) = reconcile(ready).findings
    assert finding.kind == "unprotected_position"
    assert [(a.kind, a.halts) for a in open_alerts(ready)] == [("unprotected_position", False)]
    assert _halted(ready.url) is None


def test_an_order_the_venue_disagrees_about_halts_trading(ready: REnv) -> None:
    order = execute(ready, approved(ready))
    half = order.request.quantity / 2
    liar = lying(statuses={order.client_order_id: ("filled", half)})
    (finding,) = reconcile(ready, at=CHECK_AT, liar=liar).findings
    assert finding.kind == "order_mismatch"
    assert finding.dedupe_key == f"order:{order.client_order_id}"
    assert "reported filled with" in finding.detail
    # Nothing is adopted from a report that does not add up.
    assert ready.sql("SELECT state FROM orders WHERE id = :i", i=order.id).scalar() == "open"
    halted = _halted(ready.url)
    assert halted is not None and "order_mismatch" in halted


def test_an_order_we_never_placed_halts_trading(ready: REnv) -> None:
    (finding,) = reconcile(ready, at=CHECK_AT, liar=lying(extra_open=[stranger(1)])).findings
    assert finding.kind == "unknown_venue_order"
    assert stranger(1).client_order_id in finding.subject
    halted = _halted(ready.url)
    assert halted is not None and "unknown_venue_order" in halted


def test_holdings_that_differ_from_the_venue_halt_trading(ready: REnv) -> None:
    entry = filled(ready)
    apply(ready)
    protect(ready, entry.client_order_id)
    liar = lying(extra_held={"BTC-USD": Decimal("0.5")})
    (finding,) = reconcile(ready, liar=liar).findings
    assert finding.kind == "holdings_mismatch"
    held = entry.local.filled_quantity
    assert finding.detail == f"our fills hold {held}; the venue holds {held + Decimal('0.5')}"
    assert _halted(ready.url) is not None


def test_holdings_the_venue_has_but_we_never_traded(ready: REnv) -> None:
    liar = lying(extra_held={"ETH-USD": Decimal("2")})
    (finding,) = reconcile(ready, at=CHECK_AT, liar=liar).findings
    assert finding.kind == "holdings_mismatch" and "ETH-USD" in finding.subject


def test_a_pass_that_cannot_finish_raises_an_alert_and_the_error(ready: REnv) -> None:
    with pytest.raises(OSError):
        reconcile(ready, at=CHECK_AT, liar=lying(broken=True))
    ((kind, halts, key, _, detail),) = open_alerts(ready)
    assert (kind, halts, key) == ("reconciliation_failed", True, "reconcile:paper")
    assert detail == "the pass stopped with OSError"  # never the venue's own message
    assert _halted(ready.url) is not None


def test_a_problem_seen_again_counts_on_the_same_alert(ready: REnv) -> None:
    filled(ready)
    apply(ready)
    first = reconcile(ready)
    second = reconcile(ready, at=LATER + timedelta(minutes=5))
    assert first.alert_ids == second.alert_ids
    ((_, _, _, occurrences, _),) = open_alerts(ready)
    assert occurrences == 2


def test_reconciliation_reports_and_never_trades(ready: REnv) -> None:
    filled(ready)
    apply(ready)
    before = orders_and_fills(ready)
    findings = reconcile(ready, liar=lying(extra_held={"BTC-USD": Decimal("-1")})).findings
    assert {f.kind for f in findings} == {"holdings_mismatch", "unprotected_position"}
    assert orders_and_fills(ready) == before  # no order cancelled, sent or sold


def test_only_orders_the_venue_still_works_are_checked(ready: REnv) -> None:
    """A finished order at the venue is not working: if it had traded, the holdings
    comparison would find it."""

    async def step(ex: Executor, venue: PaperVenue) -> Report:
        for n, cancel in ((3, True), (4, False)):
            cid = stranger(n).client_order_id
            await venue.place(
                OrderRequest(
                    client_order_id=cid,
                    instrument="BTC-USD",
                    side="buy",
                    order_type="market",
                    quantity=Decimal("1"),
                    limit_price=None,
                    stop_price=None,
                    not_before=CHECK_AT,
                    expires_at=EXPIRES,
                )
            )
            if cancel:
                await venue.cancel(cid)
        return await Reconciler(ex).run()

    report: Report = run(ready, step, Clock(CHECK_AT))
    assert [f.dedupe_key for f in report.findings] == [
        f"venue_order:paper:{stranger(4).client_order_id}"
    ]
