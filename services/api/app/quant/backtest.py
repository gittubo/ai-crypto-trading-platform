"""Event-driven backtest of one spec on one instrument (ADR 0007 §2).

Timing, which is what keeps the future out of every decision:

1. At the **close** of bar *i* the rules are evaluated on bars ``0..i`` only.
2. An order decided there fills at the **open** of bar *i + 1*, never at the close it was
   decided on.
3. During bar *i + 1* the position's stop and take-profit can fill.

Fills are deliberately conservative (A9): market orders pay half the spread plus
slippage and the taker fee; a stop fills at its level less those costs, or at the open
when the price gaps through it; a take-profit fills only when the price trades beyond it,
never at a touch; and if one bar reaches both, the stop is assumed to have filled first.
A position still open after the last bar is closed at its close, with costs.

Long only, one position at a time, sized by the spec's fixed fraction of equity and
never leveraged. Prices and equity are floats: IEEE arithmetic is deterministic, so a
result reproduces exactly from the same inputs. Sizing of real orders (M6) uses Decimal.
"""

from __future__ import annotations

import itertools
import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Final, Literal

from app.strategies.evaluate import Bar, evaluate, series
from app.strategies.spec import Atr, AtrDistance, PercentDistance, RiskMultiple, StrategySpec

TIMEFRAME_SECONDS: Final = {"5m": 300, "15m": 900, "1h": 3600, "4h": 14_400, "1d": 86_400}
MAX_COST_BPS: Final = 500.0

ExitReason = Literal["stop_loss", "take_profit", "exit_rule", "max_holding", "end_of_data"]


@dataclass(frozen=True, slots=True)
class CostModel:
    """Trading costs in basis points (1 bp = 0.01%). Every run records the model it used.

    The defaults are deliberately pessimistic for liquid spot pairs: a 0.10% taker fee
    each side, a 0.05% half-spread and 0.05% slippage, so a round trip costs about 0.40%.
    """

    fee_bps: float = 10.0
    half_spread_bps: float = 5.0
    slippage_bps: float = 5.0

    def __post_init__(self) -> None:
        for name in ("fee_bps", "half_spread_bps", "slippage_bps"):
            value = getattr(self, name)
            if not (math.isfinite(value) and 0 <= value <= MAX_COST_BPS):
                raise ValueError(f"{name} must be between 0 and {MAX_COST_BPS:g}")

    @property
    def fee_rate(self) -> float:
        return self.fee_bps / 10_000

    def buy(self, price: float) -> float:
        """What a market buy at ``price`` actually pays per unit, before the fee."""
        return price * (1 + (self.half_spread_bps + self.slippage_bps) / 10_000)

    def sell(self, price: float) -> float:
        """What a market or stop sell at ``price`` actually receives per unit, before the fee."""
        return price * (1 - (self.half_spread_bps + self.slippage_bps) / 10_000)


@dataclass(frozen=True, slots=True)
class Trade:
    entry_index: int
    entry_time: datetime
    entry_price: float  # the fill, costs included; fees are separate
    exit_index: int
    exit_time: datetime
    exit_price: float
    quantity: float
    fees: float  # both sides
    exit_reason: ExitReason
    pnl: float  # net of every cost
    return_pct: float  # pnl over what the entry cost, fee included
    bars_held: int


@dataclass(frozen=True, slots=True)
class BacktestResult:
    """A simulated result. Never evidence on its own: see ADR 0007 on validation."""

    trades: tuple[Trade, ...]
    equity: tuple[float, ...]  # marked at each bar's close, before any exit costs
    in_position: tuple[bool, ...]  # holding at each bar's close
    initial_equity: float
    final_equity: float  # after closing any open position, with costs
    fees_paid: float
    costs: CostModel
    first_decision_index: int  # the spec's warm-up: no decision is taken before it
    skipped_entries: int  # entries refused because the stop would be at or below zero
    label: Literal["backtest"] = field(default="backtest")


@dataclass(slots=True)
class _Position:
    entry_index: int
    entry_price: float
    quantity: float
    cost: float  # notional plus entry fee
    entry_fee: float
    stop: float
    target: float | None


def check_bars(bars: Sequence[Bar], timeframe: str) -> None:
    """Refuse data a backtest cannot be trusted on: gaps, disorder, or impossible candles."""
    if not bars:
        raise ValueError("no bars")
    step = TIMEFRAME_SECONDS[timeframe]
    for prev, cur in itertools.pairwise(bars):
        if (cur.open_time - prev.open_time).total_seconds() != step:
            raise ValueError(f"bars are not contiguous {timeframe} candles at {cur.open_time}")
    for b in bars:
        prices = (b.open, b.high, b.low, b.close)
        if not all(math.isfinite(p) and p > 0 for p in prices):
            raise ValueError(f"non-positive or non-finite price at {b.open_time}")
        if b.high < max(b.open, b.close) or b.low > min(b.open, b.close):
            raise ValueError(f"high/low do not contain open/close at {b.open_time}")


def run_backtest(
    spec: StrategySpec,
    bars: Sequence[Bar],
    costs: CostModel | None = None,
    initial_equity: float = 10_000.0,
) -> BacktestResult:
    if not spec.is_executable:
        raise ValueError("the spec has open questions and cannot be backtested")
    if not (math.isfinite(initial_equity) and initial_equity > 0):
        raise ValueError("initial equity must be positive")
    costs = costs or CostModel()
    check_bars(bars, spec.market.timeframe)
    signals = evaluate(spec, bars)
    stop_atr = _atr(spec.exit.stop_loss, bars)
    target_atr = _atr(spec.exit.take_profit, bars)
    fraction = float(spec.sizing.fraction)
    rate = costs.fee_rate
    n = len(bars)
    warmup = spec.warmup_bars

    cash = initial_equity
    position: _Position | None = None
    pending_entry = False
    pending_exit: ExitReason | None = None
    trades: list[Trade] = []
    equity: list[float] = []
    holding: list[bool] = []
    fees_paid = 0.0
    skipped = 0

    def close(i: int, unit_price: float, reason: ExitReason) -> None:
        nonlocal cash, position, fees_paid
        assert position is not None  # noqa: S101 - internal invariant
        proceeds = position.quantity * unit_price
        fee = proceeds * rate
        cash += proceeds - fee
        fees_paid += fee
        pnl = proceeds - fee - position.cost
        trades.append(
            Trade(
                entry_index=position.entry_index,
                entry_time=bars[position.entry_index].open_time,
                entry_price=position.entry_price,
                exit_index=i,
                exit_time=bars[i].open_time,
                exit_price=unit_price,
                quantity=position.quantity,
                fees=position.entry_fee + fee,
                exit_reason=reason,
                pnl=pnl,
                return_pct=pnl / position.cost * 100,
                bars_held=i - position.entry_index + 1,
            )
        )
        position = None

    for i, bar in enumerate(bars):
        # 1. Orders decided at the previous close fill at this open.
        if position is not None and pending_exit is not None:
            close(i, costs.sell(bar.open), pending_exit)
        elif position is None and pending_entry:
            fill = costs.buy(bar.open)
            stop_distance = _distance(spec.exit.stop_loss, fill, stop_atr, i - 1, None)
            if stop_distance >= fill:
                skipped += 1
            else:
                notional = cash * fraction / (1 + rate)
                fee = notional * rate
                cash -= notional + fee
                fees_paid += fee
                target = None
                if spec.exit.take_profit is not None:
                    target = fill + _distance(
                        spec.exit.take_profit, fill, target_atr, i - 1, stop_distance
                    )
                position = _Position(
                    entry_index=i,
                    entry_price=fill,
                    quantity=notional / fill,
                    cost=notional + fee,
                    entry_fee=fee,
                    stop=fill - stop_distance,
                    target=target,
                )
        pending_entry, pending_exit = False, None

        # 2. Resting stop and take-profit during the bar; the stop is assumed first.
        if position is not None:
            if bar.open <= position.stop:
                close(i, costs.sell(bar.open), "stop_loss")  # gapped through the stop
            elif bar.low <= position.stop:
                close(i, costs.sell(position.stop), "stop_loss")
            elif position.target is not None and bar.high > position.target:
                close(i, position.target, "take_profit")  # a limit: needs a trade-through

        # 3. Decisions at this close, on bars 0..i only. None on the last bar: it has no
        #    next open to fill at.
        if warmup <= i < n - 1:
            if position is not None:
                held = i - position.entry_index + 1
                if signals.exit[i]:
                    pending_exit = "exit_rule"
                elif spec.exit.max_holding_bars is not None and held >= spec.exit.max_holding_bars:
                    pending_exit = "max_holding"
            elif signals.entry[i]:
                pending_entry = True

        equity.append(cash + (position.quantity * bar.close if position else 0.0))
        holding.append(position is not None)

    if position is not None:
        close(n - 1, costs.sell(bars[-1].close), "end_of_data")

    return BacktestResult(
        trades=tuple(trades),
        equity=tuple(equity),
        in_position=tuple(holding),
        initial_equity=initial_equity,
        final_equity=cash,
        fees_paid=fees_paid,
        costs=costs,
        first_decision_index=warmup,
        skipped_entries=skipped,
    )


def _atr(
    distance: PercentDistance | AtrDistance | RiskMultiple | None, bars: Sequence[Bar]
) -> list[float | None]:
    if isinstance(distance, AtrDistance):
        return series(Atr(kind="atr", period=distance.period), bars)
    return []


def _distance(
    rule: PercentDistance | AtrDistance | RiskMultiple,
    fill: float,
    atr: list[float | None],
    decided_at: int,
    stop_distance: float | None,
) -> float:
    """A price distance from the fill. An ATR distance uses the ATR known at the decision,
    never one that includes the fill bar."""
    match rule:
        case PercentDistance():
            return fill * float(rule.percent) / 100
        case AtrDistance():
            value = atr[decided_at]
            if value is None:  # pragma: no cover - warm-up covers the ATR period
                raise ValueError("ATR not available at the decision bar")
            return value * float(rule.multiple)
        case RiskMultiple():
            assert stop_distance is not None  # noqa: S101 - only valid for take-profit
            return stop_distance * float(rule.multiple)
    raise TypeError(type(rule))  # pragma: no cover
