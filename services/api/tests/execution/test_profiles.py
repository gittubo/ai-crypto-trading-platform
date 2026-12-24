"""The venue profiles of new paper trading (design §11; plan PH-2B: T17, T69, T70, T81, M10).

The second account of ``test_two_accounts`` trades under them; ``legacy_paper`` is covered by
the tests that were there before, unchanged (T71).
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from alembic import command
from sqlalchemy import create_engine
from sqlalchemy.exc import DBAPIError

from app.core import accounts
from app.execution.adapter import OrderRefusedError
from app.execution.capabilities import ATOMIC_OCO, CONSERVATIVE
from app.execution.executor import NotExecutableError
from app.execution.paper import PaperRefusal, PaperVenue
from app.execution.paper_reads import PaperReads
from app.execution.types import OrderRequest, VenueOrder
from app.execution.venue_reads import Balances, InconsistentVenueError, VenueAccount
from app.market_data.types import Candle, Interval
from app.research import registry
from app.strategies.spec import StrategySpec
from tests.auth.test_auth_api import _run
from tests.conftest import TEST_DATABASE_URL, alembic_config, migrate_to_empty, requires_db
from tests.execution.test_capabilities import schema
from tests.execution.test_executor import FIRST_BAR, Clock, bars, m5
from tests.execution.test_paper_accounts import copy_row, other, traded
from tests.execution.test_paper_venue import request
from tests.execution.test_reconcile import FILLED_AT, LATER
from tests.execution.test_two_venues import book, cycle, desk, on_engine
from tests.research.conftest import REnv
from tests.risk.test_checks import (
    CHECK_AT,
    check,
    decide,
    owner_of,
    spec_for,
    unguarded,
    version_of,
)
from tests.risk.test_two_accounts import (
    LEGACY,
    NEW,
    SECOND,
    bind,
    open_second,
    two,
    venue_cash,
)

__all__ = ["two"]
pytestmark = requires_db

LABELLED = (
    "orders",
    "fills",
    "paper_account_snapshots",
    "paper_venue_orders",
    "paper_venue_fills",
)
BUY = {"side": "buy", "order_type": "market", "stop_price": None, "limit_price": Decimal(100)}


def buy(quantity: str, n: int = 1, **over: Any) -> OrderRequest:
    return request(**(BUY | {"client_order_id": other(n), "quantity": Decimal(quantity)} | over))


def refused(env: REnv, step: Callable[[PaperVenue], Awaitable[Any]], at: Any = CHECK_AT) -> str:
    """The code the second account's venue refuses ``step`` with."""

    async def go(engine: Any) -> str:
        with pytest.raises(OrderRefusedError) as refusal:
            await step(PaperVenue(engine, SECOND, now=Clock(at)))
        return str(refusal.value.code)

    code: str = on_engine(env, go)
    return code


def accepted(env: REnv, step: Callable[[PaperVenue], Awaitable[Any]], at: Any = CHECK_AT) -> Any:
    return on_engine(env, lambda engine: step(PaperVenue(engine, SECOND, now=Clock(at))))


NONE = Decimal(0)


def balances(env: REnv) -> Balances:
    async def go(engine: Any) -> Balances:
        reads = PaperReads(engine, clock_skew_max=timedelta(0), now=Clock(LATER))
        return (await reads.balances(VenueAccount(SECOND))).value

    found: Balances = on_engine(env, go)
    return found


def figures(env: REnv, asset: str) -> tuple[Decimal, Decimal]:
    """Free, locked."""
    found = balances(env).of(asset)
    return found.free, found.locked


def placed_at_venue(env: REnv) -> int:
    return int(env.sql("SELECT count(*) FROM paper_venue_orders").scalar_one())


def enter(env: REnv) -> Decimal:
    """The second account buys and fills BTC-USD; nothing protects it. How much it holds."""
    result = check(env, decide(env, 2).id)
    assert result.outcome == "approved", result.failures

    async def go(engine: Any) -> None:
        order = await desk(engine, SECOND, CHECK_AT).executor.execute(result.id)
        await asyncio.to_thread(bars, env, m5(FIRST_BAR))
        later = desk(engine, SECOND, FILLED_AT)
        await PaperVenue(engine, SECOND, now=Clock(FILLED_AT)).match()
        await later.executor.sync(order.client_order_id)

    on_engine(env, go)
    row = env.sql("SELECT state, filled_quantity FROM orders").one()
    assert row.state == "filled"
    return Decimal(row.filled_quantity)


@pytest.fixture
def second(ready: REnv) -> REnv:
    """The second account, open, with 1 000 USD at the venue and nothing else."""
    open_second(ready)
    venue_cash(ready, SECOND, "1000")
    return ready


# -- cash (M10) -------------------------------------------------------------------------------


def test_an_account_without_venue_cash_can_buy_nothing(ready: REnv) -> None:
    open_second(ready)
    code = refused(ready, lambda v: v.place(buy("0.0001")))
    assert code == PaperRefusal.INSUFFICIENT_BALANCE
    assert placed_at_venue(ready) == 0


@pytest.mark.parametrize(
    ("account", "asset", "message"),
    [
        (LEGACY, "USD", "takes no venue cash"),
        (NEW, "USD", "takes no venue cash"),
        (SECOND, "EUR", "is in USD, not EUR"),
    ],
)
def test_only_an_enabled_accounts_own_currency_is_accepted(
    ready: REnv, account: str, asset: str, message: str
) -> None:
    open_second(ready)
    with pytest.raises(DBAPIError, match=message):
        venue_cash(ready, account, "1", asset)
    venue_cash(ready, SECOND, "1")  # the control


@pytest.mark.parametrize(
    ("column", "value"), [("source", "'deposit'"), ("amount", "-1"), ("amount", "'NaN'")]
)
def test_the_only_money_accepted_yet_is_labelled_as_fixture_data(
    ready: REnv, column: str, value: str
) -> None:
    open_second(ready)
    row = {"account_id": "'second'", "asset": "'USD'", "amount": "1", "source": "'fixture'"}
    row |= {"note": "'x'", column: value}
    columns, values = ", ".join(row), ", ".join(row.values())
    with pytest.raises(DBAPIError, match=f"ck_paper_venue_cash_{column}"):
        ready.sql(f"INSERT INTO paper_venue_cash ({columns}) VALUES ({values})")  # noqa: S608


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE paper_venue_cash SET amount = 2",
        "DELETE FROM paper_venue_cash",
        "TRUNCATE paper_venue_cash",
    ],
)
def test_the_cash_record_is_append_only(second: REnv, statement: str) -> None:
    with pytest.raises(DBAPIError, match="append-only"):
        second.sql(statement)


# -- conservative (T17, T69) --------------------------------------------------------------------


def test_a_working_buy_reserves_its_worst_price_and_fee(second: REnv) -> None:
    accepted(second, lambda v: v.place(buy("4")))
    # 400 at the worst price, and the 0.6% fee.
    assert figures(second, "USD") == (Decimal("597.6"), Decimal("402.4"))
    assert refused(second, lambda v: v.place(buy("5.9404", 2))) == "insufficient_balance"
    accepted(second, lambda v: v.place(buy("5.9403", 3)))
    accepted(second, lambda v: v.cancel(other(3)))
    assert figures(second, "USD") == (Decimal("597.6"), Decimal("402.4"))


def test_another_accounts_cash_buys_nothing_here(second: REnv) -> None:
    unguarded(
        second,
        "paper_venue_cash",
        "INSERT INTO paper_venue_cash (account_id, asset, amount, source, note) "
        "VALUES (:a, 'USD', 5000, 'fixture', 'test money')",
        a=NEW,
    )
    assert figures(second, "USD") == (Decimal(1000), NONE)
    assert refused(second, lambda v: v.place(buy("10"))) == "insufficient_balance"


def test_the_book_and_the_venue_round_a_reservation_alike(ready: REnv) -> None:
    """An order for exactly what is there is accepted, and leaves nothing negative."""
    open_second(ready)
    cost = Decimal("33333.37") * Decimal("0.00001234")
    fee = Decimal("0.00246801")  # 0.6% of it, rounded up to 1e-8
    odd = buy("0.00001234", limit_price=Decimal("33333.37"))
    venue_cash(ready, SECOND, str(cost + fee - Decimal("1e-12")))
    assert refused(ready, lambda v: v.place(odd)) == "insufficient_balance"
    venue_cash(ready, SECOND, "0.000000000001")
    accepted(ready, lambda v: v.place(odd))
    assert figures(ready, "USD") == (NONE, cost + fee)


def test_two_buys_at_once_cannot_reserve_the_same_cash(second: REnv) -> None:
    async def go(engine: Any) -> list[Any]:
        venue = PaperVenue(engine, SECOND, now=Clock(CHECK_AT))
        return await asyncio.gather(
            *(venue.place(buy("6", n)) for n in range(1, 5)), return_exceptions=True
        )

    results = on_engine(second, go)
    assert sum(isinstance(r, VenueOrder) for r in results) == 1
    assert figures(second, "USD")[0] >= 0


def test_a_buy_without_a_worst_price_is_refused(second: REnv) -> None:
    assert refused(second, lambda v: v.place(buy("1", limit_price=None))) == "unpriced_buy"


def stop_for(quantity: Decimal, n: int = 1, price: Decimal = Decimal(99)) -> OrderRequest:
    return request(client_order_id=other(n), quantity=quantity, stop_price=price, expires_at=None)


def test_a_sell_beyond_the_free_balance_is_refused_whatever_the_platform_checked(
    two: REnv,
) -> None:
    """T17. The venue is asked directly, so none of the platform's own checks run."""
    held = enter(two)
    step = Decimal("0.0001")
    part = Decimal(2)
    assert figures(two, "BTC") == (held, NONE)
    code = refused(two, lambda v: v.place(stop_for(held + step)), FILLED_AT)
    assert code == "insufficient_balance"
    accepted(two, lambda v: v.place(stop_for(part, 2)), FILLED_AT)
    assert figures(two, "BTC") == (held - part, part)
    code = refused(two, lambda v: v.place(stop_for(held - part + step, 3)), FILLED_AT)
    assert code == "insufficient_balance"
    accepted(two, lambda v: v.place(stop_for(held - part, 4)), FILLED_AT)  # they add up
    assert figures(two, "BTC") == (NONE, held)


def test_the_legacy_account_is_judged_as_before(ready: REnv) -> None:
    """Its book knows no cash and never checked a holding."""

    async def go(engine: Any) -> list[str]:
        venue = PaperVenue(engine, LEGACY, now=Clock(CHECK_AT))
        orders = (request(), buy("1000000", 2, limit_price=None))
        return [(await venue.place(o)).status for o in orders]

    assert on_engine(ready, go) == ["open", "open"]


def test_fills_move_both_assets(two: REnv) -> None:
    held = enter(two)
    fill = two.sql("SELECT quantity, price, fee FROM paper_venue_fills").one()
    left = 4000 - fill.quantity * fill.price - fill.fee
    assert figures(two, "USD") == (left, NONE)
    assert figures(two, "BTC") == (held, NONE)
    found = balances(two)
    assert found.complete and found.unreported == frozenset()
    sale = request(client_order_id=other(1), order_type="market", stop_price=None, quantity=held)
    accepted(two, lambda v: v.place(sale), FILLED_AT)
    bars(two, m5(FIRST_BAR + timedelta(minutes=5)), m5(FIRST_BAR + timedelta(minutes=10)))
    accepted(two, lambda v: v.match(), LATER)
    sold = two.sql("SELECT * FROM paper_venue_fills ORDER BY id DESC LIMIT 1").one()
    assert sold.client_order_id == other(1)
    assert figures(two, "BTC") == (held - sold.quantity, NONE)
    assert figures(two, "USD") == (left + sold.quantity * sold.price - sold.fee, NONE)


def test_a_book_that_contradicts_itself_is_not_read(two: REnv) -> None:
    enter(two)
    unguarded(two, "paper_venue_cash", "UPDATE paper_venue_cash SET amount = 1")
    with pytest.raises(InconsistentVenueError):
        balances(two)


def test_a_stop_the_market_has_passed_is_refused(two: REnv) -> None:
    held = enter(two)
    last = m5(FIRST_BAR).close
    code = refused(two, lambda v: v.place(stop_for(held, price=last)), FILLED_AT)
    assert code == "price_breached"
    # A bar still open says nothing yet: at 10:19 the 10:15 bar has not closed.
    early = FIRST_BAR + timedelta(minutes=4)
    accepted(two, lambda v: v.place(stop_for(held, price=last)), early)
    accepted(two, lambda v: v.cancel(other(1)), early)
    below = stop_for(held, 2, last - Decimal("0.01"))
    accepted(two, lambda v: v.place(below), FILLED_AT)


def target_for(stop: OrderRequest, n: int = 2, **over: Any) -> OrderRequest:
    fields: dict[str, Any] = {
        "client_order_id": other(n),
        "order_type": "limit",
        "quantity": stop.quantity,
        "stop_price": None,
        "limit_price": Decimal(110),
        "expires_at": None,
        "one_cancels_other": stop.client_order_id,
    }
    return request(**(fields | over))


def test_conservative_takes_no_take_profit_in_any_form(two: REnv) -> None:
    held = enter(two)
    stop = stop_for(held)
    target = target_for(stop)
    alone = target_for(stop, one_cancels_other=None)
    code = "take_profit_refused"
    assert refused(two, lambda v: v.place_pair(stop, target), FILLED_AT) == code
    assert refused(two, lambda v: v.place(alone), FILLED_AT) == code
    accepted(two, lambda v: v.place(stop), FILLED_AT)
    assert refused(two, lambda v: v.place(target), FILLED_AT) == code
    assert placed_at_venue(two) == 2  # the entry and the stop


# -- atomic_oco (T69) ---------------------------------------------------------------------------

LEG = (
    "INSERT INTO orders (client_order_id, venue, purpose, parent_order_id, one_cancels_other, "
    "version_id, account_id, instrument, side, order_type, quantity, limit_price, stop_price, "
    "stop_price_raw, stop_tick, not_before, costs, state, filled_quantity, submit_attempts) "
    "SELECT :c, 'paper', :p, id, :oco, version_id, account_id, instrument, 'sell', "
    "CAST(:t AS text), :q, :l, CAST(:sp AS numeric), CAST(:sp AS numeric), "
    "CASE WHEN CAST(:t AS text) = 'stop' THEN 0.01 END, not_before, costs, "
    "'pending_submit', 0, 0 FROM orders WHERE purpose = 'decision'"
)


def record(env: REnv, *legs: OrderRequest) -> None:
    """The platform's rows for these orders, which is where the venue learns their profile."""
    for r in legs:
        env.sql(
            LEG,
            c=r.client_order_id,
            p="stop" if r.order_type == "stop" else "take_profit",
            oco=r.one_cancels_other,
            t=r.order_type,
            q=r.quantity,
            l=r.limit_price,
            sp=r.stop_price,
        )


Atomic = tuple[REnv, OrderRequest, OrderRequest]


@pytest.fixture
def atomic(two: REnv) -> Atomic:
    """The second account holds BTC-USD through a version that chose ``atomic_oco``, and has
    recorded a stop and a take profit for all of it."""
    bind(two, 2, profile="atomic_oco")
    stop = stop_for(enter(two))
    target = target_for(stop)
    record(two, stop, target)
    return two, stop, target


def test_a_pair_is_placed_in_one_step_as_one_reservation(atomic: Atomic) -> None:
    env, stop, target = atomic
    placed = accepted(env, lambda v: v.place_pair(stop, target), FILLED_AT)
    assert [o.status for o in placed] == ["open", "open"]
    assert figures(env, "BTC") == (NONE, stop.quantity)
    assert accepted(env, lambda v: v.place_pair(stop, target), FILLED_AT) == placed  # again
    assert placed_at_venue(env) == 3
    labels = env.sql("SELECT DISTINCT venue_profile, profile_version FROM paper_venue_orders")
    assert [tuple(r) for r in labels] == [("atomic_oco", 1)]


def test_a_pair_is_placed_whole_or_not_at_all(atomic: Atomic) -> None:
    env, stop, target = atomic
    # The stop alone would be fine; its take profit is for another quantity.
    wrong = target_for(stop, quantity=stop.quantity - 1)
    code = refused(env, lambda v: v.place_pair(stop, wrong), FILLED_AT)
    assert code == "pair_not_possible"
    assert placed_at_venue(env) == 1
    accepted(env, lambda v: v.place_pair(stop, target), FILLED_AT)  # the control


def test_a_pair_is_one_reservation_of_what_is_free(atomic: Atomic) -> None:
    env, stop, _ = atomic
    big = stop_for(stop.quantity + 1)
    code = refused(env, lambda v: v.place_pair(big, target_for(big)), FILLED_AT)
    assert code == "insufficient_balance"


def test_a_take_profit_is_never_attached_to_a_working_stop(atomic: Atomic) -> None:
    env, stop, target = atomic
    accepted(env, lambda v: v.place(stop), FILLED_AT)
    code = "pair_not_possible"
    assert refused(env, lambda v: v.place(target), FILLED_AT) == code
    assert refused(env, lambda v: v.place_pair(stop, target), FILLED_AT) == code
    accepted(env, lambda v: v.cancel(stop.client_order_id), FILLED_AT)
    assert refused(env, lambda v: v.place(target), FILLED_AT) == code


def test_a_pair_is_a_stop_and_the_take_profit_that_names_it(atomic: Atomic) -> None:
    """Otherwise both could fill, or a take profit reach an older stop."""
    env, stop, target = atomic
    older = stop_for(stop.quantity / 2, 11)
    accepted(env, lambda v: v.place(older), FILLED_AT)
    for first, second in (
        (stop, target_for(stop, one_cancels_other=None)),
        (stop, target_for(older, 13)),
        (target, stop),
        (stop, stop_for(stop.quantity, 14)),
        (target, target_for(target, 14)),
    ):
        code = refused(env, lambda v, a=first, b=second: v.place_pair(a, b), FILLED_AT)  # type: ignore[misc]
        assert code == "pair_not_possible"
    assert placed_at_venue(env) == 2  # the entry and the older stop


@pytest.mark.parametrize("leg", ["stop", "take_profit"])
def test_a_partial_fill_of_one_leg_cancels_the_other(atomic: Atomic, leg: str) -> None:
    env, stop, target = atomic
    accepted(env, lambda v: v.place_pair(stop, target), FILLED_AT)
    low, high = ("98", "101") if leg == "stop" else ("100", "111")
    at = FIRST_BAR + timedelta(minutes=10)
    o, h, lo, c = (Decimal(p) for p in ("100.5", high, low, "100.5"))
    bars(env, Candle(Interval.M5, at, o, h, lo, c, Decimal(10)))  # a tenth of 10 can trade

    async def outcome(venue: PaperVenue) -> list[VenueOrder | None]:
        await venue.match()
        return [await venue.lookup(r.client_order_id) for r in (stop, target)]

    orders = accepted(env, outcome, LATER)
    filled, cancelled = orders if leg == "stop" else orders[::-1]
    assert (filled.status, filled.filled_quantity) == ("open", 1)
    assert (cancelled.status, cancelled.filled_quantity) == ("cancelled", 0)
    assert figures(env, "BTC") == (NONE, stop.quantity - 1)  # what is left of the filled leg


def test_legacy_paper_places_no_pair_in_one_step(ready: REnv) -> None:
    async def go(engine: Any) -> None:
        stop = stop_for(Decimal(1))
        with pytest.raises(OrderRefusedError) as refusal:
            await PaperVenue(engine, LEGACY, now=Clock(CHECK_AT)).place_pair(stop, target_for(stop))
        assert refusal.value.code == PaperRefusal.PAIR_NOT_POSSIBLE

    on_engine(ready, go)


# -- choosing one (T69) --------------------------------------------------------------------------


def with_target(instrument: str) -> StrategySpec:
    body = spec_for(instrument).model_dump(mode="json")
    body["exit"]["take_profit"] = {"kind": "percent", "percent": "4"}
    return StrategySpec.model_validate(body)


def test_conservative_is_the_default_and_atomic_oco_is_chosen_explicitly(ready: REnv) -> None:
    def create(name: str, **kw: Any) -> registry.Version:
        made: registry.Version = _run(
            lambda c: registry.create_strategy(
                c, owner_of(ready), name=name, spec=spec_for("ETH-USD"), rationale="t", **kw
            ),
            ready.url,
        )
        return made

    assert create("a").venue_profile == CONSERVATIVE.profile
    chosen = create("b", venue_profile="atomic_oco")
    assert chosen.venue_profile == ATOMIC_OCO.profile
    logged = ready.sql(
        "SELECT payload ->> 'venue_profile' FROM audit_events "
        "WHERE action = 'strategy.version_created' ORDER BY occurred_at DESC LIMIT 1"
    ).scalar_one()
    assert logged == "atomic_oco"
    with pytest.raises(DBAPIError, match="ck_strategy_versions_venue_profile"):
        create("c", venue_profile="legacy_paper")
    later: registry.Version = _run(
        lambda c: registry.create_version(
            c,
            owner_of(ready),
            strategy_id=chosen.strategy_id,
            spec=with_target("ETH-USD"),
            rationale="t",
        ),
        ready.url,
    )
    assert later.venue_profile == "conservative"  # not taken over from its parent


@pytest.fixture
def aiming(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> REnv:
    """``two``, with strategies that take profit 4% above the entry."""
    monkeypatch.setattr("tests.risk.test_checks.spec_for", with_target)
    env: REnv = request.getfixturevalue("two")
    return env


@pytest.mark.parametrize("profile", ["conservative", "atomic_oco"])
def test_a_strategy_with_a_resting_take_profit_does_not_enter(aiming: REnv, profile: str) -> None:
    """Entering without it would trade another strategy than the one approved."""
    bind(aiming, 2, profile=profile)
    result = check(aiming, decide(aiming, 2).id)
    assert result.outcome == "approved", result.failures

    async def go(engine: Any) -> None:
        with pytest.raises(NotExecutableError, match="takes profit with a resting order"):
            await desk(engine, SECOND, CHECK_AT).executor.execute(result.id)

    on_engine(aiming, go)
    assert aiming.sql("SELECT count(*) FROM orders").scalar_one() == 0


# -- every record names its profile, for good (T70, T81) -------------------------------------------


def test_every_record_names_the_profile_it_was_made_under(two: REnv) -> None:
    bind(two, 2, profile="atomic_oco")
    for strategy_id in (1, 2):
        result = check(two, decide(two, strategy_id).id)
        assert result.outcome == "approved", result.failures
    cycle(two)
    bars(two, m5(FIRST_BAR))
    cycle(two, FILLED_AT)
    assert ("decision", "filled") in book(two, SECOND)
    for table in LABELLED:
        found = two.sql(
            f"SELECT DISTINCT account_id, venue_profile, profile_version FROM {table}"  # noqa: S608
        )
        expected = {(LEGACY, "legacy_paper", 2), (SECOND, "atomic_oco", 1)}
        if table == "paper_account_snapshots":
            # A deposit or a mark belongs to no order: it has its account's profile.
            expected.add((SECOND, "conservative", 1))
        assert {tuple(r) for r in found} == expected, table


@pytest.mark.parametrize("table", LABELLED)
@pytest.mark.parametrize("change", ["venue_profile = 'conservative'", "profile_version = 1"])
def test_no_record_changes_profile(two: REnv, table: str, change: str) -> None:
    """With a working order in both books: one that is done could not change anyway."""
    traded(two)
    bind(two, 2, profile="atomic_oco")
    cycle(two)
    assert check(two, decide(two, 2).id).approved
    cycle(two)
    working = "WHERE client_order_id IN (SELECT client_order_id FROM orders WHERE state = 'open')"
    where = working if "orders" in table else ""
    with pytest.raises(DBAPIError, match=r"never changes|append-only"):
        two.sql(f"UPDATE {table} SET {change} {where}")  # noqa: S608


@pytest.mark.parametrize("over", [{"venue_profile": "conservative"}, {"profile_version": 1}])
@pytest.mark.parametrize("table", LABELLED)
def test_no_record_claims_another_profile(ready: REnv, table: str, over: dict[str, Any]) -> None:
    traded(ready)
    if table == "paper_account_snapshots":  # a copied deposit is refused for its amount first
        ready.sql(f"DROP TRIGGER paper_account_snapshots_guard_rows ON {table}")
    with pytest.raises(DBAPIError, match="may not be labelled"):
        copy_row(ready, table, LEGACY, **over)


def test_a_version_with_an_open_position_keeps_its_profile(two: REnv) -> None:
    """T81. There is no transition record to approve, so every switch is refused, and nothing
    moves the position or its orders on its own."""
    enter(two)
    vid = version_of(two, 2)
    for change in ("venue_profile = 'atomic_oco'", "account_id = 'protective_halt'"):
        with pytest.raises(DBAPIError, match="immutable"):
            two.sql(f"UPDATE strategy_versions SET {change} WHERE id = :v", v=vid)  # noqa: S608
        with pytest.raises(
            DBAPIError, match=r"a filled order cannot change|what was asked cannot change"
        ):
            two.sql(f"UPDATE orders SET {change}")  # noqa: S608
    cycle(two, FILLED_AT)
    labels = two.sql("SELECT DISTINCT account_id, venue_profile FROM orders").all()
    assert [tuple(r) for r in labels] == [(SECOND, "conservative")]


# -- the migration (T98) ---------------------------------------------------------------------------


def test_the_migration_labels_existing_rows_and_is_reversible(ready: REnv) -> None:
    traded(ready)
    cfg, engine = alembic_config(ready.url), create_engine(ready.url)
    later = ("venue_profile", "profile_version", "stop_price_raw", "stop_tick")

    def rows() -> dict[str, list[Any]]:
        return {
            t: [
                {k: v for k, v in r.items() if k not in later}
                for r in ready.sql(f"SELECT * FROM {t} ORDER BY id").mappings()  # noqa: S608
            ]
            for t in LABELLED
        }

    try:
        before, found = rows(), schema(engine)
        assert all(before.values())
        command.downgrade(cfg, "0041")
        assert rows() == before
        command.upgrade(cfg, "head")
        assert rows() == before and schema(engine) == found
        exact = "SELECT count(*) FROM orders WHERE num_nonnulls(stop_price_raw, stop_tick) > 0"
        assert ready.sql(exact).scalar_one() == 0
        for table in LABELLED:
            labels = ready.sql(
                f"SELECT DISTINCT venue_profile, profile_version FROM {table}"  # noqa: S608
            )
            assert [tuple(r) for r in labels] == [("legacy_paper", 2)], table
    finally:
        engine.dispose()


def test_the_migration_restores_the_schema_it_found() -> None:
    assert TEST_DATABASE_URL is not None
    cfg, engine = alembic_config(TEST_DATABASE_URL), create_engine(TEST_DATABASE_URL)
    try:
        migrate_to_empty(TEST_DATABASE_URL)
        for revision, previous in (("0042", "0041"), ("0043", "0042")):
            command.upgrade(cfg, previous)
            before = schema(engine)
            command.upgrade(cfg, revision)
            command.downgrade(cfg, previous)
            assert schema(engine) == before, revision
    finally:
        engine.dispose()
        migrate_to_empty(TEST_DATABASE_URL)


@pytest.mark.parametrize("table", LABELLED)
def test_the_downgrade_refuses_to_lose_any_tables_label(ready: REnv, table: str) -> None:
    traded(ready)
    unguarded(ready, table, f"UPDATE {table} SET profile_version = 1")  # noqa: S608
    with pytest.raises(RuntimeError, match=f"{table} holds . row"):
        command.downgrade(alembic_config(ready.url), "0041")


def test_an_order_the_venue_has_under_another_profile_is_not_recorded(two: REnv) -> None:
    """The venue labels an order it alone knows by the account; the platform's may not differ."""
    bind(two, 2, profile="atomic_oco")
    stop = stop_for(enter(two))
    accepted(two, lambda v: v.place(stop), FILLED_AT)
    with pytest.raises(DBAPIError, match="under another profile"):
        record(two, stop)
    record(two, stop_for(stop.quantity, 5))  # the control


def test_an_order_belongs_to_its_entrys_version(two: REnv) -> None:
    env, stop = two, stop_for(enter(two))
    entry = env.sql("SELECT version_id FROM orders WHERE purpose = 'decision'").scalar_one()
    another = env.sql(
        "SELECT v.id FROM strategy_versions v JOIN strategy_versions e ON e.id = :e "
        "WHERE v.id <> e.id AND v.account_id = e.account_id LIMIT 1",
        e=entry,
    ).scalar()
    assert another is not None
    with pytest.raises(DBAPIError, match="another strategy version"):
        env.sql(
            LEG.replace(
                "version_id, account_id, instrument, 'sell'", ":v, account_id, instrument, 'sell'"
            ),
            v=another,
            c=other(6),
            p="stop",
            oco=None,
            t="stop",
            q=stop.quantity,
            l=None,
            sp=stop.stop_price,
        )


@pytest.mark.parametrize("kept", ["paper_venue_cash", "paper_venue_orders"])
def test_the_downgrade_refuses_to_lose_a_label_or_cash(second: REnv, kept: str) -> None:
    if kept == "paper_venue_orders":
        accepted(second, lambda v: v.place(buy("1")))
        unguarded(second, "paper_venue_cash", "DELETE FROM paper_venue_cash")
    with pytest.raises(RuntimeError, match=f"{kept} holds 1 row"):
        command.downgrade(alembic_config(second.url), "0041")


def test_what_belongs_to_no_order_has_its_accounts_profile() -> None:
    assert accounts.default_profile("protective_halt") == CONSERVATIVE.profile
    assert accounts.default_profile("legacy") == accounts.LEGACY_PROFILE
