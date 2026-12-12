"""Drift (ADR 0011 §6): a version's paper results against the walk-forward expectation it
was promoted on. Pure functions: no database, network or model.

The expectation comes from the walk-forward test windows of the version's newest
successful backtest finished before it entered paper trading, the run whose evidence the
promotion rested on:

- trade frequency: trades over test bars;
- expectancy per trade: the mean net return per trade, in percent of what the entry cost
  (fee included), weighted by each window's trades;
- cost per trade: the backtest's modelled round trip, fee, half spread and slippage on
  both sides, in basis points of what the entry cost. A take profit fills as a limit
  without spread or slippage, so this is the most a modelled trade costs.

The paper side is measured the same way from the version's fills, since it entered paper
trading or since the owner's newest release, whichever is later. A paper fill's spread and
slippage are recovered from its price and the order's cost model; a limit fill has none.

Every comparison states its sample. Below the policy's ``min_trades`` there is no verdict:
for expectancy and cost, on the paper trades; for frequency, unless the baseline expected
at least that many trades over the same bars, so a version that stopped trading is still
judged. An observed difference is an association, not a shown cause.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, Final

from app.market_data.types import Interval, floor_to_interval
from app.monitoring.policy import Condition, DriftPolicy

BASIS: Final = "simulated (paper) against backtest (walk-forward test windows)"
HUNDRED: Final = Decimal(100)
BPS: Final = Decimal(10_000)
ZERO: Final = Decimal(0)
PLACES: Final = Decimal("0.0001")


@dataclass(frozen=True)
class Baseline:
    run_id: int
    finished_at: datetime
    test_bars: int
    test_trades: int
    expectancy_pct: Decimal | None  # None: no test window traded
    round_trip_cost_bps: Decimal


@dataclass(frozen=True)
class PaperTrade:
    closed_at: datetime
    net: Decimal  # after fees
    entry_cost: Decimal  # what the entry paid, fees included
    costs: Decimal  # fees plus spread and slippage, both sides


@dataclass(frozen=True)
class Drift:
    baseline: Baseline | None
    no_baseline: str | None  # why there is none
    since: datetime | None  # paper trading entered, or the owner's newest release
    paper_bars: int
    paper_trades: int
    expected_trades: Decimal | None
    trades_per_100_bars: Decimal
    expected_per_100_bars: Decimal | None
    expectancy_pct: Decimal | None
    expected_expectancy_pct: Decimal | None
    cost_bps: Decimal | None
    modelled_cost_bps: Decimal | None
    basis: str = BASIS


@dataclass(frozen=True)
class DriftBreach:
    condition: Condition
    measured: str
    threshold: str
    detail: str


def _dec(value: Any) -> Decimal:
    return Decimal(str(value))


def baseline_from_run(
    run_id: int, finished_at: datetime, result: Mapping[str, Any], costs: Mapping[str, Any]
) -> Baseline:
    """The expectation in a stored backtest result (``run_result``) and its cost model."""
    tests = [f["test"] for f in result["walk_forward"]["folds"] if f.get("test") is not None]
    bars = sum(int(t["bars"][1]) - int(t["bars"][0]) for t in tests)
    trades = 0
    weighted = ZERO
    for t in tests:
        count = int(t["strategy"]["trade_count"])
        if count and t["strategy"]["expectancy_pct"] is not None:
            trades += count
            weighted += _dec(t["strategy"]["expectancy_pct"]) * count
    per_side = sum((_dec(costs[k]) for k in ("fee_bps", "half_spread_bps", "slippage_bps")), ZERO)
    return Baseline(
        run_id=run_id,
        finished_at=finished_at,
        test_bars=bars,
        test_trades=trades,
        expectancy_pct=(weighted / trades).quantize(PLACES) if trades else None,
        round_trip_cost_bps=2 * per_side,
    )


def crossing(side: str, quantity: Decimal, price: Decimal, crossing_bps: Decimal) -> Decimal:
    """The spread and slippage in a fill whose ``price`` was crossed by ``crossing_bps``
    from the reference: a buy paid ``ref * (1 + c)``, a sale received ``ref * (1 - c)``."""
    c = crossing_bps / BPS
    if c == 0:
        return ZERO
    if side == "buy":
        return quantity * price * c / (1 + c)
    return quantity * price * c / (1 - c)


def measure(
    *,
    baseline: Baseline | None,
    no_baseline: str | None,
    trades: Sequence[PaperTrade],
    since: datetime | None,
    timeframe: str,
    now: datetime,
) -> Drift:
    """The paper sample since ``since`` set against ``baseline``. ``trades`` in close
    order. Without ``since`` (the version never entered paper trading) nothing is counted."""
    interval = Interval(timeframe)
    sample = [t for t in trades if since is not None and t.closed_at >= since]
    bars = 0
    if since is not None:
        newest_closed = floor_to_interval(now, interval)
        bars = max(0, (newest_closed - floor_to_interval(since, interval)) // interval.delta)
    count = len(sample)
    per_100 = (Decimal(count) * HUNDRED / bars).quantize(PLACES) if bars else ZERO
    expected = expected_per_100 = None
    if baseline is not None and baseline.test_bars:
        frequency = Decimal(baseline.test_trades) / baseline.test_bars
        expected = (frequency * bars).quantize(PLACES)
        expected_per_100 = (frequency * HUNDRED).quantize(PLACES)
    expectancy = cost = None
    if count and all(t.entry_cost > 0 for t in sample):
        expectancy = (sum((t.net / t.entry_cost for t in sample), ZERO) / count * HUNDRED).quantize(
            PLACES
        )
        cost = (sum((t.costs / t.entry_cost for t in sample), ZERO) / count * BPS).quantize(PLACES)
    return Drift(
        baseline=baseline,
        no_baseline=no_baseline,
        since=since,
        paper_bars=bars,
        paper_trades=count,
        expected_trades=expected,
        trades_per_100_bars=per_100,
        expected_per_100_bars=expected_per_100,
        expectancy_pct=expectancy,
        expected_expectancy_pct=baseline.expectancy_pct if baseline else None,
        cost_bps=cost,
        modelled_cost_bps=baseline.round_trip_cost_bps if baseline else None,
    )


def _sample(drift: Drift) -> str:
    return f"{drift.paper_trades} paper trades over {drift.paper_bars} bars"


def drift_breaches(policy: DriftPolicy, drift: Drift) -> list[DriftBreach]:
    """The drift conditions of ``policy`` that ``drift`` has reached. No baseline, or a
    sample below ``min_trades``, gives no verdict and so no breach."""
    if drift.baseline is None:
        return []
    found: list[DriftBreach] = []
    enough = drift.paper_trades >= policy.min_trades
    shortfall_at = policy.hold_at_expectancy_shortfall_pct
    if (
        shortfall_at is not None
        and enough
        and drift.expectancy_pct is not None
        and drift.expected_expectancy_pct is not None
    ):
        shortfall = drift.expected_expectancy_pct - drift.expectancy_pct
        if shortfall >= shortfall_at:
            found.append(
                DriftBreach(
                    "drift_expectancy",
                    str(shortfall),
                    str(shortfall_at),
                    f"paper expectancy {drift.expectancy_pct}% per trade is {shortfall} "
                    f"points below the walk-forward {drift.expected_expectancy_pct}% "
                    f"({_sample(drift)})",
                )
            )
    ratio_at = policy.hold_at_frequency_ratio
    expected = drift.expected_trades
    if (
        ratio_at is not None
        and expected is not None
        and max(Decimal(drift.paper_trades), expected) >= policy.min_trades
    ):
        low, high = sorted((Decimal(drift.paper_trades), expected))
        if low == 0 or high / low >= ratio_at:
            measured = "unbounded" if low == 0 else str((high / low).quantize(PLACES))
            found.append(
                DriftBreach(
                    "drift_frequency",
                    measured,
                    str(ratio_at),
                    f"{drift.paper_trades} paper trades where the walk-forward rate "
                    f"expects {expected} over {drift.paper_bars} bars",
                )
            )
    excess_at = policy.hold_at_cost_excess_bps
    if (
        excess_at is not None
        and enough
        and drift.cost_bps is not None
        and drift.modelled_cost_bps is not None
    ):
        excess = drift.cost_bps - drift.modelled_cost_bps
        if excess >= excess_at:
            found.append(
                DriftBreach(
                    "drift_cost",
                    str(excess),
                    str(excess_at),
                    f"paper costs {drift.cost_bps} bps per trade, {excess} above the "
                    f"modelled round trip of {drift.modelled_cost_bps} ({_sample(drift)})",
                )
            )
    return found
