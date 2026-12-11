"""Metrics and baselines (ADR 0007 §3): hand-checked figures, the limits each one carries,
and baselines run on the same bars under the same costs."""

from __future__ import annotations

import math
import statistics

import pytest

from app.quant.backtest import BacktestResult, CostModel, run_backtest
from app.quant.metrics import (
    RATIO_CAVEAT,
    WIN_RATE_CAVEAT,
    buy_and_hold,
    compare,
    compute_metrics,
    no_trade,
)
from app.strategies.evaluate import Bar
from tests.quant.test_backtest import CROSS_SPEC, FREE, LEAD, T0, bars, lcg_bars, make_spec


def curve_result(equity: list[float], initial: float, final: float) -> BacktestResult:
    return BacktestResult(
        trades=(),
        equity=tuple(equity),
        in_position=(True,) * len(equity),
        initial_equity=initial,
        final_equity=final,
        fees_paid=0.0,
        costs=FREE,
        first_decision_index=0,
        skipped_entries=0,
    )


def test_one_losing_trade_by_hand() -> None:
    result = run_backtest(make_spec(), bars(*LEAD, (100, 100, 97, 97)), FREE)
    m = compute_metrics(result, "1h")
    assert (m.label, m.subject, m.bars, m.trade_count) == ("backtest", "strategy", 4, 1)
    assert m.net_return_pct == pytest.approx(-1)
    assert m.max_drawdown_pct == pytest.approx(1) and m.max_drawdown_bars == 1
    assert m.exposure_pct == 25
    assert (m.win_rate_pct, m.average_win, m.average_loss) == (0, None, -100)
    assert (m.expectancy, m.expectancy_pct, m.profit_factor) == (-100, -2, 0)
    assert m.turnover == pytest.approx((5_000 + 4_900) / statistics.fmean([10_000] * 4 + [9_900]))
    assert m.worst_trades_pct == (-2,)
    assert m.trade_return_percentiles == dict.fromkeys((5, 25, 50, 75, 95), -2)
    # Too little of everything to say more, and it says so.
    assert m.annualised_return_pct is None and m.sharpe is None and m.sortino is None
    assert any("Only 1 trades" in c for c in m.caveats)
    assert any("no annualised return" in c for c in m.caveats)
    assert any("no Sharpe or Sortino" in c for c in m.caveats)
    assert WIN_RATE_CAVEAT in m.caveats


def test_drawdown_depth_and_duration() -> None:
    m = compute_metrics(curve_result([100, 120, 90, 110, 125], 100, 125), "1h")
    assert m.max_drawdown_pct == pytest.approx(25) and m.max_drawdown_bars == 2
    # The last close's mark is before exit costs, so the curve ends at final equity
    # instead: here 120, then 117 after costs, a 2.5% fall that counts.
    m = compute_metrics(curve_result([100, 120, 130], 100, 117), "1h")
    assert m.max_drawdown_pct == pytest.approx(2.5) and m.net_return_pct == pytest.approx(17)


def test_annualised_return_needs_a_year() -> None:
    year_short = compute_metrics(curve_result([100.0] * 364, 100, 110), "1d")
    assert year_short.annualised_return_pct is None
    two_years = compute_metrics(curve_result([100.0] * 730, 100, 121), "1d")
    assert two_years.years == 2 and two_years.annualised_return_pct == pytest.approx(10)


def test_sharpe_and_sortino_need_thirty_returns_and_dispersion() -> None:
    equity, value = [], 100.0
    for i in range(40):
        value *= 1.02 if i % 2 == 0 else 0.99
        equity.append(value)
    m = compute_metrics(curve_result(equity, 100, equity[-1]), "1h")
    # The curve is [initial, equity[0..38], final]; final equals equity[39].
    returns = [1.02 - 1 if i % 2 == 0 else 0.99 - 1 for i in range(40)]
    mean = statistics.fmean(returns)
    per_year = math.sqrt(8_760)
    assert m.return_observations == 40
    assert m.sharpe == pytest.approx(mean / statistics.stdev(returns) * per_year)
    downside = math.sqrt(statistics.fmean([min(r, 0) ** 2 for r in returns]))
    assert m.sortino == pytest.approx(mean / downside * per_year)
    assert RATIO_CAVEAT in m.caveats

    steady = [100 * 1.01 ** (i + 1) for i in range(40)]
    no_spread = compute_metrics(curve_result(steady, 100, steady[-1]), "1h")
    assert no_spread.sharpe is None and no_spread.sortino is None
    short = compute_metrics(curve_result(equity[:28], 100, equity[27]), "1h")
    assert short.sharpe is None and short.return_observations == 28


def test_percentiles_are_values_that_occurred() -> None:
    result = run_backtest(CROSS_SPEC, lcg_bars(1_000))
    m = compute_metrics(result, "1h")
    pct = m.trade_return_percentiles
    returns = sorted(t.return_pct for t in result.trades)
    assert pct is not None and list(pct) == [5, 25, 50, 75, 95]
    # Nearest rank over 63 trades: ceil(p/100 * 63) - 1.
    assert pct == {p: returns[math.ceil(p / 100 * 63) - 1] for p in pct}
    assert m.worst_trades_pct == tuple(returns[:3])


def test_buy_and_hold_by_hand() -> None:
    path = bars((100, 101, 99, 100), (100, 111, 100, 110), (110, 121, 109, 120))
    free = buy_and_hold(path, FREE, start=1)
    assert free.equity == (10_000, 10_000 * 110 / 100, 10_000 * 120 / 100)
    assert free.final_equity == pytest.approx(12_000) and free.in_position == (False, True, True)
    costly = buy_and_hold(path, CostModel(), start=1)
    quantity = 10_000 / 1.001 / (100 * 1.001)
    assert costly.final_equity == pytest.approx(quantity * 120 * 0.999 * 0.999)
    fees = 10_000 / 1.001 * 0.001 + quantity * 120 * 0.999 * 0.001
    assert costly.fees_paid == pytest.approx(fees)
    assert buy_and_hold(path, FREE, start=3).trades == ()  # no bar left to buy on


def test_the_strategy_is_compared_on_the_same_bars_costs_and_start() -> None:
    path = lcg_bars(1_000)
    costs = CostModel(fee_bps=25, half_spread_bps=10, slippage_bps=10)
    result = run_backtest(CROSS_SPEC, path, costs)
    c = compare(result, path, "1h")
    assert c.costs == costs and c.strategy.label == c.buy_and_hold.label == "backtest"
    [held] = buy_and_hold(path, costs, result.first_decision_index + 1).trades
    assert c.buy_and_hold.net_return_pct == pytest.approx(held.return_pct)
    assert c.buy_and_hold.trade_count == 1 and c.buy_and_hold.subject == "buy_and_hold"
    flat = c.no_trade
    assert (flat.net_return_pct, flat.max_drawdown_pct, flat.trade_count) == (0, 0, 0)
    assert c.beats_buy_and_hold == (c.strategy.net_return_pct > c.buy_and_hold.net_return_pct)
    assert c.beats_no_trade == (c.strategy.net_return_pct > 0)
    # The trade-count caveat judges the strategy, not the baselines.
    assert not any("too few" in x for x in c.buy_and_hold.caveats)
    assert any("too few" in x for x in compare(result, path, "1h").strategy.caveats) == (
        c.strategy.trade_count < 30
    )


def test_a_result_cannot_be_compared_on_other_bars() -> None:
    path = lcg_bars(200)
    result = run_backtest(CROSS_SPEC, path)
    with pytest.raises(ValueError, match="not computed on these bars"):
        compare(result, path[:-1], "1h")
    with pytest.raises(ValueError, match="contiguous"):
        compare(result, [*path[:-1], Bar(T0, 1, 1, 1, 1, 1)], "1h")


def test_no_trade_is_flat() -> None:
    m = compute_metrics(no_trade(50, FREE), "1h", "no_trade")
    assert (m.net_return_pct, m.exposure_pct, m.turnover, m.trade_count) == (0, 0, 0, 0)
    assert m.win_rate_pct is None and m.profit_factor is None and m.sharpe is None
