"""Protective stop and take-profit orders (ADR 0010 §9, slice C).

The entry of ``tests/execution/test_executor`` fills at 10:15 (about 20.5858 at 101.16) and
is applied to the account; its stop is 99.13. The strategies here also take profit 4%
above the entry. Protection is placed at 10:21, so the venue matches it from the 10:25 bar,
and matching at 10:31 applies that bar.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy.exc import DBAPIError

from app.contracts.intents import TradeIntent
from app.execution.accounting import mark
from app.execution.adapter import OrderRefusedError
from app.execution.executor import Executor, NotExecutableError, StoredOrder
from app.execution.fill_model import ceil_to
from app.execution.paper import PaperVenue
from app.execution.types import OrderRequest, OrderState
from app.market_data.types import Candle, Interval
from app.risk import account, alerts, kill_switch
from app.risk.kill_switch import TradingHaltedError
from app.strategies.spec import StrategySpec
from tests.auth.test_auth_api import _run
from tests.conftest import requires_db
from tests.execution.test_accounting import apply, filled
from tests.execution.test_executor import FIRST_BAR, Clock, Flaky, bars, execute, m5, run
from tests.research.conftest import REnv
from tests.risk.test_checks import check, close_intent, decide, owner_of, spec_for

pytestmark = requires_db

PLACED = FIRST_BAR + timedelta(minutes=6)  # 10:21
NEXT_BAR = FIRST_BAR + timedelta(minutes=10)  # 10:25
MATCHED = FIRST_BAR + timedelta(minutes=16)  # 10:31, after the 10:25 bar closed


@pytest.fixture(autouse=True)
def take_profit(monkeypatch: pytest.MonkeyPatch) -> None:
    """The desk's strategies with a 4% target. Autouse, so it runs before ``desk``."""

    def with_target(instrument: str) -> StrategySpec:
        body = spec_for(instrument).model_dump(mode="json")
        body["exit"]["take_profit"] = {"kind": "percent", "percent": "4"}
        return StrategySpec.model_validate(body)

    monkeypatch.setattr("tests.risk.test_checks.spec_for", with_target)


def protect(env: REnv, cid: str, at: Any = PLACED) -> list[StoredOrder]:
    placed: list[StoredOrder] = run(env, lambda ex, _: ex.protect(cid), Clock(at))
    return placed


def protected(env: REnv) -> tuple[StoredOrder, StoredOrder, StoredOrder]:
    entry = filled(env)
    apply(env)
    stop, take = protect(env, entry.client_order_id)
    return entry, stop, take


def match_all(env: REnv, *cids: str, at: Any = MATCHED) -> list[StoredOrder]:
    async def step(ex: Executor, venue: PaperVenue) -> list[StoredOrder]:
        await venue.match()
        return [await ex.sync(c) for c in cids]

    synced: list[StoredOrder] = run(env, step, Clock(at))
    return synced


def bar(low: Decimal, high: Decimal) -> Candle:
    mid = (low + high) / 2
    return Candle(Interval.M5, NEXT_BAR, mid, high, low, mid, Decimal(1_000_000))


def exit_approval(env: REnv) -> int:
    """An approved close_long at 10:21, once the 10:15 bar has marked the account fresh."""
    assert _run(lambda c: mark(c, "legacy", now=PLACED), env.url) is not None
    result = check(env, close_intent(env, decide(env)), now=PLACED)
    assert result.outcome == "approved", result.failures
    return result.id


def sold(env: REnv) -> Decimal:
    return Decimal(
        env.sql(
            "SELECT coalesce(sum(f.quantity), 0) FROM fills f JOIN orders o "
            "ON o.id = f.order_id WHERE o.side = 'sell'"
        ).scalar()
    )


def test_an_entry_is_protected_once_its_fills_are_in_the_account(ready: REnv) -> None:
    entry = filled(ready)
    assert protect(ready, entry.client_order_id) == []  # the account does not know it yet
    apply(ready)
    stop, take = protect(ready, entry.client_order_id)

    state = _run(lambda c: account.account_state(c, "legacy"), ready.url)
    (position,) = state.positions
    rules = _run(lambda c: account.instrument_rules(c, "BTC-USD", PLACED), ready.url)
    intent = decide(ready).decision
    assert isinstance(intent, TradeIntent) and intent.exit_policy is not None
    target = intent.exit_policy.take_profit
    assert target is not None
    assert (stop.purpose, stop.request.order_type) == ("stop", "stop")
    assert stop.request.stop_price == position.stop_price
    assert take.request.limit_price == ceil_to(
        position.entry_price * (1 + target.distance_pct / 100), rules.price_increment
    )
    assert stop.request.quantity == take.request.quantity == position.quantity
    assert take.request.one_cancels_other == stop.client_order_id
    assert stop.parent_order_id == take.parent_order_id == entry.id
    assert stop.state is take.state is OrderState.OPEN
    assert "execution.protection_recorded" in ready.audit_actions()

    again = protect(ready, entry.client_order_id)
    assert [o.id for o in again] == [stop.id, take.id]
    assert ready.sql("SELECT count(*) FROM orders").scalar() == 3


def test_a_stop_send_lost_once_is_looked_up_and_sent_again_at_once(ready: REnv) -> None:
    entry = filled(ready)
    apply(ready)
    flaky: list[Flaky] = []

    def wrap(venue: PaperVenue) -> Flaky:
        flaky.append(Flaky(venue, lost=1))
        return flaky[0]

    stop, take = run(
        ready, lambda ex, _: ex.protect(entry.client_order_id), Clock(PLACED), wrap=wrap
    )
    # Looked up, found missing, sent again: active in the same call (ADR 0010 §10a).
    assert stop.state is take.state is OrderState.OPEN
    assert flaky[0].sent == [stop.client_order_id, stop.client_order_id, take.client_order_id]
    assert "execution.protection_confirmed" in ready.audit_actions()
    assert ready.sql("SELECT count(*) FROM alerts WHERE kind = 'protection_failed'").scalar() == 0


def test_the_take_profit_waits_for_its_stop_to_be_open(ready: REnv) -> None:
    entry = filled(ready)
    apply(ready)
    # The stop's send times out twice before the venue sees it: its take profit is not
    # sent, and the stop's failure is raised at once.
    stop, take = run(
        ready,
        lambda ex, _: ex.protect(entry.client_order_id),
        Clock(PLACED),
        wrap=lambda v: Flaky(v, lost=2),
    )
    assert stop.state is OrderState.UNKNOWN
    assert take.state is OrderState.PENDING_SUBMIT and take.local.submit_attempts == 0
    assert ready.sql("SELECT count(*) FROM paper_venue_orders WHERE side = 'sell'").scalar() == 0
    failed = ready.sql(
        "SELECT id, severity, halts FROM alerts WHERE kind = 'protection_failed'"
    ).one()
    assert (failed.severity, failed.halts) == ("critical", True)
    run(ready, lambda ex, _: ex.sync(stop.client_order_id), Clock(PLACED))  # found missing: resent
    # A take profit is not protective: it waits until the owner has seen the failure.
    _run(
        lambda c: alerts.acknowledge(c, owner_of(ready), failed.id, note="seen", now=PLACED),
        ready.url,
    )
    stop, take = protect(ready, entry.client_order_id)
    assert stop.state is take.state is OrderState.OPEN


def test_a_done_approval_reserves_until_its_fills_are_in_the_account(ready: REnv) -> None:
    filled(ready)  # the entry's order is done, but the account does not know it yet
    second = check(ready, decide(ready, strategy_id=2).id, now=PLACED)
    assert second.outcome == "rejected"
    assert "an approved entry in BTC-USD is still pending" in {f["detail"] for f in second.failures}


def test_a_working_entry_is_not_protected(ready: REnv) -> None:
    from tests.execution.test_executor import approved

    entry = execute(ready, approved(ready))
    assert protect(ready, entry.client_order_id, at=entry.created_at) == []
    assert ready.sql("SELECT count(*) FROM orders").scalar() == 1


def test_the_stop_fills_and_cancels_the_take_profit(ready: REnv) -> None:
    entry, stop, take = protected(ready)
    assert stop.request.stop_price is not None
    bars(ready, bar(stop.request.stop_price - 2, stop.request.stop_price + 1))
    stop, take = match_all(ready, stop.client_order_id, take.client_order_id)
    assert stop.state is OrderState.FILLED
    assert take.state is OrderState.CANCELLED and take.local.reason == "one_cancels_other"
    assert apply(ready) == 1
    assert sold(ready) == entry.local.filled_quantity
    assert not _run(lambda c: account.account_state(c, "legacy"), ready.url).positions


def test_the_take_profit_fills_and_cancels_the_stop(ready: REnv) -> None:
    entry, stop, take = protected(ready)
    assert take.request.limit_price is not None and stop.request.stop_price is not None
    bars(ready, bar(take.request.limit_price + 1, take.request.limit_price + 3))
    stop, take = match_all(ready, stop.client_order_id, take.client_order_id)
    assert take.state is OrderState.FILLED
    assert stop.state is OrderState.CANCELLED and stop.local.reason == "one_cancels_other"
    assert apply(ready) == 1
    assert sold(ready) == entry.local.filled_quantity


def test_a_bar_that_reaches_both_fills_the_stop(ready: REnv) -> None:
    entry, stop, take = protected(ready)
    assert take.request.limit_price is not None and stop.request.stop_price is not None
    bars(ready, bar(stop.request.stop_price - 2, take.request.limit_price + 3))
    stop, take = match_all(ready, stop.client_order_id, take.client_order_id)
    assert stop.state is OrderState.FILLED and take.state is OrderState.CANCELLED
    assert sold(ready) == entry.local.filled_quantity


def test_a_quiet_bar_leaves_both_working(ready: REnv) -> None:
    _, stop, take = protected(ready)
    bars(ready, m5(NEXT_BAR))  # 100 to 102: neither level
    stop, take = match_all(ready, stop.client_order_id, take.client_order_id)
    assert stop.state is take.state is OrderState.OPEN
    assert sold(ready) == 0


def test_an_exit_cancels_the_protection_before_it_sells(ready: REnv) -> None:
    entry, stop, take = protected(ready)
    # The entry's approval is done once its fill is in the account: it no longer blocks
    # an exit, though its intent has not expired.
    exit_order = execute(ready, exit_approval(ready), Clock(PLACED + timedelta(minutes=1)))
    stop_now, take_now = (
        ready.sql("SELECT state, reason FROM orders WHERE id = :i", i=o.id).one()
        for o in (stop, take)
    )
    assert stop_now.state == take_now.state == "cancelled"
    assert exit_order.request.side == "sell"
    assert exit_order.request.quantity == entry.local.filled_quantity
    # The venue's book agrees: nothing but the exit is left to sell.
    working = ready.sql(
        "SELECT client_order_id FROM paper_venue_orders WHERE status = 'open' AND side = 'sell'"
    ).scalars()
    assert list(working) == [exit_order.client_order_id]


def test_an_exit_sells_only_what_a_partly_filled_stop_left(ready: REnv) -> None:
    entry, stop, _ = protected(ready)
    approval = exit_approval(ready)  # sized for the whole position
    assert stop.request.stop_price is not None
    low = stop.request.stop_price - 2
    # 10% of a 100-unit bar: the stop sells 10 of about 20.5858, and the venue cancels
    # the take profit.
    bars(ready, Candle(Interval.M5, NEXT_BAR, low, low + 1, low - 1, low, Decimal(100)))
    run(ready, lambda _, venue: venue.match(), Clock(MATCHED))
    exit_order = execute(ready, approval, Clock(MATCHED))
    assert exit_order.request.quantity == entry.local.filled_quantity - 10
    assert sold(ready) + exit_order.request.quantity == entry.local.filled_quantity


def test_an_exit_is_refused_while_a_protective_order_cannot_be_cancelled(ready: REnv) -> None:
    _, stop, _ = protected(ready)
    approval = exit_approval(ready)

    class NoCancel(PaperVenue):
        async def cancel(self, client_order_id: str) -> Any:
            raise OrderRefusedError("busy")

    def wrap(venue: PaperVenue) -> NoCancel:
        return NoCancel(venue.engine, venue.account_id, now=venue.now)

    with pytest.raises(NotExecutableError, match="could not be cancelled"):
        run(ready, lambda ex, _: ex.execute(approval), Clock(PLACED), wrap=wrap)
    assert ready.sql("SELECT count(*) FROM orders WHERE purpose = 'decision'").scalar() == 1
    assert ready.sql("SELECT state FROM orders WHERE id = :i", i=stop.id).scalar() == "open"


def test_protection_is_not_recorded_while_the_kill_switch_is_engaged(ready: REnv) -> None:
    entry = filled(ready)
    apply(ready)
    _run(lambda c: kill_switch.engage(c, owner_of(ready), reason="x", via="api"), ready.url)
    with pytest.raises(TradingHaltedError):
        protect(ready, entry.client_order_id)
    assert ready.sql("SELECT count(*) FROM orders").scalar() == 1
    _run(lambda c: kill_switch.release(c, owner_of(ready), reason="y"), ready.url)
    assert len(protect(ready, entry.client_order_id)) == 2  # placed once released


# -- what the database and the venue refuse ----------------------------------------------------

SELL = (
    "INSERT INTO orders (client_order_id, venue, purpose, parent_order_id, one_cancels_other, "
    "version_id, account_id, instrument, side, order_type, quantity, limit_price, stop_price, "
    "not_before, costs, state, filled_quantity, submit_attempts) SELECT :c, 'paper', :p, id, :oco, "
    "version_id, account_id, instrument, 'sell', :t, :q, :l, :sp, not_before, costs, "
    "'pending_submit', 0, 0 FROM orders WHERE purpose = 'decision'"
)


def sell(env: REnv, cid: str, quantity: Decimal, purpose: str = "stop", **over: Any) -> None:
    params = {"c": cid, "p": purpose, "oco": None, "t": "stop", "q": quantity, "l": None}
    env.sql(SELL, **(params | {"sp": 95} | over))


def test_the_database_keeps_sales_within_holdings(ready: REnv) -> None:
    held = filled(ready).local.filled_quantity
    a, b, c = (f"c0ffee00-0000-5000-8000-00000000000{i}" for i in (1, 2, 3))
    with pytest.raises(DBAPIError, match="may not exceed what is held"):
        sell(ready, a, held + Decimal("0.0001"))
    sell(ready, a, held)  # the control: exactly what is held
    with pytest.raises(DBAPIError, match="pairs with the untouched working stop"):
        sell(ready, b, held, "take_profit", oco=c, t="limit", l=200, sp=None)
    with pytest.raises(DBAPIError, match="pairs with the untouched working stop"):
        sell(ready, b, held / 2, "take_profit", oco=a, t="limit", l=200, sp=None)
    sell(ready, b, held, "take_profit", oco=a, t="limit", l=200, sp=None)  # beside its stop


def test_the_venue_pairs_a_take_profit_only_with_an_open_stop(ready: REnv) -> None:
    request = OrderRequest(
        client_order_id="c0ffee00-0000-5000-8000-000000000009",
        instrument="BTC-USD",
        side="sell",
        order_type="limit",
        quantity=Decimal(1),
        limit_price=Decimal(200),
        stop_price=None,
        not_before=PLACED,
        expires_at=None,
        one_cancels_other="c0ffee00-0000-5000-8000-000000000008",
    )
    with pytest.raises(OrderRefusedError, match="pairs only with an untouched open stop"):
        run(ready, lambda _, venue: venue.place(request), Clock(PLACED))
