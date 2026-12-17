"""Paper evidence v2 measurements: unitised NAV drawdown and execution shortfall (pure)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from app.monitoring.paper_nav import (
    AllocationSet,
    Candle5m,
    NavFill,
    NavInputError,
    ShortfallFill,
    nav_drawdown,
    shortfall,
)

T0 = datetime(2026, 12, 1, tzinfo=UTC)
M = timedelta(minutes=1)
B = timedelta(minutes=5)
D = Decimal


def bar(i: int, low: str, close: str, instrument: str = "BTC-USD") -> Candle5m:
    return Candle5m(instrument, T0 + i * B, D(close), D(low), D(close))


def buy(at: datetime, qty: str, price: str, fee: str = "0") -> NavFill:
    return NavFill(at, "BTC-USD", "buy", D(qty), D(price), D(fee))


def sell(at: datetime, qty: str, price: str, fee: str = "0") -> NavFill:
    return NavFill(at, "BTC-USD", "sell", D(qty), D(price), D(fee))


ALLOC = [AllocationSet(T0, D(1000))]
# Half the capital buys at 500; lows of 400, then a new peak at a close of 600, then a low
# of 440 before the sale at 450.
FILLS = [buy(T0 + M, "1", "500"), sell(T0 + 3 * B + M, "1", "450")]
CANDLES = [bar(0, "400", "500"), bar(1, "550", "600"), bar(2, "440", "450")]


def test_drawdown_runs_from_a_close_peak_to_a_later_low() -> None:
    r = nav_drawdown(allocations=ALLOC, fills=FILLS, candles=CANDLES, start=T0, end=T0 + 4 * B)
    assert r.problem is None and r.candles_valued == 3
    # Peak 1.1 at the second close (500 cash + 600); trough 0.94 at the third low.
    assert (r.peak_nav, r.trough_nav) == (D("1.1"), D("0.94"))
    assert r.max_drawdown_pct == D("14.5455") and r.trough_at == T0 + 3 * B
    assert r.nav_now == D("0.95")


def test_a_low_inside_the_first_candle_counts_against_the_entry_value() -> None:
    r = nav_drawdown(allocations=ALLOC, fills=FILLS[:1], candles=CANDLES[:1], start=T0, end=T0 + B)
    assert r.max_drawdown_pct == D("10") and r.peak_nav == D("1")


def test_adding_or_withdrawing_capital_never_moves_the_nav() -> None:
    # The first candle falls 10% at its low and closes at 1.0; capital is then doubled. The
    # earlier fall is neither diluted nor repeated, and the NAV stays 1.0.
    more = [*ALLOC, AllocationSet(T0 + B + M, D(2000))]
    candles = [CANDLES[0], bar(1, "500", "500")]
    r = nav_drawdown(allocations=more, fills=FILLS[:1], candles=candles, start=T0, end=T0 + B)
    later = nav_drawdown(
        allocations=more, fills=FILLS[:1], candles=candles, start=T0, end=T0 + 2 * B
    )
    assert r.max_drawdown_pct == later.max_drawdown_pct == D("10")
    assert later.nav_now == D("1")
    flat = nav_drawdown(
        allocations=[*ALLOC, AllocationSet(T0 + M, D(1)), AllocationSet(T0 + 2 * M, D(10**6))],
        fills=[],
        candles=[],
        start=T0,
        end=T0 + 10 * B,
    )
    assert flat.max_drawdown_pct == 0 and flat.nav_now == 1


def test_the_window_is_not_reset_by_a_later_allocation_change() -> None:
    r = nav_drawdown(
        allocations=[*ALLOC, AllocationSet(T0 + 3 * B + 2 * M, D(500))],
        fills=FILLS,
        candles=CANDLES,
        start=T0,
        end=T0 + 20 * B,
    )
    assert r.max_drawdown_pct == D("14.5455")


@pytest.mark.parametrize(
    ("allocations", "fills", "candles", "expected"),
    [
        ([], [], [], "no capital allocation"),
        (ALLOC, [buy(T0 - M, "1", "500")], CANDLES, "traded before its first allocation"),
        (ALLOC, FILLS, [CANDLES[0], CANDLES[2]], "no 5m candle for BTC-USD at 2026-12-01 00:05"),
        (
            [*ALLOC, AllocationSet(T0 + 2 * M, D(0))],
            FILLS,
            CANDLES,
            "withdrawn while capital was still at risk",
        ),
    ],
    ids=["no-allocation", "fills-first", "missing-candle", "withdrawn"],
)
def test_it_fails_closed(
    allocations: list[AllocationSet],
    fills: list[NavFill],
    candles: list[Candle5m],
    expected: str,
) -> None:
    r = nav_drawdown(
        allocations=allocations, fills=fills, candles=candles, start=T0, end=T0 + 4 * B
    )
    assert r.max_drawdown_pct is None and r.problem is not None and expected in r.problem


def test_candles_are_needed_only_while_holding_and_outside_the_ingestion_lag() -> None:
    flat = nav_drawdown(allocations=ALLOC, fills=FILLS, candles=CANDLES, start=T0, end=T0 + 50 * B)
    assert flat.problem is None  # no candles after the sale, and none needed
    held = FILLS[:1]
    late = nav_drawdown(
        allocations=ALLOC, fills=held, candles=CANDLES, start=T0, end=T0 + 5 * B, lag=2 * B
    )
    assert late.problem is None and late.candles_valued == 3  # the last two not ingested yet
    stale = nav_drawdown(
        allocations=ALLOC, fills=held, candles=CANDLES, start=T0, end=T0 + 6 * B, lag=2 * B
    )
    assert stale.problem is not None and "00:15" in stale.problem


def test_a_short_sale_is_an_input_error() -> None:
    with pytest.raises(NavInputError, match="exceeds"):
        nav_drawdown(
            allocations=ALLOC, fills=[sell(T0 + M, "1", "500")], candles=[], start=T0, end=T0 + B
        )


def test_events_before_the_window_only_set_the_starting_nav() -> None:
    start = T0 + 2 * B
    r = nav_drawdown(allocations=ALLOC, fills=[], candles=[], start=start, end=start + B)
    assert r.peak_at == start and r.max_drawdown_pct == 0


@settings(max_examples=300, deadline=None)
@given(
    scale=st.integers(min_value=1, max_value=1000),
    closes=st.lists(st.integers(min_value=1, max_value=10_000), min_size=1, max_size=30),
    dips=st.lists(st.integers(min_value=0, max_value=100), min_size=30, max_size=30),
    top_up=st.integers(min_value=0, max_value=10_000),
)
def test_nav_drawdown_properties(
    scale: int, closes: list[int], dips: list[int], top_up: int
) -> None:
    """Bounded in [0, 100]; unchanged by the size of the allocation with the position scaled
    to it; and unchanged by a top-up of capital after the last price move."""
    candles = [bar(i, str(D(c) * (100 - dips[i]) / 100), str(c)) for i, c in enumerate(closes)]
    end = T0 + len(closes) * B

    def run(k: int, extra: int) -> Decimal | None:
        allocations = [AllocationSet(T0, D(20_000 * k))]
        if extra:
            allocations.append(AllocationSet(end, D(20_000 * k + extra)))
        fills = [buy(T0, str(k), str(closes[0]))]
        r = nav_drawdown(allocations=allocations, fills=fills, candles=candles, start=T0, end=end)
        assert r.problem is None
        return r.max_drawdown_pct

    base = run(1, 0)
    assert base is not None and 0 <= base <= 100
    assert run(scale, 0) == base
    assert run(1, top_up) == base


# --- Shortfall ------------------------------------------------------------------------


def sfill(order_type: str, side: str, price: str, ref: str | None, qty: str = "1") -> ShortfallFill:
    return ShortfallFill(
        T0,
        side,  # type: ignore[arg-type]
        order_type,  # type: ignore[arg-type]
        D(qty),
        D(price),
        None if ref is None else D(ref),
    )


def test_shortfall_against_reference_prices() -> None:
    fills = [
        sfill("market", "buy", "101", "100"),  # 100 bps adverse
        sfill("limit", "sell", "105", "104"),  # better than the limit: 0
        sfill("stop", "sell", "95", "97", qty="2"),  # gapped through the stop
    ]
    s = shortfall(fills, D("10"))
    assert s.problem is None and s.fills == 3
    gap_bps = (D(2) / D(97) * 10_000).quantize(D("0.0001"))
    assert s.max_adverse_bps == gap_bps
    expected = (D(100) * 101 + D(2) / D(97) * 10_000 * 190) / (101 + 105 + 190)
    assert s.weighted_adverse_bps is not None
    assert abs(s.weighted_adverse_bps - expected) < D("0.001")
    assert s.over_model_pct == D("66.6667")
    assert (s.stop_gap_fills, s.stop_gap_bps, s.stop_gap_loss) == (1, gap_bps, D(4))


def test_favourable_fills_count_as_zero_and_missing_references_fail_closed() -> None:
    s = shortfall(
        [sfill("market", "buy", "99", "100"), sfill("market", "sell", "101", "100")], D(5)
    )
    assert s.weighted_adverse_bps == 0 and s.max_adverse_bps == 0 and s.over_model_pct == 0
    assert s.stop_gap_fills == 0 and s.stop_gap_bps is None
    missing = shortfall([sfill("market", "buy", "101", None)], D(5))
    assert missing.weighted_adverse_bps is None and "no reference price" in (missing.problem or "")
    assert shortfall([], D(5)).problem is not None


# -- allocation and drawdown integrity (paper evidence v3) -------------------------------------


def eth(i: int, low: str, close: str) -> Candle5m:
    return bar(i, low, close, "ETH-USD")


def test_a_large_idle_allocation_shows_as_low_exposure_not_as_safety() -> None:
    # 100 000 allocated, one unit bought at 500 that falls 20% at the low. The NAV
    # drawdown on allocated capital is 0.1%; the exposure says why.
    r = nav_drawdown(
        allocations=[AllocationSet(T0, D(100_000))],
        fills=[buy(T0 + M, "1", "500")],
        candles=[bar(0, "400", "500")],
        start=T0,
        end=T0 + B,
    )
    assert r.max_drawdown_pct == D("0.1") and r.max_exposure_pct == D("0.5")


def test_a_small_allocation_fully_exposed_shows_the_whole_fall() -> None:
    r = nav_drawdown(
        allocations=[AllocationSet(T0, D(500))],
        fills=[buy(T0 + M, "1", "500")],
        candles=[bar(0, "400", "500")],
        start=T0,
        end=T0 + B,
    )
    assert r.max_drawdown_pct == D("20") and r.max_exposure_pct == D("100")


def test_an_increase_after_a_loss_keeps_the_peak_and_the_drawdown() -> None:
    # Down 20% on the first candle, then the allocation is raised tenfold: units are
    # bought at the lower NAV, so the NAV, its peak and the drawdown stay where they were.
    base = [AllocationSet(T0, D(500))]
    raised = [*base, AllocationSet(T0 + B + M, D(5000))]
    fills = [buy(T0 + M, "1", "500")]
    candles = [bar(0, "400", "400"), bar(1, "400", "400")]
    before = nav_drawdown(allocations=base, fills=fills, candles=candles, start=T0, end=T0 + B)
    after = nav_drawdown(allocations=raised, fills=fills, candles=candles, start=T0, end=T0 + 2 * B)
    assert before.max_drawdown_pct == after.max_drawdown_pct == D("20")
    assert before.peak_nav == after.peak_nav == D("1")
    assert after.nav_now == D("0.8")  # not lifted towards 1 by the new money


def test_a_withdrawal_with_a_position_open_keeps_the_nav() -> None:
    # Half the allocation is withdrawn while a unit is held: units are redeemed at the
    # NAV of the moment, so the NAV is unchanged and the later fall is measured in full.
    fills = [buy(T0 + M, "1", "500")]
    candles = [bar(0, "500", "500"), bar(1, "450", "450")]
    r = nav_drawdown(
        allocations=[AllocationSet(T0, D(1000)), AllocationSet(T0 + B + M, D(500))],
        fills=fills,
        candles=candles,
        start=T0,
        end=T0 + 2 * B,
    )
    assert r.problem is None and r.peak_nav == D("1")
    # After the withdrawal: 0 cash and one unit; 450 on 500 units' worth is a 10% fall.
    assert r.max_drawdown_pct == D("10") and r.nav_now == D("0.9")
    assert r.max_exposure_pct == D("100")


def test_several_positions_at_once_are_valued_together() -> None:
    # 1 000: 400 in BTC and 400 in ETH. Both lows in the same candle count together.
    r = nav_drawdown(
        allocations=[AllocationSet(T0, D(1000))],
        fills=[
            buy(T0 + M, "1", "400"),
            NavFill(T0 + 2 * M, "ETH-USD", "buy", D(2), D(200), D(0)),
        ],
        candles=[bar(0, "300", "400"), eth(0, "150", "200")],
        start=T0,
        end=T0 + B,
    )
    # Trough: 200 cash + 300 + 2 x 150 = 800, a 20% fall from 1.0.
    assert r.max_drawdown_pct == D("20") and r.max_exposure_pct == D("80")


def test_allocation_changes_never_reset_the_nav_or_its_peak() -> None:
    # A gain to a peak of 1.1, a fall, then repeated allocation changes: the peak and the
    # drawdown are the same as with no change at all.
    fills = [buy(T0 + M, "1", "500")]
    candles = [bar(0, "500", "600"), bar(1, "450", "450"), bar(2, "450", "450")]
    plain = nav_drawdown(allocations=ALLOC, fills=fills, candles=candles, start=T0, end=T0 + 3 * B)
    churned = nav_drawdown(
        allocations=[
            *ALLOC,
            AllocationSet(T0 + 2 * B + M, D(3000)),
            AllocationSet(T0 + 2 * B + 2 * M, D(700)),
        ],
        fills=fills,
        candles=candles,
        start=T0,
        end=T0 + 3 * B,
    )
    assert plain.peak_nav == churned.peak_nav == D("1.1")
    assert plain.max_drawdown_pct == churned.max_drawdown_pct
    assert plain.nav_now == churned.nav_now
