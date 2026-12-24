"""Database integration tests. Skipped unless TEST_DATABASE_URL points at a disposable DB.

WARNING: these tests run ``alembic downgrade base`` against TEST_DATABASE_URL. Never point
it at a database whose contents matter.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator

import pytest
from alembic import command
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, inspect, text
from sqlalchemy.exc import DBAPIError

from app.core.config import Settings
from app.main import create_app
from tests.conftest import TEST_DATABASE_URL, alembic_config, requires_db

pytestmark = requires_db


@pytest.fixture
def migrated_engine(migrated_db_url: str) -> Iterator[Engine]:
    engine = create_engine(migrated_db_url)
    try:
        yield engine
    finally:
        engine.dispose()


def test_upgrade_creates_audit_events(migrated_engine: Engine) -> None:
    assert "audit_events" in inspect(migrated_engine).get_table_names()


def test_migrations_are_reversible_and_repeatable(migrated_engine: Engine) -> None:
    assert TEST_DATABASE_URL is not None
    cfg = alembic_config(TEST_DATABASE_URL)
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
        # Without CASCADE, PostgreSQL refuses first: the asset ledger refers to these rows.
        "TRUNCATE audit_events CASCADE",
    ],
)
def test_audit_events_are_append_only(migrated_engine: Engine, statement: str) -> None:
    _insert_event(migrated_engine)
    with (
        pytest.raises(DBAPIError, match="audit_events is append-only"),
        migrated_engine.begin() as conn,
    ):
        conn.execute(text(statement))
    with migrated_engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM audit_events")).scalar_one() == 1
        assert conn.execute(text("SELECT actor FROM audit_events")).scalar_one() == "test"


def test_audit_events_cannot_be_truncated_alone(migrated_engine: Engine) -> None:
    _insert_event(migrated_engine)
    with pytest.raises(DBAPIError, match="cannot truncate"), migrated_engine.begin() as conn:
        conn.execute(text("TRUNCATE audit_events"))
    with migrated_engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM audit_events")).scalar_one() == 1


def test_readiness_ok_with_reachable_database(
    migrated_engine: Engine, make_settings: Callable[..., Settings]
) -> None:
    with TestClient(create_app(make_settings(database_url=TEST_DATABASE_URL))) as client:
        resp = client.get("/health/ready")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ready"
    assert resp.json()["dependencies"] == [{"name": "database", "status": "ok", "detail": None}]
