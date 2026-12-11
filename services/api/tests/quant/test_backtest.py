"""Backtest engine (ADR 0007 §2): hand-checked fills, conservative cost and fill rules,
refusals of untrustworthy input, property tests that no result depends on a later bar,
and a pinned regression result."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from app.quant.backtest import BacktestResult, CostModel, Trade, run_backtest
from app.strategies.evaluate import Bar
from app.strategies.spec import StrategySpec

T0 = datetime(2024, 1, 1, tzinfo=UTC)
FREE = CostModel(fee_bps=0, half_spread_bps=0, slippage_bps=0)
CLOSE = {"kind": "price", "field": "close"}


def const(v: float) -> dict[str, Any]:
    return {"kind": "const", "value": str(v)}


def above(v: float) -> dict[str, Any]:
    return {"kind": "gt", "left": CLOSE, "right": const(v)}


def below(v: float) -> dict[str, Any]:
    return {"kind": "lt", "left": CLOSE, "right": const(v)}


def make_spec(
    entry: dict[str, Any] | None = None,
    *,
    stop: dict[str, Any] | None = None,
    take_profit: dict[str, Any] | None = None,
    exit_when: dict[str, Any] | None = None,
    max_holding_bars: int | None = None,
    fraction: str = "0.5",
    open_questions: list[dict[str, str]] | None = None,
) -> StrategySpec:
    return StrategySpec.model_validate(
        {
            "spec_version": "1",
            "name": "t",
            "market": {"instruments": ["BTC-USD"], "market_type": "spot", "timeframe": "1h"},
            "side": "long",
            "entry": entry or above(100),
            "exit": {
                "stop_loss": stop or {"kind": "percent", "percent": "2"},
                "take_profit": take_profit,
                "exit_when": exit_when,
                "max_holding_bars": max_holding_bars,
            },
            "sizing": {"method": "fixed_fraction", "fraction": fraction},
            "regime_assumptions": ["any"],
            "expected_trades_per_month": {"min_per_month": "0", "max_per_month": "100"},
            "known_failure_modes": ["test"],
            "open_questions": open_questions or [],
        }
    )


def bars(*ohlc: tuple[float, float, float, float]) -> list[Bar]:
    return [
        Bar(T0 + timedelta(hours=i), o, h, low, c, 1.0) for i, (o, h, low, c) in enumerate(ohlc)
    ]


# Signal at the close of bar 1 (101 > 100); the entry fills at bar 2's open, 100.
LEAD = ((99, 99, 99, 99), (99, 101, 99, 101), (100, 100, 100, 100))


def one(result: BacktestResult) -> Any:
    [trade] = result.trades
    return trade


# --- hand-checked fills -------------------------------------------------------------------


def test_an_entry_fills_at_the_next_open_and_a_stop_at_its_level() -> None:
    result = run_backtest(make_spec(), bars(*LEAD, (100, 100, 97, 97)), FREE)
    trade = one(result)
    assert (trade.entry_index, trade.entry_price, trade.quantity) == (2, 100, 50)
    assert (trade.exit_index, trade.exit_price, trade.exit_reason) == (3, 98, "stop_loss")
    assert trade.pnl == -100 and trade.return_pct == -2 and trade.bars_held == 2
    assert result.equity == (10_000, 10_000, 10_000, 9_900) and result.final_equity == 9_900
    assert result.in_position == (False, False, True, False)


def test_costs_are_charged_on_both_sides() -> None:
    costs = CostModel()  # 10 bp fee, 5 bp half-spread, 5 bp slippage
    result = run_backtest(make_spec(), bars(*LEAD, (100, 100, 97, 97)), costs)
    trade = one(result)
    fill = 100 * 1.001
    notional = 10_000 * 0.5 / 1.001
    stop = fill * 0.98
    proceeds = notional / fill * stop * 0.999
    expected = proceeds * 0.999 - notional * 1.001
    assert trade.entry_price == pytest.approx(fill) and trade.exit_price == pytest.approx(
        stop * 0.999
    )
    assert trade.pnl == pytest.approx(expected)
    assert trade.fees == pytest.approx(notional * 0.001 + proceeds * 0.001)
    assert result.fees_paid == pytest.approx(trade.fees)
    assert result.final_equity == pytest.approx(10_000 + expected)
    assert result.costs == costs and result.label == "backtest"


def test_a_gap_through_the_stop_fills_at_the_open() -> None:
    trade = one(run_backtest(make_spec(), bars(*LEAD, (100, 100, 99, 99), (95, 96, 94, 95)), FREE))
    assert (trade.exit_index, trade.exit_price, trade.exit_reason) == (4, 95, "stop_loss")


def test_when_one_bar_reaches_stop_and_target_the_stop_fills() -> None:
    spec = make_spec(take_profit={"kind": "percent", "percent": "1"})
    trade = one(run_backtest(spec, bars(*LEAD, (100, 102, 97, 100)), FREE))
    assert (trade.exit_price, trade.exit_reason) == (98, "stop_loss")


def test_a_take_profit_needs_a_trade_through_not_a_touch() -> None:
    spec = make_spec(take_profit={"kind": "r_multiple", "multiple": "0.5"})  # 100 + 1 = 101
    result = run_backtest(spec, bars(*LEAD, (100, 101, 99.5, 100), (100, 101.5, 100, 101)), FREE)
    trade = one(result)
    assert (trade.exit_index, trade.exit_price, trade.exit_reason) == (4, 101, "take_profit")


def test_rule_and_holding_exits_fill_at_the_next_open() -> None:
    path = bars(*LEAD, (100, 100, 99, 99.5), (99.8, 100, 99, 99.5), (99.6, 100, 99, 99.5))
    rule = one(run_backtest(make_spec(exit_when=below(100)), path, FREE))
    assert (rule.exit_index, rule.exit_price, rule.exit_reason) == (4, 99.8, "exit_rule")
    held = one(run_backtest(make_spec(max_holding_bars=3, entry=above(99.7)), path, FREE))
    # Holding three bars by the close of bar 4, so it leaves at bar 5's open.
    assert (held.entry_index, held.exit_index, held.exit_reason) == (2, 5, "max_holding")
    assert held.exit_price == 99.6


def test_an_open_position_is_closed_at_the_last_close_with_costs() -> None:
    costs = CostModel(fee_bps=0, half_spread_bps=10, slippage_bps=0)
    trade = one(run_backtest(make_spec(), bars(*LEAD, (100, 100, 99, 99.5)), costs))
    assert (trade.exit_index, trade.exit_reason) == (3, "end_of_data")
    assert trade.exit_price == pytest.approx(99.5 * 0.999)


def test_no_decision_is_taken_on_the_last_bar_or_before_warm_up() -> None:
    assert run_backtest(make_spec(), bars(*LEAD[:2]), FREE).trades == ()
    sma3 = {"kind": "gt", "left": CLOSE, "right": {"kind": "sma", "of": CLOSE, "period": 3}}
    result = run_backtest(make_spec(entry=sma3), bars(*LEAD, (100, 100, 100, 100)), FREE)
    assert result.first_decision_index == 2 and result.trades == ()


def test_an_atr_stop_uses_the_atr_known_at_the_decision() -> None:
    spec = make_spec(stop={"kind": "atr_multiple", "period": 2, "multiple": "1"})
    # ATR(2) at bar 2, the decision bar, is 1, so the stop is 100 - 1 = 99 and the fill
    # bar's low of 90 takes it out. With the fill bar's 30-point range included, the ATR
    # would be 15.5 and the stop 84.5, which that bar never reaches.
    path = bars(LEAD[0], *LEAD[:2], (100, 120, 90, 110), (110, 110, 98.5, 105))
    trade = run_backtest(spec, path, FREE).trades[0]
    assert (trade.entry_index, trade.exit_index) == (3, 3)
    assert trade.exit_price == 99 and trade.exit_reason == "stop_loss"


# --- refusals -----------------------------------------------------------------------------


def test_untrustworthy_input_is_refused() -> None:
    with pytest.raises(ValueError, match="open questions"):
        run_backtest(make_spec(open_questions=[{"path": "entry", "question": "?"}]), bars(*LEAD))
    gap = [*bars(*LEAD[:2]), Bar(T0 + timedelta(hours=3), 100, 100, 100, 100, 1.0)]
    with pytest.raises(ValueError, match="contiguous"):
        run_backtest(make_spec(), gap)
    with pytest.raises(ValueError, match="contain"):
        run_backtest(make_spec(), bars((100, 99, 98, 100)))
    with pytest.raises(ValueError, match="non-positive"):
        run_backtest(make_spec(), bars((0, 1, 0, 1)))
    with pytest.raises(ValueError, match="no bars"):
        run_backtest(make_spec(), [])
    with pytest.raises(ValueError, match="initial equity"):
        run_backtest(make_spec(), bars(*LEAD), initial_equity=0)
    for bad in ({"fee_bps": -1}, {"slippage_bps": 501}, {"half_spread_bps": float("nan")}):
        with pytest.raises(ValueError, match="between"):
            CostModel(**bad)


# --- no look-ahead ------------------------------------------------------------------------

CROSS_SPEC = make_spec(
    entry={
        "kind": "crosses_above",
        "left": {"kind": "ema", "of": CLOSE, "period": 3},
        "right": {"kind": "sma", "of": CLOSE, "period": 8},
    },
    stop={"kind": "atr_multiple", "period": 5, "multiple": "1.5"},
    take_profit={"kind": "r_multiple", "multiple": "2"},
    exit_when={
        "kind": "lt",
        "left": CLOSE,
        "right": {"kind": "lowest", "of": {"kind": "lag", "of": CLOSE, "bars": 1}, "period": 4},
    },
    max_holding_bars=12,
    fraction="0.9",
)


def walk(steps: list[tuple[float, float, float]]) -> list[Bar]:
    out, close = [], 100.0
    for i, (ret, up, down) in enumerate(steps):
        open_ = close
        close = open_ * (1 + ret)
        out.append(
            Bar(
                T0 + timedelta(hours=i),
                open_,
                max(open_, close) * (1 + up),
                min(open_, close) * (1 - down),
                close,
                1.0,
            )
        )
    return out


STEPS = st.lists(
    st.tuples(
        st.floats(-0.05, 0.05, allow_nan=False),
        st.floats(0, 0.03, allow_nan=False),
        st.floats(0, 0.03, allow_nan=False),
    ),
    min_size=2,
    max_size=120,
)


@settings(max_examples=150, deadline=None)
@given(STEPS, st.data())
def test_no_result_depends_on_a_later_bar(steps: list[Any], data: st.DataObject) -> None:
    full_bars = walk(steps)
    full = run_backtest(CROSS_SPEC, full_bars)
    k = data.draw(st.integers(1, len(full_bars)))
    prefix = run_backtest(CROSS_SPEC, full_bars[:k])
    assert prefix.equity == full.equity[:k]
    assert prefix.in_position == full.in_position[:k]

    # Trades closed by a real exit up to bar k-1 are the same; only the forced close at
    # the end of the data differs, and it belongs to whichever run ends there.
    def closed(trades: tuple[Trade, ...]) -> list[Trade]:
        return [t for t in trades if t.exit_index <= k - 1 and t.exit_reason != "end_of_data"]

    assert closed(prefix.trades) == closed(full.trades)

    # Rewriting every bar after k-1 changes nothing up to k-1.
    future = walk([(-s[0], s[2], s[1]) for s in steps])[k:]
    shift = full_bars[k - 1].close / future[0].open if future else 1.0
    rewritten = full_bars[:k] + [
        Bar(b.open_time, b.open * shift, b.high * shift, b.low * shift, b.close * shift, 1.0)
        for b in future
    ]
    assert run_backtest(CROSS_SPEC, rewritten).equity[:k] == full.equity[:k]


@settings(max_examples=100, deadline=None)
@given(STEPS)
def test_accounting_holds_and_nothing_is_leveraged(steps: list[Any]) -> None:
    path = walk(steps)
    result = run_backtest(CROSS_SPEC, path)
    assert result.final_equity == pytest.approx(
        result.initial_equity + sum(t.pnl for t in result.trades), rel=1e-9
    )
    assert all(e > 0 for e in result.equity)
    for t in result.trades:
        assert t.entry_index >= result.first_decision_index + 1
        # Never more than the stated fraction of equity at the time of entry.
        before = result.equity[t.entry_index - 1]
        assert t.quantity * t.entry_price <= before * 0.9 + 1e-9


# --- regression fixture -------------------------------------------------------------------


def lcg_bars(n: int, seed: int = 20_261_211) -> list[Bar]:
    """A fixed pseudo-random walk from a linear congruential generator: the same on every
    platform and Python version, unlike ``random``."""
    state, steps = seed, []
    for _ in range(n):
        draws = []
        for _ in range(3):
            state = (state * 6_364_136_223_846_793_005 + 1_442_695_040_888_963_407) % 2**64
            draws.append(state / 2**64)
        steps.append(((draws[0] - 0.5) * 0.04, draws[1] * 0.01, draws[2] * 0.01))
    return walk(steps)


def test_regression_fixture_reproduces_exactly() -> None:
    first = run_backtest(CROSS_SPEC, lcg_bars(1_000))
    again = run_backtest(CROSS_SPEC, lcg_bars(1_000))
    assert first == again
    # Pinned when the engine was written (ADR 0007). A change here is a change in results:
    # update it only with a recorded reason.
    assert len(first.trades) == PINNED_TRADES
    assert round(first.final_equity, 6) == PINNED_FINAL_EQUITY
    reasons = [t.exit_reason for t in first.trades]
    assert {r: reasons.count(r) for r in sorted(set(reasons))} == PINNED_EXIT_REASONS


PINNED_TRADES = 63
PINNED_FINAL_EQUITY = 7531.602357
PINNED_EXIT_REASONS = {"exit_rule": 52, "max_holding": 1, "stop_loss": 6, "take_profit": 4}
