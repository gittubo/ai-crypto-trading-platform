"""Milestone 0 acceptance: live trading is impossible by default, and tests prove it."""

from __future__ import annotations

from collections.abc import Callable

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.core import safety
from app.core.config import Settings, get_settings
from app.core.safety import (
    LIVE_MODES,
    LiveTradingDisabledError,
    TradingMode,
    is_live_trading_permitted,
    require_live_trading_permitted,
    validate_trading_mode,
)
from app.main import create_app
from tests.conftest import UNREACHABLE_DATABASE_URL

LIVE_MODE_VALUES = sorted(m.value for m in LIVE_MODES)


def test_live_trading_is_not_supported_in_this_build() -> None:
    assert safety.LIVE_TRADING_SUPPORTED is False


def test_live_modes_are_exactly_the_two_live_modes() -> None:
    assert {TradingMode.LIVE_ASSISTED, TradingMode.LIVE_AUTONOMOUS} == LIVE_MODES
    assert all(m.is_live for m in LIVE_MODES)
    assert not any(m.is_live for m in TradingMode if m not in LIVE_MODES)


def test_default_trading_mode_is_paper(make_settings: Callable[..., Settings]) -> None:
    assert make_settings().trading_mode is TradingMode.PAPER


def test_default_mode_from_bare_environment_is_paper(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", UNREACHABLE_DATABASE_URL)
    settings = get_settings()
    assert settings.trading_mode is TradingMode.PAPER
    assert not is_live_trading_permitted(settings.trading_mode)


@pytest.mark.parametrize("mode", LIVE_MODE_VALUES)
def test_settings_reject_live_mode_via_environment(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    monkeypatch.setenv("DATABASE_URL", UNREACHABLE_DATABASE_URL)
    monkeypatch.setenv("TRADING_MODE", mode)
    with pytest.raises(ValidationError, match="live trading is disabled"):
        get_settings()


@pytest.mark.parametrize("mode", LIVE_MODE_VALUES)
def test_settings_reject_live_mode_via_constructor(
    make_settings: Callable[..., Settings], mode: str
) -> None:
    with pytest.raises(ValidationError, match="live trading is disabled"):
        make_settings(trading_mode=mode)


@pytest.mark.parametrize("mode", LIVE_MODE_VALUES)
def test_app_refuses_to_start_in_live_mode(monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    monkeypatch.setenv("DATABASE_URL", UNREACHABLE_DATABASE_URL)
    monkeypatch.setenv("TRADING_MODE", mode)
    with pytest.raises(ValidationError):
        create_app()


def test_settings_cannot_be_mutated_into_live_mode(
    make_settings: Callable[..., Settings],
) -> None:
    settings = make_settings()
    with pytest.raises(ValidationError):
        settings.trading_mode = TradingMode.LIVE_AUTONOMOUS  # type: ignore[misc]


@pytest.mark.parametrize("mode", ["research", "backtest", "paper"])
def test_non_live_modes_are_accepted(make_settings: Callable[..., Settings], mode: str) -> None:
    assert make_settings(trading_mode=mode).trading_mode.value == mode


@pytest.mark.parametrize("mode", list(TradingMode))
def test_live_order_gate_refuses_every_mode(mode: TradingMode) -> None:
    assert is_live_trading_permitted(mode) is False
    with pytest.raises(LiveTradingDisabledError):
        require_live_trading_permitted(mode)


@pytest.mark.parametrize("mode", sorted(LIVE_MODES))
def test_validate_trading_mode_rejects_live(mode: TradingMode) -> None:
    with pytest.raises(LiveTradingDisabledError):
        validate_trading_mode(mode)


def test_health_reports_live_trading_not_permitted(
    make_settings: Callable[..., Settings],
) -> None:
    with TestClient(create_app(make_settings())) as client:
        body = client.get("/health/live").json()
    assert body["safety"] == {
        "trading_mode": "paper",
        "live_trading_supported": False,
        "live_trading_permitted": False,
    }
