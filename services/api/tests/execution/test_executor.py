"""The executor against the paper venue in PostgreSQL (ADR 0010 §4, §6 slice B).

Approvals come from the real risk service (the ``ready`` desk of ``tests/risk``): the 09:00
H1 bar is decided at 10:07, checked at 10:12, and the intent is good until 11:00. The venue
matches on M5 bars from 10:15, the first boundary after the order reaches it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.safety import LiveTradingDisabledError, TradingMode
from app.execution.adapter import OrderOutcomeUnknownError
from app.execution.executor import (
    ConcurrentOrderUpdateError,
    Executor,
    NotExecutableError,
    StoredOrder,
    _save,
    get_order,
    recorded_fills,
)
from app.execution.orders import ReconciliationMismatchError
from app.execution.paper import PaperVenue
from app.execution.types import OrderRequest, OrderState, VenueFill, VenueOrder
from app.market_data import repository as repo
from app.market_data.ingest import PROVIDER
from app.market_data.repository import CandleSource
from app.market_data.types import Candle, Interval
from app.risk import kill_switch
from app.risk.kill_switch import TradingHaltedError
from tests.auth.test_auth_api import _run
from tests.conftest import requires_db
from tests.research.conftest import REnv
from tests.risk.test_checks import CHECK_AT, T0, check, decide, owner_of, unguarded

pytestmark = requires_db

FIRST_BAR = T0 + timedelta(hours=10, minutes=15)
EXPIRES = T0 + timedelta(hours=11)


@dataclass
class Clock:
    t: datetime = CHECK_AT

    def __call__(self) -> datetime:
        return self.t


def m5(at: datetime, price: str = "101", volume: str = "1000000") -> Candle:
    p = Decimal(price)
    return Candle(Interval.M5, at, p, p + 1, p - 1, p, Decimal(volume))


def bars(env: REnv, *candles: Candle, instrument: str = "BTC-USD") -> None:
    async def go(conn: Any) -> None:
        iid = await repo.get_instrument_id(conn, provider=PROVIDER, symbol=instrument)
        assert iid is not None
        await repo.insert_candles(conn, iid, list(candles), source=CandleSource.PROVIDER)

    _run(go, env.url)


def approved(env: REnv) -> int:
    result = check(env, decide(env).id)
    assert result.outcome == "approved", result.failures
    return result.id


@dataclass
class Flaky:
    """The paper venue behind a link that times out on chosen sends: before the venue
    saw the order (``lost``) or after it took it (``late``)."""

    inner: PaperVenue
    lost: int = 0
    late: int = 0
    sent: list[str] = field(default_factory=list)

    @property
    def name(self) -> str:
        return self.inner.name

    @property
    def account_id(self) -> str:
        return self.inner.account_id

    @property
    def live(self) -> bool:
        return self.inner.live

    async def place(self, request: OrderRequest) -> VenueOrder:
        self.sent.append(request.client_order_id)
        if self.lost:
            self.lost -= 1
            raise OrderOutcomeUnknownError("timed out")
        placed = await self.inner.place(request)
        if self.late:
            self.late -= 1
            raise OrderOutcomeUnknownError("timed out")
        return placed

    async def lookup(self, client_order_id: str) -> VenueOrder | None:
        return await self.inner.lookup(client_order_id)

    async def cancel(self, client_order_id: str) -> VenueOrder:
        return await self.inner.cancel(client_order_id)

    async def fills(self, client_order_id: str) -> list[VenueFill]:
        return await self.inner.fills(client_order_id)

    async def open_orders(self) -> list[VenueOrder]:
        return await self.inner.open_orders()

    async def holdings(self) -> dict[str, Decimal]:
        return await self.inner.holdings()


@dataclass
class LiveFake(Flaky):
    @property
    def live(self) -> bool:
        return True


Step = Callable[[Executor, PaperVenue], Awaitable[Any]]


def run(
    env: REnv,
    step: Step,
    clock: Clock | None = None,
    *,
    wrap: Callable[[PaperVenue], Any] | None = None,
    mode: TradingMode = TradingMode.PAPER,
) -> Any:
    clock = clock or Clock()

    async def go() -> Any:
        engine = create_async_engine(env.url)
        try:
            venue = PaperVenue(engine, "legacy", now=clock)
            adapter = venue if wrap is None else wrap(venue)
            return await step(Executor(engine, adapter, mode=mode, now=clock), venue)
        finally:
            await engine.dispose()

    return asyncio.run(go())


def execute(env: REnv, check_id: int, clock: Clock | None = None, **kw: Any) -> StoredOrder:
    order: StoredOrder = run(env, lambda ex, _: ex.execute(check_id), clock, **kw)
    return order


def match_and_sync(env: REnv, cid: str, clock: Clock, **kw: Any) -> StoredOrder:
    async def step(ex: Executor, venue: PaperVenue) -> StoredOrder:
        await venue.match()
        return await ex.sync(cid)

    order: StoredOrder = run(env, step, clock, **kw)
    return order


def fills_of(env: REnv, order: StoredOrder) -> list[VenueFill]:
    found: list[VenueFill] = _run(lambda c: recorded_fills(c, order.id), env.url)
    return found


def events(env: REnv, order: StoredOrder) -> list[str]:
    rows = env.sql("SELECT event FROM order_events WHERE order_id = :o ORDER BY id", o=order.id)
    return [r.event for r in rows]


def orders(env: REnv) -> int:
    return int(env.sql("SELECT count(*) FROM orders").scalar())


# -- execute -----------------------------------------------------------------------------------


def test_an_approval_becomes_a_recorded_then_sent_paper_order(ready: REnv) -> None:
    check_id = approved(ready)
    verdict = check(ready, decide(ready).id)  # the first verdict is final: the same one
    order = execute(ready, check_id)

    assert order.state is OrderState.OPEN and order.venue == "paper"
    assert (
        order.local.submit_attempts == 1
        and order.venue_order_id == f"paper-{order.client_order_id}"
    )
    assert order.risk_check_id == check_id and order.request.quantity == verdict.quantity
    assert order.request.order_type == "market" and order.request.side == "buy"
    assert order.request.expires_at == EXPIRES
    assert order.request.limit_price is not None and order.request.limit_price > Decimal(101)
    assert events(ready, order) == ["recorded", "sending", "venue"]
    assert "execution.order_recorded" in ready.audit_actions()
    venue_row = ready.sql("SELECT * FROM paper_venue_orders").one()
    assert venue_row.not_before == FIRST_BAR  # 10:12 → the next M5 boundary
    # The costs the venue applies are never below the floor.
    assert Decimal(venue_row.costs["fee_bps"]) >= 60


def test_executing_an_approval_again_returns_the_same_order(ready: REnv) -> None:
    check_id = approved(ready)
    first = execute(ready, check_id)
    second = execute(ready, check_id)
    assert second.id == first.id and orders(ready) == 1
    assert int(ready.sql("SELECT count(*) FROM paper_venue_orders").scalar()) == 1


def test_a_rejected_check_is_not_executable(ready: REnv) -> None:
    _run(lambda c: kill_switch.engage(c, owner_of(ready), reason="x", via="api"), ready.url)
    rejected = check(ready, decide(ready).id)
    assert rejected.outcome == "rejected"
    _run(lambda c: kill_switch.release(c, owner_of(ready), reason="y"), ready.url)
    with pytest.raises(NotExecutableError, match="rejected"):
        execute(ready, rejected.id)
    assert orders(ready) == 0


def test_an_expired_approval_is_not_executable(ready: REnv) -> None:
    check_id = approved(ready)
    with pytest.raises(NotExecutableError, match="expired"):
        execute(ready, check_id, Clock(EXPIRES))
    assert orders(ready) == 0


def test_an_intent_changed_after_approval_is_not_executable(ready: REnv) -> None:
    check_id = approved(ready)
    unguarded(
        ready,
        "trade_decisions",
        "UPDATE trade_decisions SET body = jsonb_set(body, '{thesis}', '\"changed\"')",
    )
    with pytest.raises(NotExecutableError, match="hash"):
        execute(ready, check_id)
    assert orders(ready) == 0


def test_an_unknown_check_is_not_found(ready: REnv) -> None:
    with pytest.raises(LookupError):
        execute(ready, 999)


def test_an_engaged_kill_switch_records_nothing(ready: REnv) -> None:
    check_id = approved(ready)
    _run(lambda c: kill_switch.engage(c, owner_of(ready), reason="x", via="api"), ready.url)
    with pytest.raises(TradingHaltedError):
        execute(ready, check_id)
    assert orders(ready) == 0


def test_a_switch_engaged_after_recording_withdraws_the_unsent_order(
    ready: REnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    check_id = approved(ready)
    real = kill_switch.ensure_trading_allowed
    calls = 0

    async def engage_after_first(engine: Any, action: Any = "entry") -> Any:
        nonlocal calls
        calls += 1
        gate = await real(engine, action)
        if calls == 1:
            async with engine.begin() as conn:
                await kill_switch.engage(conn, owner_of(ready), reason="x", via="api")
        return gate

    monkeypatch.setattr("app.execution.executor.ensure_trading_allowed", engage_after_first)
    order = execute(ready, check_id)
    assert order.state is OrderState.CANCELLED and order.local.reason == "kill_switch"
    assert order.local.submit_attempts == 0 and events(ready, order) == ["recorded", "withdrawn"]
    assert int(ready.sql("SELECT count(*) FROM paper_venue_orders").scalar()) == 0


@pytest.mark.parametrize("mode", [m for m in TradingMode if m is not TradingMode.PAPER])
def test_the_executor_trades_only_in_paper_mode(ready: REnv, mode: TradingMode) -> None:
    check_id = approved(ready)
    with pytest.raises(LiveTradingDisabledError):
        execute(ready, check_id, mode=mode)
    assert orders(ready) == 0


def test_a_live_adapter_is_refused(ready: REnv) -> None:
    check_id = approved(ready)
    with pytest.raises(LiveTradingDisabledError):
        execute(ready, check_id, wrap=LiveFake)
    assert orders(ready) == 0


def test_an_order_too_late_to_trade_is_rejected(ready: REnv) -> None:
    check_id = approved(ready)
    order = execute(ready, check_id, Clock(EXPIRES - timedelta(minutes=2)))  # 10:58 → 11:00
    assert order.state is OrderState.REJECTED and "expires before" in (order.local.reason or "")
    assert events(ready, order) == ["recorded", "sending", "refused"]


# -- sync --------------------------------------------------------------------------------------


def test_a_matched_order_fills_and_its_fill_is_recorded_once(ready: REnv) -> None:
    order = execute(ready, approved(ready))
    bars(ready, m5(FIRST_BAR), m5(FIRST_BAR + timedelta(minutes=5)))
    clock = Clock(FIRST_BAR + timedelta(minutes=6))  # only the 10:15 bar has closed
    synced = match_and_sync(ready, order.client_order_id, clock)

    assert synced.state is OrderState.FILLED
    assert synced.local.filled_quantity == order.request.quantity
    (fill,) = fills_of(ready, synced)
    assert fill.quantity == order.request.quantity and fill.filled_at == FIRST_BAR
    assert Decimal(101) < fill.price <= (order.request.limit_price or 0)
    assert ready.sql("SELECT fee_currency FROM fills").scalar() == "USD"

    again = match_and_sync(ready, order.client_order_id, Clock(clock.t + timedelta(hours=1)))
    assert again.state is OrderState.FILLED and len(fills_of(ready, again)) == 1
    assert events(ready, again) == ["recorded", "sending", "venue", "venue"]


def test_an_unclosed_bar_is_not_used(ready: REnv) -> None:
    order = execute(ready, approved(ready))
    bars(ready, m5(FIRST_BAR))
    synced = match_and_sync(ready, order.client_order_id, Clock(FIRST_BAR + timedelta(minutes=4)))
    assert synced.state is OrderState.OPEN and fills_of(ready, synced) == []


def test_a_market_order_partly_filled_expires_with_what_it_got(ready: REnv) -> None:
    order = execute(ready, approved(ready))
    quantity = order.request.quantity
    thin = str((quantity * 5).quantize(Decimal(1)))  # 10% of it is half the order, or so
    bars(ready, m5(FIRST_BAR, volume=thin))
    synced = match_and_sync(ready, order.client_order_id, Clock(FIRST_BAR + timedelta(minutes=5)))

    assert synced.state is OrderState.EXPIRED and synced.local.reason == "remainder_expired"
    assert Decimal(0) < synced.local.filled_quantity < quantity
    assert sum(f.quantity for f in fills_of(ready, synced)) == synced.local.filled_quantity


def test_price_protection_expires_the_order_without_a_fill(ready: REnv) -> None:
    order = execute(ready, approved(ready))
    bars(ready, m5(FIRST_BAR, price="110"))
    synced = match_and_sync(ready, order.client_order_id, Clock(FIRST_BAR + timedelta(minutes=5)))
    assert synced.state is OrderState.EXPIRED and synced.local.reason == "price_protection"
    assert synced.local.filled_quantity == 0 and fills_of(ready, synced) == []


def test_an_order_without_bars_expires_at_its_deadline(ready: REnv) -> None:
    order = execute(ready, approved(ready))
    synced = match_and_sync(ready, order.client_order_id, Clock(EXPIRES))
    assert synced.state is OrderState.EXPIRED and synced.local.reason == "expired"


def test_a_send_lost_in_a_timeout_is_looked_up_then_sent_again(ready: REnv) -> None:
    flaky: list[Flaky] = []

    def wrap(venue: PaperVenue) -> Flaky:
        flaky.append(Flaky(venue, lost=1))
        return flaky[-1]

    order = execute(ready, approved(ready), wrap=wrap)
    assert order.state is OrderState.UNKNOWN and order.local.submit_attempts == 1

    synced = run(ready, lambda ex, _: ex.sync(order.client_order_id), wrap=Flaky)
    assert synced.state is OrderState.OPEN and synced.local.submit_attempts == 2
    assert events(ready, synced) == [
        "recorded",
        "sending",
        "outcome_unknown",
        "not_at_venue",
        "sending",
        "venue",
    ]
    assert int(ready.sql("SELECT count(*) FROM paper_venue_orders").scalar()) == 1


def test_a_send_that_arrived_before_the_timeout_is_found_not_resent(ready: REnv) -> None:
    order = execute(ready, approved(ready), wrap=lambda v: Flaky(v, late=1))
    assert order.state is OrderState.UNKNOWN

    adapters: list[Flaky] = []

    def wrap(venue: PaperVenue) -> Flaky:
        adapters.append(Flaky(venue))
        return adapters[-1]

    synced = run(ready, lambda ex, _: ex.sync(order.client_order_id), wrap=wrap)
    assert synced.state is OrderState.OPEN and synced.local.submit_attempts == 1
    assert adapters[0].sent == []  # found by its client order id; nothing sent again


def test_a_send_lost_every_time_ends_rejected_as_not_placed(ready: REnv) -> None:
    order = execute(ready, approved(ready), wrap=lambda v: Flaky(v, lost=99))
    cid = order.client_order_id
    for _ in range(3):
        order = run(ready, lambda ex, _: ex.sync(cid), wrap=lambda v: Flaky(v, lost=99))
    assert order.state is OrderState.REJECTED and order.local.reason == "not_placed"
    assert order.local.submit_attempts == 3
    assert int(ready.sql("SELECT count(*) FROM paper_venue_orders").scalar()) == 0


def test_an_accepted_order_missing_at_the_venue_is_a_mismatch(ready: REnv) -> None:
    order = execute(ready, approved(ready))
    unguarded(ready, "paper_venue_orders", "DELETE FROM paper_venue_orders")
    with pytest.raises(ReconciliationMismatchError):
        run(ready, lambda ex, _: ex.sync(order.client_order_id))
    assert _run(lambda c: get_order(c, order.client_order_id), ready.url).state is OrderState.OPEN


def test_a_stale_writer_cannot_move_an_order(ready: REnv) -> None:
    order = execute(ready, approved(ready))
    bars(ready, m5(FIRST_BAR))
    match_and_sync(ready, order.client_order_id, Clock(FIRST_BAR + timedelta(minutes=5)))
    # ``order`` was read while open; the order has since filled. Writing from the old read
    # must not land, whatever it writes.
    with pytest.raises(ConcurrentOrderUpdateError):
        _run(lambda c: _save(c, order, order.local, event="x", at=CHECK_AT), ready.url)


# -- the database's own guards -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("statement", "message"),
    [
        ("DELETE FROM orders", "DELETE is not allowed"),
        ("TRUNCATE orders CASCADE", "TRUNCATE is not allowed"),
        ("UPDATE orders SET quantity = quantity + 1", "what was asked cannot change"),
        ("UPDATE orders SET instrument = 'ETH-USD'", "what was asked cannot change"),
        ("UPDATE orders SET filled_quantity = -1", "never go down"),
        ("UPDATE orders SET submit_attempts = 0", "never go down"),
        ("UPDATE order_events SET event = 'x'", "append-only"),
        ("DELETE FROM order_events", "append-only"),
        ("UPDATE paper_venue_orders SET filled_quantity = -1", "only an open order changes"),
        ("DELETE FROM paper_venue_orders", "DELETE is not allowed"),
    ],
)
def test_the_database_guards_orders(ready: REnv, statement: str, message: str) -> None:
    execute(ready, approved(ready))
    with pytest.raises(DBAPIError, match=message):
        ready.sql(statement)


def test_a_terminal_order_cannot_change(ready: REnv) -> None:
    order = execute(ready, approved(ready))
    bars(ready, m5(FIRST_BAR))
    match_and_sync(ready, order.client_order_id, Clock(FIRST_BAR + timedelta(minutes=5)))
    with pytest.raises(DBAPIError, match="a filled order cannot change"):
        ready.sql("UPDATE orders SET state = 'open'")
    for statement in ("UPDATE fills SET price = 1", "DELETE FROM fills"):
        with pytest.raises(DBAPIError, match="append-only"):
            ready.sql(statement)
    for statement in ("UPDATE paper_venue_fills SET price = 1", "DELETE FROM paper_venue_fills"):
        with pytest.raises(DBAPIError, match="append-only"):
            ready.sql(statement)


STOP_ORDER = (
    "INSERT INTO orders (client_order_id, venue, purpose, parent_order_id, version_id, "
    "account_id, instrument, side, order_type, quantity, stop_price, not_before, costs, state, "
    "filled_quantity, submit_attempts) SELECT :c, :v, 'stop', id, version_id, account_id, "
    "instrument, 'sell', 'stop', quantity / 2, 95, not_before, costs, 'pending_submit', 0, 0 "
    "FROM orders WHERE purpose = 'decision'"
)


def test_only_paper_orders_can_be_stored(ready: REnv) -> None:
    # A stop protects a filled entry (0025): each row offers half of what was bought.
    order = execute(ready, approved(ready))
    bars(ready, m5(FIRST_BAR))
    match_and_sync(ready, order.client_order_id, Clock(FIRST_BAR + timedelta(minutes=5)))
    ready.sql(STOP_ORDER, c="b1d6c2a4-0000-5000-8000-000000000001", v="paper")  # the control
    with pytest.raises(DBAPIError, match="ck_orders_paper_only"):
        ready.sql(STOP_ORDER, c="b1d6c2a4-0000-5000-8000-000000000002", v="binance")
    assert orders(ready) == 2
