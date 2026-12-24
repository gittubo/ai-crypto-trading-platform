"""Paper portfolio accounting (ADR 0010 §8, slice C): pure rules first, then fills and marks
through PostgreSQL, whose trigger re-checks every snapshot."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st
from sqlalchemy.exc import DBAPIError

from app.contracts.intents import TradeIntent
from app.core.accounts import Account
from app.execution.accounting import (
    AccountingError,
    LedgerFill,
    apply_fill,
    apply_fills,
    attribute,
    mark,
    pnl_by_version,
)
from app.execution.executor import StoredOrder
from app.risk import account
from app.risk.account import AccountState, Position
from tests.auth.test_auth_api import _run
from tests.conftest import requires_db
from tests.execution.test_executor import (
    FIRST_BAR,
    Clock,
    approved,
    bars,
    execute,
    m5,
    match_and_sync,
)
from tests.research.conftest import REnv
from tests.risk.test_checks import allocate, check, decide

D = Decimal
ACCOUNT = Account("legacy", "legacy")
T = datetime(2026, 12, 11, 12, tzinfo=UTC)


def state(cash: str = "1000", *positions: Position, as_of: datetime = T) -> AccountState:
    equity = D(cash) + sum((p.value for p in positions), D(0))
    return AccountState(
        snapshot_id=1,
        quote_currency="USD",
        cash=D(cash),
        equity=equity,
        high_water_mark=max(equity, D(1000)),
        positions=list(positions),
        as_of=as_of,
    )


def pos(instrument: str = "BTC-USD", quantity: str = "2", mark_price: str = "100") -> Position:
    return Position(
        instrument=instrument,
        quantity=D(quantity),
        entry_price=D(100),
        stop_price=D(95),
        mark_price=D(mark_price),
    )


def lf(
    side: str,
    quantity: str,
    price: str,
    fee: str = "0",
    *,
    fid: int = 1,
    version: int = 1,
    instrument: str = "BTC-USD",
    at: datetime = T + timedelta(minutes=5),
) -> LedgerFill:
    values = (fid, version, instrument, side, D(quantity), D(price), D(fee), at)
    return LedgerFill(*values, "legacy", "legacy_paper")  # type: ignore[arg-type]


# -- applying one fill (pure) ------------------------------------------------------------------


def test_a_buy_opens_a_position_with_its_stop_measured_from_the_fill() -> None:
    after = apply_fill(
        state(),
        lf("buy", "3", "101.16", "1.8"),
        stop_distance_pct=D(5),
        tick=D("0.01"),
        accounting_model="legacy",
    )
    (p,) = after.positions
    assert after.cash == D(1000) - D("303.48") - D("1.8")
    assert (p.quantity, p.entry_price, p.mark_price) == (D(3), D("101.16"), D("101.16"))
    assert p.stop_price == D("96.10")  # 101.16 x 0.95 = 96.102, rounded down to the tick
    assert after.equity == after.cash + D("303.48") and after.high_water_mark == D(1000)
    assert after.as_of == T + timedelta(minutes=5)


def test_a_second_buy_averages_the_entry_upwards() -> None:
    after = apply_fill(
        state("800", pos()),
        lf("buy", "1", "103"),
        stop_distance_pct=D(10),
        tick=D("0.01"),
        accounting_model="legacy",
    )
    (p,) = after.positions
    assert p.quantity == D(3) and p.entry_price == D("101.000000000000")
    after = apply_fill(
        state("800", pos()),
        lf("buy", "1", "101"),
        stop_distance_pct=D(10),
        tick=D("0.01"),
        accounting_model="legacy",
    )
    assert after.positions[0].entry_price == D("100.333333333334")  # 301/3, rounded up


def test_sells_reduce_then_close_the_position() -> None:
    half = apply_fill(
        state("800", pos()),
        lf("sell", "1", "110", "0.5"),
        stop_distance_pct=None,
        tick=D("0.01"),
        accounting_model="legacy",
    )
    (p,) = half.positions
    assert half.cash == D("909.5") and p.quantity == D(1) and p.mark_price == D(110)
    assert (p.entry_price, p.stop_price) == (D(100), D(95))  # unchanged by a sale
    closed = apply_fill(
        state("800", pos()),
        lf("sell", "2", "90"),
        stop_distance_pct=None,
        tick=D("0.01"),
        accounting_model="legacy",
    )
    assert closed.positions == () and closed.equity == D(980)
    assert closed.high_water_mark == D(1000)  # a loss leaves the high-water mark


def test_a_fill_leaves_other_positions_and_the_oldest_mark_alone() -> None:
    eth = pos("ETH-USD", "1", "50")
    after = apply_fill(
        state("700", eth),
        lf("buy", "1", "100"),
        stop_distance_pct=D(5),
        tick=D("0.01"),
        accounting_model="legacy",
    )
    assert eth in after.positions and after.as_of == T  # ETH's mark is still from T


@pytest.mark.parametrize(
    ("prev", "fill", "message"),
    [
        (state("100"), lf("buy", "1", "101"), "more cash"),
        (state("800", pos()), lf("sell", "3", "100"), "more than is held"),
        (state("800"), lf("sell", "1", "100"), "more than is held"),
    ],
)
def test_impossible_fills_are_refused(prev: AccountState, fill: LedgerFill, message: str) -> None:
    with pytest.raises(AccountingError, match=message):
        apply_fill(prev, fill, stop_distance_pct=D(5), tick=D("0.01"), accounting_model="legacy")


def test_a_buy_without_a_stop_distance_is_refused() -> None:
    with pytest.raises(AccountingError, match="stop distance"):
        apply_fill(
            state(),
            lf("buy", "1", "100"),
            stop_distance_pct=None,
            tick=D("0.01"),
            accounting_model="legacy",
        )


# -- attribution (pure) ------------------------------------------------------------------------


def test_pnl_is_attributed_per_version_and_instrument() -> None:
    fills = [
        lf("buy", "2", "100", "1", fid=1),
        lf("sell", "1", "110", "0.5", fid=2),
        lf("buy", "1", "50", "0.2", fid=3, version=2, instrument="ETH-USD"),
    ]
    one, two = attribute(ACCOUNT, fills, {"BTC-USD": D(120), "ETH-USD": D(40)})
    assert (one.version_id, one.realised, one.unrealised, one.fees) == (1, D(10), D(20), D("1.5"))
    assert one.net == D("28.5") and one.open_quantity == D(1) and one.average_cost == D(100)
    assert (two.version_id, two.unrealised, two.net) == (2, D(-10), D("-10.2"))
    assert one.basis == "simulated (paper)"


def test_an_open_lot_without_a_mark_has_no_unrealised_figure() -> None:
    (row,) = attribute(ACCOUNT, [lf("buy", "1", "100")], {})
    assert row.unrealised is None and row.net is None


def test_attribution_refuses_selling_what_a_version_never_bought() -> None:
    with pytest.raises(AccountingError):
        attribute(ACCOUNT, [lf("buy", "1", "100"), lf("sell", "1", "100", version=2)], {})


@given(
    price=st.decimals("0.01", "1000", places=2),
    sells=st.lists(
        st.tuples(st.integers(1, 5), st.decimals("0.01", "1000", places=2)), min_size=1, max_size=6
    ),
)
def test_a_closed_round_trip_realises_proceeds_less_cost(
    price: Decimal, sells: list[tuple[int, Decimal]]
) -> None:
    quantity = sum(q for q, _ in sells)
    fills = [lf("buy", str(quantity), str(price), fid=0)] + [
        lf("sell", str(q), str(p), fid=i + 1) for i, (q, p) in enumerate(sells)
    ]
    (row,) = attribute(ACCOUNT, fills, {})
    assert row.open_quantity == 0 and row.unrealised == 0
    assert row.realised == sum(q * p for q, p in sells) - quantity * price


# -- through the database ----------------------------------------------------------------------


def db[F: Callable[..., Any]](test: F) -> F:
    """The database marks, per test: the pure tests above run without PostgreSQL."""
    for marker in requires_db:
        test = marker(test)
    return test


def filled(env: REnv) -> StoredOrder:
    order = execute(env, approved(env))
    bars(env, m5(FIRST_BAR))
    done = match_and_sync(env, order.client_order_id, Clock(FIRST_BAR + timedelta(minutes=5)))
    assert done.state.value == "filled"
    return done


def apply(env: REnv) -> int:
    count: int = _run(lambda c: apply_fills(c, "legacy"), env.url)
    return count


def latest(env: REnv) -> Any:
    return env.sql("SELECT * FROM paper_account_snapshots ORDER BY id DESC LIMIT 1").one()


@db
def test_a_fill_becomes_a_checked_account_snapshot(ready: REnv) -> None:
    filled(ready)
    fill = ready.sql("SELECT * FROM fills").one()
    assert apply(ready) == 1
    snap = latest(ready)
    assert snap.source == "fill" and snap.fill_id == fill.id
    assert snap.cash == D(10000) - fill.quantity * fill.price - fill.fee
    state = _run(lambda c: account.account_state(c, "legacy"), ready.url)
    (p,) = state.positions
    intent = decide(ready).decision
    assert isinstance(intent, TradeIntent) and intent.exit_policy is not None
    distance = intent.exit_policy.stop_loss.distance_pct
    assert p.quantity == fill.quantity and p.entry_price == fill.price
    assert p.stop_price <= fill.price * (1 - distance / 100) < p.stop_price + D("0.01")
    assert state.as_of == fill.filled_at
    assert "execution.fill_applied" in ready.audit_actions()
    assert apply(ready) == 0  # each fill once


@db
def test_the_account_then_blocks_a_second_entry_in_the_same_instrument(ready: REnv) -> None:
    allocate(ready, 1, "5000")  # so the second strategy's entry fails on the position alone
    allocate(ready, 2, "5000")
    filled(ready)
    apply(ready)
    at = FIRST_BAR + timedelta(minutes=6)
    assert _run(lambda c: mark(c, "legacy", now=at), ready.url) is not None  # fresh, so it is read
    result = check(ready, decide(ready, strategy_id=2).id, now=at)
    assert result.outcome == "rejected"
    # The position does it: the entry's approval stopped reserving once applied.
    assert {f["detail"] for f in result.failures} == {"a position in BTC-USD is already open"}


@db
def test_marks_follow_the_newest_closed_bar_and_never_invent_one(ready: REnv) -> None:
    filled(ready)
    apply(ready)
    before = latest(ready)
    # The fill's own bar (10:15) has closed by 10:21: its close is a newer price.
    first = _run(lambda c: mark(c, "legacy", now=FIRST_BAR + timedelta(minutes=6)), ready.url)
    assert first is not None and first.as_of == FIRST_BAR + timedelta(minutes=5)
    assert first.positions[0].mark_price == D(101) and first.cash == before.cash
    at = FIRST_BAR + timedelta(minutes=12)
    assert _run(lambda c: mark(c, "legacy", now=at), ready.url) is None  # no newer closed bar
    bars(ready, m5(FIRST_BAR + timedelta(minutes=5), price="104"))
    marked = _run(lambda c: mark(c, "legacy", now=at), ready.url)
    assert marked is not None and marked.positions[0].mark_price == D(104)
    assert marked.as_of == FIRST_BAR + timedelta(minutes=10)
    assert marked.high_water_mark >= marked.equity
    assert _run(lambda c: mark(c, "legacy", now=at), ready.url) is None  # nothing newer

    (row,) = _run(lambda c: pnl_by_version(c), ready.url)
    assert row.unrealised == row.open_quantity * D(104) - row.open_quantity * row.average_cost


@db
def test_a_position_with_no_recent_bar_is_not_marked(ready: REnv) -> None:
    filled(ready)
    apply(ready)
    # Two days on, the only bars are older than the lookback: no price is carried forward.
    later = FIRST_BAR + timedelta(days=2)
    assert _run(lambda c: mark(c, "legacy", now=later), ready.url) is None
    assert latest(ready).source == "fill"


# -- the database's own checks -----------------------------------------------------------------

COPY = (
    "INSERT INTO paper_account_snapshots (account_id, quote_currency, cash, equity, "
    "high_water_mark, positions, as_of, source, fill_id, note, principal_id) "
    "SELECT account_id, quote_currency, cash + :dc, equity + :de, high_water_mark + :dh, "
    "CAST(:p AS jsonb), as_of, :s, :f, 'test', "
    "(SELECT p.id FROM principals p WHERE p.kind = :k ORDER BY p.id LIMIT 1) "
    "FROM paper_account_snapshots s ORDER BY s.id DESC LIMIT 1"
)


def copy(env: REnv, **over: Any) -> None:
    positions = env.sql(
        "SELECT positions::text FROM paper_account_snapshots ORDER BY id DESC LIMIT 1"
    ).scalar()
    params = {"dc": 0, "de": 0, "dh": 0, "p": positions, "s": "mark", "f": None, "k": "system"}
    env.sql(COPY, **(params | over))


@db
def test_an_unchanged_mark_is_accepted(ready: REnv) -> None:
    filled(ready)
    apply(ready)
    copy(ready)  # the control for the cases below
    assert latest(ready).source == "mark"


@db
@pytest.mark.parametrize(
    ("over", "message"),
    [
        ({"k": "owner"}, "only the execution service"),
        ({"dc": 1, "de": 1}, "a mark changes prices only"),
        ({"de": 1, "dh": 1}, "equity must equal cash"),
        ({"dh": 1}, "high-water mark is the highest"),
        ({"p": "[]", "de": -1}, "equity must equal cash"),
    ],
)
def test_the_database_checks_marks(ready: REnv, over: dict[str, Any], message: str) -> None:
    filled(ready)
    apply(ready)
    with pytest.raises(DBAPIError, match=message):
        copy(ready, **over)


@db
def test_the_database_checks_fills(ready: REnv) -> None:
    filled(ready)
    fill_id = ready.sql("SELECT id FROM fills").scalar()
    # The deposit copied as the fill's snapshot: neither cash nor the position moved.
    with pytest.raises(DBAPIError, match="a fill moves cash"):
        copy(ready, s="fill", f=fill_id)
    with pytest.raises(DBAPIError, match="no such fill"):
        copy(ready, s="fill", f=None)
    fill = ready.sql("SELECT * FROM fills").one()
    cost = fill.quantity * fill.price
    spent = {"dc": -(cost + fill.fee)}

    def held(quantity: Decimal, extra: str = "") -> str:
        return (
            f'[{{"instrument": "BTC-USD", "quantity": "{quantity}", '
            f'"entry_price": "{fill.price}", "stop_price": "99.13", '
            f'"mark_price": "{fill.price}"}}{extra}]'
        )

    # Cash moved right, but the position did not appear.
    with pytest.raises(DBAPIError, match="moves its own position"):
        copy(ready, s="fill", f=fill_id, p="[]", de=-(cost + fill.fee), **spent)
    # The position appeared, and so did another one.
    other = ', {"instrument": "ETH-USD", "quantity": "0.001", "entry_price": "1", '
    other += '"stop_price": "0.5", "mark_price": "1"}'
    with pytest.raises(DBAPIError, match="moves its own position"):
        copy(
            ready,
            s="fill",
            f=fill_id,
            p=held(fill.quantity, other),
            de=-fill.fee + Decimal("0.001"),
            **spent,
        )
    apply(ready)
    # Applying it again, with arithmetic the trigger accepts: only uniqueness stops it.
    twice = held(2 * fill.quantity)
    with pytest.raises(DBAPIError, match="uq_paper_account_fill"):
        copy(ready, s="fill", f=fill_id, p=twice, de=-fill.fee, **spent)
