"""StrategySpec v1: what is accepted, what is refused, and canonical identity."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator
from pydantic import ValidationError

from app.strategies.spec import MAX_DEPTH, MAX_NODES, StrategySpec, json_schema_text

CLOSE = {"kind": "price", "field": "close"}
_DELETE = object()


def sma(period: int, of: dict[str, Any] = CLOSE) -> dict[str, Any]:
    return {"kind": "sma", "of": of, "period": period}


def example() -> dict[str, Any]:
    return {
        "spec_version": "1",
        "name": "SMA 20/50 cross",
        "summary": "Trend following on hourly bitcoin.",
        "market": {"instruments": ["BTC-USD"], "market_type": "spot", "timeframe": "1h"},
        "side": "long",
        "entry": {"kind": "crosses_above", "left": sma(20), "right": sma(50)},
        "exit": {
            "stop_loss": {"kind": "atr_multiple", "period": 14, "multiple": "2.0"},
            "take_profit": {"kind": "r_multiple", "multiple": 2},
            "exit_when": {"kind": "crosses_below", "left": sma(20), "right": sma(50)},
        },
        "sizing": {"method": "fixed_fraction", "fraction": "0.10"},
        "regime_assumptions": ["sustained trends"],
        "expected_trades_per_month": {"min_per_month": "1", "max_per_month": "4"},
        "known_failure_modes": ["whipsaw in sideways markets"],
    }


def _with(path: str, value: Any) -> dict[str, Any]:
    raw = copy.deepcopy(example())
    *parents, last = path.split(".")
    node = raw
    for key in parents:
        node = node[key]
    if value is _DELETE:
        del node[last]
    else:
        node[last] = value
    return raw


def test_example_is_valid_and_executable() -> None:
    spec = StrategySpec.model_validate(example())
    assert spec.is_executable
    assert spec.warmup_bars == 50  # SMA 50 needs 49 earlier bars; the cross one more
    assert spec.required_fields == {"close", "high", "low"}  # the ATR stop needs high/low


def test_open_questions_make_a_spec_non_executable() -> None:
    raw = example() | {
        "open_questions": [{"path": "entry", "question": "Which moving average: SMA or EMA?"}]
    }
    assert not StrategySpec.model_validate(raw).is_executable


def test_identity_ignores_key_order_and_number_spelling() -> None:
    a = StrategySpec.model_validate(example())
    raw = json.loads(json.dumps(example()), object_pairs_hook=lambda p: dict(reversed(p)))
    raw["exit"]["stop_loss"]["multiple"] = "2"  # was "2.0"
    raw["sizing"]["fraction"] = "0.1000"
    b = StrategySpec.model_validate(raw)
    assert a.canonical_json() == b.canonical_json()
    assert a.content_hash() == b.content_hash()
    changed = _with("exit.stop_loss", {"kind": "atr_multiple", "period": 14, "multiple": "2.5"})
    assert StrategySpec.model_validate(changed).content_hash() != a.content_hash()


def test_canonical_json_round_trips() -> None:
    spec = StrategySpec.model_validate(example())
    again = StrategySpec.model_validate(json.loads(spec.canonical_json()))
    assert again == spec
    assert again.content_hash() == spec.content_hash()


def _gt(left: Any, right: Any = CLOSE) -> dict[str, Any]:
    return {"kind": "gt", "left": left, "right": right}


@pytest.mark.parametrize(
    ("path", "value"),
    [
        # Free text where a rule belongs.
        ("entry", "buy when the trend looks strong"),
        # Operators and fields outside the closed language.
        ("entry", {"kind": "eq", "left": CLOSE, "right": sma(5)}),
        ("entry", _gt({"kind": "vwap"})),
        ("entry", _gt({"kind": "price", "field": "close", "lag": 1})),
        # The future: a lag must look back at least one bar.
        ("entry", _gt({"kind": "lag", "of": CLOSE, "bars": 0})),
        ("entry", _gt({"kind": "lag", "of": CLOSE, "bars": -1})),
        ("entry", _gt(sma(501))),
        ("entry", _gt({"kind": "const", "value": "NaN"})),
        ("entry", _gt({"kind": "const", "value": "Infinity"})),
        ("entry", {"kind": "all", "of": [_gt(sma(5))]}),
        # Scope of v1: spot, long-only, a stop on every position, no leverage.
        ("market.market_type", "futures"),
        ("side", "short"),
        ("exit.stop_loss", _DELETE),
        ("exit.stop_loss", {"kind": "percent", "percent": "0"}),
        ("sizing.fraction", "1.5"),
        # Declared expectations must be present and coherent.
        ("market.instruments", ["BTC-USD", "BTC-USD"]),
        ("market.instruments", ["btc/usd"]),
        ("market.timeframe", "2h"),
        ("known_failure_modes", []),
        ("regime_assumptions", []),
        ("expected_trades_per_month", {"min_per_month": "5", "max_per_month": "1"}),
        ("unexpected_field", True),
    ],
)
def test_ambiguous_or_out_of_scope_specs_are_refused(path: str, value: Any) -> None:
    with pytest.raises(ValidationError):
        StrategySpec.model_validate(_with(path, value))


def test_rule_trees_are_bounded() -> None:
    deep: dict[str, Any] = CLOSE
    for _ in range(MAX_DEPTH):
        deep = {"kind": "lag", "of": deep, "bars": 1}
    with pytest.raises(ValidationError, match="nested"):
        StrategySpec.model_validate(_with("entry", _gt(deep)))

    wide = {"kind": "any", "of": [_gt(sma(p)) for p in range(1, 17)]}
    assert MAX_NODES < 1 + 2 * (1 + 16 * 4)
    with pytest.raises(ValidationError, match="nodes"):
        StrategySpec.model_validate(_with("entry", {"kind": "all", "of": [wide, wide]}))


def test_published_json_schema_matches_the_code() -> None:
    root = Path(__file__).resolve().parents[4]
    published = root / "packages/strategy-spec/strategy-spec.v1.schema.json"
    assert published.read_text() == json_schema_text(), (
        "regenerate: uv run python -m app.cli strategy-schema "
        "> ../../packages/strategy-spec/strategy-spec.v1.schema.json"
    )


def test_published_schema_is_usable_without_pydantic() -> None:
    # Other consumers (the web UI, an LLM's structured output) validate with plain JSON
    # Schema; it must agree with the model on the basic cases.
    validator = Draft202012Validator(json.loads(json_schema_text()))
    assert not list(validator.iter_errors(json.loads(json.dumps(example()))))
    free_text = _with("entry", {"kind": "text", "rule": "buy when it looks bullish"})
    assert list(validator.iter_errors(free_text))
    assert list(validator.iter_errors(_with("market.market_type", "futures")))
    assert list(validator.iter_errors(_with("exit.stop_loss", _DELETE)))
