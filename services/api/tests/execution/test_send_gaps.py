"""Two gaps between recording an order and knowing what became of it, on an account whose
entries are not paused (plan revision 1.44, "Older than PH-2A").

1. An order recorded and never sent is picked up by no later pass.
2. An order on its last send attempt can be closed as ``not_placed`` while another pass is
   placing it.

Plan revision 1.46 settles both: a later pass sends such an order while its approval is good
and withdraws it otherwise, and an account has one pass at a time.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.safety import TradingMode
from app.execution.cycle import CycleReport, Desk, ExecutionCycle
from app.execution.executor import Executor, NotExecutableError, StoredOrder
from app.execution.orders import MAX_SUBMIT_ATTEMPTS
from app.execution.paper import PaperVenue
from app.execution.pass_lock import PassLockLostError, pass_locks
from app.execution.types import OrderRequest, VenueOrder
from app.monitoring.monitor import MonitorReport
from app.risk import holds, kill_switch
from app.risk.holds import HoldStateUnknownError
from tests.auth.test_auth_api import _run
from tests.conftest import requires_db
from tests.execution.test_cycle import cycle
from tests.execution.test_executor import EXPIRES, FIRST_BAR, Clock, approved, bars, m5, run
from tests.execution.test_protection import PLACED
from tests.execution.test_protective_halt import stale
from tests.execution.test_reconcile import FILLED_AT, Lying, lying, open_alerts
from tests.execution.test_reservation import reserved_cash
from tests.research.conftest import REnv
from tests.risk.test_checks import CHECK_AT, check, close_intent, decide, owner_of

pytestmark = requires_db

MINUTE = timedelta(minutes=1)


class Died(BaseException):
    """The process ended here. Not an ``Exception``, so no handler of the pass sees it."""


def die_before_the_send(env: REnv, monkeypatch: pytest.MonkeyPatch, at: datetime) -> None:
    """One pass that records a decision's order and ends before sending it."""

    async def died(_: Executor, order: StoredOrder) -> StoredOrder:
        raise Died(order.client_order_id)

    with monkeypatch.context() as m:
        m.setattr(Executor, "_send", died)
        with pytest.raises(Died):
            cycle(env, at)


def passes(env: REnv, first: datetime, last: datetime) -> None:
    """A pass a minute from ``first`` to ``last``, with every five-minute bar as it closes."""
    at = first
    while at <= last:
        if at.minute % 5 == 0 and at > FILLED_AT:
            bars(env, m5(at - timedelta(minutes=5)))
        cycle(env, at)
        at += MINUTE


def decision(env: REnv, side: str) -> Any:
    return env.sql(
        "SELECT o.client_order_id, o.state, o.submit_attempts, o.reason, "
        "(SELECT v.status FROM paper_venue_orders v WHERE v.client_order_id = "
        "o.client_order_id) AS at_venue FROM orders o "
        "WHERE o.purpose = 'decision' AND o.side = :s",
        s=side,
    ).one()


def held_at_venue(env: REnv) -> Decimal:
    return Decimal(
        env.sql(
            "SELECT coalesce(sum(CASE WHEN o.side = 'buy' THEN f.quantity ELSE -f.quantity END), "
            "0) FROM paper_venue_fills f JOIN paper_venue_orders o "
            "ON o.client_order_id = f.client_order_id"
        ).scalar()
    )


def offered_at_venue(env: REnv) -> Decimal:
    """What working sells at the venue, stops or exits, would sell."""
    return Decimal(
        env.sql(
            "SELECT coalesce(sum(quantity - filled_quantity), 0) FROM paper_venue_orders "
            "WHERE side = 'sell' AND status = 'open'"
        ).scalar()
    )


@pytest.fixture
def unmonitored(monkeypatch: pytest.MonkeyPatch) -> None:
    """The exits here are strategy 2's, of a position strategy 1 opened (``close_intent``).
    The monitor refuses to measure such a sale, which has no bearing on these tests."""

    async def nothing(*_: Any, **__: Any) -> MonitorReport:
        return MonitorReport(unconfigured="not under test")

    monkeypatch.setattr("app.execution.cycle.run_monitor", nothing)


def approve_exit(env: REnv) -> None:
    result = check(env, close_intent(env, decide(env)), now=PLACED)
    assert result.outcome == "approved", result.failures


# -- 1. recorded, never sent -------------------------------------------------------------------


def test_a_buy_never_sent_does_not_stay_so_past_its_approval(
    ready: REnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    approved(ready)
    die_before_the_send(ready, monkeypatch, CHECK_AT)
    held_back = reserved_cash(ready, CHECK_AT)
    assert held_back > 0 and decision(ready, "buy").at_venue is None

    for n in range(1, 13):
        cycle(ready, CHECK_AT + n * MINUTE)
    for n in range(3):
        cycle(ready, EXPIRES + n * MINUTE)

    left = decision(ready, "buy")
    assert (left.state, left.submit_attempts) != ("pending_submit", 0)
    assert reserved_cash(ready, EXPIRES + 3 * MINUTE) == 0


def test_an_exit_never_sent_does_not_leave_the_position_without_a_sell(
    ready: REnv, unmonitored: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    approved(ready)
    cycle(ready)
    bars(ready, m5(FIRST_BAR))
    cycle(ready, FILLED_AT)
    held = held_at_venue(ready)
    assert held > 0 and offered_at_venue(ready) == held  # its stop works

    approve_exit(ready)
    die_before_the_send(ready, monkeypatch, PLACED)
    assert offered_at_venue(ready) == 0  # the stop was cancelled to make room for the exit

    passes(ready, PLACED + MINUTE, EXPIRES + 2 * MINUTE)
    assert offered_at_venue(ready) >= held_at_venue(ready)
    left = decision(ready, "sell")
    assert (left.state, left.submit_attempts) != ("pending_submit", 0)


def unsent_buy(env: REnv, monkeypatch: pytest.MonkeyPatch) -> None:
    approved(env)
    die_before_the_send(env, monkeypatch, CHECK_AT)
    assert (decision(env, "buy").state, decision(env, "buy").at_venue) == ("pending_submit", None)


def test_a_buy_still_approved_is_sent_by_the_next_pass(
    ready: REnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    unsent_buy(ready, monkeypatch)
    cycle(ready, CHECK_AT + MINUTE)
    sent = decision(ready, "buy")
    assert (sent.state, sent.submit_attempts, sent.at_venue) == ("open", 1, "open")


def test_a_buy_whose_approval_expired_is_withdrawn(
    ready: REnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    unsent_buy(ready, monkeypatch)
    cycle(ready, EXPIRES)
    left = decision(ready, "buy")
    assert (left.state, left.reason, left.at_venue) == ("cancelled", "approval_expired", None)


def test_a_buy_of_a_version_held_since_is_withdrawn(
    ready: REnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    unsent_buy(ready, monkeypatch)
    vid = ready.sql("SELECT version_id FROM orders").scalar()
    _run(lambda c: holds.hold(c, owner_of(ready), vid, reason="looks wrong"), ready.url)
    cycle(ready, CHECK_AT + MINUTE)
    left = decision(ready, "buy")
    assert (left.state, left.reason, left.at_venue) == ("cancelled", "strategy_held", None)
    assert reserved_cash(ready, CHECK_AT + MINUTE) == 0


def test_a_buy_waits_while_the_hold_state_cannot_be_read(
    ready: REnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    unsent_buy(ready, monkeypatch)

    async def unknown(*_: Any) -> None:
        raise HoldStateUnknownError("hold state unknown")

    with monkeypatch.context() as m:
        m.setattr("app.execution.executor.held_for_entry", unknown)
        report = cycle(ready, CHECK_AT + MINUTE)
    assert len(report.skipped) == 1 and "hold state unknown" in report.skipped[0]
    left = decision(ready, "buy")
    assert (left.state, left.submit_attempts, left.at_venue) == ("pending_submit", 0, None)


def test_a_buy_is_not_sent_without_a_completed_monitor_pass(
    ready: REnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The monitor may be about to hold its version."""
    unsent_buy(ready, monkeypatch)

    async def fails(*_: Any, **__: Any) -> MonitorReport:
        raise RuntimeError("monitor")

    with monkeypatch.context() as m:
        m.setattr("app.execution.cycle.run_monitor", fails)
        with pytest.raises(RuntimeError, match="monitor"):
            cycle(ready, CHECK_AT + MINUTE)
    left = decision(ready, "buy")
    assert (left.state, left.submit_attempts, left.at_venue) == ("pending_submit", 0, None)


@pytest.fixture
def unsent_exit(ready: REnv, unmonitored: None, monkeypatch: pytest.MonkeyPatch) -> REnv:
    approved(ready)
    cycle(ready)
    bars(ready, m5(FIRST_BAR))
    cycle(ready, FILLED_AT)
    approve_exit(ready)
    die_before_the_send(ready, monkeypatch, PLACED)
    assert held_at_venue(ready) > 0 and offered_at_venue(ready) == 0
    return ready


def test_an_exit_still_approved_is_sent_by_the_next_pass(unsent_exit: REnv) -> None:
    cycle(unsent_exit, PLACED + MINUTE)
    sent = decision(unsent_exit, "sell")
    assert (sent.state, sent.submit_attempts, sent.at_venue) == ("open", 1, "open")
    assert offered_at_venue(unsent_exit) == held_at_venue(unsent_exit)


def test_a_withdrawn_exit_gives_the_position_its_stop_back_in_the_same_pass(
    unsent_exit: REnv,
) -> None:
    cycle(unsent_exit, EXPIRES + timedelta(hours=2))  # past the exit's approval too
    left = decision(unsent_exit, "sell")
    assert (left.state, left.reason, left.at_venue) == ("cancelled", "approval_expired", None)
    assert offered_at_venue(unsent_exit) == held_at_venue(unsent_exit)
    working = unsent_exit.sql("SELECT purpose FROM orders WHERE state = 'open'").all()
    assert [r.purpose for r in working] == ["stop"]


def test_an_exit_never_sent_waits_while_the_venue_holds_less(unsent_exit: REnv) -> None:
    """The pass's own reconciliation comes first, and what it finds stops the exit."""
    held = held_at_venue(unsent_exit)
    instrument = unsent_exit.sql("SELECT instrument FROM orders LIMIT 1").scalar()
    cycle(unsent_exit, PLACED + MINUTE, liar=lying(extra_held={instrument: -held / 2}))
    assert [a.kind for a in open_alerts(unsent_exit)] == ["holdings_mismatch"]
    left = decision(unsent_exit, "sell")
    assert (left.submit_attempts, left.at_venue) == (0, None)


def test_syncing_an_unsent_exit_asks_what_the_venue_holds(unsent_exit: REnv) -> None:
    cid = decision(unsent_exit, "sell").client_order_id
    instrument = unsent_exit.sql("SELECT instrument FROM orders LIMIT 1").scalar()
    liar = lying(extra_held={instrument: Decimal("-0.01")})

    def wrap(venue: PaperVenue) -> Lying:
        liar.inner = venue
        return liar

    with pytest.raises(NotExecutableError, match="the venue holds"):
        run(unsent_exit, lambda ex, _: ex.sync(cid), Clock(PLACED + MINUTE), wrap=wrap)
    assert decision(unsent_exit, "sell").at_venue is None


def test_an_unsent_exit_goes_during_a_stale_price_halt(unsent_exit: REnv) -> None:
    stale(unsent_exit)
    cycle(unsent_exit, PLACED + MINUTE)
    assert decision(unsent_exit, "sell").at_venue == "open"
    assert offered_at_venue(unsent_exit) == held_at_venue(unsent_exit)


def test_the_kill_switch_withdraws_an_unsent_exit_and_its_release_brings_the_stop(
    unsent_exit: REnv,
) -> None:
    owner = owner_of(unsent_exit)
    _run(lambda c: kill_switch.engage(c, owner, reason="x", via="api"), unsent_exit.url)
    cycle(unsent_exit, PLACED + MINUTE)
    left = decision(unsent_exit, "sell")
    assert (left.state, left.reason, left.at_venue) == ("cancelled", "kill_switch", None)
    assert offered_at_venue(unsent_exit) == 0  # nothing is placed while it is engaged
    _run(lambda c: kill_switch.release(c, owner, reason="y"), unsent_exit.url)
    cycle(unsent_exit, PLACED + 2 * MINUTE)
    assert offered_at_venue(unsent_exit) == held_at_venue(unsent_exit)


# -- 2. closed while being placed --------------------------------------------------------------


class Overlapped(Lying):
    """While this pass's request is on its way, another process runs a whole pass."""

    async def place(self, request: OrderRequest) -> VenueOrder:
        engine = create_async_engine(self.inner.engine.url)
        try:
            venue = PaperVenue(engine, "legacy", now=self.inner.now)
            other = Executor(engine, venue, mode=TradingMode.PAPER, now=self.inner.now)
            await ExecutionCycle([Desk(other, venue)]).run()
        finally:
            await engine.dispose()
        return await self.inner.place(request)


def last_attempt_overlapped(env: REnv, at: datetime) -> None:
    """Every send but the last is lost; another pass runs during the last."""
    for _ in range(MAX_SUBMIT_ATTEMPTS - 1):
        cycle(env, at, liar=lying(lost=1))
    cycle(env, at, liar=Overlapped(None))  # type: ignore[arg-type]  # the venue is set per run


def test_a_buy_placed_while_another_pass_gives_it_up_is_adopted_and_gets_a_stop(
    ready: REnv,
) -> None:
    approved(ready)
    last_attempt_overlapped(ready, CHECK_AT)
    assert decision(ready, "buy").at_venue == "open"

    bars(ready, m5(FIRST_BAR))
    passes(ready, FILLED_AT, FILLED_AT + 12 * MINUTE)
    assert held_at_venue(ready) > 0
    assert decision(ready, "buy").state == "filled"
    assert offered_at_venue(ready) == held_at_venue(ready)


def test_an_exit_placed_while_another_pass_gives_it_up_is_adopted(
    ready: REnv, unmonitored: None
) -> None:
    approved(ready)
    cycle(ready)
    bars(ready, m5(FIRST_BAR))
    cycle(ready, FILLED_AT)
    approve_exit(ready)
    last_attempt_overlapped(ready, PLACED)
    assert decision(ready, "sell").at_venue == "open"
    assert offered_at_venue(ready) == held_at_venue(ready)  # never more on sale than is held

    passes(ready, PLACED + MINUTE, PLACED + 12 * MINUTE)
    assert held_at_venue(ready) == 0  # the exit sold it all
    assert decision(ready, "sell").state == "filled"


# -- 3. sent, and not at the venue --------------------------------------------------------------


@pytest.fixture
def lost_buy(ready: REnv) -> REnv:
    """A buy whose send was counted and never reached the venue, with attempts left."""
    approved(ready)
    cycle(ready, liar=lying(lost=1))
    left = decision(ready, "buy")
    assert (left.submit_attempts, left.at_venue) == (1, None)
    return ready


def last_event(env: REnv) -> str:
    return str(env.sql("SELECT event FROM order_events ORDER BY id DESC LIMIT 1").scalar())


def test_a_lost_buy_still_approved_is_sent_again(lost_buy: REnv) -> None:
    cycle(lost_buy, CHECK_AT + MINUTE)
    sent = decision(lost_buy, "buy")
    assert (sent.state, sent.submit_attempts, sent.at_venue) == ("open", 2, "open")


def test_a_lost_buy_of_a_version_held_since_is_closed(lost_buy: REnv) -> None:
    vid = lost_buy.sql("SELECT version_id FROM orders").scalar()
    _run(lambda c: holds.hold(c, owner_of(lost_buy), vid, reason="looks wrong"), lost_buy.url)
    cycle(lost_buy, CHECK_AT + MINUTE)
    left = decision(lost_buy, "buy")
    assert (left.state, left.reason, left.at_venue) == ("rejected", "not_placed", None)
    assert left.submit_attempts == 1 and last_event(lost_buy) == "strategy_held"
    assert reserved_cash(lost_buy, CHECK_AT + MINUTE) == 0


def test_a_lost_buy_whose_approval_expired_is_closed(lost_buy: REnv) -> None:
    cycle(lost_buy, EXPIRES)
    left = decision(lost_buy, "buy")
    assert (left.state, left.reason, left.at_venue) == ("rejected", "not_placed", None)
    assert left.submit_attempts == 1 and last_event(lost_buy) == "approval_expired"


def test_a_buy_the_venue_has_is_adopted_although_its_version_is_held(ready: REnv) -> None:
    """Only its answer was lost. The hold stops a send, not what the venue already took."""
    approved(ready)
    cycle(ready, liar=lying(late=1))
    assert decision(ready, "buy").at_venue == "open"
    vid = ready.sql("SELECT version_id FROM orders").scalar()
    _run(lambda c: holds.hold(c, owner_of(ready), vid, reason="looks wrong"), ready.url)
    cycle(ready, CHECK_AT + MINUTE)
    assert decision(ready, "buy").state == "open"


def test_a_lost_buy_waits_while_the_hold_state_cannot_be_read(
    lost_buy: REnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = tuple(decision(lost_buy, "buy"))

    async def unknown(*_: Any) -> None:
        raise HoldStateUnknownError("hold state unknown")

    with monkeypatch.context() as m:
        m.setattr("app.execution.executor.held_for_entry", unknown)
        cycle(lost_buy, CHECK_AT + MINUTE)  # and the rest of the pass goes on
    assert tuple(decision(lost_buy, "buy")) == before
    assert [a.kind for a in open_alerts(lost_buy) if a.halts] == []


# -- the lock that keeps passes apart ----------------------------------------------------------


def free(env: REnv, account_id: str = "legacy") -> bool:
    async def go() -> bool:
        engine = create_async_engine(env.url)
        try:
            async with pass_locks(engine) as locks:
                return await locks.take(account_id)
        finally:
            await engine.dispose()

    return asyncio.run(go())


def test_an_overlapping_pass_skips_the_account_and_says_so(ready: REnv) -> None:
    approved(ready)

    async def go() -> CycleReport:
        engine = create_async_engine(ready.url)
        try:
            async with pass_locks(engine) as locks:
                assert await locks.take("legacy")
                return await asyncio.to_thread(cycle, ready)
        finally:
            await engine.dispose()

    report = asyncio.run(go())
    assert report.overlapped == ["legacy"]
    assert (report.executed, report.monitored, report.marked) == (0, False, False)
    assert ready.sql("SELECT count(*) FROM orders").scalar() == 0

    after = cycle(ready)
    assert (after.overlapped, after.executed) == ([], 1)


def test_the_lock_is_free_after_a_pass_however_it_ended(
    ready: REnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On the pass's own engine: its pooled connection must not keep the lock."""
    approved(ready)

    async def passes_on_one_engine() -> list[bool]:
        engine = create_async_engine(ready.url)
        other = create_async_engine(ready.url)

        async def is_free() -> bool:
            async with pass_locks(other) as locks:
                return await locks.take("legacy")

        async def died(_: Executor, order: StoredOrder) -> StoredOrder:
            raise Died(order.client_order_id)

        try:
            venue = PaperVenue(engine, "legacy", now=lambda: CHECK_AT)
            executor = Executor(engine, venue, mode=TradingMode.PAPER, now=lambda: CHECK_AT)
            one = ExecutionCycle([Desk(executor, venue)])
            with monkeypatch.context() as m:
                m.setattr(Executor, "_send", died)
                with pytest.raises(Died):
                    await one.run()
            found = [await is_free()]
            await one.run()
            return [*found, await is_free()]
        finally:
            await engine.dispose()
            await other.dispose()

    assert asyncio.run(passes_on_one_engine()) == [True, True]


def end_the_holder(env: REnv) -> None:
    ended = env.sql(
        "SELECT pg_terminate_backend(pid) AS ended FROM pg_locks WHERE locktype = 'advisory' "
        "AND database = (SELECT oid FROM pg_database WHERE datname = current_database()) "
        "AND pid <> pg_backend_pid() AND objid = CAST(CAST(hashtext('execution_cycle:legacy') "
        "AS bigint) & 4294967295 AS oid)"
    ).all()
    assert [r.ended for r in ended] == [True]


def test_a_pass_that_lost_its_lock_places_nothing_more(
    ready: REnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    approved(ready)

    async def cut(*_: Any, **__: Any) -> MonitorReport:
        await asyncio.to_thread(end_the_holder, ready)
        return MonitorReport(unconfigured="not under test")

    with monkeypatch.context() as m:
        m.setattr("app.execution.cycle.run_monitor", cut)
        with pytest.raises(PassLockLostError):
            cycle(ready)
    assert ready.sql("SELECT count(*) FROM orders").scalar() == 0
    assert free(ready)


def test_a_lost_lock_stays_lost(ready: REnv) -> None:
    async def go() -> None:
        engine = create_async_engine(ready.url)
        try:
            async with pass_locks(engine) as locks:
                assert await locks.take("legacy")
                await locks.require()
                await asyncio.to_thread(end_the_holder, ready)
                for _ in range(2):  # it must not reconnect and pass for the session it was
                    with pytest.raises(PassLockLostError):
                        await locks.require()
        finally:
            await engine.dispose()

    asyncio.run(go())


@pytest.mark.parametrize("lost", [1, MAX_SUBMIT_ATTEMPTS])
def test_a_pass_that_lost_its_lock_neither_sends_again_nor_gives_up(
    ready: REnv, monkeypatch: pytest.MonkeyPatch, lost: int
) -> None:
    """Within one step too: the lock is lost after the pass began, before it reconciles."""
    approved(ready)
    for _ in range(lost):
        cycle(ready, liar=lying(lost=1))
    before = tuple(decision(ready, "buy"))
    match = PaperVenue.match

    async def cut(venue: PaperVenue) -> int:
        await asyncio.to_thread(end_the_holder, ready)
        return await match(venue)

    with monkeypatch.context() as m:
        m.setattr(PaperVenue, "match", cut)
        with pytest.raises(PassLockLostError):
            cycle(ready)
    assert tuple(decision(ready, "buy")) == before and before[-1] is None
    # Nothing is wrong with the account, so nothing waits for the owner.
    assert [a.kind for a in open_alerts(ready) if a.halts] == []


def test_an_order_is_not_sent_once_the_lock_is_lost(
    ready: REnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Lost between recording the order and sending it, with no step in between."""
    approved(ready)
    send = Executor._send

    async def cut(executor: Executor, order: StoredOrder) -> StoredOrder:
        await asyncio.to_thread(end_the_holder, ready)
        return await send(executor, order)

    with monkeypatch.context() as m:
        m.setattr(Executor, "_send", cut)
        with pytest.raises(PassLockLostError):
            cycle(ready)
    left = decision(ready, "buy")
    assert (left.state, left.submit_attempts, left.at_venue) == ("pending_submit", 0, None)
    cycle(ready, CHECK_AT + MINUTE)
    assert decision(ready, "buy").at_venue == "open"  # the next pass sends it
