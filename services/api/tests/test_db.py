"""Database integration tests. Skipped unless TEST_DATABASE_URL points at a disposable DB.

WARNING: these tests run ``alembic downgrade base`` against TEST_DATABASE_URL. Never point
it at a database whose contents matter.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, inspect, text
from sqlalchemy.exc import DBAPIError

from app.core.config import Settings
from app.main import create_app

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")

pytestmark = [
    pytest.mark.db,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="TEST_DATABASE_URL not set"),
]

ALEMBIC_INI = Path(__file__).resolve().parents[1] / "alembic.ini"


def _alembic_config(url: str) -> Config:
    cfg = Config(str(ALEMBIC_INI))
    cfg.attributes["database_url"] = url
    cfg.attributes["configure_logger"] = False
    return cfg


@pytest.fixture
def migrated_engine() -> Iterator[Engine]:
    assert TEST_DATABASE_URL is not None
    cfg = _alembic_config(TEST_DATABASE_URL)
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "head")
    engine = create_engine(TEST_DATABASE_URL)
    try:
        yield engine
    finally:
        engine.dispose()
        command.downgrade(cfg, "base")


def test_upgrade_creates_audit_events(migrated_engine: Engine) -> None:
    assert "audit_events" in inspect(migrated_engine).get_table_names()


def test_migrations_are_reversible_and_repeatable(migrated_engine: Engine) -> None:
    assert TEST_DATABASE_URL is not None
    cfg = _alembic_config(TEST_DATABASE_URL)
    command.downgrade(cfg, "base")
    assert "audit_events" not in inspect(migrated_engine).get_table_names()
    command.upgrade(cfg, "head")
    command.upgrade(cfg, "head")  # no-op at head
    assert "audit_events" in inspect(migrated_engine).get_table_names()


def _insert_event(engine: Engine) -> None:
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO audit_events (id, actor, action) "
                "VALUES (gen_random_uuid(), 'test', 'test.event')"
            )
        )


def test_audit_events_accept_inserts(migrated_engine: Engine) -> None:
    _insert_event(migrated_engine)
    with migrated_engine.connect() as conn:
        row = conn.execute(text("SELECT actor, payload, occurred_at FROM audit_events")).one()
    assert row.actor == "test"
    assert row.payload == {}
    assert row.occurred_at.tzinfo is not None


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE audit_events SET actor = 'tampered'",
        "DELETE FROM audit_events",
        "TRUNCATE audit_events",
    ],
)
def test_audit_events_are_append_only(migrated_engine: Engine, statement: str) -> None:
    _insert_event(migrated_engine)
    with pytest.raises(DBAPIError, match="append-only"), migrated_engine.begin() as conn:
        conn.execute(text(statement))
    with migrated_engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM audit_events")).scalar_one() == 1
        assert conn.execute(text("SELECT actor FROM audit_events")).scalar_one() == "test"


def test_readiness_ok_with_reachable_database(
    migrated_engine: Engine, make_settings: Callable[..., Settings]
) -> None:
    with TestClient(create_app(make_settings(database_url=TEST_DATABASE_URL))) as client:
        resp = client.get("/health/ready")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ready"
    assert resp.json()["dependencies"] == [{"name": "database", "status": "ok", "detail": None}]
