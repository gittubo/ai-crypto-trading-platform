"""Trade decision contract v1 (ADR 0008 §1): proposals only, tied to their bar and their
sources, never carrying a quantity, and never live."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator
from pydantic import BaseModel, ValidationError

from app.contracts.intents import (
    NoTrade,
    TradeIntent,
    decision_key,
    json_schema_text,
    parse_decision,
)

BAR = datetime(2024, 1, 1, 10, tzinfo=UTC)
HASH = "a" * 64


def _key(**over: Any) -> str:
    args: dict[str, Any] = {
        "strategy_id": 7,
        "version_number": 2,
        "instrument": "BTC-USD",
        "timeframe": "1h",
        "bar_open_time": BAR,
        "mode": "paper",
    }
    args.update(over)
    return decision_key(**args)


def _common(**over: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "contract_version": "1",
        "mode": "paper",
        "decision_key": _key(),
        "strategy": {"strategy_id": 7, "version_number": 2, "spec_hash": HASH},
        "instrument": "BTC-USD",
        "market_type": "spot",
        "timeframe": "1h",
        "bar_open_time": BAR.isoformat(),
        "decided_at": (BAR + timedelta(hours=1, seconds=5)).isoformat(),
    }
    data.update(over)
    return data


def open_long(**over: Any) -> dict[str, Any]:
    data = _common(
        kind="trade_intent",
        action="open_long",
        side="buy",
        entry={"order": "market_next_open", "reference_price": "100", "worst_price": "100.5"},
        exit_policy={
            "stop_loss": {"kind": "percent", "distance_pct": "2", "indicative_price": "98"},
            "take_profit": {"kind": "r_multiple", "distance_pct": "4", "indicative_price": "104"},
            "exit_rule": False,
            "max_holding_bars": 24,
        },
        data_as_of=(BAR + timedelta(hours=1)).isoformat(),
        expires_at=(BAR + timedelta(hours=2)).isoformat(),
        market_snapshot={"snapshot_id": 3, "content_sha256": "b" * 64},
        thesis="The entry rule of SMA cross v2 was true at the bar's close.",
        invalidation_conditions=["Price trades through the stop at 98."],
        evidence_refs=[{"kind": "backtest_run", "id": 11}],
        proposed_risk_budget={"basis": "spec_sizing_fraction", "fraction": "0.5", "advisory": True},
        expected_costs={
            "fee_bps": "10",
            "half_spread_bps": "5",
            "slippage_bps": "5",
            "round_trip_bps": "40",
        },
        expected_holding_bars=24,
        ai_contribution=None,
    )
    data.update(over)
    return data


def close_long(**over: Any) -> dict[str, Any]:
    data = open_long(
        action="close_long",
        side="sell",
        entry={"order": "market_next_open", "reference_price": "100", "worst_price": "99.5"},
        exit_policy=None,
        proposed_risk_budget=None,
        expected_holding_bars=None,
    )
    data.update(over)
    return data


def no_trade(**over: Any) -> dict[str, Any]:
    data = _common(
        kind="no_trade",
        reason="stale_data",
        detail="1h candles stale: newest closed 9000s ago",
        data_as_of=None,
        market_snapshot=None,
    )
    data.update(over)
    return data


def _refused(data: dict[str, Any], match: str) -> None:
    with pytest.raises(ValidationError, match=match):
        parse_decision(data)


def test_the_three_shapes_validate_and_round_trip() -> None:
    for data, cls in (
        (open_long(), TradeIntent),
        (close_long(), TradeIntent),
        (no_trade(), NoTrade),
    ):
        decision = parse_decision(data)
        assert isinstance(decision, cls)
        again = parse_decision(json.loads(decision.canonical_json()))
        assert again == decision and again.content_hash() == decision.content_hash()


def test_equal_meaning_hashes_equally() -> None:
    a = parse_decision(open_long())
    entry = {"order": "market_next_open", "reference_price": "100.00", "worst_price": "1005E-1"}
    b = parse_decision(open_long(entry=entry))
    assert a.content_hash() == b.content_hash()


def _field_names(model: type[BaseModel]) -> set[str]:
    names: set[str] = set()
    for name, info in model.model_fields.items():
        names.add(name)
        for arg in getattr(info.annotation, "__args__", (info.annotation,)):
            if isinstance(arg, type) and issubclass(arg, BaseModel):
                names |= _field_names(arg)
    return names


@pytest.mark.parametrize("field", ["quantity", "size", "leverage", "risk_pct", "notional"])
def test_no_decision_carries_or_accepts_a_quantity(field: str) -> None:
    for model in (TradeIntent, NoTrade):
        assert not {n for n in _field_names(model) if field in n}, model
    _refused(open_long(**{field: "1"}), "Extra inputs")
    entry = {**open_long()["entry"], field: "1"}
    _refused(open_long(entry=entry), "Extra inputs")


def test_live_mode_does_not_exist_in_v1() -> None:
    _refused(open_long(mode="live", decision_key=_key(mode="live")), "mode")
    _refused(no_trade(mode="live", decision_key=_key(mode="live")), "mode")


def test_the_key_is_the_bar_and_mode_and_must_match() -> None:
    assert _key() != _key(mode="research")
    assert _key() != _key(bar_open_time=BAR + timedelta(hours=1))
    assert _key() != _key(version_number=3)
    _refused(open_long(decision_key=_key(mode="research")), "decision_key")
    _refused(no_trade(decision_key="f" * 64), "decision_key")


def test_bars_are_on_their_timeframe_boundary_and_in_utc() -> None:
    off = BAR + timedelta(minutes=30)
    _refused(
        no_trade(bar_open_time=off.isoformat(), decision_key=_key(bar_open_time=off)), "boundary"
    )
    _refused(no_trade(bar_open_time="2024-01-01T10:00:00"), "UTC")
    plus_one = BAR.astimezone(timezone(timedelta(hours=1))).isoformat()
    _refused(no_trade(bar_open_time=plus_one), "UTC")


def test_an_intent_lives_only_between_its_bar_close_and_the_next() -> None:
    close = BAR + timedelta(hours=1)
    _refused(open_long(decided_at=(close - timedelta(seconds=1)).isoformat()), "decided after")
    _refused(open_long(decided_at=(close + timedelta(hours=1)).isoformat()), "expires")
    _refused(open_long(data_as_of=BAR.isoformat()), "data_as_of")
    _refused(open_long(expires_at=(close + timedelta(hours=3)).isoformat()), "expires_at")
    assert parse_decision(open_long(decided_at=close.isoformat()))


def test_an_open_needs_a_stop_below_and_a_target_above() -> None:
    ep = open_long()["exit_policy"]
    _refused(open_long(side="sell"), "open_long is a buy")
    _refused(open_long(exit_policy=None), "exit policy")
    _refused(open_long(proposed_risk_budget=None), "risk budget")
    stop_high = {**ep, "stop_loss": {**ep["stop_loss"], "indicative_price": "100"}}
    _refused(open_long(exit_policy=stop_high), "stop must sit below")
    tp_low = {**ep, "take_profit": {**ep["take_profit"], "indicative_price": "99"}}
    _refused(open_long(exit_policy=tp_low), "take-profit must sit above")
    no_stop = {k: v for k, v in ep.items() if k != "stop_loss"}
    _refused(open_long(exit_policy=no_stop), "stop_loss")
    cheap = {"order": "market_next_open", "reference_price": "100", "worst_price": "99"}
    _refused(open_long(entry=cheap), "worst price")
    far = {**ep["take_profit"], "distance_pct": "150", "indicative_price": "250"}
    assert parse_decision(open_long(exit_policy={**ep, "take_profit": far}))
    whole = {**ep["stop_loss"], "distance_pct": "100"}
    _refused(open_long(exit_policy={**ep, "stop_loss": whole}), "less than 100%")
    r_stop = {**ep["stop_loss"], "kind": "r_multiple"}
    _refused(open_long(exit_policy={**ep, "stop_loss": r_stop}), "never an R multiple")
    rb = open_long()["proposed_risk_budget"]
    _refused(open_long(proposed_risk_budget={**rb, "advisory": False}), "advisory")
    _refused(open_long(proposed_risk_budget={**rb, "fraction": "1.5"}), "fraction")


def test_a_close_carries_no_exit_policy_and_never_sells_above_its_floor() -> None:
    _refused(close_long(side="buy"), "close_long is a sell")
    _refused(close_long(exit_policy=open_long()["exit_policy"]), "carries no exit policy")
    high = {"order": "market_next_open", "reference_price": "100", "worst_price": "101"}
    _refused(close_long(entry=high), "worst price")


def test_costs_must_add_up_and_stay_bounded() -> None:
    costs = open_long()["expected_costs"]
    _refused(open_long(expected_costs={**costs, "round_trip_bps": "20"}), "round_trip_bps")
    _refused(open_long(expected_costs={**costs, "fee_bps": "-1"}), "fee_bps")
    _refused(open_long(expected_costs={**costs, "fee_bps": "NaN"}), "finite")


def test_a_no_trade_names_a_known_reason_and_never_postdates_its_data() -> None:
    _refused(no_trade(reason="feels_bearish"), "reason")
    _refused(no_trade(decided_at=(BAR - timedelta(seconds=1)).isoformat()), "precede")
    later = (BAR + timedelta(hours=3)).isoformat()
    _refused(no_trade(data_as_of=later), "data_as_of")
    _refused(no_trade(detail=""), "detail")


def test_published_json_schema_matches_the_code() -> None:
    root = Path(__file__).resolve().parents[4]
    published = root / "packages/contracts/trade-decision.v1.schema.json"
    assert published.read_text() == json_schema_text(), (
        "regenerate: uv run python -m app.cli decision-schema "
        "> ../../packages/contracts/trade-decision.v1.schema.json"
    )


def test_published_schema_is_usable_without_pydantic() -> None:
    validator = Draft202012Validator(json.loads(json_schema_text()))
    for data in (open_long(), close_long(), no_trade()):
        assert not list(validator.iter_errors(data))
    assert list(validator.iter_errors(open_long(quantity="1")))
    assert list(validator.iter_errors(open_long(mode="live")))
    assert list(validator.iter_errors(no_trade(reason="feels_bearish")))
