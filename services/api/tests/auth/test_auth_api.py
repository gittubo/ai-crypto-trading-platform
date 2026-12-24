"""End-to-end auth behaviour through the HTTP app against PostgreSQL."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

import pyotp
import pytest
from fastapi import Depends
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

from app.auth import service
from app.auth.deps import CSRF_HEADER, SESSION_COOKIE, require_scope
from app.auth.service import AuthKeys, Principal, Scope
from app.core.config import Settings
from app.main import create_app
from tests.conftest import requires_db

pytestmark = requires_db

SECRET_KEY = "s" * 48
OWNER = "owner"
PASSWORD = "correct horse battery staple"
# Longer than any request takes, far shorter than a 30 s TOTP step.
TOTP_MARGIN = timedelta(seconds=5)


def _run(coro_factory: Callable[[Any], Any], url: str) -> Any:
    async def go() -> Any:
        engine = create_async_engine(url)
        try:
            async with engine.begin() as conn:
                return await coro_factory(conn)
        finally:
            await engine.dispose()

    return asyncio.run(go())


class Env:
    def __init__(self, url: str, client: TestClient, totp: pyotp.TOTP) -> None:
        self.url = url
        self.client = client
        self.totp = totp
        self.sync = create_engine(url)
        self._used = -1

    def _fresh_code(self, now: datetime | None = None) -> tuple[int, str]:
        """A code within the server's ±1 step window that no successful login used yet.

        The previous step is the lowest the server accepts, but only until the next step
        boundary: a request that crosses it is checked against a window one step later.
        Within ``TOTP_MARGIN`` of a boundary the current step is the lowest safe one.
        """
        lowest = self.totp.timecode((now or datetime.now(UTC)) + TOTP_MARGIN) - 1
        step = max(self._used + 1, lowest)
        return step, self.totp.generate_otp(step)

    def login(self, password: str = PASSWORD, code: str | None = None, user: str = OWNER) -> Any:
        step, fresh = self._fresh_code()
        response = self.client.post(
            "/auth/login",
            json={"username": user, "password": password, "totp_code": code or fresh},
        )
        if response.status_code == 200 and code is None:
            self._used = step  # the server now rejects this step and earlier ones
        return response

    def next_code(self) -> str:
        return self._fresh_code()[1]

    def sql(self, statement: str, **params: Any) -> Any:
        with self.sync.begin() as conn:
            return conn.execute(text(statement), params)

    def audit_actions(self) -> list[str]:
        return [r.action for r in self.sql("SELECT action FROM audit_events ORDER BY occurred_at")]


def test_a_test_login_code_survives_a_step_boundary() -> None:
    """Regression: a code taken just before a 30 s boundary and checked just after it must
    still be in the server's window. Taking the previous step made random tests flaky."""
    totp = pyotp.TOTP(pyotp.random_base32())
    env = Env("postgresql+psycopg://unused@127.0.0.1/unused", None, totp)  # type: ignore[arg-type]
    boundary = datetime.fromtimestamp((totp.timecode(datetime.now(UTC)) + 1) * 30, UTC)
    latency = timedelta(seconds=1)  # a slow request; CI's are milliseconds
    # The first two cross the boundary in flight; the others stay inside one step.
    for before in ("0.1", "0.9", "1.5", "4.9", "5.1", "20"):
        taken = boundary - timedelta(seconds=float(before))
        step, code = env._fresh_code(taken)
        assert service._matching_totp_step(totp.secret, code, taken + latency) == step, before
    env.sync.dispose()


@pytest.fixture
def env(migrated_db_url: str, make_settings: Callable[..., Settings]) -> Iterator[Env]:
    keys = AuthKeys(SECRET_KEY)
    _, uri = _run(
        lambda conn: service.create_owner(conn, keys, name=OWNER, password=PASSWORD),
        migrated_db_url,
    )
    settings = make_settings(database_url=migrated_db_url, app_secret_key=SECRET_KEY)
    app = create_app(settings)

    @app.get("/test/knowledge-write")
    async def needs_write(
        p: Annotated[Principal, Depends(require_scope(Scope.KNOWLEDGE_WRITE))],
    ) -> dict[str, str]:
        return {"principal": p.name}

    with TestClient(app, base_url="https://testserver") as client:
        e = Env(migrated_db_url, client, pyotp.parse_uri(uri))  # type: ignore[arg-type]
        yield e
        e.sync.dispose()


def test_login_sets_hardened_cookie_and_session_works(env: Env) -> None:
    response = env.login()
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["principal"] == OWNER and body["csrf_token"]
    cookie = response.headers["set-cookie"]
    assert cookie.startswith(f"{SESSION_COOKIE}=")
    for attribute in ("HttpOnly", "Secure", "SameSite=strict", "Path=/"):
        assert attribute.lower() in cookie.lower()
    assert "domain=" not in cookie.lower()  # __Host- forbids Domain

    session = env.client.get("/auth/session")
    assert session.status_code == 200
    assert session.json()["csrf_token"] == body["csrf_token"]
    assert "auth.login_succeeded" in env.audit_actions()
    # Only a hash of the token is stored.
    token = env.client.cookies[SESSION_COOKIE]
    stored = env.sql("SELECT token_hash FROM sessions").scalar_one()
    assert token.encode() not in bytes(stored)


@pytest.mark.parametrize(
    ("user", "password", "use_bad_code"),
    [("nobody", PASSWORD, False), (OWNER, "wrong password!!", False), (OWNER, PASSWORD, True)],
)
def test_failures_are_indistinguishable(
    env: Env, user: str, password: str, use_bad_code: bool
) -> None:
    code = "000000" if use_bad_code else None
    response = env.login(password=password, code=code, user=user)
    if use_bad_code and env.totp.verify("000000", valid_window=1):  # pragma: no cover
        pytest.skip("000000 happens to be valid right now")
    assert response.status_code == 401
    assert response.json() == {"detail": "invalid credentials"}
    assert SESSION_COOKIE not in response.headers.get("set-cookie", "")
    assert env.audit_actions()[-1] == "auth.login_failed"


OTHER_DIGITS = str.maketrans(
    "0123456789", "\u0660\u0661\u0662\u0663\u0664\u0665\u0666\u0667\u0668\u0669"
)
LONE_SURROGATE = "\\ud800"  # as JSON: no UTF-8 text can hold it


def _outcome(env: Env, path: str, headers: dict[str, str], **body: str) -> tuple[Any, ...]:
    """What a caller sees, and what was counted and recorded."""
    env.sql("UPDATE owner_credentials SET failed_attempts = 0, locked_until = NULL")
    recorded = len(env.audit_actions())
    raw = json.dumps(body).replace("SURROGATE", LONE_SURROGATE)
    response = env.client.post(
        path, content=raw, headers={"Content-Type": "application/json", **headers}
    )
    counted = env.sql("SELECT failed_attempts FROM owner_credentials").scalar_one()
    seen = response.json()["detail"]
    if response.status_code == 422:
        seen = [(e["type"], e["loc"]) for e in seen]
    return response.status_code, seen, counted, env.audit_actions()[recorded:]


@pytest.mark.parametrize("name", ["other digits", "superscripts", "letters"])
def test_a_malformed_code_says_nothing_about_the_password(env: Env, name: str) -> None:
    """Regression: a six-digit code in non-ASCII digits crashed the check, but only once the
    password was right: 500 against 401, neither counted nor recorded."""
    code = {
        "other digits": env.next_code().translate(OTHER_DIGITS),
        "superscripts": "\u00b2" * 6,
        "letters": "abcdef",
    }[name]
    right, wrong = (
        _outcome(env, "/auth/login", {}, username=OWNER, password=p, totp_code=code)
        for p in (PASSWORD, "wrong-password")
    )
    assert right == wrong
    assert right[0] == 422  # refused before the password is looked at

    headers = {CSRF_HEADER: env.login().json()["csrf_token"]}
    right, wrong = (
        _outcome(
            env,
            "/auth/password",
            headers,
            current_password=p,
            new_password="another-long-password",
            totp_code=code,
        )
        for p in (PASSWORD, "wrong-password")
    )
    assert right == wrong == (403, "re-authentication failed", 1, ["auth.reauth_failed"])


def test_a_password_that_is_no_text_is_a_failed_attempt(env: Env) -> None:
    headers = {CSRF_HEADER: env.login().json()["csrf_token"]}
    found = _outcome(
        env,
        "/auth/password",
        headers,
        current_password="SURROGATE",
        new_password="another-long-password",
        totp_code=env.next_code(),
    )
    assert found == (403, "re-authentication failed", 1, ["auth.reauth_failed"])


def test_totp_code_cannot_be_replayed(env: Env) -> None:
    code = env.next_code()
    assert env.login(code=code).status_code == 200
    env.client.cookies.clear()
    assert env.login(code=code).status_code == 401
    reasons = [
        r.payload["reason"]
        for r in env.sql("SELECT payload FROM audit_events WHERE action = 'auth.login_failed'")
    ]
    assert reasons == ["totp_replayed"]


def test_lockout_after_repeated_failures_then_recovers(env: Env) -> None:
    for _ in range(service.MAX_FAILED_ATTEMPTS):
        assert env.login(password="wrong password!!").status_code == 401
    # Correct credentials are refused while locked, with the same generic answer.
    locked = env.login()
    assert locked.status_code == 401 and locked.json() == {"detail": "invalid credentials"}
    assert "auth.owner_locked" in env.audit_actions()
    env.sql("UPDATE owner_credentials SET locked_until = now() - interval '1 second'")
    assert env.login().status_code == 200


def test_state_change_requires_csrf_then_logout_ends_session(env: Env) -> None:
    csrf = env.login().json()["csrf_token"]
    assert env.client.post("/auth/logout").status_code == 403
    assert env.client.post("/auth/logout", headers={CSRF_HEADER: "forged"}).status_code == 403
    assert env.client.post("/auth/logout", headers={CSRF_HEADER: csrf}).status_code == 204
    # The old cookie value is dead server-side, even if a client kept it.
    stale = env.sql("SELECT count(*) FROM sessions WHERE revoked_at IS NOT NULL").scalar_one()
    assert stale == 1
    assert env.client.get("/auth/session").status_code == 401


def test_unauthenticated_and_garbage_credentials_are_rejected(env: Env) -> None:
    assert env.client.get("/auth/session").status_code == 401
    env.client.cookies.set(SESSION_COOKIE, "not-a-session")
    assert env.client.get("/auth/session").status_code == 401
    env.client.cookies.clear()
    for header in ("Bearer", "Bearer tpa_nope", "Basic abc", "Token x"):
        assert env.client.get("/auth/session", headers={"Authorization": header}).status_code == 401


def test_idle_and_absolute_expiry(env: Env) -> None:
    env.login()
    env.sql("UPDATE sessions SET last_seen_at = now() - interval '3 hours'")
    assert env.client.get("/auth/session").status_code == 401
    env.client.cookies.clear()
    env.login()
    env.sql("UPDATE sessions SET expires_at = now() - interval '1 second' WHERE revoked_at IS NULL")
    assert env.client.get("/auth/session").status_code == 401


def test_agent_tokens_are_scoped_and_never_owner(env: Env) -> None:
    now = datetime.now(UTC)
    read_token = _run(
        lambda conn: service.create_agent_token(
            conn,
            agent_name="research-agent",
            scopes=frozenset({Scope.KNOWLEDGE_READ}),
            ttl=timedelta(days=1),
            now=now,
        ),
        env.url,
    )
    bearer = {"Authorization": f"Bearer {read_token}"}
    me = env.client.get("/auth/session", headers=bearer)
    assert me.status_code == 200 and me.json()["kind"] == "agent"
    assert me.json()["csrf_token"] is None
    # Missing scope, and owner-only routes, are both forbidden.
    assert env.client.get("/test/knowledge-write", headers=bearer).status_code == 403
    assert env.client.post("/auth/logout", headers=bearer).status_code == 403
    # Only the hash is stored.
    assert read_token.encode() not in bytes(
        env.sql("SELECT token_hash FROM agent_tokens").scalar_one()
    )

    prefix = read_token[: len(service.AGENT_TOKEN_PREFIX) + 8]
    assert _run(lambda conn: service.revoke_agent_token(conn, prefix, now=now), env.url)
    assert env.client.get("/auth/session", headers=bearer).status_code == 401


def test_expired_agent_token_rejected_and_ttl_bounded(env: Env) -> None:
    now = datetime.now(UTC)
    token = _run(
        lambda conn: service.create_agent_token(
            conn,
            agent_name="a",
            scopes=frozenset({Scope.KNOWLEDGE_READ}),
            ttl=timedelta(days=1),
            now=now,
        ),
        env.url,
    )
    env.sql(
        "UPDATE agent_tokens SET created_at = now() - interval '2 days', "
        "expires_at = now() - interval '1 second'"
    )
    assert (
        env.client.get("/auth/session", headers={"Authorization": f"Bearer {token}"}).status_code
        == 401
    )
    with pytest.raises(ValueError, match="lifetime"):
        _run(
            lambda conn: service.create_agent_token(
                conn,
                agent_name="a",
                scopes=frozenset({Scope.KNOWLEDGE_READ}),
                ttl=timedelta(days=91),
                now=now,
            ),
            env.url,
        )
    with pytest.raises(ValueError, match="not an agent"):
        _run(
            lambda conn: service.create_agent_token(
                conn,
                agent_name=OWNER,
                scopes=frozenset({Scope.KNOWLEDGE_READ}),
                ttl=timedelta(days=1),
                now=now,
            ),
            env.url,
        )


def test_secrets_at_rest_and_single_owner(env: Env) -> None:
    row = env.sql("SELECT password_hash, totp_secret_enc FROM owner_credentials").one()
    assert row.password_hash.startswith("$argon2id$")
    assert env.totp.secret not in row.totp_secret_enc
    with pytest.raises(IntegrityError, match="uq_principals_single_owner"):
        _run(
            lambda conn: service.create_owner(
                conn, AuthKeys(SECRET_KEY), name="second-owner", password=PASSWORD
            ),
            env.url,
        )


def test_auth_fails_closed_without_secret_key(
    migrated_db_url: str, make_settings: Callable[..., Settings]
) -> None:
    app = create_app(make_settings(database_url=migrated_db_url))
    with TestClient(app, base_url="https://testserver") as client:
        response = client.post(
            "/auth/login", json={"username": OWNER, "password": PASSWORD, "totp_code": "123456"}
        )
        assert response.status_code == 503
        assert client.get("/auth/session").status_code == 503
