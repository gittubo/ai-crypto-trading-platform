"""Health checks distinguish app health (liveness) from dependency readiness."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from typing import Any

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
    settings = make_settings(app_env="production", app_secret_key="k" * 43)
    with TestClient(create_app(settings)) as client:
        assert client.get("/openapi.json").status_code == 404
        assert client.get("/docs").status_code == 404


def _flatten(routes: Iterable[Any]) -> Iterator[Any]:
    # FastAPI wraps included routers; walk into them so no route is missed.
    for route in routes:
        if hasattr(route, "original_router"):
            yield from _flatten(route.original_router.routes)
        else:
            yield route


# Mutating routes that are public by design. Everything else must demand credentials.
PUBLIC_MUTATING_ROUTES = {("POST", "/auth/login")}


def test_every_mutating_route_requires_authentication(
    make_settings: Callable[..., Settings],
) -> None:
    app = create_app(make_settings(app_secret_key="k" * 43))
    routes = list(_flatten(app.routes))
    assert ("/health/live", "GET") in {
        (r.path, m) for r in routes for m in getattr(r, "methods", None) or ()
    }  # the walker really sees routes
    mutating = {
        (method, route.path)
        for route in routes
        for method in getattr(route, "methods", None) or ()
        if method not in {"GET", "HEAD"}
    }
    assert mutating >= PUBLIC_MUTATING_ROUTES
    with TestClient(app, base_url="https://testserver") as client:
        for method, path in sorted(mutating - PUBLIC_MUTATING_ROUTES):
            assert client.request(method, path).status_code == 401, (method, path)
