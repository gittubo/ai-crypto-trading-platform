"""Shared fixtures for research tests: an owner, and a client that acts as owner or agent."""

from __future__ import annotations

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
