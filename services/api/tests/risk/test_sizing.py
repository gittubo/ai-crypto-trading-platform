"""Sizing a long spot entry from trusted state (ADR 0009 §5). Pure: no database."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from fractions import Fraction
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from app.market_data.types import InstrumentRules
from app.risk import checks
from app.risk.account import AccountState, Position
from app.risk.allocations import Allocation, VersionCapital
from app.risk.policy import RiskPolicy
from app.risk.sizing import (
    LIMITS,
    Reserved,
    Sized,
    SizingInput,
    Unsized,
    VersionBook,
    size_long,
    unit_cash,
    unit_risk,
)
from tests.risk.test_policy import example

D = Decimal
NOW = datetime(2026, 12, 11, 12, tzinfo=UTC)
UNLIMITED = D("1e12")  # an allocation too large to bind, for tests of the other limits


def size(
    *args: Any,
    room: Decimal | None = UNLIMITED,
    base: Decimal | None = UNLIMITED,
    book: VersionBook | None = None,
) -> Sized | Unsized:
    if book is None and base is not None:
        book = VersionBook(base)
    return size_long(*args, allocation_room=room, version=book)


def policy(**over: Any) -> RiskPolicy:
    return RiskPolicy.model_validate(example(**over))


def account(cash: str | Decimal = "10000", positions: list[Position] | None = None) -> AccountState:
    positions = positions or []
    equity = D(cash) + sum((p.value for p in positions), D(0))
    return AccountState(
        snapshot_id=1,
        quote_currency="USDT",
        cash=D(cash),
        equity=equity,
        high_water_mark=max(equity, D(1)),
        positions=positions,
        as_of=NOW,
    )


def rules(
    increment: str = "0.01", min_notional: str | None = None, enabled: bool = True
) -> InstrumentRules:
    return InstrumentRules(
        price_increment=D("0.01"),
        size_increment=D(increment),
        min_notional=None if min_notional is None else D(min_notional),
        status="online",
        trading_enabled=enabled,
    )


def request(
    price: str = "100", stop: str = "2", costs: str = "20", inst: str = "BTC-USDT"
) -> SizingInput:
    return SizingInput(inst, D(price), D(stop), D(costs))


def position(inst: str, qty: str, mark: str, stop: str) -> Position:
    return Position(
        instrument=inst,
        quantity=D(qty),
        entry_price=D(mark),
        stop_price=D(stop),
        mark_price=D(mark),
    )


def test_risk_per_trade_sets_the_size_and_rounds_down() -> None:
    # Risk budget 0.5% of 10 000 = 50. Per unit: 2% of 100 plus 20 bps of 100 = 2.2.
    # 50 / 2.2 = 22.7272..., down to the 0.01 increment.
    result = size(policy(), account(), rules(), request())
    assert isinstance(result, Sized)
    assert result.binding == "risk_per_trade"
    assert result.quantity == D("22.72")
    assert result.notional == D("2272.00")
    assert result.risk_amount == D("22.72") * D("2.2") <= D(50)
    assert result.cash_required == D("22.72") * D("100.1")


@pytest.mark.parametrize(
    ("reserved", "binding", "quantity"),
    [
        # Open risk 2% of 10 000 = 200, 180 of it held: 20 / 2.2 = 9.09.
        (Reserved(open_risk=D(180)), "open_risk", D("9.09")),
        # 9 900 of the cash held: 100 / 100.1 = 0.99.
        (Reserved(cash=D(9900)), "cash", D("0.99")),
        # BTC exposure 30% of 10 000 = 3 000, 2 900 of it held: 100 / 100 = 1.
        (Reserved(exposure=(("BTC", D(1900)), ("BTC", D(1000)))), "asset_exposure", D("1")),
        # Held in another asset: no effect on BTC.
        (Reserved(exposure=(("ETH", D(2900)),)), "risk_per_trade", D("22.72")),
    ],
)
def test_pending_approvals_reduce_the_room(reserved: Reserved, binding: str, quantity: D) -> None:
    result = size(policy(), account(), rules(), request(), reserved)
    assert isinstance(result, Sized), result
    assert (result.binding, result.quantity) == (binding, quantity)


def test_without_an_allocation_nothing_is_opened() -> None:
    result = size(policy(), account(), rules(), request(), room=None)
    assert isinstance(result, Unsized) and result.reason == "no_allocation"


def test_the_allocation_caps_the_buy_and_its_entry_cost() -> None:
    # 1 001 left of the version's capital at 100.1 a unit (price plus 10 bps): 10 units.
    result = size(policy(), account(), rules(), request(), room=D("1001"))
    assert isinstance(result, Sized), result
    assert (result.binding, result.quantity) == ("allocation", D("10.00"))
    assert result.cash_required <= D("1001")


def test_a_small_allocation_is_not_sized_on_the_whole_accounts_equity() -> None:
    # 10 000 of equity, but the version's base is 1 000: risk 0.5% of 1 000 = 5, at
    # 2.2 a unit, 2.27 units, where the account alone would allow 22.72.
    whole = size(policy(), account(), rules(), request())
    small = size(policy(), account(), rules(), request(), base=D(1000))
    assert isinstance(whole, Sized) and isinstance(small, Sized)
    assert (small.binding, small.quantity) == ("version_risk_per_trade", D("2.27"))
    assert small.risk_amount <= D(5) < whole.risk_amount


def test_a_tight_stop_is_capped_by_the_versions_notional_share() -> None:
    # A 0.1% stop: risk allows a lot; 25% of a 1 000 base is 250 of notional, 2.5 units.
    result = size(policy(), account(), rules(), request(stop="0.1", costs="0"), base=D(1000))
    assert isinstance(result, Sized), result
    assert (result.binding, result.quantity) == ("version_position_notional_pct", D("2.50"))


def test_a_version_worth_nothing_sizes_nothing() -> None:
    result = size(policy(), account(), rules(), request(), base=D(0))
    assert isinstance(result, Unsized) and result.reason == "no_capacity"


@pytest.mark.parametrize("room", [D(0), D("-250")])
def test_a_spent_or_overdrawn_allocation_leaves_no_room(room: Decimal) -> None:
    # Overdrawn: the owner lowered the allocation below what the version has committed.
    result = size(policy(), account(), rules(), request(), room=room)
    assert isinstance(result, Unsized) and result.reason == "no_capacity"
    assert result.caps["allocation"] == 0


def test_fully_reserved_capacity_refuses() -> None:
    result = size(policy(), account(), rules(), request(), Reserved(cash=D(10000)))
    assert isinstance(result, Unsized) and result.reason == "no_capacity"


def test_a_tight_stop_is_capped_by_notional() -> None:
    # Risk alone would allow 50 / 0.3 = 166 units; 25% of equity at 100 allows 25.
    result = size(policy(), account(), rules(), request(stop="0.1"))
    assert isinstance(result, Sized)
    assert (result.binding, result.quantity) == ("position_notional_pct", D("25"))


def test_the_absolute_notional_limit_applies() -> None:
    capped = policy(max_position_notional="1000")
    result = size(capped, account(), rules(), request(stop="0.1"))
    assert isinstance(result, Sized)
    assert (result.binding, result.quantity) == ("position_notional", D("10"))


def test_cash_limits_a_buy_without_leverage() -> None:
    # Equity is mostly an ETH position: cash 500 buys 500 / 100.1 = 4.995 BTC.
    eth = position("ETH-USDT", "10", "950", "940")
    result = size(policy(), account("500", [eth]), rules(), request(stop="0.1"))
    assert isinstance(result, Sized)
    assert (result.binding, result.quantity) == ("cash", D("4.99"))


def test_open_positions_use_up_open_risk() -> None:
    # Open risk allowed: 2% of equity 10 000 = 200, and one position already risks 200.
    eth = position("ETH-USDT", "10", "100", "80")
    result = size(policy(), account("9000", [eth]), rules(), request())
    assert isinstance(result, Unsized)
    assert (result.reason, result.caps["open_risk"]) == ("no_capacity", D(0))


def test_a_stop_above_the_mark_carries_no_open_risk() -> None:
    eth = position("ETH-USDT", "10", "100", "120")
    assert eth.open_risk == 0
    assert isinstance(size(policy(), account("9000", [eth]), rules(), request()), Sized)


def test_exposure_in_the_same_asset_is_counted() -> None:
    # 30% of 10 000 = 3000 in BTC; 2900 already held leaves room for 1 unit at 100.
    btc = position("BTC-USDT", "29", "100", "99")
    result = size(policy(), account("7100", [btc]), rules(), request(stop="0.1"))
    assert isinstance(result, Sized)
    assert (result.binding, result.quantity) == ("asset_exposure", D("1"))


@pytest.mark.parametrize(
    ("kwargs", "reason"),
    [
        ({"increment": "100"}, "below_size_increment"),
        ({"min_notional": "5000"}, "below_min_notional"),
        ({"enabled": False}, "trading_disabled"),
    ],
)
def test_venue_rules_can_refuse_a_size(kwargs: dict[str, Any], reason: str) -> None:
    result = size(policy(), account(), rules(**kwargs), request())
    assert isinstance(result, Unsized) and result.reason == reason


def test_currencies_must_agree() -> None:
    result = size(policy(), account(), rules(), request(inst="BTC-USD"))
    assert isinstance(result, Unsized) and result.reason == "currency_mismatch"


def test_an_empty_account_sizes_nothing() -> None:
    result = size(policy(), account("0"), rules(), request())
    assert isinstance(result, Unsized) and result.reason == "no_equity"


@pytest.mark.parametrize(
    ("price", "stop", "costs"),
    [("0", "2", "0"), ("100", "0", "0"), ("100", "100", "0"), ("100", "2", "-1")],
)
def test_a_malformed_request_is_an_error(price: str, stop: str, costs: str) -> None:
    with pytest.raises(ValueError):
        request(price, stop, costs)


def _state(cash: str, equity: str, hwm: str) -> AccountState:
    return AccountState(
        snapshot_id=1,
        quote_currency="USDT",
        cash=D(cash),
        equity=D(equity),
        high_water_mark=D(hwm),
        positions=[],
        as_of=NOW,
    )


def test_account_state_must_add_up() -> None:
    with pytest.raises(ValidationError, match="equity must equal"):
        _state("100", "101", "101")
    with pytest.raises(ValidationError, match="high-water mark"):
        _state("100", "100", "99")
    with pytest.raises(ValidationError, match="not quoted in USDT"):
        account("100", [position("ETH-USD", "1", "10", "9")])
    with pytest.raises(ValidationError, match="one position per instrument"):
        eth = position("ETH-USDT", "1", "10", "9")
        account("100", [eth, eth])


# -- properties ---------------------------------------------------------------------------

INSTRUMENTS = ["BTC-USDT", "ETH-USDT", "SOL-USDT"]
INCREMENTS = ["0.00000001", "0.00001", "0.001", "0.01", "0.5", "1", "10"]


def dec(lo: str, hi: str, places: int) -> st.SearchStrategy[Decimal]:
    return st.decimals(D(lo), D(hi), places=places, allow_nan=False, allow_infinity=False)


@st.composite
def positions(draw: st.DrawFn) -> list[Position]:
    names = draw(st.lists(st.sampled_from(INSTRUMENTS), unique=True, max_size=3))
    out = []
    for name in names:
        mark = draw(dec("0.01", "100000", 2))
        stop = max((mark * draw(dec("0.5", "1.2", 3))).quantize(D("0.01")), D("0.01"))
        qty = draw(dec("0.0001", "100", 4))
        out.append(position(name, str(qty), str(mark), str(stop)))
    return out


@st.composite
def policies(draw: st.DrawFn) -> RiskPolicy:
    per_trade = draw(dec("0.01", "5", 2))
    return policy(
        max_risk_per_trade_pct=str(per_trade),
        max_open_risk_pct=str(min(per_trade + draw(dec("0", "15", 2)), D(20))),
        max_position_notional_pct=str(draw(dec("0.01", "100", 2))),
        max_position_notional=str(draw(dec("1", "1000000", 2))),
        max_asset_exposure_pct=str(draw(dec("0.01", "100", 2))),
    )


def fr(value: Decimal) -> Fraction:
    return Fraction(value)


@settings(max_examples=400, deadline=None)
@given(
    p=policies(),
    cash=dec("0", "10000000", 2),
    held=positions(),
    increment=st.sampled_from(INCREMENTS),
    min_notional=st.none() | dec("1", "100", 2),
    inst=st.sampled_from(INSTRUMENTS),
    price=dec("0.01", "100000", 4),
    stop=dec("0.1", "50", 2),
    costs=dec("0", "200", 1),
    room=st.none() | dec("-1000", "10000000", 2),
    vbase=dec("-1000", "10000000", 2),
    v_risk=dec("0", "100000", 2),
    v_held=dec("0", "1000000", 2),
    v_reserved_risk=dec("0", "100000", 2),
    v_reserved=dec("0", "1000000", 2),
)
def test_sizing_never_breaks_a_limit_and_rounds_down(
    p: RiskPolicy,
    cash: Decimal,
    held: list[Position],
    increment: str,
    min_notional: Decimal | None,
    inst: str,
    price: Decimal,
    stop: Decimal,
    costs: Decimal,
    room: Decimal | None,
    vbase: Decimal,
    v_risk: Decimal,
    v_held: Decimal,
    v_reserved_risk: Decimal,
    v_reserved: Decimal,
) -> None:
    acct = account(cash, held)
    asset = inst.split("-")[0]
    book = VersionBook(
        vbase,
        open_risk=v_risk,
        exposure=((asset, v_held), ("OTHER", D(1))),
        reserved=Reserved(open_risk=v_reserved_risk, exposure=((asset, v_reserved),)),
    )
    venue = rules(increment, None if min_notional is None else str(min_notional))
    result = size_long(
        p,
        acct,
        venue,
        SizingInput(inst, price, stop, costs),
        allocation_room=room,
        version=None if room is None else book,
    )
    if room is None and acct.equity > 0:  # no allocation: nothing is ever opened
        assert isinstance(result, Unsized) and result.reason == "no_allocation"
    if isinstance(result, Unsized):
        refusals = (
            "no_equity",
            "no_allocation",
            "no_capacity",
            "below_size_increment",
            "below_min_notional",
        )
        assert result.reason in refusals
        return
    assert room is not None

    q, inc = fr(result.quantity), fr(D(increment))
    assert q > 0 and (q / inc).denominator == 1  # a whole number of increments

    eq, price_f = fr(acct.equity), fr(price)
    risk = fr(unit_risk(price, stop, costs))
    assert risk == price_f * fr(stop) / 100 + price_f * fr(costs) / 10000  # computed exactly
    cash_unit = fr(unit_cash(price, costs))
    assert cash_unit == price_f * (1 + fr(costs) / 20000)
    base = inst.split("-")[0]
    held_in_base = sum((fr(h.value) for h in held if h.base_asset == base), Fraction(0))
    limits = {
        "risk_per_trade": (q * risk, eq * fr(p.max_risk_per_trade_pct) / 100),
        "open_risk": (q * risk, eq * fr(p.max_open_risk_pct) / 100 - fr(acct.open_risk)),
        "position_notional_pct": (q * price_f, eq * fr(p.max_position_notional_pct) / 100),
        "position_notional": (q * price_f, fr(p.max_position_notional)),
        "asset_exposure": (q * price_f, eq * fr(p.max_asset_exposure_pct) / 100 - held_in_base),
        "cash": (q * cash_unit, fr(acct.cash)),
        "allocation": (q * cash_unit, fr(room)),
        "version_risk_per_trade": (q * risk, fr(vbase) * fr(p.max_risk_per_trade_pct) / 100),
        "version_position_notional_pct": (
            q * price_f,
            fr(vbase) * fr(p.max_position_notional_pct) / 100,
        ),
        "version_open_risk": (
            q * risk,
            fr(vbase) * fr(p.max_open_risk_pct) / 100 - fr(v_risk) - fr(v_reserved_risk),
        ),
        "version_asset_exposure": (
            q * price_f,
            fr(vbase) * fr(p.max_asset_exposure_pct) / 100 - fr(v_held) - fr(v_reserved),
        ),
    }
    assert set(limits) == set(LIMITS)
    for name, (used, allowed) in limits.items():
        assert used <= allowed, name
    # Rounded down, not merely under: one more increment breaks some limit.
    more = q + inc
    assert any(used / q * more > allowed for used, allowed in limits.values())
    assert fr(result.notional) == q * price_f
    if min_notional is not None:
        assert fr(result.notional) >= fr(min_notional)


# -- the version's capital base (ADR 0009 §5b) -------------------------------------------------


def capital(amount: str, bought: str = "0", fees: str = "0", **held: str) -> VersionCapital:
    allocation = Allocation(1, 7, D(amount), "USDT", "t", "owner", NOW)
    holdings = tuple((f"{k}-USDT", D(v)) for k, v in held.items())
    return VersionCapital(7, allocation, D(bought), D(0), D(fees), holdings)


def book_of(
    cap: VersionCapital, acct: AccountState, pending: list[Any] | None = None
) -> tuple[VersionBook | None, list[str]]:
    v = checks._Verdict(NOW)
    v.inputs["allocation"] = {}
    return checks._version_book(v, cap, acct, pending or []), [f["detail"] for f in v.failures]


def base_of(cap: VersionCapital, acct: AccountState) -> tuple[Decimal | None, list[str]]:
    book, failures = book_of(cap, acct)
    return (None if book is None else book.base), failures


def test_an_idle_allocation_is_its_own_base() -> None:
    assert base_of(capital("1000"), account()) == (D(1000), [])


def test_a_loss_lowers_the_base_below_the_allocation() -> None:
    # 5 000 bought 50 BTC (and 5 of fees); now marked at 80: worth 4 000.
    acct = account(positions=[position("BTC-USDT", "50", "80", "70")])
    found, failures = base_of(capital("10000", bought="5000", fees="5", BTC="50"), acct)
    assert (found, failures) == (D("8995"), [])


def test_a_large_allocation_never_lifts_the_base_above_what_the_version_is_worth() -> None:
    # Raised to 100 000 after the same loss: the base is what the version holds, not
    # the number the owner typed, until the new capital is actually there to lose.
    acct = account(positions=[position("BTC-USDT", "50", "80", "70")])
    found, _ = base_of(capital("10000", bought="5000", fees="5", BTC="50"), acct)
    raised, _ = base_of(capital("100000", bought="5000", fees="5", BTC="50"), acct)
    assert found == D("8995") and raised == D("98995")  # new capital, not a hidden loss


def test_a_holding_without_a_mark_sizes_nothing() -> None:
    found, failures = base_of(capital("1000", bought="500", ETH="5"), account())
    assert found is None and "cannot value" in failures[0]
