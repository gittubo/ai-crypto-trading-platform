"""Metrics for a backtest and the baselines it must beat (ADR 0007 §3).

Every figure is computed from the same inputs the engine produced, under the same cost
model, and none is shown without what limits it: annualised figures need a year of data,
Sharpe and Sortino need enough observations, and a small trade count is called out.
"""

from __future__ import annotations

import itertools
import math
import statistics
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final, Literal

from app.quant.backtest import TIMEFRAME_SECONDS, BacktestResult, CostModel, Trade, check_bars
from app.strategies.evaluate import Bar

SECONDS_PER_YEAR: Final = 365 * 86_400  # crypto trades every day
MIN_RETURNS_FOR_RATIOS: Final = 30
FEW_TRADES: Final = 30
PERCENTILES: Final = (5, 25, 50, 75, 95)
NO_DISPERSION: Final = 1e-12

WIN_RATE_CAVEAT: Final = (
    "Win rate says nothing about profitability on its own: read it with average win, "
    "average loss and expectancy."
)
RATIO_CAVEAT: Final = (
    "Sharpe and Sortino are computed from per-bar returns and assume they are independent "
    "and roughly stable; crypto returns are fat-tailed, so treat them as rough."
)


@dataclass(frozen=True, slots=True)
class Metrics:
    label: Literal["backtest"]
    subject: str  # "strategy", "buy_and_hold" or "no_trade"
    bars: int
    years: float
    net_return_pct: float
    annualised_return_pct: float | None  # None for less than a year of data
    max_drawdown_pct: float
    max_drawdown_bars: int  # longest stretch below a previous high
    exposure_pct: float
    turnover: float  # traded value over average equity
    trade_count: int
    win_rate_pct: float | None
    average_win: float | None
    average_loss: float | None
    expectancy: float | None  # mean net profit per trade, in account currency
    expectancy_pct: float | None  # mean net return per trade
    profit_factor: float | None  # None when there are no losing trades
    sharpe: float | None
    sortino: float | None
    return_observations: int
    worst_trades_pct: tuple[float, ...]
    trade_return_percentiles: dict[int, float] | None
    fees_paid: float
    caveats: tuple[str, ...]


CAPACITY_CAVEAT: Final = (
    "Participation is the order's quantity over the whole bar's traded volume on the data "
    "source, at the backtest's starting equity. It grows in proportion to account size, and "
    "a fill that takes a large share of a bar would move the price more than the cost model "
    "assumes."
)


@dataclass(frozen=True, slots=True)
class Capacity:
    """How much of each fill bar's traded volume the strategy's orders would have taken."""

    label: Literal["backtest"]
    initial_equity: float
    fills: int  # entries and exits
    max_participation_pct: float | None  # None when no fill had volume to compare with
    median_participation_pct: float | None
    fills_on_empty_bars: int  # a fill in a bar with no recorded volume: not a realistic fill
    caveats: tuple[str, ...]


def capacity(result: BacktestResult, bars: Sequence[Bar]) -> Capacity:
    """Each fill's quantity as a share of the volume of the bar it filled in."""
    if len(bars) != len(result.equity):
        raise ValueError("the result was not computed on these bars")
    shares: list[float] = []
    empty = 0
    for t in result.trades:
        for index in (t.entry_index, t.exit_index):
            volume = bars[index].volume
            if volume > 0:
                shares.append(t.quantity / volume * 100)
            else:
                empty += 1
    caveats = [CAPACITY_CAVEAT]
    if empty:
        caveats.append(
            f"{empty} fills fell in bars with no recorded volume: those fills could not have "
            "happened as simulated."
        )
    return Capacity(
        label="backtest",
        initial_equity=result.initial_equity,
        fills=2 * len(result.trades),
        max_participation_pct=max(shares) if shares else None,
        median_participation_pct=statistics.median(shares) if shares else None,
        fills_on_empty_bars=empty,
        caveats=tuple(caveats),
    )


@dataclass(frozen=True, slots=True)
class Comparison:
    """A strategy and its baselines, on the same bars and under the same costs."""

    strategy: Metrics
    buy_and_hold: Metrics
    no_trade: Metrics
    costs: CostModel
    beats_buy_and_hold: bool  # higher net return after costs; not evidence on its own
    beats_no_trade: bool
    capacity: Capacity  # the strategy's fills only


def compute_metrics(result: BacktestResult, timeframe: str, subject: str = "strategy") -> Metrics:
    step = TIMEFRAME_SECONDS[timeframe]
    n = len(result.equity)
    years = n * step / SECONDS_PER_YEAR
    # The curve the account actually went through, ending after exit costs.
    curve = [result.initial_equity, *result.equity[:-1], result.final_equity]
    returns = [b / a - 1 for a, b in itertools.pairwise(curve)]
    growth = result.final_equity / result.initial_equity
    trades = result.trades
    caveats: list[str] = []

    annualised = None
    if years >= 1:
        annualised = (growth ** (1 / years) - 1) * 100
    else:
        caveats.append("Less than a year of data: no annualised return is given.")

    sharpe = sortino = None
    if len(returns) >= MIN_RETURNS_FOR_RATIOS:
        per_year = math.sqrt(SECONDS_PER_YEAR / step)
        mean = statistics.fmean(returns)
        spread = statistics.stdev(returns)
        downside = math.sqrt(statistics.fmean([min(r, 0.0) ** 2 for r in returns]))
        # Dispersion below rounding noise is none: dividing by it would give nonsense.
        sharpe = mean / spread * per_year if spread > NO_DISPERSION else None
        sortino = mean / downside * per_year if downside > NO_DISPERSION else None
        caveats.append(RATIO_CAVEAT)
    else:
        caveats.append(
            f"Fewer than {MIN_RETURNS_FOR_RATIOS} returns: no Sharpe or Sortino is given."
        )

    if subject == "strategy" and len(trades) < FEW_TRADES:
        caveats.append(
            f"Only {len(trades)} trades: too few to tell an edge from luck. Look for at "
            f"least {FEW_TRADES} independent trades before reading anything into the result."
        )

    wins = [t.pnl for t in trades if t.pnl > 0]
    losses = [t.pnl for t in trades if t.pnl <= 0]
    win_rate = average_win = average_loss = expectancy = expectancy_pct = None
    profit_factor = None
    percentiles = None
    if trades:
        win_rate = len(wins) / len(trades) * 100
        caveats.append(WIN_RATE_CAVEAT)
        average_win = statistics.fmean(wins) if wins else None
        average_loss = statistics.fmean(losses) if losses else None
        expectancy = statistics.fmean(t.pnl for t in trades)
        expectancy_pct = statistics.fmean(t.return_pct for t in trades)
        gross_loss = -math.fsum(losses)
        profit_factor = math.fsum(wins) / gross_loss if gross_loss > 0 else None
        percentiles = _percentiles([t.return_pct for t in trades])

    traded = math.fsum(t.quantity * (t.entry_price + t.exit_price) for t in trades)
    drawdown, drawdown_bars = _max_drawdown(curve)
    return Metrics(
        label="backtest",
        subject=subject,
        bars=n,
        years=years,
        net_return_pct=(growth - 1) * 100,
        annualised_return_pct=annualised,
        max_drawdown_pct=drawdown,
        max_drawdown_bars=drawdown_bars,
        exposure_pct=sum(result.in_position) / n * 100,
        turnover=traded / statistics.fmean(curve),
        trade_count=len(trades),
        win_rate_pct=win_rate,
        average_win=average_win,
        average_loss=average_loss,
        expectancy=expectancy,
        expectancy_pct=expectancy_pct,
        profit_factor=profit_factor,
        sharpe=sharpe,
        sortino=sortino,
        return_observations=len(returns),
        worst_trades_pct=tuple(sorted(t.return_pct for t in trades)[:3]),
        trade_return_percentiles=percentiles,
        fees_paid=result.fees_paid,
        caveats=tuple(caveats),
    )


def buy_and_hold(
    bars: Sequence[Bar], costs: CostModel, start: int, initial_equity: float = 10_000.0
) -> BacktestResult:
    """All equity bought at the open of bar ``start`` and sold at the last close, with the
    same costs as the strategy. ``start`` is the strategy's first possible entry."""
    n = len(bars)
    if not 0 <= start < n:
        return no_trade(n, costs, initial_equity)
    rate = costs.fee_rate
    fill = costs.buy(bars[start].open)
    notional = initial_equity / (1 + rate)
    quantity = notional / fill
    entry_fee = notional * rate
    exit_price = costs.sell(bars[-1].close)
    proceeds = quantity * exit_price
    exit_fee = proceeds * rate
    pnl = proceeds - exit_fee - initial_equity
    trade = Trade(
        entry_index=start,
        entry_time=bars[start].open_time,
        entry_price=fill,
        exit_index=n - 1,
        exit_time=bars[-1].open_time,
        exit_price=exit_price,
        quantity=quantity,
        fees=entry_fee + exit_fee,
        exit_reason="end_of_data",
        pnl=pnl,
        return_pct=pnl / initial_equity * 100,
        bars_held=n - start,
    )
    return BacktestResult(
        trades=(trade,),
        equity=tuple(
            initial_equity if i < start else quantity * b.close for i, b in enumerate(bars)
        ),
        in_position=tuple(i >= start for i in range(n)),
        initial_equity=initial_equity,
        final_equity=initial_equity + pnl,
        fees_paid=entry_fee + exit_fee,
        costs=costs,
        first_decision_index=max(start - 1, 0),
        skipped_entries=0,
    )


def no_trade(n: int, costs: CostModel, initial_equity: float = 10_000.0) -> BacktestResult:
    return BacktestResult(
        trades=(),
        equity=(initial_equity,) * n,
        in_position=(False,) * n,
        initial_equity=initial_equity,
        final_equity=initial_equity,
        fees_paid=0.0,
        costs=costs,
        first_decision_index=0,
        skipped_entries=0,
    )


def compare(result: BacktestResult, bars: Sequence[Bar], timeframe: str) -> Comparison:
    """The strategy's metrics beside both baselines over the same bars and costs."""
    check_bars(bars, timeframe)
    if len(bars) != len(result.equity):
        raise ValueError("the result was not computed on these bars")
    costs, start = result.costs, result.first_decision_index + 1
    strategy = compute_metrics(result, timeframe)
    held = compute_metrics(
        buy_and_hold(bars, costs, start, result.initial_equity), timeframe, "buy_and_hold"
    )
    flat = compute_metrics(no_trade(len(bars), costs, result.initial_equity), timeframe, "no_trade")
    return Comparison(
        strategy=strategy,
        buy_and_hold=held,
        no_trade=flat,
        costs=costs,
        beats_buy_and_hold=strategy.net_return_pct > held.net_return_pct,
        beats_no_trade=strategy.net_return_pct > 0,
        capacity=capacity(result, bars),
    )


def _max_drawdown(curve: Sequence[float]) -> tuple[float, int]:
    """Deepest fall from a previous high, in percent, and the longest time below a high."""
    peak, deepest, longest, below = curve[0], 0.0, 0, 0
    for value in curve:
        if value >= peak:
            peak, below = value, 0
        else:
            below += 1
            deepest = max(deepest, (peak - value) / peak * 100)
            longest = max(longest, below)
    return deepest, longest


def _percentiles(values: Sequence[float]) -> dict[int, float]:
    """Nearest-rank percentiles: each one is a value that actually occurred."""
    ordered = sorted(values)
    return {p: ordered[max(math.ceil(p / 100 * len(ordered)) - 1, 0)] for p in PERCENTILES}
