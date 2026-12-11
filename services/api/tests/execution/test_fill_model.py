"""The conservative paper fill model (ADR 0010 §5, A9). Pure: no database."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from fractions import Fraction

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from app.execution.fill_model import (
    COST_FLOOR,
    FEE_STEP,
    MAX_PARTICIPATION,
    NoFill,
    PaperCosts,
    SimFill,
    ceil_to,
    floor_to,
    simulate,
)
from app.execution.types import OrderRequest
from app.market_data.types import Candle, InstrumentRules, Interval

D = Decimal
T0 = datetime(2026, 12, 11, 12, tzinfo=UTC)
HOUR = timedelta(hours=1)
COSTS = PaperCosts(fee_bps=D(60), half_spread_bps=D(5), slippage_bps=D(10))  # 15 bps adverse


def rules(
    tick: str = "0.01", step: str = "0.001", min_notional: str | None = None, on: bool = True
) -> InstrumentRules:
    return InstrumentRules(
        price_increment=D(tick),
        size_increment=D(step),
        min_notional=None if min_notional is None else D(min_notional),
        status="online",
        trading_enabled=on,
    )


def bar(
    o: str = "100",
    h: str = "110",
    lo: str = "90",
    c: str = "105",
    v: str = "1000",
    at: datetime = T0,
) -> Candle:
    return Candle(Interval.H1, at, D(o), D(h), D(lo), D(c), D(v))


def market(
    side: str = "buy", qty: str = "5", worst: str | None = None, expires: bool = True
) -> OrderRequest:
    return OrderRequest(
        client_order_id="c",
        instrument="BTC-USD",
        side=side,  # type: ignore[arg-type]
        order_type="market",
        quantity=D(qty),
        limit_price=None if worst is None else D(worst),
        stop_price=None,
        not_before=T0,
        expires_at=T0 + HOUR if expires else None,
    )


def stop(price: str, qty: str = "5") -> OrderRequest:
    return OrderRequest("c", "BTC-USD", "sell", "stop", D(qty), None, D(price), T0, None)


def limit(price: str, qty: str = "5") -> OrderRequest:
    return OrderRequest("c", "BTC-USD", "sell", "limit", D(qty), D(price), None, T0, None)


def filled(result: SimFill | NoFill) -> SimFill:
    assert isinstance(result, SimFill), result
    return result


# -- market orders ----------------------------------------------------------------------


def test_a_market_buy_pays_the_spread_and_slippage_and_the_fee() -> None:
    f = filled(simulate(market(), D(5), bar(), rules(), COSTS))
    assert f.price == D("100.15")  # 100 x 1.0015
    assert f.quantity == D(5)
    assert f.fee == D("3.0045")  # 500.75 x 0.006
    assert (f.liquidity, f.bar_open_time) == ("taker", T0)


def test_prices_round_against_the_trader() -> None:
    odd = bar(o="100.01")  # x 1.0015 = 100.160015
    assert filled(simulate(market("buy"), D(5), odd, rules(), COSTS)).price == D("100.17")
    assert filled(simulate(market("sell"), D(5), odd, rules(), COSTS)).price == D("99.85")


def test_price_protection_refuses_a_fill_beyond_the_worst_price() -> None:
    assert simulate(market("buy", worst="100.14"), D(5), bar(), rules(), COSTS) == NoFill(
        "price_protection"
    )
    assert filled(simulate(market("buy", worst="100.15"), D(5), bar(), rules(), COSTS))
    assert simulate(market("sell", worst="99.86"), D(5), bar(), rules(), COSTS) == NoFill(
        "price_protection"
    )
    assert filled(simulate(market("sell", worst="99.85"), D(5), bar(), rules(), COSTS))


def test_no_fill_from_a_bar_before_it_is_due_or_after_it_expires() -> None:
    assert simulate(market(), D(5), bar(at=T0 - HOUR), rules(), COSTS) == NoFill("not_due")
    assert simulate(market(), D(5), bar(at=T0 + HOUR), rules(), COSTS) == NoFill("expired")
    assert filled(simulate(market(expires=False), D(5), bar(at=T0 + HOUR), rules(), COSTS))


def test_no_fill_while_the_venue_has_trading_disabled() -> None:
    assert simulate(market(), D(5), bar(), rules(on=False), COSTS) == NoFill("trading_disabled")


# -- volume and partial fills -----------------------------------------------------------


def test_a_bar_fills_at_most_its_participation_share() -> None:
    f = filled(simulate(market(qty="5"), D(5), bar(v="12.3456"), rules(), COSTS))
    assert f.quantity == D("1.234")  # 10% of 12.3456, rounded down to 0.001
    assert D("0.10") == MAX_PARTICIPATION


def test_only_the_remaining_quantity_fills() -> None:
    f = filled(simulate(market(qty="5"), D("0.5"), bar(), rules(), COSTS))
    assert f.quantity == D("0.5")


def test_too_little_volume_or_notional_fills_nothing() -> None:
    assert simulate(market(), D(5), bar(v="0.009"), rules(), COSTS) == NoFill("no_volume")
    assert simulate(market(), D(5), bar(v="0"), rules(), COSTS) == NoFill("no_volume")
    small = rules(min_notional="1000")
    assert simulate(market(), D(5), bar(), small, COSTS) == NoFill("below_min_notional")


def test_remaining_must_be_part_of_the_order() -> None:
    with pytest.raises(ValueError):
        simulate(market(qty="5"), D(6), bar(), rules(), COSTS)
    with pytest.raises(ValueError):
        simulate(market(qty="5"), D(0), bar(), rules(), COSTS)


# -- stops ------------------------------------------------------------------------------


def test_a_stop_waits_until_the_low_reaches_it() -> None:
    assert simulate(stop("89.99"), D(5), bar(), rules(), COSTS) == NoFill("not_triggered")


def test_a_stop_at_the_touch_fills_below_the_stop() -> None:
    f = filled(simulate(stop("90"), D(5), bar(), rules(), COSTS))
    assert f.price == D("89.86")  # 90 x 0.9985 = 89.865, rounded down
    assert f.liquidity == "taker"


def test_a_gap_through_the_stop_fills_at_the_open() -> None:
    gap = bar(o="80", h="85", lo="75", c="82")
    assert filled(simulate(stop("90"), D(5), gap, rules(), COSTS)).price == D("79.88")


# -- take profits -----------------------------------------------------------------------


def test_a_limit_never_fills_at_the_touch() -> None:
    assert simulate(limit("110"), D(5), bar(), rules(), COSTS) == NoFill("not_traded_through")


def test_a_limit_traded_through_fills_at_the_limit_and_no_better() -> None:
    f = filled(simulate(limit("109.99"), D(5), bar(), rules(), COSTS))
    assert (f.price, f.liquidity) == (D("109.99"), "maker")
    gap = bar(o="120", h="125", lo="118", c="121")
    assert filled(simulate(limit("110"), D(5), gap, rules(), COSTS)).price == D(110)


# -- costs ------------------------------------------------------------------------------


def test_costs_never_fall_below_the_floor() -> None:
    cheap = PaperCosts(fee_bps=D(10), half_spread_bps=D(8), slippage_bps=D(2))
    assert cheap.at_least(COST_FLOOR) == PaperCosts(D(60), D(8), D(10))
    assert PaperCosts(D(60), D(5), D(10)) == COST_FLOOR


@pytest.mark.parametrize("bad", [D(-1), D(1001), D("NaN"), D("Infinity")])
def test_costs_are_bounded(bad: Decimal) -> None:
    with pytest.raises(ValueError):
        PaperCosts(fee_bps=bad, half_spread_bps=D(0), slippage_bps=D(0))


def test_a_zero_fee_charges_nothing() -> None:
    free = PaperCosts(D(0), D(0), D(0))
    f = filled(simulate(market(), D(5), bar(), rules(), free))
    assert (f.price, f.fee) == (D(100), D(0))


# -- properties -------------------------------------------------------------------------


def frac(x: Decimal) -> Fraction:
    return Fraction(x)


@settings(max_examples=300, deadline=None)
@given(
    value=st.decimals(min_value=D("0.000001"), max_value=D(10**9), places=8),
    step=st.sampled_from([D("0.01"), D("0.001"), D("0.00000001"), D(1), D("0.5")]),
)
def test_rounding_to_a_step_is_exact(value: Decimal, step: Decimal) -> None:
    down, up = floor_to(value, step), ceil_to(value, step)
    assert frac(down) <= frac(value) <= frac(up)
    assert frac(up) - frac(down) in (0, frac(step))
    assert frac(down) / frac(step) == int(frac(down) / frac(step))
    assert frac(up) / frac(step) == int(frac(up) / frac(step))


prices = st.decimals(min_value=D("0.5"), max_value=D(100_000), places=2)
amounts = st.decimals(min_value=D("0.001"), max_value=D(1000), places=3)


@st.composite
def bars(draw: st.DrawFn) -> Candle:
    o, c = draw(prices), draw(prices)
    h = max(o, c) + draw(st.decimals(min_value=D(0), max_value=D(1000), places=2))
    lo = max(min(o, c) - draw(st.decimals(min_value=D(0), max_value=D(1000), places=2)), D("0.01"))
    v = draw(st.decimals(min_value=D(0), max_value=D(100_000), places=4))
    return Candle(Interval.H1, T0, o, h, lo, c, v)


costs_st = st.builds(
    PaperCosts,
    fee_bps=st.decimals(min_value=D(0), max_value=D(200), places=1),
    half_spread_bps=st.decimals(min_value=D(0), max_value=D(100), places=1),
    slippage_bps=st.decimals(min_value=D(0), max_value=D(100), places=1),
)


def check_fill(f: SimFill, remaining: Decimal, b: Candle, c: PaperCosts) -> None:
    step = rules().size_increment
    assert 0 < f.quantity <= remaining
    assert frac(f.quantity) <= frac(b.volume) * frac(MAX_PARTICIPATION)
    assert frac(f.quantity) / frac(step) == int(frac(f.quantity) / frac(step))
    exact_fee = frac(f.quantity) * frac(f.price) * frac(c.fee_bps) / 10_000
    assert exact_fee <= frac(f.fee) < exact_fee + frac(FEE_STEP)


@settings(max_examples=400, deadline=None)
@given(b=bars(), c=costs_st, qty=amounts, side=st.sampled_from(["buy", "sell"]))
def test_a_market_fill_is_never_better_than_the_open_after_costs(
    b: Candle, c: PaperCosts, qty: Decimal, side: str
) -> None:
    result = simulate(market(side, qty=str(qty)), qty, b, rules(), c)
    if isinstance(result, NoFill):
        assert result.reason in ("no_volume", "price_protection")
        return
    check_fill(result, qty, b, c)
    adverse = (frac(c.half_spread_bps) + frac(c.slippage_bps)) / 10_000
    if side == "buy":
        assert frac(result.price) >= frac(b.open) * (1 + adverse)
    else:
        assert frac(result.price) <= frac(b.open) * (1 - adverse)


@settings(max_examples=400, deadline=None)
@given(b=bars(), c=costs_st, qty=amounts, level=prices)
def test_stops_and_limits_never_fill_better_than_their_price(
    b: Candle, c: PaperCosts, qty: Decimal, level: Decimal
) -> None:
    s = simulate(stop(str(level), str(qty)), qty, b, rules(), c)
    if isinstance(s, SimFill):
        check_fill(s, qty, b, c)
        assert b.low <= level
        assert s.price <= min(b.open, level)
    else:
        assert s.reason in ("not_triggered", "no_volume", "price_protection")
        assert s.reason != "not_triggered" or b.low > level

    t = simulate(limit(str(level), str(qty)), qty, b, rules(), c)
    if isinstance(t, SimFill):
        check_fill(t, qty, b, c)
        assert b.high > level
        assert t.price == level
    else:
        assert t.reason in ("not_traded_through", "no_volume")
        assert t.reason != "not_traded_through" or b.high <= level
