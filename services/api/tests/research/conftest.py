"""Shared fixtures for research tests: an owner, and a client that acts as owner or agent."""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pyotp
import pytest
from fastapi.testclient import TestClient

from app.auth import service
from app.auth.service import AuthKeys, Scope
from app.core.config import Settings
from app.main import create_app
from tests.auth.test_auth_api import OWNER, PASSWORD, SECRET_KEY, Env, _run
from tests.strategies.test_spec import example


class REnv(Env):
    headers: dict[str, str]

    def as_owner(self) -> REnv:
        response = self.login()
        assert response.status_code == 200, response.text
        self.headers = {"X-CSRF-Token": response.json()["csrf_token"]}
        return self

    def as_agent(self, *scopes: Scope) -> REnv:
        token = _run(
            lambda conn: service.create_agent_token(
                conn,
                agent_name="researcher",
                scopes=frozenset(scopes),
                ttl=timedelta(days=1),
                now=datetime.now(UTC),
            ),
            self.url,
        )
        self.client.cookies.clear()
        self.headers = {"Authorization": f"Bearer {token}"}
        return self

    def post(self, path: str, body: dict[str, Any]) -> Any:
        return self.client.post(path, json=body, headers=self.headers)

    def get(self, path: str) -> Any:
        return self.client.get(path, headers=self.headers)

    def create(self, name: str = "SMA cross", spec: dict[str, Any] | None = None) -> Any:
        return self.post(
            "/strategies",
            {"name": name, "spec": spec or example(), "rationale": "from reviewed claims"},
        )

    def move(self, number: int, source: str, target: str, sid: int = 1) -> Any:
        return self.post(
            f"/strategies/{sid}/versions/{number}/transitions",
            {"from_state": source, "to_state": target, "reason": "test"},
        )


@pytest.fixture
def renv(migrated_db_url: str, make_settings: Callable[..., Settings]) -> Iterator[REnv]:
    keys = AuthKeys(SECRET_KEY)
    _, uri = _run(
        lambda conn: service.create_owner(conn, keys, name=OWNER, password=PASSWORD),
        migrated_db_url,
    )
    app = create_app(make_settings(database_url=migrated_db_url, app_secret_key=SECRET_KEY))
    with TestClient(app, base_url="https://testserver") as client:
        e = REnv(migrated_db_url, client, pyotp.parse_uri(uri))  # type: ignore[arg-type]
        yield e
        e.sync.dispose()


def bind_to_legacy(env: REnv) -> None:
    """Test shortcut around the binding guard: every version belongs to the legacy account, as
    the ones made before migration 0039 do. A new one belongs to the new account, which may
    not trade yet, so it never enters a paper-trading state (T116)."""
    env.sql("ALTER TABLE strategy_versions DISABLE TRIGGER USER")
    try:
        env.sql(
            "UPDATE strategy_versions SET account_id = 'legacy', venue_profile = 'legacy_paper'"
        )
    finally:
        env.sql("ALTER TABLE strategy_versions ENABLE TRIGGER USER")


def insert_claim(env: REnv, review_status: str = "accepted", title: str = "My notes") -> int:
    """A claim on a one-chunk source, inserted directly: the knowledge pipeline has its
    own tests, and research code only reads these rows."""
    digest = hashlib.sha256(f"{title}{review_status}".encode()).hexdigest()
    source = env.sql(
        "INSERT INTO knowledge_sources (title, source_kind, media_type, blob_sha256, "
        "size_bytes, rights_basis, allow_ai_processing, uploaded_by) VALUES (:t, 'text', "
        "'text/plain', :d, 40, 'own_work', true, 1) RETURNING id",
        t=title,
        d=digest,
    ).scalar_one()
    extraction = env.sql(
        "INSERT INTO knowledge_extractions (source_id, extractor, text_sha256, char_count, "
        "chunk_count) VALUES (:s, 'plain', :d, 40, 1) RETURNING id",
        s=source,
        d=digest,
    ).scalar_one()
    chunk = env.sql(
        "INSERT INTO knowledge_chunks (extraction_id, source_id, ordinal, text, char_start, "
        "char_end, line_start, line_end) VALUES (:e, :s, 0, "
        "'Risk at most 1% of equity per trade.', 0, 36, 3, 4) RETURNING id",
        e=extraction,
        s=source,
    ).scalar_one()
    run = env.sql(
        "INSERT INTO knowledge_claim_runs (source_id, provider, requested_model, "
        "prompt_version, effort, requested_by) VALUES (:s, 'fake', 'm', 'claims-v1', 'low', 1) "
        "RETURNING id",
        s=source,
    ).scalar_one()
    claim: int = env.sql(
        "INSERT INTO knowledge_claims (run_id, source_id, chunk_id, kind, statement, quote, "
        "review_status) VALUES (:r, :s, :c, 'risk_rule', 'Risk one percent per trade.', "
        "'Risk at most 1% of equity per trade.', :rs) RETURNING id",
        r=run,
        s=source,
        c=chunk,
        rs=review_status,
    ).scalar_one()
    return claim
