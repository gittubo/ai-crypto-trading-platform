from __future__ import annotations

from collections.abc import Callable

import pytest
from pydantic import ValidationError

from app.core.config import AppEnv, LogFormat, Settings, get_settings
from app.core.safety import TradingMode, is_live_trading_permitted


def test_database_url_is_required() -> None:
    with pytest.raises(ValidationError, match="database_url"):
        get_settings()


def test_database_url_must_use_psycopg_scheme(make_settings: Callable[..., Settings]) -> None:
    with pytest.raises(ValidationError, match="postgresql\\+psycopg"):
        make_settings(database_url="sqlite:///tmp.db")


def test_database_password_never_appears_in_repr_or_dump(
    make_settings: Callable[..., Settings],
) -> None:
    settings = make_settings()
    assert "not-a-real-pw" not in repr(settings)
    assert "not-a-real-pw" not in str(settings.model_dump())
    assert "not-a-real-pw" not in settings.model_dump_json()


def test_unknown_log_level_rejected(make_settings: Callable[..., Settings]) -> None:
    with pytest.raises(ValidationError, match="unknown log level"):
        make_settings(log_level="verbose")


def test_log_level_normalised(make_settings: Callable[..., Settings]) -> None:
    assert make_settings(log_level="debug").log_level == "DEBUG"


def test_unknown_live_flag_has_no_effect(monkeypatch: pytest.MonkeyPatch) -> None:
    """A plausible-looking 'enable live' variable is ignored, never honoured."""
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://u:p@127.0.0.1:1/db")
    monkeypatch.setenv("LIVE_TRADING_ENABLED", "true")
    settings = get_settings()
    assert settings.trading_mode is TradingMode.PAPER
    assert not hasattr(settings, "live_trading_enabled")
    assert not is_live_trading_permitted(settings.trading_mode)


def test_production_requires_json_logs(make_settings: Callable[..., Settings]) -> None:
    with pytest.raises(ValidationError, match="LOG_FORMAT=json"):
        make_settings(app_env="production", log_format="console")


def test_production_rejects_wildcard_cors(make_settings: Callable[..., Settings]) -> None:
    with pytest.raises(ValidationError, match="wildcard CORS"):
        make_settings(app_env="production", cors_allowed_origins=["*"])


TEST_SECRET_KEY = "k" * 43


def test_production_requires_secret_key(make_settings: Callable[..., Settings]) -> None:
    with pytest.raises(ValidationError, match="APP_SECRET_KEY"):
        make_settings(app_env="production")


def test_short_secret_key_rejected(make_settings: Callable[..., Settings]) -> None:
    with pytest.raises(ValidationError, match="at least 43"):
        make_settings(app_secret_key="k" * 42)


def test_example_placeholder_secret_key_rejected(make_settings: Callable[..., Settings]) -> None:
    with pytest.raises(ValidationError, match="placeholder"):
        make_settings(app_secret_key="replace-me-with-a-generated-value-of-at-least-43-chars")


def test_production_valid_config_accepted(make_settings: Callable[..., Settings]) -> None:
    settings = make_settings(app_env="production", app_secret_key=TEST_SECRET_KEY)
    assert settings.app_env is AppEnv.PRODUCTION
    assert settings.log_format is LogFormat.JSON


@pytest.mark.parametrize("value", ["0", "51"])
def test_pool_size_bounds(make_settings: Callable[..., Settings], value: str) -> None:
    with pytest.raises(ValidationError):
        make_settings(db_pool_size=value)


def test_llm_is_off_by_default_and_needs_model_and_key(
    make_settings: Callable[..., Settings],
) -> None:
    from app.knowledge.llm import llm_from_settings

    assert llm_from_settings(make_settings()) is None
    with pytest.raises(ValidationError, match="ANTHROPIC_MODEL"):
        make_settings(llm_provider="anthropic", anthropic_api_key="dummy-not-a-real-key")
    with pytest.raises(ValidationError, match="ANTHROPIC_API_KEY"):
        make_settings(llm_provider="anthropic", anthropic_model="m", anthropic_api_key="  ")
    settings = make_settings(
        llm_provider="anthropic", anthropic_model="m", anthropic_api_key="dummy-not-a-real-key"
    )
    assert "dummy-not-a-real-key" not in repr(settings)
    llm = llm_from_settings(settings)
    assert llm is not None and llm.model == "m" and llm.provider == "anthropic"


def test_code_revision_blank_is_unset_and_validated(
    make_settings: Callable[..., Settings],
) -> None:
    assert make_settings().code_revision is None
    assert make_settings(code_revision="").code_revision is None
    assert make_settings(code_revision="2c73be2").code_revision == "2c73be2"
    with pytest.raises(ValidationError):
        make_settings(code_revision="abc; rm -rf")
