"""Drift against the walk-forward expectation (ADR 0011 §6): pure functions."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from app.monitoring.drift import (
    Baseline,
    Drift,
    PaperTrade,
    baseline_from_run,
    crossing,
    drift_breaches,
    measure,
)
from app.monitoring.health import FillRow, VersionHealth, breaches, summarise, trades
from app.monitoring.policy import DriftPolicy, MonitoringPolicy
from app.monitoring.service import _crossing_bps
from tests.monitoring.test_health import example

T0 = datetime(2024, 1, 1, tzinfo=UTC)
HOUR = timedelta(hours=1)
COSTS = {"fee_bps": 10.0, "half_spread_bps": 5.0, "slippage_bps": 5.0}


def window(start: int, end: int, trades: int, expectancy: float | None) -> dict[str, Any]:
    return {"bars": [start, end], "strategy": {"trade_count": trades, "expectancy_pct": expectancy}}


def result(*tests: dict[str, Any] | None) -> dict[str, Any]:
    return {"walk_forward": {"folds": [{"train_end": 0, "chosen": None, "test": t} for t in tests]}}


def base(test_bars: int = 1000, test_trades: int = 50, expectancy: str | None = "1") -> Baseline:
    return Baseline(
        run_id=9,
        finished_at=T0,
        test_bars=test_bars,
        test_trades=test_trades,
        expectancy_pct=None if expectancy is None else Decimal(expectancy),
        round_trip_cost_bps=Decimal(40),
    )


def trade(hour: int, net: str, entry: str = "100", costs: str = "0.4") -> PaperTrade:
    return PaperTrade(T0 + hour * HOUR, Decimal(net), Decimal(entry), Decimal(costs))


def drift(
    sample: list[PaperTrade],
    baseline: Baseline | None = None,
    since: datetime | None = T0,
    now: datetime = T0 + 100 * HOUR + timedelta(minutes=5),
) -> Drift:
    return measure(
        baseline=base() if baseline is None else baseline,
        no_baseline=None,
        trades=sample,
        since=since,
        timeframe="1h",
        now=now,
    )


def rules(**over: Any) -> DriftPolicy:
    return DriftPolicy.model_validate({"min_trades": 5} | over)


def conditions(policy: DriftPolicy, d: Drift) -> list[str]:
    return [b.condition for b in drift_breaches(policy, d)]


def health(fills: list[FillRow], now: datetime, **kw: Any) -> VersionHealth:
    return summarise(
        version_id=7,
        strategy_id=3,
        version_number=1,
        state="paper_trading",
        timeframe="1h",
        held=False,
        fills=fills,
        decisions=[],
        marks={},
        active_since=T0,
        now=now,
        paper_since=T0,
        baseline=base(),
        **kw,
    )


# -- the baseline ------------------------------------------------------------------------------


def test_the_baseline_weights_each_test_window_by_its_trades() -> None:
    folds = result(
        window(100, 200, 10, 2.0), None, window(200, 400, 30, -1.0), window(400, 500, 0, None)
    )
    b = baseline_from_run(9, T0, folds, COSTS)
    assert (b.test_bars, b.test_trades) == (400, 40)
    assert b.expectancy_pct == Decimal("-0.25")  # (10 * 2 + 30 * -1) / 40
    assert b.round_trip_cost_bps == Decimal(40)  # fee, half spread and slippage, both sides


def test_a_baseline_with_no_trades_has_no_expectancy() -> None:
    b = baseline_from_run(9, T0, result(window(0, 50, 0, None)), COSTS)
    assert (b.test_trades, b.expectancy_pct) == (0, None)


# -- the paper sample --------------------------------------------------------------------------


def test_spread_and_slippage_are_recovered_from_a_crossed_price() -> None:
    # A buy at a reference of 100 crossed by 10 bps paid 100.1; a sale received 99.9.
    assert crossing("buy", Decimal(2), Decimal("100.1"), Decimal(10)) == Decimal("0.2")
    assert crossing("sell", Decimal(2), Decimal("99.9"), Decimal(10)) == Decimal("0.2")
    assert crossing("sell", Decimal(2), Decimal("99.9"), Decimal(0)) == 0


def test_a_trade_carries_what_its_entry_cost_and_every_cost_it_paid() -> None:
    fills = [
        FillRow("X", "buy", Decimal(1), Decimal("100.1"), Decimal("0.1"), T0, Decimal(10)),
        FillRow("X", "sell", Decimal(1), Decimal(110), Decimal("0.11"), T0 + HOUR),  # a limit
    ]
    (t,) = trades(fills)
    assert t.entry_cost == Decimal("100.2")
    assert t.costs == Decimal("0.31")  # both fees and the entry's crossing


def test_the_sample_starts_at_since_and_is_set_against_the_baseline() -> None:
    sample = [trade(1, "5"), trade(30, "1", costs="0.5"), trade(60, "-2", costs="0.3")]
    d = drift(sample, since=T0 + 2 * HOUR)
    assert (d.paper_bars, d.paper_trades) == (98, 2)
    assert d.expected_trades == Decimal("4.9")  # 50 trades in 1000 bars expects 4.9 in 98
    assert d.expected_per_100_bars == Decimal(5)
    assert d.trades_per_100_bars == Decimal("2.0408")
    assert d.expectancy_pct == Decimal("-0.5")  # (1% - 2%) / 2
    assert d.cost_bps == Decimal(40)  # (50 + 30) / 2 bps of entry
    assert (d.expected_expectancy_pct, d.modelled_cost_bps) == (Decimal(1), Decimal(40))


def test_a_version_never_in_paper_trading_counts_nothing() -> None:
    d = drift([trade(1, "5")], since=None)
    assert (d.paper_bars, d.paper_trades, d.expectancy_pct) == (0, 0, None)


# -- verdicts ----------------------------------------------------------------------------------


def test_no_expectancy_or_cost_verdict_below_the_minimum_sample() -> None:
    policy = rules(hold_at_expectancy_shortfall_pct="1", hold_at_cost_excess_bps="5")
    losing = [trade(h, "-10", costs="2") for h in range(1, 5)]
    assert conditions(policy, drift(losing)) == []
    five = [*losing, trade(5, "-10", costs="2")]
    assert conditions(policy, drift(five)) == ["drift_expectancy", "drift_cost"]


def test_expectancy_and_cost_breach_once_they_reach_the_threshold() -> None:
    sample = [trade(h, "0", costs="0.45") for h in range(1, 6)]  # 0% and 45 bps
    at = rules(hold_at_expectancy_shortfall_pct="1", hold_at_cost_excess_bps="5")
    found = drift_breaches(at, drift(sample))
    assert [(b.condition, b.measured, b.threshold) for b in found] == [
        ("drift_expectancy", "1.0000", "1"),
        ("drift_cost", "5.0000", "5"),
    ]
    assert "5 paper trades over 100 bars" in found[0].detail
    below = rules(hold_at_expectancy_shortfall_pct="1.0001", hold_at_cost_excess_bps="5.01")
    assert conditions(below, drift(sample)) == []


def test_a_version_that_stopped_trading_is_judged_on_what_was_expected() -> None:
    at = rules(hold_at_frequency_ratio="2")
    # 50 per 1000 bars expects 5 in 100: enough to judge, and none happened.
    found = drift_breaches(at, drift([]))
    assert [(b.condition, b.measured) for b in found] == [("drift_frequency", "unbounded")]
    # Over 60 bars only 3 were expected and none happened: too small a sample.
    assert conditions(at, drift([], now=T0 + 60 * HOUR + timedelta(minutes=5))) == []


@pytest.mark.parametrize(("count", "breached"), [(2, True), (3, False), (9, False), (10, True)])
def test_frequency_breaches_by_the_ratio_either_way(count: int, breached: bool) -> None:
    sample = [trade(h, "1") for h in range(1, count + 1)]
    # 5 expected: the ratio is 2.5 at 2 trades, 1.67 at 3, 1.8 at 9 and 2 at 10.
    at = rules(min_trades=2, hold_at_frequency_ratio="2")
    assert (conditions(at, drift(sample)) == ["drift_frequency"]) is breached


def test_without_a_baseline_or_a_threshold_nothing_breaches() -> None:
    losing = [trade(h, "-10", costs="9") for h in range(1, 20)]
    none = measure(
        baseline=None, no_baseline="none", trades=losing, since=T0, timeframe="1h", now=T0
    )
    every = rules(
        hold_at_expectancy_shortfall_pct="1",
        hold_at_frequency_ratio="2",
        hold_at_cost_excess_bps="1",
    )
    assert conditions(every, none) == []
    assert conditions(rules(), drift(losing)) == []


# -- in the health and the policy --------------------------------------------------------------


def test_drift_is_measured_from_the_later_of_paper_entry_and_release() -> None:
    fills = []
    for h in (1, 4):
        fills += [
            FillRow("X", "buy", Decimal(1), Decimal(100), Decimal(0), T0 + h * HOUR),
            FillRow("X", "sell", Decimal(1), Decimal(90), Decimal(0), T0 + (h + 1) * HOUR),
        ]
    now = T0 + 10 * HOUR
    first = health(fills, now).drift
    assert first is not None and (first.since, first.paper_trades) == (T0, 2)
    released = T0 + 3 * HOUR
    later = health(fills, now, since=released).drift
    assert later is not None and (later.since, later.paper_trades) == (released, 1)


def test_drift_breaches_join_the_policy_breaches() -> None:
    policy = MonitoringPolicy.model_validate(
        example(
            hold_at_version_drawdown="1000000",
            hold_at_consecutive_losses=100,
            hold_at_consecutive_data_no_trades=1000,
            hold_at_decision_gap_bars=1000,
            drift={"min_trades": 1, "hold_at_frequency_ratio": "2"},
        )
    )
    h = health([], T0 + 100 * HOUR)
    assert [b.condition for b in breaches(policy, h)] == ["drift_frequency"]


@pytest.mark.parametrize(
    ("contract", "absent"),
    [("1", {"drift", "max_strategy_drawdown_pct"}), ("2", {"max_strategy_drawdown_pct"})],
)
def test_older_contracts_still_load_with_their_original_hash(
    contract: str, absent: set[str]
) -> None:
    body = {k: v for k, v in example(contract_version=contract).items() if k not in absent}
    if "drift" in body:
        # A stored drift section spells out every threshold, unset ones as null.
        unset = dict.fromkeys(
            (
                "hold_at_expectancy_shortfall_pct",
                "hold_at_frequency_ratio",
                "hold_at_cost_excess_bps",
            )
        )
        body["drift"] = unset | body["drift"]
    old = MonitoringPolicy.model_validate(body)
    assert old.max_strategy_drawdown_pct is None and old.body() == body
    # What was hashed when published: the canonical JSON of the body as published.
    published = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    assert old.content_hash() == hashlib.sha256(published.encode()).hexdigest()


def test_only_market_and_stop_fills_carry_spread_and_slippage() -> None:
    costs = {"fee_bps": "10", "half_spread_bps": "5", "slippage_bps": "3"}
    assert _crossing_bps("market", costs) == Decimal(8)
    assert _crossing_bps("stop", costs) == Decimal(8)
    assert _crossing_bps("limit", costs) == 0
