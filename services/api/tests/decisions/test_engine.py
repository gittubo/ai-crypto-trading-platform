"""The pure decision engine (ADR 0008 §4)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from app.contracts.intents import (
    EvidenceRef,
    NoTrade,
    SnapshotRef,
    StrategyRef,
    TradeIntent,
    parse_decision,
)
from app.decisions.engine import Context, DecisionPolicy, decide
from app.market_data.types import Candle, Interval
from app.quant.backtest import CostModel
from app.strategies.spec import StrategySpec
from tests.quant.test_backtest import above, below, make_spec

T0 = datetime(2024, 1, 1, tzinfo=UTC)
SNAP = SnapshotRef(snapshot_id=1, content_sha256="c" * 64)
REF = StrategyRef(strategy_id=3, version_number=2, spec_hash="a" * 64)
EVIDENCE = [EvidenceRef(kind="backtest_run", id=9)]


def candles(*closes: float, spread: float = 1.0) -> list[Candle]:
    out = []
    for i, c in enumerate(closes):
        p = Decimal(repr(c))
        s = Decimal(repr(spread))
        out.append(Candle(Interval.H1, T0 + timedelta(hours=i), p, p + s, p - s, p, Decimal(1)))
    return out


def run(
    spec: StrategySpec,
    window: list[Candle],
    *,
    costs: CostModel | None = None,
    policy: DecisionPolicy | None = None,
) -> TradeIntent | NoTrade:
    bar = window[-1].open_time
    ctx = Context(
        strategy=REF,
        spec=spec,
        instrument="BTC-USD",
        mode="paper",
        bar_open_time=bar,
        decided_at=bar + timedelta(hours=1, minutes=7),
    )
    args: dict[str, Any] = {"candles": window, "snapshot": SNAP, "costs": costs or CostModel()}
    if policy is not None:
        args["policy"] = policy
    return decide(ctx, evidence=EVIDENCE, **args)


def test_entry_proposes_an_open_with_stop_worst_price_and_provenance() -> None:
    d = run(make_spec(above(100)), candles(99, 101))
    assert isinstance(d, TradeIntent) and (d.action, d.side) == ("open_long", "buy")
    assert d.entry.reference_price == Decimal(101)
    assert d.entry.worst_price == Decimal("101.202")  # 2 x (5 + 5) bp above
    assert d.exit_policy is not None
    assert (d.exit_policy.stop_loss.distance_pct, d.exit_policy.stop_loss.indicative_price) == (
        Decimal(2),
        Decimal("98.98"),
    )
    assert d.exit_policy.take_profit is None and not d.exit_policy.exit_rule
    assert d.expected_costs.round_trip_bps == Decimal(40)
    assert d.market_snapshot == SNAP and d.evidence_refs == EVIDENCE
    assert d.proposed_risk_budget is not None and d.proposed_risk_budget.advisory
    assert d.data_as_of == T0 + timedelta(hours=2) and d.expires_at == T0 + timedelta(hours=3)
    assert d.invalidation_conditions[0] == "Price trades at or below the stop at 98.98."
    assert "Known failure mode: test" in d.invalidation_conditions
    assert d.ai_contribution is None
    # Deterministic, and survives the published JSON form.
    assert run(make_spec(above(100)), candles(99, 101)).content_hash() == d.content_hash()
    assert parse_decision(json.loads(d.canonical_json())) == d


def test_no_rule_gives_no_signal() -> None:
    d = run(make_spec(above(100)), candles(101, 99))
    assert isinstance(d, NoTrade) and d.reason == "no_signal"
    assert d.market_snapshot == SNAP and d.data_as_of == T0 + timedelta(hours=2)


def test_exit_rule_proposes_a_close_that_is_never_gated_by_costs() -> None:
    spec = make_spec(above(100), exit_when=below(100))
    pricey = CostModel(fee_bps=40, half_spread_bps=10, slippage_bps=10)  # 120 bp round trip
    d = run(spec, candles(101, 99), costs=pricey)
    assert isinstance(d, TradeIntent) and (d.action, d.side) == ("close_long", "sell")
    assert d.exit_policy is None and d.proposed_risk_budget is None
    assert d.entry.worst_price == Decimal("98.604")  # 2 x (10 + 10) bp below


def test_both_rules_conflict() -> None:
    d = run(make_spec(above(100), exit_when=above(50)), candles(99, 101))
    assert isinstance(d, NoTrade) and d.reason == "conflicting_signals"


def test_costs_above_policy_withhold_an_open() -> None:
    pricey = CostModel(fee_bps=30, half_spread_bps=10, slippage_bps=15)  # 110 bp
    d = run(make_spec(above(100)), candles(99, 101), costs=pricey)
    assert isinstance(d, NoTrade) and d.reason == "excessive_costs"
    assert "110 bps" in d.detail


@pytest.mark.parametrize(
    ("stop", "tp"),
    [
        ({"kind": "percent", "percent": "0.3"}, None),  # 1R = 30 bp < 2 x 40
        ({"kind": "percent", "percent": "2"}, {"kind": "percent", "percent": "0.5"}),
    ],
)
def test_too_little_reward_for_the_costs_is_insufficient_edge(
    stop: dict[str, Any], tp: dict[str, Any] | None
) -> None:
    d = run(make_spec(above(100), stop=stop, take_profit=tp), candles(99, 101))
    assert isinstance(d, NoTrade) and d.reason == "insufficient_edge"
    loose = DecisionPolicy(version="test", min_reward_to_cost=Decimal("0.5"))
    assert isinstance(
        run(make_spec(above(100), stop=stop, take_profit=tp), candles(99, 101), policy=loose),
        TradeIntent,
    )


def test_r_multiple_target_is_measured_from_the_stop() -> None:
    spec = make_spec(above(100), take_profit={"kind": "r_multiple", "multiple": "3"})
    d = run(spec, candles(99, 100.5))
    assert isinstance(d, TradeIntent) and d.exit_policy and d.exit_policy.take_profit
    assert d.exit_policy.take_profit.distance_pct == Decimal(6)
    assert d.exit_policy.take_profit.indicative_price == Decimal("106.53")


def test_atr_stop_uses_the_atr_at_the_decision_bar() -> None:
    spec = make_spec(above(50), stop={"kind": "atr_multiple", "period": 3, "multiple": "2"})
    d = run(spec, candles(100, 100, 100, 100))  # true range 2 each bar, ATR 2
    assert isinstance(d, TradeIntent) and d.exit_policy is not None
    assert d.exit_policy.stop_loss.kind == "atr_multiple"
    assert d.exit_policy.stop_loss.distance_pct == Decimal(4)
    assert d.exit_policy.stop_loss.indicative_price == Decimal(96)


def test_a_zero_atr_stop_is_invalid_data() -> None:
    spec = make_spec(above(50), stop={"kind": "atr_multiple", "period": 3, "multiple": "2"})
    d = run(spec, candles(100, 100, 100, 100, spread=0))
    assert isinstance(d, NoTrade) and d.reason == "invalid_data"


def test_a_window_that_misses_the_bar_or_the_warm_up_is_a_bug() -> None:
    spec = make_spec(above(50), stop={"kind": "atr_multiple", "period": 3, "multiple": "2"})
    window = candles(100, 100, 100, 100)
    ctx = Context(REF, spec, "BTC-USD", "paper", T0, T0 + timedelta(hours=1))
    with pytest.raises(ValueError, match="end at the decision bar"):
        decide(ctx, candles=window, snapshot=SNAP, costs=CostModel(), evidence=[])
    with pytest.raises(ValueError, match="need 4 bars"):
        run(spec, window[1:])
