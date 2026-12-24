"""Protective stops are rounded up, or refused (plan PH-3; design §6; T36 to T40).

``protective_halt`` accounts only: the legacy account keeps its rounding down (A18), pinned
here beside it and by the legacy replay. The second account is a test-only one (M8).
"""

from __future__ import annotations

import random
from collections.abc import Callable
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from alembic import command
from sqlalchemy import create_engine
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

from app.execution.accounting import Applied, apply_fill, apply_fills
from app.execution.executor import protection_report
from app.execution.paper import PaperVenue
from app.execution.stops import protective_stop, raise_to_minimum, raw_stop
from app.risk import alerts, kill_switch
from app.risk.account import Position
from tests.auth.test_auth_api import _run
from tests.conftest import (
    TEST_DATABASE_URL,
    alembic_config,
    forget_ledger,
    migrate_to_empty,
    requires_db,
)
from tests.execution.test_accounting import lf, state
from tests.execution.test_capabilities import schema
from tests.execution.test_executor import FIRST_BAR, Clock, bars, m5
from tests.execution.test_paper_accounts import copy_row, other
from tests.execution.test_reconcile import FILLED_AT
from tests.execution.test_two_venues import approved, book, cids, cycle, desk, holding, on_engine
from tests.research.conftest import REnv
from tests.risk.test_checks import check, close_intent, decide, owner_of, unguarded
from tests.risk.test_two_accounts import LEGACY, SECOND, balance, two

__all__ = ["approved", "holding", "two"]
D = Decimal
MINUTE = timedelta(minutes=1)


def db[F: Callable[..., Any]](test: F) -> F:
    """The database marks, per test: the pure tests here run without PostgreSQL."""
    for marker in requires_db:
        test = marker(test)
    return test


def booked(entry: str, distance: str, tick: str, model: str = "protective_halt") -> Applied:
    """The account after one unit is bought at ``entry``."""
    return apply_fill(
        state("1000000000"),
        lf("buy", "1", entry),
        stop_distance_pct=D(distance),
        tick=D(tick),
        accounting_model=model,
    )


# -- T36: the design's five examples -----------------------------------------------------------


@pytest.mark.parametrize(
    ("entry", "distance", "tick", "raw", "legacy", "stop"),
    [
        ("101.13", "2.37", "0.01", "98.733219", "98.73", "98.74"),
        ("101.13", "2.37", "0.5", "98.733219", "98.5", "99.0"),
        ("100.00", "2.50", "0.01", "97.5", "97.50", "97.50"),
        ("0.0153", "1.00", "0.0001", "0.015147", "0.0151", "0.0152"),
        ("0.0153", "0.50", "0.0001", "0.0152235", "0.0152", None),
    ],
)
def test_the_designs_examples(
    entry: str, distance: str, tick: str, raw: str, legacy: str, stop: str | None
) -> None:
    (new,) = booked(entry, distance, tick).positions
    assert (new.stop_price_raw, new.stop_price) == (D(raw), None if stop is None else D(stop))
    (old,) = booked(entry, distance, tick, "legacy").positions
    assert (old.stop_price_raw, old.stop_price) == (None, D(legacy))


# -- T37: the property -------------------------------------------------------------------------


def test_every_stop_is_the_next_tick_up_or_refused() -> None:
    """20 000 seeded cases through the accounting, from fractions of a cent to large prices
    and from fine ticks to ticks as large as the distance. Checked in whole numbers, so the
    check shares no arithmetic with the code."""
    rng = random.Random(20261224)  # noqa: S311 - a reproducible test, not a secret

    def whole(value: Decimal, places: int) -> int:
        n = value.scaleb(places)
        assert n == n.to_integral_value()
        return int(n)

    refused = on_a_tick = 0
    for case in range(20_000):
        places = rng.randrange(9)
        entry = D(rng.randrange(1, 10 ** rng.randrange(2, 9))).scaleb(-places)
        distance = D(rng.randrange(1, 10 ** rng.randrange(2, 7))).scaleb(-4)
        if case % 2:
            distance = D(rng.randrange(1, 100))  # a whole percentage often ends on a tick
        tick = D(rng.choice((1, 2, 5, 25))).scaleb(-rng.randrange(max(places - 1, 0), places + 3))
        (p,) = booked(str(entry), str(distance), str(tick)).positions
        assert p.entry_price == entry and p.stop_price_raw is not None

        # Prices in units of 1e-18, and with the distance's six places in units of 1e-24.
        e, d, t = whole(entry, 18), whole(distance, 4), whole(tick, 18)
        raw = e * 10**6 - e * d
        assert whole(p.stop_price_raw, 24) == raw, case
        if p.stop_price is None:
            refused += 1
            assert -(-raw // (t * 10**6)) * t >= e, case  # the next tick up is not below it
            continue
        stop = whole(p.stop_price, 18)
        assert stop % t == 0, case
        assert 0 <= stop * 10**6 - raw < t * 10**6, case
        assert stop < e and (e - stop) * 10**6 <= e * d, case  # never more than approved
        on_a_tick += stop * 10**6 == raw
    assert refused > 1000 and on_a_tick > 100 and 20_000 - refused >= 10_000


def test_the_arithmetic_is_exact_however_long_the_figures_are() -> None:
    """Exactly, this stop is 1e-36 above a tick. In Python's usual 28 digits it is on it, and
    the stop would be placed below what was approved."""
    entry, distance = D("1.000000000001"), D("0.0000000000999999999999")
    raw = raw_stop(entry, distance)
    assert raw == D("1.000000000000000000000000000000000001")
    assert protective_stop(entry, raw, D("1e-13")).price == D("1.0000000000001")
    # More ticks than Python's usual 28 digits can count.
    many = protective_stop(D("2e20"), D("12345678901234567890.0000000000005"), D("1e-12"))
    assert many.price == D("12345678901234567890.000000000001")


def test_the_exact_price_is_kept_whole_through_the_account() -> None:
    """Booked, written and read back with every digit, so that it rounds to the same stop."""
    entry, distance, tick = "1.000000000001", "0.0000000000999999999999", D("1e-13")
    (held,) = booked(entry, distance, str(tick)).positions
    read = Position.model_validate_json(held.model_dump_json())
    assert read == held and read.stop_price_raw == raw_stop(D(entry), D(distance))
    assert read.stop_price_raw is not None
    assert protective_stop(read.entry_price, read.stop_price_raw, tick).price == held.stop_price


@pytest.mark.parametrize("bad", [("0", "5"), ("-1", "5"), ("100", "0"), ("100", "100")])
def test_an_impossible_distance_is_refused(bad: tuple[str, str]) -> None:
    with pytest.raises(ValueError, match="no stop"):
        raw_stop(D(bad[0]), D(bad[1]))


@pytest.mark.parametrize("bad", [("100", "0", "1"), ("100", "100", "1"), ("100", "95", "0")])
def test_an_impossible_stop_is_refused(bad: tuple[str, str, str]) -> None:
    with pytest.raises(ValueError, match="no stop"):
        protective_stop(D(bad[0]), D(bad[1]), D(bad[2]))


# -- T39: a venue's minimum price --------------------------------------------------------------


@pytest.mark.parametrize(
    ("minimum", "last", "expected"),
    [
        ("90", "100", "95.5"),  # already above it: unchanged
        ("95.5", None, "95.5"),
        ("95.6", "100", "96.0"),  # up, by whole ticks
        ("97", "100", "97.0"),
        ("97", "97", None),  # at the market
        ("97", "96", None),  # above it
        ("97", None, None),  # the market is not known
    ],
)
def test_a_filter_only_ever_moves_a_stop_up(
    minimum: str, last: str | None, expected: str | None
) -> None:
    moved = raise_to_minimum(
        D("95.5"), tick=D("0.5"), min_price=D(minimum), last_price=None if last is None else D(last)
    )
    assert moved == (None if expected is None else D(expected))


def test_no_filter_ever_lowers_a_stop() -> None:
    rng = random.Random(39)  # noqa: S311 - a reproducible test, not a secret
    raised = 0
    for _ in range(5_000):
        tick = D(rng.choice((1, 5))).scaleb(-rng.randrange(4))
        price = tick * rng.randrange(1, 10_000)
        minimum, last = (D(rng.randrange(1, 10**7)).scaleb(-3) for _ in range(2))
        moved = raise_to_minimum(price, tick=tick, min_price=minimum, last_price=last)
        if moved is None:
            assert price < minimum
            continue
        assert moved >= max(price, minimum) and moved % tick == 0
        assert moved == price or (moved - tick < minimum and moved < last)
        raised += moved > price
    assert raised > 500


# -- a position without a stop price -----------------------------------------------------------


def test_a_position_without_a_stop_price_is_wholly_at_risk() -> None:
    (p,) = booked("0.0153", "0.50", "0.0001").positions
    assert p.stop_price is None and p.open_risk == p.value  # nothing limits its loss
    (q,) = booked("100", "5", "0.01").positions
    assert q.open_risk == 5


def test_a_second_buy_and_a_part_sale_keep_the_exact_price() -> None:
    (first,) = booked("100", "0.50", "1").positions
    assert first.stop_price is None

    def then(side: str, quantity: str) -> Position:
        (after,) = apply_fill(
            state("1000", first),
            lf(side, quantity, "101", fid=2),
            stop_distance_pct=D("0.50") if side == "buy" else None,
            tick=D(1),
            accounting_model="protective_halt",
        ).positions
        return after

    sold, more = then("sell", "0.5"), then("buy", "1")  # 100.5 on average
    assert (sold.quantity, sold.stop_price, sold.stop_price_raw) == (D("0.5"), None, D("99.5"))
    assert (more.quantity, more.stop_price, more.stop_price_raw) == (D(2), D(100), D("99.9975"))


def test_a_position_with_neither_price_does_not_load() -> None:
    held = {"instrument": "BTC-USD", "quantity": "1", "entry_price": "100", "mark_price": "100"}
    with pytest.raises(ValueError, match="no stop price"):
        Position.model_validate(held)


# -- through whole passes ----------------------------------------------------------------------


def ruled(env: REnv, column: str, value: str) -> None:
    """The venue's rule for BTC-USD, changed under the platform."""
    unguarded(
        env,
        "instrument_rules",
        f"UPDATE instrument_rules SET {column} = :v WHERE instrument_id = "  # noqa: S608
        "(SELECT id FROM market_instruments WHERE provider_symbol = 'BTC-USD')",
        v=D(value),
    )


def stops(env: REnv, account_id: str) -> list[Any]:
    rows = env.sql(
        "SELECT * FROM orders WHERE order_type = 'stop' AND account_id = :a ORDER BY id",
        a=account_id,
    )
    return list(rows)


def bought(env: REnv) -> None:
    """Both approved entries have filled and are recorded, but not yet in the accounts."""
    cycle(env)
    bars(env, m5(FIRST_BAR))

    async def go(engine: AsyncEngine) -> None:
        for name in (LEGACY, SECOND):
            settled = desk(engine, name, FILLED_AT)
            await PaperVenue(engine, name, now=Clock(FILLED_AT)).match()
            for cid in cids(env, "orders", name):
                await settled.executor.sync(cid)

    on_engine(env, go)
    for name in (LEGACY, SECOND):
        assert book(env, name) == [("decision", "filled")]


def without_stops(env: REnv) -> None:
    """Both accounts' stops are gone, here and at the venue: nothing is offered."""
    for table, column in (("orders", "state"), ("paper_venue_orders", "status")):
        unguarded(
            env,
            table,
            f"UPDATE {table} SET {column} = 'cancelled' WHERE order_type = 'stop'",  # noqa: S608
        )


def failures(env: REnv) -> list[Any]:
    return list(env.sql("SELECT * FROM alerts WHERE kind = 'protection_failed' ORDER BY id"))


@db
def test_the_new_account_rounds_up_and_the_legacy_one_as_before(holding: REnv) -> None:
    (new,), (old,) = stops(holding, SECOND), stops(holding, LEGACY)
    (held,), (was,) = balance(holding, SECOND).positions, balance(holding, LEGACY).positions
    assert held.entry_price == was.entry_price
    assert (new.stop_price_raw, new.stop_price) == (held.stop_price_raw, held.stop_price)
    assert new.stop_tick == D("0.01")
    assert new.stop_price_raw < new.stop_price < new.stop_price_raw + new.stop_tick
    assert (old.stop_price_raw, old.stop_tick) == (None, None)
    assert old.stop_price == was.stop_price == new.stop_price - new.stop_tick  # a tick lower
    snapshots = holding.sql(
        "SELECT positions FROM paper_account_snapshots WHERE account_id = 'legacy'"
    )
    assert not [p for r in snapshots for p in r.positions if "stop_price_raw" in p]


@db
def test_a_lost_stop_is_replaced_at_the_tick_now_in_force(holding: REnv) -> None:
    """The tick changed after the fill was booked: the exact price is rounded again."""
    ruled(holding, "price_increment", "0.5")
    without_stops(holding)
    cycle(holding, FILLED_AT + MINUTE)
    first, second = stops(holding, SECOND)
    assert second.stop_price_raw == first.stop_price_raw and second.stop_tick == D("0.5")
    assert second.stop_price % D("0.5") == 0
    assert second.stop_price_raw <= second.stop_price < second.stop_price_raw + D("0.5")


# -- T38: a distance that cannot be represented ------------------------------------------------


@db
def test_an_unrepresentable_stop_is_refused_at_approval(two: REnv) -> None:
    ruled(two, "price_increment", "75")
    result = check(two, decide(two, 2).id)
    assert result.outcome == "rejected"
    (failure,) = result.failures
    assert failure["check"] == "sizing" and failure["detail"].startswith("stop_unrepresentable")
    assert result.inputs["rules"]["price_increment"] == "75"
    legacy = check(two, decide(two, 1).id)
    assert legacy.outcome == "approved", legacy.failures
    assert "price_increment" not in legacy.inputs["rules"]


@db
@pytest.mark.parametrize(("beyond", "outcome"), [("0", "approved"), ("1e-9", "rejected")])
def test_the_approved_distance_is_at_least_one_tick(two: REnv, beyond: str, outcome: str) -> None:
    decision = decide(two, 2)
    body = two.sql("SELECT body FROM trade_decisions WHERE id = :d", d=decision.id).scalar_one()
    reference = D(body["entry"]["reference_price"])
    distance = reference * D(body["exit_policy"]["stop_loss"]["distance_pct"]) / 100
    ruled(two, "price_increment", str(distance + D(beyond)))
    result = check(two, decision.id)
    assert result.outcome == outcome, result.failures


@db
def test_an_unrepresentable_stop_is_never_placed_and_blocks_entries(approved: REnv) -> None:
    """The tick grew after the approval. The fill is booked, no other price is used, and one
    critical alert halts entries. It is not raised or audited again while it is open."""
    bought(approved)
    ruled(approved, "price_increment", "75")
    report = cycle(approved, FILLED_AT)
    assert any("stop_unrepresentable" in s for s in report.skipped)
    assert book(approved, SECOND) == [("decision", "filled")]
    assert len(stops(approved, LEGACY)) == 1  # its own rounding still finds a price
    (held,) = balance(approved, SECOND).positions
    assert held.stop_price is None and held.stop_price_raw is not None
    (alert,) = failures(approved)
    assert (alert.severity, alert.halts) == ("critical", True)
    assert SECOND in alert.dedupe_key and "stop_unrepresentable" in alert.dedupe_key
    assert str(held.stop_price_raw) in alert.detail

    cycle(approved, FILLED_AT + MINUTE)
    (again,) = failures(approved)
    assert "4.1171 of the 4.1171 held has no stop" in alert.detail
    assert again.occurrences == 1 and book(approved, SECOND) == [("decision", "filled")]
    audited = approved.sql(
        "SELECT count(*) FROM audit_events WHERE action = 'execution.protection_failed'"
    )
    assert audited.scalar_one() == 1
    found = _run(lambda c: protection_report(c, "paper"), approved.url)
    (shown,) = [p for p in found if p.account_id == SECOND]
    assert shown.status != "protected" and shown.covered == 0
    assert "the approved stop cannot be placed" in str(shown.doubt)


@db
def test_no_entry_may_go_while_a_stop_cannot_be_placed(approved: REnv) -> None:
    bought(approved)
    ruled(approved, "price_increment", "75")
    cycle(approved, FILLED_AT)

    async def go(engine: AsyncEngine) -> None:
        with pytest.raises(kill_switch.TradingHaltedError):
            await kill_switch.ensure_trading_allowed(engine, "entry")
        assert (await kill_switch.ensure_trading_allowed(engine, "reduce")).halt is not None

    on_engine(approved, go)


@db
def test_a_tick_that_grows_after_booking_is_found_when_a_stop_is_needed(holding: REnv) -> None:
    """The alert blocks entries. The booked stop price stays in the account, so its risk
    figure still counts the booked distance (a recorded limit, plan revision 1.46)."""
    ruled(holding, "price_increment", "75")
    without_stops(holding)
    cycle(holding, FILLED_AT + MINUTE)
    (alert,) = failures(holding)
    assert alert.halts and "stop_unrepresentable" in alert.dedupe_key
    assert [s.state for s in stops(holding, SECOND)] == ["cancelled"]
    (held,) = balance(holding, SECOND).positions
    assert held.stop_price is not None and held.open_risk < held.value


@db
def test_acknowledging_does_not_make_it_placeable(approved: REnv) -> None:
    """The next pass finds no price either and says so again: entries stay blocked until the
    position is resolved (design §6, A11)."""
    bought(approved)
    ruled(approved, "price_increment", "75")
    cycle(approved, FILLED_AT)
    (first,) = failures(approved)
    _run(
        lambda c: alerts.acknowledge(c, owner_of(approved), first.id, note="seen", now=FILLED_AT),
        approved.url,
    )
    cycle(approved, FILLED_AT + MINUTE)
    assert [a.acknowledged_at is None for a in failures(approved)] == [False, True]
    assert book(approved, SECOND) == [("decision", "filled")]


@db
def test_a_tick_that_fits_again_lets_the_approved_stop_be_placed(approved: REnv) -> None:
    bought(approved)
    ruled(approved, "price_increment", "75")
    cycle(approved, FILLED_AT)
    ruled(approved, "price_increment", "0.01")
    cycle(approved, FILLED_AT + MINUTE)
    (stop,) = stops(approved, SECOND)
    assert stop.state == "open"
    assert stop.stop_price_raw <= stop.stop_price < stop.stop_price_raw + stop.stop_tick


@db
def test_a_position_without_a_stop_can_be_valued_and_sold(approved: REnv) -> None:
    bought(approved)
    ruled(approved, "price_increment", "75")
    cycle(approved, FILLED_AT)
    bars(approved, m5(FIRST_BAR + timedelta(minutes=5), "102"))
    later = FILLED_AT + timedelta(minutes=5)
    cycle(approved, later)
    (held,) = balance(approved, SECOND).positions
    assert held.mark_price == 102 and held.stop_price is None and held.open_risk == held.value
    result = check(approved, close_intent(approved, decide(approved, 1), 3), now=later)
    assert result.outcome == "approved" and result.quantity == held.quantity, result.failures
    cycle(approved, later + MINUTE)
    ruled(approved, "price_increment", "0.01")  # at 75 the sale's own price would be 75
    bars(approved, *(m5(FIRST_BAR + timedelta(minutes=n), "102") for n in (10, 15)))
    done = FILLED_AT + timedelta(minutes=16)

    async def go(engine: AsyncEngine) -> None:  # without the monitor: the test exits under
        await PaperVenue(engine, SECOND, now=Clock(done)).match()  # another version's name
        (sale,) = approved.sql(
            "SELECT client_order_id FROM orders WHERE side = 'sell' AND account_id = 'second'"
        ).scalars()
        await desk(engine, SECOND, done).executor.sync(sale)

    on_engine(approved, go)
    assert _run(lambda c: apply_fills(c, SECOND), approved.url) == 1
    assert balance(approved, SECOND).positions == []


# -- T40: the quantity -------------------------------------------------------------------------


@db
def test_the_quantity_rounds_down_to_the_venues_step(approved: REnv) -> None:
    bought(approved)
    ruled(approved, "size_increment", "0.7")
    cycle(approved, FILLED_AT)
    (stop,) = stops(approved, SECOND)
    (held,) = balance(approved, SECOND).positions
    assert stop.quantity % D("0.7") == 0 and 0 < held.quantity - stop.quantity < D("0.7")
    cycle(approved, FILLED_AT + MINUTE)
    assert len(stops(approved, SECOND)) == 1  # the rest is less than the venue can sell
    ruled(approved, "price_increment", "75")  # nor is it a failure when no price fits it
    cycle(approved, FILLED_AT + 2 * MINUTE)
    assert len(stops(approved, SECOND)) == 1 and failures(approved) == []
    (old,) = stops(approved, LEGACY)
    assert old.quantity == balance(approved, LEGACY).positions[0].quantity  # as before


@db
def test_a_holding_under_one_step_is_reported_and_blocks_entries(approved: REnv) -> None:
    bought(approved)
    ruled(approved, "size_increment", "1000000")
    report = cycle(approved, FILLED_AT)
    assert stops(approved, SECOND) == [] and len(stops(approved, LEGACY)) == 1
    assert any("below_size_step" in s for s in report.skipped)
    (alert,) = failures(approved)
    assert alert.halts and SECOND in alert.dedupe_key and "below_size_step" in alert.dedupe_key
    cycle(approved, FILLED_AT + MINUTE)
    assert len(failures(approved)) == 1
    found = _run(lambda c: protection_report(c, "paper"), approved.url)
    (shown,) = [p for p in found if p.account_id == SECOND]
    assert "too small for a stop" in str(shown.doubt)


# -- the database ------------------------------------------------------------------------------

BOTH_NEEDED = "needs its exact price and its tick"
OTHERS = "only a stop outside the legacy account"


@db
@pytest.mark.parametrize(
    ("over", "message"),
    [
        ({"stop_price": D("90.00")}, "ck_orders_stop_rounding"),  # below the exact price
        ({"stop_price": D("99.145")}, "ck_orders_stop_rounding"),  # above it, between two ticks
        ({"stop_price_raw": None}, BOTH_NEEDED),
        ({"stop_tick": None}, BOTH_NEEDED),
        ({"stop_price_raw": None, "stop_tick": None}, BOTH_NEEDED),
        ({"stop_tick": D(0)}, "ck_orders_stop_rounding"),
        ({"stop_tick": D("-0.01")}, "ck_orders_stop_rounding"),
        ({"stop_price_raw": D(0)}, "ck_orders_stop_rounding"),
        ({"stop_price_raw": D("NaN")}, "ck_orders_stop_rounding"),
        ({"order_type": "limit", "stop_price": None, "limit_price": D(200)}, OTHERS),
    ],
)
def test_the_database_refuses_a_stop_rounded_down(
    holding: REnv, over: dict[str, Any], message: str
) -> None:
    again = {"state": "pending_submit", "client_order_id": other(9)}
    without_stops(holding)
    with pytest.raises(DBAPIError, match=message):
        copy_row(holding, "orders", SECOND, **again, **over)
    copy_row(holding, "orders", SECOND, **again)  # the control


@db
def test_the_legacy_account_records_no_exact_price(holding: REnv) -> None:
    (stop,) = stops(holding, LEGACY)
    without_stops(holding)
    own = {k: getattr(stop, k) for k in ("version_id", "parent_order_id", "quantity")}
    again = own | {"state": "pending_submit", "client_order_id": other(9)}
    with pytest.raises(DBAPIError, match=OTHERS):
        copy_row(holding, "orders", LEGACY, **again)
    copy_row(holding, "orders", LEGACY, **again, stop_price_raw=None, stop_tick=None)


@db
@pytest.mark.parametrize("column", ["stop_price_raw", "stop_tick"])
def test_what_a_stop_was_rounded_from_never_changes(holding: REnv, column: str) -> None:
    with pytest.raises(DBAPIError, match="what was asked cannot change"):
        holding.sql(
            f"UPDATE orders SET {column} = {column} / 2 "  # noqa: S608
            "WHERE order_type = 'stop' AND account_id = 'second'"
        )


@db
@pytest.mark.parametrize(
    "seen", ["paper_holdings(p)", "paper_other_positions(p, 'ETH-USD')"], ids=["mark", "fill"]
)
def test_no_snapshot_moves_an_exact_stop(holding: REnv, seen: str) -> None:
    """The guard compares these before and after a mark, or a fill of another instrument."""
    same = holding.sql(
        f"SELECT {seen.replace('p)', 'positions)').replace('(p,', '(positions,')} = "  # noqa: S608
        f"{seen.replace('(p', chr(40) + 'moved')} "
        "FROM (SELECT positions, jsonb_set(positions, '{0,stop_price_raw}', '\"1\"') AS moved "
        "FROM paper_account_snapshots WHERE account_id = 'second' ORDER BY id DESC LIMIT 1) q"
    )
    assert same.scalar_one() is False


@db
@pytest.mark.parametrize("change", ["dropped", "changed", "null"])
def test_a_mark_that_moves_an_exact_stop_is_refused(holding: REnv, change: str) -> None:
    def mark(positions: str) -> None:
        holding.sql(
            "INSERT INTO paper_account_snapshots (account_id, quote_currency, cash, equity, "  # noqa: S608
            "high_water_mark, positions, as_of, source, note, principal_id) SELECT account_id, "
            f"quote_currency, cash, equity, high_water_mark, {positions}, as_of, 'mark', 'x', "
            "(SELECT id FROM principals WHERE kind = 'system' ORDER BY id LIMIT 1) AS by "
            "FROM paper_account_snapshots WHERE account_id = 'second' ORDER BY id DESC LIMIT 1"
        )

    moved = {
        "dropped": "positions #- '{0,stop_price_raw}'",
        "changed": "jsonb_set(positions, '{0,stop_price_raw}', '\"1\"')",
        "null": "jsonb_set(positions, '{0,stop_price_raw}', 'null')",
    }
    with pytest.raises(DBAPIError, match="a mark changes prices only"):
        mark(moved[change])
    mark("positions")  # the control


# -- the migration (T98) -----------------------------------------------------------------------


@db
def test_the_migration_restores_the_schema_it_found() -> None:
    assert TEST_DATABASE_URL is not None
    cfg, engine = alembic_config(TEST_DATABASE_URL), create_engine(TEST_DATABASE_URL)
    try:
        migrate_to_empty(TEST_DATABASE_URL)
        command.upgrade(cfg, "0043")
        before = schema(engine)
        command.upgrade(cfg, "0044")
        after = schema(engine)
        assert after != before
        command.downgrade(cfg, "0043")
        assert schema(engine) == before
        command.upgrade(cfg, "0044")
        assert schema(engine) == after
    finally:
        engine.dispose()
        migrate_to_empty(TEST_DATABASE_URL)


@db
@pytest.mark.parametrize("kept", ["orders", "paper_account_snapshots"])
def test_the_downgrade_refuses_to_lose_an_exact_stop(holding: REnv, kept: str) -> None:
    if kept == "paper_account_snapshots":
        unguarded(holding, "orders", "UPDATE orders SET stop_price_raw = NULL, stop_tick = NULL")
    engine = create_engine(holding.url)
    try:
        with engine.begin() as conn:
            forget_ledger(conn)  # 0045 refuses first, for its own rows
    finally:
        engine.dispose()
    command.downgrade(alembic_config(holding.url), "0044")
    with pytest.raises(RuntimeError, match=f"{kept} holds . row"):
        command.downgrade(alembic_config(holding.url), "0043")
