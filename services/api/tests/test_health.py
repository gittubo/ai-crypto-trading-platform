"""Health checks distinguish app health (liveness) from dependency readiness."""

from __future__ import annotations

from collections.abc import Callable

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import REQUEST_ID_HEADER, create_app


def test_liveness_ok_even_when_database_is_down(make_settings: Callable[..., Settings]) -> None:
    with TestClient(create_app(make_settings())) as client:
        resp = client.get("/health/live")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"
    assert resp.json()["app_env"] == "test"


def test_readiness_503_when_database_is_down(make_settings: Callable[..., Settings]) -> None:
    with TestClient(create_app(make_settings())) as client:
        resp = client.get("/health/ready")
    assert resp.status_code == 503
    body = resp.json()
    assert body["status"] == "not_ready"
    assert body["dependencies"][0]["name"] == "database"
    assert body["dependencies"][0]["status"] == "unavailable"
    # Connection details (host, user, password) must not leak to the caller.
    assert "not-a-real-pw" not in resp.text
    assert "tester" not in resp.text
    assert "127.0.0.1" not in resp.text


def test_request_id_is_echoed(make_settings: Callable[..., Settings]) -> None:
    with TestClient(create_app(make_settings())) as client:
        resp = client.get("/health/live", headers={REQUEST_ID_HEADER: "abc-123"})
    assert resp.headers[REQUEST_ID_HEADER] == "abc-123"


@pytest.mark.parametrize("bad", ["x" * 65, "tab\tinside"])
def test_unsafe_request_id_is_replaced(make_settings: Callable[..., Settings], bad: str) -> None:
    with TestClient(create_app(make_settings())) as client:
        resp = client.get("/health/live", headers={REQUEST_ID_HEADER: bad})
    assert resp.headers[REQUEST_ID_HEADER] != bad
    assert len(resp.headers[REQUEST_ID_HEADER]) == 36


def test_request_id_generated_when_absent(make_settings: Callable[..., Settings]) -> None:
    with TestClient(create_app(make_settings())) as client:
        resp = client.get("/health/live")
    assert len(resp.headers[REQUEST_ID_HEADER]) == 36


def test_openapi_hidden_in_production(make_settings: Callable[..., Settings]) -> None:
    with TestClient(create_app(make_settings(app_env="production"))) as client:
        assert client.get("/openapi.json").status_code == 404
        assert client.get("/docs").status_code == 404


def test_no_mutating_routes_exist(make_settings: Callable[..., Settings]) -> None:
    """Milestone 0 exposes read-only endpoints only: there is nothing to trade with."""
    app = create_app(make_settings())
    methods: set[str] = set()
    for route in app.routes:
        methods |= set(getattr(route, "methods", None) or set())
    assert methods <= {"GET", "HEAD"}
