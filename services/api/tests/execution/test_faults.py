"""Every failure a venue can show the platform can be produced on the paper venue (T72).

Later milestones use these to test what the platform does. Here each one is only shown to
be reachable, and to change nothing when it is not asked for.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.safety import TradingMode
from app.execution.adapter import OrderOutcomeUnknownError, OrderRefusedError
from app.execution.capabilities import LEGACY_PAPER, Capabilities, RejectCategory
from app.execution.executor import Executor
from app.execution.paper import PaperVenue
from app.execution.paper_reads import PaperReads
from app.execution.types import OrderState
from app.execution.venue_faults import AnswerPoint
from app.execution.venue_reads import (
    LEGACY_ACCOUNT,
    AssetBalance,
    Balances,
    OrderReport,
    VenueCondition,
)
from tests.conftest import requires_db
from tests.execution.faults import Faults
from tests.execution.test_executor import FIRST_BAR, Clock, approved, bars
from tests.execution.test_paper_venue import CID, bar, request
from tests.execution.test_venue_reads import AFTER, BUY, buy
from tests.research.conftest import REnv
from tests.risk.test_checks import T0

pytestmark = requires_db

Step = Callable[[PaperVenue, PaperReads], Awaitable[Any]]


def faulty(env: REnv, faults: Faults | None, step: Step, clock: Clock = AFTER) -> Any:
    async def go() -> Any:
        engine = create_async_engine(env.url)
        try:
            return await step(
                PaperVenue(engine, "legacy", now=clock, faults=faults),
                PaperReads(engine, clock_skew_max=timedelta(0), now=clock, faults=faults),
            )
        finally:
            await engine.dispose()

    return asyncio.run(go())


def exists(env: REnv, cid: str = CID) -> Any:
    return faulty(env, None, lambda v, _: v.lookup(cid))


# -- sending and cancelling ---------------------------------------------------------------


@pytest.mark.parametrize("category", list(RejectCategory))
def test_a_refusal_of_every_category(desk: REnv, category: RejectCategory) -> None:
    code = f"injected_{category}"
    codes = {} if category is RejectCategory.UNKNOWN else {code: category}
    declared = Capabilities(**LEGACY_PAPER.model_dump() | {"reject_categories": codes})
    faults = Faults(fail={"place_before": OrderRefusedError("refused", code=code)})
    with pytest.raises(OrderRefusedError) as refusal:
        faulty(desk, faults, lambda v, _: v.place(request()))
    assert declared.classify(refusal.value.code) is category
    assert exists(desk) is None


@pytest.mark.parametrize(("point", "arrived"), [("place_before", False), ("place_after", True)])
def test_a_send_with_an_unknown_outcome(desk: REnv, point: Any, arrived: bool) -> None:
    faults = Faults(fail={point: OrderOutcomeUnknownError("timed out")})
    with pytest.raises(OrderOutcomeUnknownError):
        faulty(desk, faults, lambda v, _: v.place(request()))
    assert (exists(desk) is not None) is arrived


@pytest.mark.parametrize(
    ("point", "left"), [("cancel_before", "open"), ("cancel_after", "cancelled")]
)
def test_a_cancel_that_times_out(desk: REnv, point: Any, left: str) -> None:
    faulty(desk, None, lambda v, _: v.place(request()))
    faults = Faults(fail={point: OrderOutcomeUnknownError("timed out")})
    with pytest.raises(OrderOutcomeUnknownError):
        faulty(desk, faults, lambda v, _: v.cancel(CID))
    assert exists(desk).status == left


def test_the_executor_meets_an_injected_refusal_as_it_would_a_real_one(ready: REnv) -> None:
    check_id = approved(ready)
    faults = Faults(fail={"place_before": OrderRefusedError("too busy", code="busy")})

    async def go() -> Any:
        engine = create_async_engine(ready.url)
        try:
            venue = PaperVenue(engine, "legacy", now=Clock(), faults=faults)
            return await Executor(engine, venue, mode=TradingMode.PAPER, now=Clock()).execute(
                check_id
            )
        finally:
            await engine.dispose()

    order = asyncio.run(go())
    assert order.local.state is OrderState.REJECTED
    assert faults.reached == ["place_before"]


# -- answers ------------------------------------------------------------------------------


def test_a_lookup_that_lags(desk: REnv) -> None:
    faulty(desk, None, lambda v, _: v.place(request()))
    lag = Faults(answer={"lookup": lambda _: None})

    async def step(venue: PaperVenue, reads: PaperReads) -> Any:
        return await venue.lookup(CID), (await reads.lookup(LEGACY_ACCOUNT, CID)).value

    assert faulty(desk, lag, step) == (None, None)
    assert exists(desk) is not None


def test_an_order_the_platform_did_not_send(desk: REnv) -> None:
    faulty(desk, None, lambda v, _: v.place(request()))

    def add(orders: tuple[OrderReport, ...]) -> tuple[OrderReport, ...]:
        return (*orders, replace(orders[0], client_order_id=None, venue_order_id="theirs"))

    faults = Faults(answer={"open_orders": add})
    ours, theirs = faulty(desk, faults, lambda _, r: r.open_orders(LEGACY_ACCOUNT)).value
    assert (ours.client_order_id, theirs.client_order_id) == (CID, None)


def filled(env: REnv) -> REnv:
    bars(env, bar(0, "100", "101", "99.5", "100", volume="1000"))
    faulty(env, None, lambda v, _: v.place(buy()), Clock(FIRST_BAR - timedelta(minutes=3)))
    faulty(env, None, lambda v, _: v.match())
    return env


def test_a_reservation_the_platform_did_not_make(desk: REnv) -> None:
    def lock(b: Balances) -> Balances:
        btc = b.of("BTC")
        moved = AssetBalance("BTC", free=btc.free - 4, locked=btc.locked + 4)
        return replace(b, by_asset={**b.by_asset, "BTC": moved})

    faults = Faults(answer={"balances": lock})
    seen = faulty(filled(desk), faults, lambda _, r: r.balances(LEGACY_ACCOUNT)).value.of("BTC")
    assert (seen.free, seen.locked) == (Decimal(11), Decimal(4))


@pytest.mark.parametrize("asset", ["BTC", "USD", "BNB"])
def test_a_fee_in_the_base_the_quote_or_a_third_asset(desk: REnv, asset: str) -> None:
    faults = Faults(
        answer={"fills": lambda fills: tuple(replace(f, fee_asset=asset) for f in fills)}
    )

    async def step(_: PaperVenue, reads: PaperReads) -> Any:
        (direct,) = (await reads.fills(LEGACY_ACCOUNT, BUY)).value
        (closed,) = (await reads.order_history(LEGACY_ACCOUNT, T0)).value
        return direct, closed.fills[0]

    direct, in_history = faulty(filled(desk), faults, step)
    assert direct == in_history and direct.fee_asset == asset


@pytest.mark.parametrize("condition", list(VenueCondition))
def test_a_change_of_venue_condition(desk: REnv, condition: VenueCondition) -> None:
    faults = Faults(answer={"venue_status": lambda _: condition})
    assert faulty(desk, faults, lambda _, r: r.venue_status()).value is condition


def test_the_hook_survives_into_a_snapshot(desk: REnv) -> None:
    faults = Faults(answer={"venue_status": lambda _: VenueCondition.OFFLINE})

    async def step(venue: PaperVenue, reads: PaperReads) -> Any:
        async with reads.snapshot() as (snapshot, _):
            return await snapshot.venue_status()

    assert faulty(desk, faults, step).value is VenueCondition.OFFLINE


def test_a_hook_that_injects_nothing_changes_nothing(desk: REnv) -> None:
    filled(desk)

    async def step(venue: PaperVenue, reads: PaperReads) -> Any:
        return [
            await venue.lookup(BUY),
            await reads.balances(LEGACY_ACCOUNT),
            await reads.open_orders(LEGACY_ACCOUNT),
            await reads.lookup(LEGACY_ACCOUNT, BUY),
            await reads.order_history(LEGACY_ACCOUNT, T0),
            await reads.fills(LEGACY_ACCOUNT, BUY),
            await reads.venue_status(),
        ]

    idle = Faults()
    assert faulty(desk, idle, step) == faulty(desk, None, step)
    points: set[AnswerPoint] = {"lookup", "balances", "open_orders", "fills", "venue_status"}
    assert set(idle.reached) == points
