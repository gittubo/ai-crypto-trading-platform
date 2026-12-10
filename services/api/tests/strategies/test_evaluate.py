"""Reference evaluator: hand-checked indicator values, three-valued logic, and property
tests that no signal depends on the future and warm-up matches the declared lookback."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from pydantic import TypeAdapter

from app.strategies.evaluate import Bar, Signals, evaluate, series
from app.strategies.spec import Series, StrategySpec, lookback

T0 = datetime(2024, 1, 1, tzinfo=UTC)
CLOSE = {"kind": "price", "field": "close"}
SERIES: TypeAdapter[Series] = TypeAdapter(Series)


def bars_from(closes: list[float], *, spread: float = 0.0) -> list[Bar]:
    return [
        Bar(T0 + timedelta(hours=i), c, c + spread, c - spread, c, 1.0)
        for i, c in enumerate(closes)
    ]


def values(node: dict[str, Any], bars: list[Bar]) -> list[float | None]:
    return list(series(SERIES.validate_python(node), bars))


def spec_with(entry: dict[str, Any], exit_when: dict[str, Any] | None = None) -> StrategySpec:
    return StrategySpec.model_validate(
        {
            "spec_version": "1",
            "name": "t",
            "summary": "test",
            "market": {"instruments": ["BTC-USD"], "market_type": "spot", "timeframe": "1h"},
            "side": "long",
            "entry": entry,
            "exit": {"stop_loss": {"kind": "percent", "percent": "2"}, "exit_when": exit_when},
            "sizing": {"method": "fixed_fraction", "fraction": "0.1"},
            "regime_assumptions": ["any"],
            "expected_trades_per_month": {"min_per_month": "0", "max_per_month": "100"},
            "known_failure_modes": ["test"],
        }
    )


# --- hand-checked values ----------------------------------------------------------------


def test_moving_averages_extremes_and_lag() -> None:
    bars = bars_from([1, 2, 3, 4, 5])
    assert values({"kind": "sma", "of": CLOSE, "period": 3}, bars) == [None, None, 2, 3, 4]
    # EMA seeded with SMA(3) = 2 at bar 2; alpha = 0.5.
    assert values({"kind": "ema", "of": CLOSE, "period": 3}, bars) == [None, None, 2, 3, 4]
    zigzag = bars_from([1, 3, 2, 5, 4])
    assert values({"kind": "highest", "of": CLOSE, "period": 3}, zigzag) == [None, None, 3, 5, 5]
    assert values({"kind": "lowest", "of": CLOSE, "period": 3}, zigzag) == [None, None, 1, 2, 2]
    assert values({"kind": "lag", "of": CLOSE, "bars": 2}, bars) == [None, None, 1, 2, 3]


def test_rsi_uses_wilder_smoothing() -> None:
    # Changes: +1 +1 -1 +1. Seed (bar 2): gain 1, loss 0 -> 100.
    # Bar 3: gain (1+0)/2 = .5, loss (0+1)/2 = .5 -> 50. Bar 4: gain .75, loss .25 -> 75.
    rsi = {"kind": "rsi", "of": CLOSE, "period": 2}
    assert values(rsi, bars_from([1, 2, 3, 2, 3])) == [None, None, 100, 50, 75]
    assert values(rsi, bars_from([5, 5, 5]))[-1] == 50


def test_atr_uses_true_range_from_the_previous_close() -> None:
    hour = timedelta(hours=1)
    bars = [
        Bar(T0, 9, 10, 8, 9, 1),
        Bar(T0 + hour, 9, 11, 9, 10, 1),  # TR 2
        Bar(T0 + 2 * hour, 10, 12, 10, 11, 1),  # TR 2 -> seed (2+2)/2 = 2
        Bar(T0 + 3 * hour, 11, 15, 11, 14, 1),  # TR 4 -> (2+4)/2 = 3
        Bar(T0 + 4 * hour, 8, 8, 7, 7.5, 1),  # gap down: TR |7 - 14| = 7 -> 5
    ]
    assert values({"kind": "atr", "period": 2}, bars) == [None, None, 2, 3, 5]


def test_division_by_zero_is_undefined_not_an_error() -> None:
    zero = {"kind": "const", "value": "0"}
    assert values({"kind": "div", "left": CLOSE, "right": zero}, bars_from([1, 2])) == [None, None]


def test_crossing_needs_the_previous_bar_on_the_other_side() -> None:
    two = {"kind": "const", "value": "2"}
    spec = spec_with({"kind": "crosses_above", "left": CLOSE, "right": two})
    # 1 -> 2 is not above 2 yet; 2 -> 3 crosses; 3 -> 4 is not a new cross.
    assert evaluate(spec, bars_from([1, 2, 3, 4])).entry == (False, False, True, False)


def test_negation_does_not_fire_during_warm_up() -> None:
    above = {"kind": "gt", "left": CLOSE, "right": {"kind": "sma", "of": CLOSE, "period": 3}}
    signals = evaluate(spec_with({"kind": "not", "of": above}), bars_from([5, 4, 3, 4, 1]))
    # Bars 0-1: SMA undefined -> unknown -> no signal, even under "not".
    assert signals.entry == (False, False, True, False, True)


def test_any_with_one_true_branch_fires_while_the_other_warms_up() -> None:
    slow = {"kind": "gt", "left": CLOSE, "right": {"kind": "sma", "of": CLOSE, "period": 50}}
    cheap = {"kind": "lt", "left": CLOSE, "right": {"kind": "const", "value": "2"}}
    spec = spec_with({"kind": "any", "of": [slow, cheap]})
    assert evaluate(spec, bars_from([1, 3])).entry == (True, False)


def test_exit_rule_is_evaluated_separately() -> None:
    gt3 = {"kind": "gt", "left": CLOSE, "right": {"kind": "const", "value": "3"}}
    lt2 = {"kind": "lt", "left": CLOSE, "right": {"kind": "const", "value": "2"}}
    assert evaluate(spec_with(gt3, lt2), bars_from([1, 4, 2])) == Signals(
        entry=(False, True, False), exit=(True, False, False)
    )


def test_unordered_or_non_finite_bars_are_refused() -> None:
    spec = spec_with({"kind": "gt", "left": CLOSE, "right": {"kind": "const", "value": "1"}})
    bars = bars_from([1, 2])
    with pytest.raises(ValueError):
        evaluate(spec, [bars[1], bars[0]])
    with pytest.raises(ValueError):
        evaluate(spec, [bars[0], bars[0]])
    with pytest.raises(ValueError):
        evaluate(spec, [Bar(T0, 1, float("nan"), 1, 1, 1)])


# --- properties -------------------------------------------------------------------------

FIELDS = st.sampled_from(["open", "high", "low", "close", "volume"])
PERIODS = st.integers(min_value=1, max_value=12)


def series_nodes(*, allow_div: bool) -> st.SearchStrategy[dict[str, Any]]:
    leaves = st.one_of(
        FIELDS.map(lambda f: {"kind": "price", "field": f}),
        st.decimals(min_value=-100, max_value=100, places=2).map(
            lambda d: {"kind": "const", "value": str(d)}
        ),
        PERIODS.map(lambda p: {"kind": "atr", "period": p}),
    )
    ops = ["add", "sub", "mul", *(["div"] if allow_div else [])]

    def extend(inner: st.SearchStrategy[dict[str, Any]]) -> st.SearchStrategy[dict[str, Any]]:
        return st.one_of(
            st.builds(lambda o, b: {"kind": "lag", "of": o, "bars": b}, inner, PERIODS),
            st.builds(
                lambda k, o, p: {"kind": k, "of": o, "period": p},
                st.sampled_from(["sma", "ema", "highest", "lowest"]),
                inner,
                PERIODS,
            ),
            st.builds(
                lambda o, p: {"kind": "rsi", "of": o, "period": p},
                inner,
                st.integers(min_value=2, max_value=12),
            ),
            st.builds(
                lambda k, a, b: {"kind": k, "left": a, "right": b},
                st.sampled_from(ops),
                inner,
                inner,
            ),
        )

    return st.recursive(leaves, extend, max_leaves=4)


def conditions(nodes: st.SearchStrategy[dict[str, Any]]) -> st.SearchStrategy[dict[str, Any]]:
    simple = st.builds(
        lambda k, a, b: {"kind": k, "left": a, "right": b},
        st.sampled_from(["gt", "ge", "lt", "le", "crosses_above", "crosses_below"]),
        nodes,
        nodes,
    )
    return st.recursive(
        simple,
        lambda inner: st.one_of(
            inner.map(lambda c: {"kind": "not", "of": c}),
            st.builds(
                lambda k, cs: {"kind": k, "of": cs},
                st.sampled_from(["all", "any"]),
                st.lists(inner, min_size=2, max_size=3),
            ),
        ),
        max_leaves=3,
    )


@st.composite
def price_bars(draw: st.DrawFn, min_size: int = 1, max_size: int = 60) -> list[Bar]:
    n = draw(st.integers(min_value=min_size, max_value=max_size))
    out = []
    for i in range(n):
        close = draw(st.floats(1, 1e5))
        spread = draw(st.floats(0, close * 0.05))
        volume = draw(st.floats(0, 1e6))
        out.append(
            Bar(T0 + timedelta(hours=i), close, close + spread, close - spread, close, volume)
        )
    return out


@settings(max_examples=200, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    entry=conditions(series_nodes(allow_div=True)),
    exit_when=conditions(series_nodes(allow_div=True)),
    bars=price_bars(min_size=2),
    future=price_bars(),
    data=st.data(),
)
def test_signals_never_depend_on_later_bars(
    entry: dict[str, Any],
    exit_when: dict[str, Any],
    bars: list[Bar],
    future: list[Bar],
    data: st.DataObject,
) -> None:
    spec = spec_with(entry, exit_when)
    cut = data.draw(st.integers(min_value=0, max_value=len(bars) - 1))
    # Replace everything after bar `cut` with unrelated bars, shifted to stay in time order.
    shift = bars[cut].open_time - future[0].open_time + timedelta(hours=1)
    rewritten = bars[: cut + 1] + [replace(b, open_time=b.open_time + shift) for b in future]
    original, altered = evaluate(spec, bars), evaluate(spec, rewritten)
    assert original.entry[: cut + 1] == altered.entry[: cut + 1]
    assert original.exit[: cut + 1] == altered.exit[: cut + 1]
    prefix = evaluate(spec, bars[: cut + 1])
    assert prefix.entry == original.entry[: cut + 1]
    assert prefix.exit == original.exit[: cut + 1]


@settings(max_examples=200, deadline=None)
@given(node=series_nodes(allow_div=False), bars=price_bars(max_size=80))
def test_warm_up_is_exactly_the_declared_lookback(node: dict[str, Any], bars: list[Bar]) -> None:
    parsed = SERIES.validate_python(node)
    out = series(parsed, bars)
    need = lookback(parsed)
    assert all(v is None for v in out[:need])
    # Without division nothing is undefined once warmed up.
    assert all(v is not None for v in out[need:])
