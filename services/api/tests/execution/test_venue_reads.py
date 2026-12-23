"""The account-scoped venue reads on the paper venue (design §2.1; plan PH-1).

Each read is checked against the venue's own book. Nothing in the running platform uses
them yet: the executor and the reconciler still go through ``ExecutionAdapter``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.execution.capabilities import LEGACY_PAPER, ClockSkewError
from app.execution.paper import PaperVenue
from app.execution.paper_reads import PaperReads
from app.execution.venue_reads import (
    LEGACY_ACCOUNT,
    AssetBalance,
    BalanceNotReportedError,
    InconsistentVenueError,
    TransfersNotReadableError,
    UnknownVenueAccountError,
    VenueAccount,
    VenueCondition,
    VenueReads,
)
from tests.conftest import requires_db
from tests.execution.test_executor import FIRST_BAR, Clock, bars
from tests.execution.test_paper_venue import PLACED, bar, request
from tests.research.conftest import REnv
from tests.risk.test_checks import T0

pytestmark = requires_db

BUY = "00000000-0000-5000-8000-000000000001"
STOP = "00000000-0000-5000-8000-000000000002"
TAKE = "00000000-0000-5000-8000-000000000003"
AFTER = Clock(FIRST_BAR + timedelta(minutes=30))
ZERO = timedelta(0)

Step = Callable[[PaperReads, PaperVenue], Awaitable[Any]]


def on_reads(env: REnv, step: Step, clock: Clock = AFTER) -> Any:
    async def go() -> Any:
        engine = create_async_engine(env.url)
        try:
            venue = PaperVenue(engine, "legacy", now=clock)
            return await step(PaperReads(engine, clock_skew_max=ZERO, now=clock), venue)
        finally:
            await engine.dispose()

    return asyncio.run(go())


def buy(quantity: int = 15, cid: str = BUY, **over: Any) -> Any:
    fields = {"side": "buy", "order_type": "market", "stop_price": None}
    return request(client_order_id=cid, quantity=Decimal(quantity), **(fields | over))


def stop(quantity: int = 15, **over: Any) -> Any:
    return request(client_order_id=STOP, quantity=Decimal(quantity), **over)


def take(quantity: int = 15) -> Any:
    return request(
        client_order_id=TAKE,
        order_type="limit",
        quantity=Decimal(quantity),
        stop_price=None,
        limit_price=Decimal(120),
        one_cancels_other=STOP,
    )


def trade(env: REnv, *requests: Any, at: Clock | None = None) -> None:
    async def step(_: PaperReads, venue: PaperVenue) -> None:
        for r in requests:
            await venue.place(r)

    on_reads(env, step, at or Clock(PLACED))


def match(env: REnv, clock: Clock = AFTER) -> None:
    on_reads(env, lambda _, v: v.match(), clock)


@pytest.fixture
def held(desk: REnv) -> REnv:
    """Fifteen bought and filled, nothing working."""
    bars(desk, bar(0, "100", "101", "99.5", "100", volume="1000"))
    trade(desk, buy())
    match(desk)
    return desk


# -- balances -----------------------------------------------------------------------------


def balances(env: REnv) -> Any:
    return on_reads(env, lambda r, _: r.balances(LEGACY_ACCOUNT)).value


def test_an_untouched_venue_reports_nothing_rather_than_zero(desk: REnv) -> None:
    b = balances(desk)
    assert b.by_asset == {} and b.unreported == frozenset()
    assert not b.complete  # nothing is known to be missing, and still it is not everything
    for asset in ("BTC", "USD"):
        with pytest.raises(BalanceNotReportedError):
            b.of(asset)


def test_a_bought_quantity_is_free(held: REnv) -> None:
    assert balances(held).of("BTC") == AssetBalance("BTC", free=Decimal(15), locked=Decimal(0))


def test_cash_is_never_reported_as_a_number(held: REnv) -> None:
    b = balances(held)
    assert b.unreported == {"USD"} and "USD" not in b.by_asset and not b.complete
    with pytest.raises(BalanceNotReportedError, match="USD"):
        b.of("USD")


def test_a_working_stop_locks_what_it_would_sell(held: REnv) -> None:
    trade(held, stop(10), at=AFTER)
    b = balances(held).of("BTC")
    assert (b.free, b.locked, b.total) == (Decimal(5), Decimal(10), Decimal(15))


def test_a_stop_and_its_take_profit_lock_the_position_once(held: REnv) -> None:
    trade(held, stop(), take(), at=AFTER)
    b = balances(held).of("BTC")
    assert (b.free, b.locked) == (Decimal(0), Decimal(15))


def test_two_instruments_of_one_asset_are_one_balance(held: REnv) -> None:
    """The per-asset sum that ``holdings()`` cannot give (N1)."""

    async def second_instrument(_: PaperReads, venue: PaperVenue) -> None:
        async with venue.engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO paper_venue_orders (account_id, client_order_id, venue_order_id, "
                    "instrument, side, order_type, quantity, not_before, costs, status, "
                    "filled_quantity, "
                    "created_at, updated_at) VALUES ('legacy', 'eur', 'paper-eur', 'BTC-EUR', "
                    "'buy', 'market', 2, :t, '{}', 'filled', 2, :t, :t)"
                ),
                {"t": T0},
            )
            await conn.execute(
                text(
                    "INSERT INTO paper_venue_fills (account_id, venue_fill_id, client_order_id, "
                    "quantity, price, fee, liquidity, bar_open_time, filled_at) "
                    "VALUES ('legacy', 'eur:1', 'eur', 2, 90, 1, 'taker', :t, :t)"
                ),
                {"t": T0},
            )

    on_reads(held, second_instrument)
    b = balances(held)
    assert b.of("BTC").total == Decimal(17)
    assert b.unreported == {"USD", "EUR"}
    held_by_instrument = on_reads(held, lambda _, v: v.holdings())
    assert held_by_instrument == {"BTC-USD": Decimal(15), "BTC-EUR": Decimal(2)}


def test_a_stop_for_more_than_is_held_is_an_error_not_a_negative_balance(desk: REnv) -> None:
    trade(desk, stop())
    with pytest.raises(InconsistentVenueError, match="BTC"):
        balances(desk)


def test_holdings_are_unchanged(held: REnv) -> None:
    """N1 stays as it is for the legacy account: per instrument, sells netted."""
    bars(held, bar(30, "98", "99", "97", "98", volume="1000"))
    trade(held, stop(5), at=AFTER)
    match(held, Clock(FIRST_BAR + timedelta(minutes=40)))
    assert on_reads(held, lambda _, v: v.holdings()) == {"BTC-USD": Decimal(10)}


def test_what_expired_or_was_cancelled_reserves_nothing(held: REnv) -> None:
    bars(held, bar(30, "98", "99", "97", "98", volume="100"))
    trade(held, stop(), at=AFTER)
    match(held, Clock(FIRST_BAR + timedelta(minutes=35)))  # ten of fifteen sold
    assert balances(held).of("BTC") == AssetBalance("BTC", free=Decimal(0), locked=Decimal(5))
    match(held, Clock(T0 + timedelta(hours=13)))  # the rest expires
    assert balances(held).of("BTC") == AssetBalance("BTC", free=Decimal(5), locked=Decimal(0))


def test_a_take_profit_whose_stop_is_gone_reserves_for_itself(held: REnv) -> None:
    trade(held, stop(), take(), at=AFTER)
    on_reads(held, lambda _, v: v.cancel(STOP))
    assert balances(held).of("BTC") == AssetBalance("BTC", free=Decimal(0), locked=Decimal(15))


def test_a_stop_below_the_market_already_waits_for_a_bar_that_trades_there(held: REnv) -> None:
    """Why ``breached_stop`` is declared unknown: it is neither refused nor triggered."""
    bars(held, bar(25, "98", "98", "97", "98"), bar(30, "100", "101", "99.5", "100"))
    trade(held, stop(), at=AFTER)  # last traded at 98; the stop is 99
    match(held, Clock(FIRST_BAR + timedelta(minutes=35)))
    (order,) = on_reads(held, lambda r, _: r.open_orders(LEGACY_ACCOUNT)).value
    assert (order.status, order.filled_quantity) == ("open", 0)


# -- orders and fills ---------------------------------------------------------------------


def test_open_orders_carry_every_field_reconciliation_needs(held: REnv) -> None:
    trade(held, stop(), take(), at=AFTER)
    orders = on_reads(held, lambda r, _: r.open_orders(LEGACY_ACCOUNT)).value
    first, second = orders
    assert (first.client_order_id, first.venue_order_id) == (STOP, f"paper-{STOP}")
    assert (first.instrument, first.side, first.order_type) == ("BTC-USD", "sell", "stop")
    assert (first.quantity, first.filled_quantity, first.remaining) == (15, 0, 15)
    assert (first.status, first.stop_price, first.limit_price) == ("open", Decimal(99), None)
    assert (first.linked_to, first.reserved) == (None, Decimal(15))
    assert (first.created_at, first.updated_at) == (AFTER(), AFTER())
    assert (second.linked_to, second.limit_price) == (STOP, Decimal(120))
    assert second.reserved == Decimal(0)  # the pair reserves once


def test_a_working_buy_does_not_claim_to_know_its_reservation(desk: REnv) -> None:
    trade(desk, buy())
    (order,) = on_reads(desk, lambda r, _: r.open_orders(LEGACY_ACCOUNT)).value
    assert order.side == "buy" and order.reserved is None


def test_a_partly_filled_order_stays_open_with_its_remainder(desk: REnv) -> None:
    bars(
        desk,
        bar(0, "100", "101", "99.5", "100", volume="1000"),
        bar(5, "99", "100", "98", "99", volume="100"),
    )
    trade(desk, buy())
    match(desk, Clock(FIRST_BAR + timedelta(minutes=5)))
    trade(desk, stop(), at=Clock(FIRST_BAR + timedelta(minutes=5)))
    clock = Clock(FIRST_BAR + timedelta(minutes=10))
    match(desk, clock)
    (order,) = on_reads(desk, lambda r, _: r.open_orders(LEGACY_ACCOUNT)).value
    assert (order.filled_quantity, order.remaining, order.reserved) == (10, 5, 5)
    b = balances(desk).of("BTC")
    assert (b.free, b.locked) == (Decimal(0), Decimal(5))
    history = on_reads(desk, lambda r, _: r.order_history(LEGACY_ACCOUNT, T0)).value
    assert [c.order.client_order_id for c in history] == [BUY]  # still open: not history


def test_lookup_finds_open_and_closed_orders_and_says_when_there_is_none(held: REnv) -> None:
    async def step(reads: PaperReads, venue: PaperVenue) -> Any:
        await venue.place(stop())
        await venue.cancel(STOP)
        await venue.place(request(client_order_id=TAKE))
        return [await reads.lookup(LEGACY_ACCOUNT, c) for c in (BUY, STOP, TAKE, "never")]

    filled, cancelled, working, missing = on_reads(held, step)
    assert filled.value.status == "filled" and filled.value.remaining == 0
    assert cancelled.value.status == "cancelled" and cancelled.value.reason == "cancelled"
    assert working.value.status == "open"
    assert missing.value is None
    assert filled.value.reserved == cancelled.value.reserved == 0


def test_an_expired_order_is_in_history_with_no_fills(desk: REnv) -> None:
    trade(desk, stop())
    late = Clock(T0 + timedelta(hours=13))
    match(desk, late)
    (closed,) = on_reads(desk, lambda r, _: r.order_history(LEGACY_ACCOUNT, T0), late).value
    assert closed.order.status == "expired" and closed.fills == ()


def test_fills_name_the_asset_the_fee_was_taken_in(held: REnv) -> None:
    (fill,) = on_reads(held, lambda r, _: r.fills(LEGACY_ACCOUNT, BUY)).value
    (stored,) = on_reads(held, lambda _, v: v.fills(BUY))
    assert (fill.quantity, fill.price, fill.fee) == (stored.quantity, stored.price, stored.fee)
    assert fill.venue_fill_id == stored.venue_fill_id and fill.filled_at == stored.filled_at
    assert (fill.instrument, fill.side, fill.fee_asset) == ("BTC-USD", "buy", "USD")
    assert fill.fee > 0 and isinstance(fill.fee, Decimal)
    assert on_reads(held, lambda r, _: r.fills(LEGACY_ACCOUNT, "never")).value == ()


def test_history_starts_at_the_moment_asked_for_inclusive(held: REnv) -> None:
    def since(at: Any) -> Any:
        return on_reads(held, lambda r, _: r.order_history(LEGACY_ACCOUNT, at)).value

    (closed,) = since(T0)
    assert closed.order.client_order_id == BUY
    assert [f.quantity for f in closed.fills] == [Decimal(15)]
    assert len(since(closed.order.updated_at)) == 1
    assert since(closed.order.updated_at + timedelta(microseconds=1)) == ()


def test_history_needs_an_aware_time(desk: REnv) -> None:
    with pytest.raises(ValueError, match="UTC"):
        on_reads(desk, lambda r, _: r.order_history(LEGACY_ACCOUNT, T0.replace(tzinfo=None)))


# -- what paper cannot say -----------------------------------------------------------------


def test_transfers_are_refused_rather_than_reported_as_none(desk: REnv) -> None:
    assert LEGACY_PAPER.transfers_readable is False
    with pytest.raises(TransfersNotReadableError):
        on_reads(desk, lambda r, _: r.transfers(LEGACY_ACCOUNT, T0))


def test_time_and_condition(desk: REnv) -> None:
    async def step(reads: PaperReads, _: PaperVenue) -> Any:
        return await reads.server_time(), await reads.venue_status()

    clock, condition = on_reads(desk, step)
    assert clock.value == clock.venue_time == clock.received_at == AFTER()
    assert condition.value is VenueCondition.NORMAL


def test_each_reading_keeps_venue_time_and_receipt_time_apart(desk: REnv) -> None:
    ticks = iter([FIRST_BAR, FIRST_BAR + timedelta(milliseconds=7)])

    async def go() -> Any:
        engine = create_async_engine(desk.url)
        try:
            reads = PaperReads(engine, clock_skew_max=ZERO, now=lambda: next(ticks))
            return await reads.open_orders(LEGACY_ACCOUNT)
        finally:
            await engine.dispose()

    reading = asyncio.run(go())
    assert reading.venue_time == FIRST_BAR
    assert reading.received_at == FIRST_BAR + timedelta(milliseconds=7)


# -- the account argument (T107, interface part) --------------------------------------------

ACCOUNT_READS: dict[str, Callable[[PaperReads, VenueAccount], Awaitable[Any]]] = {
    "balances": lambda r, a: r.balances(a),
    "open_orders": lambda r, a: r.open_orders(a),
    "lookup": lambda r, a: r.lookup(a, BUY),
    "order_history": lambda r, a: r.order_history(a, T0),
    "fills": lambda r, a: r.fills(a, BUY),
    "transfers": lambda r, a: r.transfers(a, T0),
}


@pytest.mark.parametrize("name", sorted(ACCOUNT_READS))
def test_an_account_the_venue_does_not_know_is_refused(desk: REnv, name: str) -> None:
    read = ACCOUNT_READS[name]
    for wrong in (VenueAccount("someone_else"), "legacy", None):
        with pytest.raises(UnknownVenueAccountError):
            on_reads(desk, lambda r, _, w=wrong: read(r, w))  # type: ignore[misc]


async def test_leaving_the_account_out_is_a_type_error_and_a_refusal() -> None:
    """The ignores are the type check: strict mypy reports one that hides no error."""
    engine = create_async_engine("postgresql+psycopg://nobody@127.0.0.1:1/none")
    reads: VenueReads = PaperReads(engine, clock_skew_max=ZERO)
    with pytest.raises(TypeError, match="account"):
        await reads.balances()  # type: ignore[call-arg]
    with pytest.raises(TypeError, match="account"):
        await reads.open_orders()  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        await reads.lookup(BUY)  # type: ignore[call-arg, arg-type]
    with pytest.raises(TypeError):
        await reads.order_history(T0)  # type: ignore[call-arg, arg-type]
    with pytest.raises(TypeError):
        await reads.fills(BUY)  # type: ignore[call-arg, arg-type]
    with pytest.raises(TypeError):
        await reads.transfers(T0)  # type: ignore[call-arg, arg-type]


# -- starting (T52) --------------------------------------------------------------------------


async def test_the_reads_do_not_start_without_a_valid_skew_limit() -> None:
    engine = create_async_engine("postgresql+psycopg://nobody@127.0.0.1:1/none")
    with pytest.raises(TypeError, match="clock_skew_max"):
        PaperReads(engine)  # type: ignore[call-arg]
    for wrong in (None, timedelta(milliseconds=1), timedelta(milliseconds=-1)):
        with pytest.raises(ClockSkewError):
            PaperReads(engine, clock_skew_max=wrong)
    assert PaperReads(engine, clock_skew_max=ZERO).capabilities == LEGACY_PAPER


# -- one snapshot (A15, M4) -------------------------------------------------------------------


def test_reads_on_one_snapshot_do_not_see_a_fill_committed_between_them(desk: REnv) -> None:
    bars(desk, bar(0, "100", "101", "99.5", "100", volume="1000"))
    trade(desk, buy())

    async def step(reads: PaperReads, venue: PaperVenue) -> Any:
        async with reads.snapshot() as (snapshot, conn):
            assert await conn.scalar(text("SHOW transaction_isolation")) == "repeatable read"
            assert await conn.scalar(text("SHOW transaction_read_only")) == "on"
            before = await snapshot.open_orders(LEGACY_ACCOUNT)
            assert await venue.match() == 1  # another session fills it, and commits
            inside = (
                await snapshot.balances(LEGACY_ACCOUNT),
                await snapshot.open_orders(LEGACY_ACCOUNT),
                await snapshot.fills(LEGACY_ACCOUNT, BUY),
                await snapshot.order_history(LEGACY_ACCOUNT, T0),
                await snapshot.lookup(LEGACY_ACCOUNT, BUY),
            )
        return before, inside, await reads.balances(LEGACY_ACCOUNT)

    before, (held, working, fills, history, found), after = on_reads(desk, step)
    assert working.value == before.value and len(working.value) == 1
    assert held.value.of("BTC").total == 0
    assert fills.value == () and history.value == () and found.value.status == "open"
    assert after.value.of("BTC").total == Decimal(15)


def test_a_snapshot_keeps_the_time_its_data_dates_from(desk: REnv) -> None:
    clock = [FIRST_BAR]

    async def go() -> Any:
        engine = create_async_engine(desk.url)
        try:
            reads = PaperReads(engine, clock_skew_max=ZERO, now=lambda: clock[0])
            async with reads.snapshot() as (snapshot, _):
                clock[0] += timedelta(minutes=1)
                return await snapshot.open_orders(LEGACY_ACCOUNT), await snapshot.server_time()
        finally:
            await engine.dispose()

    orders, server = asyncio.run(go())
    assert orders.venue_time == FIRST_BAR  # a minute old, and says so
    assert orders.received_at == server.value == FIRST_BAR + timedelta(minutes=1)
