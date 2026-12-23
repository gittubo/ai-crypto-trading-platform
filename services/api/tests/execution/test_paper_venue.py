"""The paper venue's own book in PostgreSQL (ADR 0010 §5-6): placing, matching across
bars and matches, and cancelling, with no local order behind it (floor costs)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from app.execution.adapter import OrderRefusedError
from app.execution.paper import PaperVenue
from app.execution.types import OrderRequest, VenueFill, VenueOrder
from app.market_data.types import Candle, Interval
from tests.conftest import requires_db
from tests.execution.test_executor import FIRST_BAR, Clock, bars
from tests.research.conftest import REnv
from tests.risk.test_checks import T0

pytestmark = requires_db

PLACED = T0 + timedelta(hours=10, minutes=12)
CID = "6f1c0f0e-8a51-5d55-9d63-1a3b4c5d6e7f"


def bar(minutes: int, o: str, h: str, low: str, c: str, volume: str = "100") -> Candle:
    return Candle(
        Interval.M5,
        FIRST_BAR + timedelta(minutes=minutes),
        Decimal(o),
        Decimal(h),
        Decimal(low),
        Decimal(c),
        Decimal(volume),
    )


def request(**over: Any) -> OrderRequest:
    fields: dict[str, Any] = {
        "client_order_id": CID,
        "instrument": "BTC-USD",
        "side": "sell",
        "order_type": "stop",
        "quantity": Decimal(15),
        "limit_price": None,
        "stop_price": Decimal(99),
        "not_before": T0 + timedelta(hours=10),
        "expires_at": T0 + timedelta(hours=12),
    } | over
    return OrderRequest(**fields)


def on_venue(env: REnv, step: Callable[[PaperVenue], Awaitable[Any]], clock: Clock) -> Any:
    async def go() -> Any:
        engine = create_async_engine(env.url)
        try:
            return await step(PaperVenue(engine, "legacy", now=clock))
        finally:
            await engine.dispose()

    return asyncio.run(go())


def place(env: REnv, req: OrderRequest, at: Clock | None = None) -> VenueOrder:
    placed: VenueOrder = on_venue(env, lambda v: v.place(req), at or Clock(PLACED))
    return placed


def match(env: REnv, minutes_after_first_bar: int) -> tuple[VenueOrder, list[VenueFill]]:
    async def step(venue: PaperVenue) -> tuple[VenueOrder, list[VenueFill]]:
        await venue.match()
        found = await venue.lookup(CID)
        assert found is not None
        return found, await venue.fills(CID)

    result: tuple[VenueOrder, list[VenueFill]] = on_venue(
        env, step, Clock(FIRST_BAR + timedelta(minutes=minutes_after_first_bar))
    )
    return result


def test_an_order_trades_only_from_the_first_bar_boundary_after_it_arrives(desk: REnv) -> None:
    place(desk, request())
    row = desk.sql("SELECT * FROM paper_venue_orders").one()
    assert row.not_before == FIRST_BAR and row.status == "open"
    assert row.costs == {"fee_bps": "60", "half_spread_bps": "5", "slippage_bps": "10"}
    # The 10:10 bar opened before the order arrived: a stop it would trigger is ignored.
    bars(desk, bar(-5, "100", "100", "90", "95", volume="1000"))
    order, fills = match(desk, 1)
    assert order.status == "open" and fills == []


def test_a_stop_fills_across_bars_and_matches(desk: REnv) -> None:
    place(desk, request())
    bars(
        desk,
        bar(0, "100", "101", "99.5", "100"),  # not triggered
        bar(5, "100", "100", "98", "98.5"),  # triggered: 10% of 100 = 10
        bar(10, "98.5", "99", "97", "98"),  # still below the stop: the last 5
    )
    order, fills = match(desk, 10)  # the first two bars have closed
    assert order.status == "open" and order.filled_quantity == Decimal(10)
    (first,) = fills
    assert first.price < Decimal(99) and first.liquidity == "taker"
    assert first.filled_at == FIRST_BAR + timedelta(minutes=10)  # known when its bar closed

    order, fills = match(desk, 15)
    assert order.status == "filled" and order.filled_quantity == Decimal(15)
    assert [f.quantity for f in fills] == [Decimal(10), Decimal(5)]
    assert len({f.venue_fill_id for f in fills}) == 2

    again, refills = match(desk, 60)  # nothing open: nothing more
    assert again == order and refills == fills


def test_a_limit_sell_fills_only_when_traded_through(desk: REnv) -> None:
    place(desk, request(order_type="limit", stop_price=None, limit_price=Decimal(105)))
    bars(desk, bar(0, "101", "105", "100", "104"), bar(5, "104", "106", "103", "105"))
    order, fills = match(desk, 5)
    assert order.status == "open" and fills == []  # touched, not traded through

    order, fills = match(desk, 10)
    (fill,) = fills
    assert fill.price == Decimal(105) and fill.liquidity == "maker"
    assert order.filled_quantity == Decimal(10)


def test_an_open_order_expires_at_its_deadline(desk: REnv) -> None:
    place(desk, request(expires_at=FIRST_BAR + timedelta(minutes=10)))
    bars(desk, bar(0, "100", "101", "99.5", "100"), bar(5, "100", "101", "99.5", "100"))
    order, fills = match(desk, 10)
    assert order.status == "expired" and order.reason == "expired" and fills == []


def test_placing_is_idempotent_on_the_client_order_id(desk: REnv) -> None:
    first = place(desk, request())
    later = place(desk, request(), Clock(PLACED + timedelta(minutes=20)))
    assert later == first
    assert int(desk.sql("SELECT count(*) FROM paper_venue_orders").scalar()) == 1


def test_a_client_order_id_cannot_be_reused_for_another_order(desk: REnv) -> None:
    place(desk, request())
    with pytest.raises(OrderRefusedError, match="already used"):
        place(desk, request(quantity=Decimal(16)))


def test_an_unknown_instrument_is_refused(desk: REnv) -> None:
    with pytest.raises(OrderRefusedError, match="unknown instrument"):
        place(desk, request(instrument="DOGE-USD"))
    assert int(desk.sql("SELECT count(*) FROM paper_venue_orders").scalar()) == 0


def test_an_order_that_would_expire_before_trading_is_refused(desk: REnv) -> None:
    with pytest.raises(OrderRefusedError, match="expires before"):
        place(desk, request(expires_at=FIRST_BAR))


def test_a_cancelled_order_no_longer_matches(desk: REnv) -> None:
    place(desk, request())
    cancelled = on_venue(desk, lambda v: v.cancel(CID), Clock(PLACED + timedelta(minutes=1)))
    assert cancelled.status == "cancelled"
    bars(desk, bar(0, "100", "100", "90", "95"))
    order, fills = match(desk, 5)
    assert order.status == "cancelled" and fills == []
    with pytest.raises(OrderRefusedError, match="no such order"):
        on_venue(desk, lambda v: v.cancel("0" * 36), Clock(PLACED))
