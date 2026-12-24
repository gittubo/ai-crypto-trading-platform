from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Connection, create_engine, text

from app.core.config import Settings, get_settings

# Integration tests run only against a DISPOSABLE database: they migrate it to empty.
TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")
requires_db = [
    pytest.mark.db,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="TEST_DATABASE_URL not set"),
]
ALEMBIC_INI = Path(__file__).resolve().parents[1] / "alembic.ini"


def alembic_config(url: str) -> Config:
    cfg = Config(str(ALEMBIC_INI))
    cfg.attributes["database_url"] = url
    cfg.attributes["configure_logger"] = False
    return cfg


ACCOUNT_TABLES = (
    "strategy_versions",
    "risk_policies",
    "paper_account_snapshots",
    "strategy_allocations",
    "risk_checks",
    "orders",
    "order_events",
    "fills",
    "paper_venue_orders",
    "paper_venue_fills",
)


PROFILE_TABLES = (
    "orders",
    "fills",
    "paper_account_snapshots",
    "paper_venue_orders",
    "paper_venue_fills",
)


HAS_EXACT_STOPS = (
    "SELECT EXISTS (SELECT 1 FROM information_schema.columns "
    "WHERE table_schema = 'public' AND table_name = 'orders' AND column_name = 'stop_tick')"
)


LEDGER_TABLES = (
    "asset_ledger_checks",
    "asset_ledger_freezes",
    "asset_ledger_entries",
    "asset_ledger_actions",
)


def forget_ledger(conn: Connection, *, alerts: bool = True) -> None:
    """Test shortcut around the guards: no asset ledger, nor the venue cash it accounts for,
    nor (``alerts``) an open alert about it."""
    if alerts:
        conn.execute(text("ALTER TABLE alerts DISABLE TRIGGER USER"))
        conn.execute(
            text(
                "UPDATE alerts SET acknowledged_at = last_seen_at, acknowledged_by = (SELECT "
                "min(id) FROM principals), ack_note = 'test' WHERE acknowledged_at IS NULL "
                "AND (kind LIKE 'ledger_%' OR kind = 'snapshot_inconclusive')"
            )
        )
        conn.execute(text("ALTER TABLE alerts ENABLE TRIGGER USER"))
    for table in ("paper_venue_cash", *LEDGER_TABLES):
        conn.execute(text(f"ALTER TABLE {table} DISABLE TRIGGER USER"))
        conn.execute(text(f"DELETE FROM {table}"))  # noqa: S608
        conn.execute(text(f"ALTER TABLE {table} ENABLE TRIGGER USER"))


def forget_profiles(conn: Connection) -> None:
    """Test shortcut around the guards: no fixture cash, and only ``legacy_paper`` records."""
    for table, statement in (
        ("paper_venue_cash", "DELETE FROM paper_venue_cash"),
        *(
            (t, f"UPDATE {t} SET venue_profile = 'legacy_paper', profile_version = 2")  # noqa: S608
            for t in PROFILE_TABLES
        ),
    ):
        conn.execute(text(f"ALTER TABLE {table} DISABLE TRIGGER USER"))
        conn.execute(text(statement))
        conn.execute(text(f"ALTER TABLE {table} ENABLE TRIGGER USER"))


def forget_exact_stops(conn: Connection) -> None:
    """Test shortcut around the guards: no stop keeps its exact price or its tick."""
    for table, statement in (
        ("orders", "UPDATE orders SET stop_price_raw = NULL, stop_tick = NULL"),
        (
            "paper_account_snapshots",
            "UPDATE paper_account_snapshots SET positions = '[]' "
            "WHERE jsonb_path_exists(positions, '$[*].stop_price_raw')",
        ),
    ):
        conn.execute(text(f"ALTER TABLE {table} DISABLE TRIGGER USER"))
        conn.execute(text(statement))
        conn.execute(text(f"ALTER TABLE {table} ENABLE TRIGGER USER"))


def relabel_as_legacy(conn: Connection, table: str) -> None:
    """Test shortcut around the guards: put every row of ``table`` in the legacy account."""
    if not conn.scalar(text(f"SELECT EXISTS (SELECT 1 FROM {table} WHERE account_id <> 'legacy')")):  # noqa: S608
        return
    profile = ", venue_profile = 'legacy_paper'" if table == "strategy_versions" else ""
    conn.execute(text(f"ALTER TABLE {table} DISABLE TRIGGER USER"))
    if table == "risk_policies":  # numbered per account: make room beside the legacy ones
        conn.execute(
            text("UPDATE risk_policies SET version = 1000 + id WHERE account_id <> 'legacy'")
        )
    conn.execute(text(f"UPDATE {table} SET account_id = 'legacy'{profile}"))  # noqa: S608
    conn.execute(text(f"ALTER TABLE {table} ENABLE TRIGGER USER"))


def freeze_for_rollback(conn: Connection) -> None:
    """Test shortcut around the guards: the state the runbook asks for before migration 0040
    is rolled back. Freeze Execution is engaged, and no version is left that may trade."""
    if not conn.scalar(text("SELECT EXISTS (SELECT 1 FROM strategy_versions)")):
        return
    for table, statement in (
        ("strategy_versions", "UPDATE strategy_versions SET state = 'draft'"),
        (
            "kill_switch_events",
            "INSERT INTO kill_switch_events (action, reason, open_positions, via, principal_id) "
            "SELECT 'engage', 'rollback', 'leave_open', 'api', min(id) FROM principals",
        ),
    ):
        conn.execute(text(f"ALTER TABLE {table} DISABLE TRIGGER USER"))
        conn.execute(text(statement))
        conn.execute(text(f"ALTER TABLE {table} ENABLE TRIGGER USER"))


def migrate_to_empty(url: str) -> None:
    """Migrate a disposable database back to nothing. Migration 0038 refuses to drop its
    rows, 0039 to drop the account of a row outside ``legacy``, 0040 to drop the entry pause
    of a version that may trade, 0042 to drop a profile or venue cash, 0044 to drop an
    exact stop price, and 0045 to drop an asset ledger. Whatever a test (or a killed
    run) left there is cleared, relabelled or made safe first, as the owner."""
    engine = create_engine(url)
    try:
        with engine.begin() as conn:
            if conn.scalar(text("SELECT to_regclass('public.venue_capabilities')")) is not None:
                conn.execute(text("ALTER TABLE venue_capabilities DISABLE TRIGGER USER"))
                conn.execute(text("DELETE FROM venue_capabilities"))
                conn.execute(text("ALTER TABLE venue_capabilities ENABLE TRIGGER USER"))
            if conn.scalar(text("SELECT to_regclass('public.asset_ledger_entries')")) is not None:
                forget_ledger(conn)
            if conn.scalar(text("SELECT to_regclass('public.paper_accounts')")) is not None:
                for table in ACCOUNT_TABLES:
                    relabel_as_legacy(conn, table)
            if conn.scalar(text("SELECT to_regclass('public.paper_account_events')")) is not None:
                freeze_for_rollback(conn)
            if conn.scalar(text("SELECT to_regclass('public.paper_venue_cash')")) is not None:
                forget_profiles(conn)
            if conn.scalar(text(HAS_EXACT_STOPS)):
                forget_exact_stops(conn)
    finally:
        engine.dispose()
    command.downgrade(alembic_config(url), "base")


@pytest.fixture
def migrated_db_url() -> Iterator[str]:
    """A freshly migrated empty schema for one test, torn down afterwards."""
    assert TEST_DATABASE_URL is not None
    cfg = alembic_config(TEST_DATABASE_URL)
    migrate_to_empty(TEST_DATABASE_URL)
    command.upgrade(cfg, "head")
    try:
        yield TEST_DATABASE_URL
    finally:
        migrate_to_empty(TEST_DATABASE_URL)


# Port 1 on loopback refuses connections immediately: a deterministic "database down".
UNREACHABLE_DATABASE_URL = "postgresql+psycopg://tester:not-a-real-pw@127.0.0.1:1/unreachable"

_SETTINGS_ENV_VARS = (
    "APP_ENV",
    "APP_NAME",
    "TRADING_MODE",
    "DATABASE_URL",
    "DB_POOL_SIZE",
    "DB_CONNECT_TIMEOUT_SECONDS",
    "READINESS_TIMEOUT_SECONDS",
    "LOG_LEVEL",
    "LOG_FORMAT",
    "CORS_ALLOWED_ORIGINS",
    "APP_SECRET_KEY",
    "BLOB_STORAGE_DIR",
    "MAX_UPLOAD_BYTES",
    "EMBEDDING_PROVIDER",
    "EMBEDDING_MODEL",
    "TRANSCRIPTION_PROVIDER",
    "WHISPER_MODEL",
    "TRANSCRIPTION_CPU_THREADS",
    "MODEL_CACHE_DIR",
    "LLM_PROVIDER",
    "ANTHROPIC_MODEL",
    "ANTHROPIC_API_KEY",
    "LLM_EFFORT",
    "LLM_MAX_INPUT_CHARS_PER_RUN",
)


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Keep the developer's shell, .env file and settings cache out of every test."""
    for name in _SETTINGS_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def make_settings() -> Callable[..., Settings]:
    def _make(**overrides: Any) -> Settings:
        values: dict[str, Any] = {
            "database_url": UNREACHABLE_DATABASE_URL,
            "app_env": "test",
            "readiness_timeout_seconds": 1.0,
        }
        values.update(overrides)
        return Settings(**values)

    return _make
