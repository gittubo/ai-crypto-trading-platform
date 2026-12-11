"""Validated application configuration.

All settings come from environment variables (optionally a local ``.env`` file).
Invalid or unsafe configuration fails at startup: the process does not run with a
guessed value.
"""

from __future__ import annotations

from enum import StrEnum
from functools import lru_cache
from pathlib import Path
from typing import Annotated

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.core.safety import DEFAULT_TRADING_MODE, TradingMode, validate_trading_mode


class LLMProvider(StrEnum):
    NONE = "none"  # AI extraction disabled
    ANTHROPIC = "anthropic"


class LLMEffort(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class EmbeddingProvider(StrEnum):
    NONE = "none"
    FASTEMBED = "fastembed"  # local ONNX model; text never leaves the machine


class TranscriptionProvider(StrEnum):
    NONE = "none"
    FASTER_WHISPER = "faster_whisper"  # local CTranslate2 model; audio never leaves the machine


class AppEnv(StrEnum):
    LOCAL = "local"
    TEST = "test"
    STAGING = "staging"
    PRODUCTION = "production"


class LogFormat(StrEnum):
    JSON = "json"
    CONSOLE = "console"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        # The shared .env also holds non-API keys (POSTGRES_*, API_BASE_URL): ignore them.
        # Unknown keys can never enable anything: live trading is gated in code.
        extra="ignore",
        frozen=True,
        case_sensitive=False,
    )

    app_env: AppEnv = AppEnv.LOCAL
    app_name: str = "trading-platform-api"

    trading_mode: TradingMode = DEFAULT_TRADING_MODE

    # Contains credentials: kept as SecretStr so it never appears in repr() or logs.
    database_url: SecretStr = Field(
        description="SQLAlchemy URL, e.g. postgresql+psycopg://user:pass@host:5432/db",
    )
    db_pool_size: Annotated[int, Field(ge=1, le=50)] = 5
    db_connect_timeout_seconds: Annotated[float, Field(gt=0, le=30)] = 3.0
    readiness_timeout_seconds: Annotated[float, Field(gt=0, le=30)] = 2.0

    log_level: str = "INFO"
    log_format: LogFormat = LogFormat.JSON

    cors_allowed_origins: list[str] = Field(default_factory=list)

    # Root key for server-side secrets (TOTP encryption, CSRF tokens). Generate with
    # `python -c "import secrets; print(secrets.token_urlsafe(48))"`. Without it the
    # auth endpoints refuse to work (fail closed); production requires it.
    app_secret_key: SecretStr | None = None

    # Knowledge uploads (ADR 0003 D8): local content-addressed storage.
    blob_storage_dir: Path = Path("data/blobs")
    max_upload_bytes: Annotated[int, Field(ge=1024, le=2 * 1024**3)] = 50 * 1024**2
    # Semantic retrieval (ADR 0005 §4). "none" keeps search full-text only.
    embedding_provider: EmbeddingProvider = EmbeddingProvider.NONE
    embedding_model: str = "BAAI/bge-small-en-v1.5"
    model_cache_dir: Path = Path("data/models")
    # Audio/video transcription (ADR 0005 §7). "none" leaves media sources failed with a hint.
    transcription_provider: TranscriptionProvider = TranscriptionProvider.NONE
    whisper_model: str = "base"
    transcription_cpu_threads: Annotated[int, Field(ge=0, le=64)] = 0
    # AI claim extraction (ADR 0003 D5, ADR 0005 §5). Disabled unless configured. The model
    # identifier is configuration, never a code constant; the key never leaves this object.
    llm_provider: LLMProvider = LLMProvider.NONE
    anthropic_model: str | None = None
    anthropic_api_key: SecretStr | None = None
    llm_effort: LLMEffort = LLMEffort.MEDIUM
    # Spending cap per extraction run, in characters of source text sent (about 4 per token).
    llm_max_input_chars_per_run: Annotated[int, Field(ge=1000, le=5_000_000)] = 400_000

    # Alert delivery by Telegram (ADR 0010 §12, D11). Off unless both are set. Alerts are
    # recorded in Postgres either way; the bot token never leaves this object or a log.
    telegram_bot_token: SecretStr | None = None
    telegram_chat_id: Annotated[
        str | None, Field(pattern=r"^(-?[0-9]{1,20}|@[A-Za-z0-9_]{5,32})$")
    ] = None

    # The deployed source revision (for example a git commit), recorded with every backtest
    # so a result can be traced to the code that produced it. Unset means "unknown", and
    # reports say so.
    code_revision: Annotated[str | None, Field(max_length=64, pattern=r"^[0-9A-Za-z._-]+$")] = None

    @field_validator("trading_mode")
    @classmethod
    def _trading_mode_must_be_permitted(cls, value: TradingMode) -> TradingMode:
        # Raising here (inside validation) makes settings construction fail, so the
        # application cannot start in a live mode.
        try:
            return validate_trading_mode(value)
        except RuntimeError as exc:
            raise ValueError(str(exc)) from exc

    @field_validator("code_revision", "telegram_bot_token", "telegram_chat_id", mode="before")
    @classmethod
    def _blank_is_unset(cls, value: object) -> object:
        # docker compose passes an unset variable through as "".
        return None if value == "" else value

    @field_validator("log_level")
    @classmethod
    def _log_level_known(cls, value: str) -> str:
        upper = value.upper()
        if upper not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
            raise ValueError(f"unknown log level {value!r}")
        return upper

    @field_validator("database_url")
    @classmethod
    def _database_url_is_postgres(cls, value: SecretStr) -> SecretStr:
        if not value.get_secret_value().startswith("postgresql+psycopg://"):
            raise ValueError("DATABASE_URL must use the 'postgresql+psycopg://' scheme")
        return value

    @field_validator("app_secret_key")
    @classmethod
    def _secret_key_strong(cls, value: SecretStr | None) -> SecretStr | None:
        if value is None:
            return value
        if value.get_secret_value().startswith("replace-me"):
            raise ValueError("APP_SECRET_KEY is still the .env.example placeholder")
        if len(value.get_secret_value()) < 43:  # >= 256 bits urlsafe
            raise ValueError("APP_SECRET_KEY must be at least 43 characters (32 random bytes)")
        return value

    @model_validator(mode="after")
    def _llm_complete(self) -> Settings:
        if self.llm_provider is LLMProvider.ANTHROPIC:
            if not self.anthropic_model:
                raise ValueError("LLM_PROVIDER=anthropic requires ANTHROPIC_MODEL")
            key = self.anthropic_api_key
            if key is None or not key.get_secret_value().strip():
                raise ValueError("LLM_PROVIDER=anthropic requires ANTHROPIC_API_KEY")
        return self

    @model_validator(mode="after")
    def _telegram_complete(self) -> Settings:
        token = self.telegram_bot_token
        has_token = token is not None and bool(token.get_secret_value().strip())
        if has_token != (self.telegram_chat_id is not None):
            raise ValueError(
                "TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID are set together or not at all"
            )
        return self

    @model_validator(mode="after")
    def _production_guards(self) -> Settings:
        if self.app_env is AppEnv.PRODUCTION:
            if self.log_format is not LogFormat.JSON:
                raise ValueError("production requires LOG_FORMAT=json")
            if any(origin == "*" for origin in self.cors_allowed_origins):
                raise ValueError("wildcard CORS origin is not allowed in production")
            if self.app_secret_key is None:
                raise ValueError("production requires APP_SECRET_KEY")
        return self


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Process-wide settings, read once from the environment."""
    return Settings()  # required fields (DATABASE_URL) come from the environment
