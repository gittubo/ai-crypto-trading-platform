"""Risk policy v1 contract (ADR 0009 §1): bounds, consistency rules and a stable hash."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from app.risk.policy import RiskPolicy


def example(**overrides: Any) -> dict[str, Any]:
    """Test values only. They are not recommended limits: those are the owner's to set."""
    body: dict[str, Any] = {
        "contract_version": "1",
        "environment": "paper",
        "quote_currency": "USDT",
        "allowed_instruments": ["BTC-USDT", "ETH-USDT"],
        "max_leverage": 1,
        "max_risk_per_trade_pct": "0.5",
        "max_open_risk_pct": "2",
        "max_position_notional_pct": "25",
        "max_position_notional": "5000",
        "max_asset_exposure_pct": "30",
        "max_concurrent_positions": 3,
        "max_daily_loss_pct": "2",
        "max_drawdown_pct": "10",
        "max_state_age_seconds": 120,
    }
    return body | overrides


def test_the_example_is_a_valid_policy() -> None:
    policy = RiskPolicy.model_validate(example())
    assert policy.environment == "paper" and policy.max_leverage == 1


def test_the_hash_ignores_spelling_and_key_order() -> None:
    a = RiskPolicy.model_validate(example())
    b = RiskPolicy.model_validate(
        dict(
            reversed(list(example(max_risk_per_trade_pct="0.50", max_open_risk_pct="2.0").items()))
        )
    )
    assert a.canonical_json() == b.canonical_json()
    assert a.content_hash() == b.content_hash()
    assert (
        a.content_hash() != RiskPolicy.model_validate(example(max_drawdown_pct="11")).content_hash()
    )


@pytest.mark.parametrize(
    "field, value",
    [
        ("max_risk_per_trade_pct", "5"),
        ("max_open_risk_pct", "20"),
        ("max_position_notional_pct", "100"),
        ("max_asset_exposure_pct", "100"),
        ("max_concurrent_positions", 1),
        ("max_concurrent_positions", 50),
        ("max_state_age_seconds", 1),
        ("max_state_age_seconds", 3600),
        ("max_risk_per_trade_pct", "0.0001"),
        ("max_position_notional", "0.00000001"),
    ],
)
def test_values_at_the_bounds_are_accepted(field: str, value: object) -> None:
    extra = {"max_open_risk_pct": "20"} if field == "max_risk_per_trade_pct" else {}
    RiskPolicy.model_validate(example(**{field: value, **extra}))


def test_daily_loss_and_drawdown_at_their_ceilings() -> None:
    RiskPolicy.model_validate(example(max_daily_loss_pct="20", max_drawdown_pct="50"))


@pytest.mark.parametrize(
    "overrides, message",
    [
        ({"environment": "live"}, "environment"),
        ({"max_leverage": 2}, "max_leverage"),
        ({"contract_version": "2"}, "contract_version"),
        ({"quantity": "1"}, "Extra inputs are not permitted"),
        ({"max_risk_per_trade_pct": "5.0001", "max_open_risk_pct": "20"}, "less than or equal"),
        ({"max_risk_per_trade_pct": "0"}, "greater than 0"),
        ({"max_risk_per_trade_pct": "-1"}, "greater than 0"),
        ({"max_risk_per_trade_pct": "0.00001"}, "at most 4 decimal places"),
        ({"max_risk_per_trade_pct": "NaN"}, "finite"),
        ({"max_risk_per_trade_pct": "Infinity"}, "finite"),
        ({"max_open_risk_pct": "20.01"}, "less than or equal"),
        ({"max_daily_loss_pct": "20.01", "max_drawdown_pct": "50"}, "less than or equal"),
        ({"max_drawdown_pct": "50.01"}, "less than or equal"),
        ({"max_position_notional_pct": "100.01"}, "less than or equal"),
        ({"max_asset_exposure_pct": "100.01"}, "less than or equal"),
        ({"max_position_notional": "0"}, "greater than 0"),
        ({"max_position_notional": "1e13"}, "at most 1E"),
        ({"max_position_notional": "0.000000001"}, "at most 8 decimal places"),
        ({"max_concurrent_positions": 0}, "greater than or equal"),
        ({"max_concurrent_positions": 51}, "less than or equal"),
        ({"max_state_age_seconds": 0}, "greater than or equal"),
        ({"max_state_age_seconds": 3601}, "less than or equal"),
        ({"quote_currency": "usdt"}, "pattern"),
        ({"allowed_instruments": []}, "at least 1"),
        ({"allowed_instruments": ["BTC/USDT"]}, "pattern"),
        ({"allowed_instruments": ["BTC-USDT", "BTC-USDT"]}, "duplicates"),
        ({"allowed_instruments": ["BTC-USDT", "ETH-BTC"]}, "not quoted in USDT"),
        ({"max_risk_per_trade_pct": "3", "max_open_risk_pct": "2"}, "may not exceed max_open"),
        ({"max_daily_loss_pct": "11", "max_drawdown_pct": "10"}, "may not exceed max_drawdown"),
    ],
)
def test_a_policy_outside_the_rules_is_refused(overrides: dict[str, Any], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        RiskPolicy.model_validate(example(**overrides))


@pytest.mark.parametrize("field", sorted(example()))
def test_every_field_is_required(field: str) -> None:
    body = example()
    del body[field]
    with pytest.raises(ValidationError, match="Field required"):
        RiskPolicy.model_validate(body)
