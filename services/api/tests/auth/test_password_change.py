"""The owner's password change, and 422 responses that never echo what was sent."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from argon2 import PasswordHasher
from argon2.exceptions import VerificationError

from app.auth import service
from app.auth.service import AuthKeys, Scope
from tests.auth.test_auth_api import PASSWORD, SECRET_KEY, _run
from tests.conftest import requires_db
from tests.research.conftest import REnv, renv  # noqa: F401  (fixture)

pytestmark = requires_db

NEW = "a different long passphrase"
ROUTE = "/auth/password"


def stored_hash(env: REnv) -> str:
    return str(env.sql("SELECT password_hash FROM owner_credentials").scalar_one())


def matches(env: REnv, password: str) -> bool:
    try:
        return PasswordHasher().verify(stored_hash(env), password)
    except VerificationError:
        return False


def change(env: REnv, current: str = PASSWORD, new: str = NEW, code: str | None = None) -> Any:
    step, fresh = env._fresh_code()
    response = env.post(
        ROUTE, {"current_password": current, "new_password": new, "totp_code": code or fresh}
    )
    if response.status_code in (204, 422):  # re-authenticated: the step is spent
        env._used = step
    return response


def other_session(env: REnv) -> int:
    owner_id = int(env.sql("SELECT id FROM principals WHERE kind = 'owner'").scalar_one())
    _run(
        lambda c: service.create_session(
            c,
            AuthKeys(SECRET_KEY),
            owner_id,
            now=datetime.now(UTC),
            user_agent="another browser",
            client_ip=None,
        ),
        env.url,
    )
    return int(env.sql("SELECT max(id) FROM sessions").scalar_one())


def open_sessions(env: REnv) -> set[int]:
    return {r.id for r in env.sql("SELECT id FROM sessions WHERE revoked_at IS NULL")}


def test_the_owner_changes_the_password_and_other_sessions_end(renv: REnv) -> None:  # noqa: F811
    owner = renv.as_owner()
    (mine,) = open_sessions(owner)
    other = other_session(owner)

    response = change(owner)
    assert response.status_code == 204, response.text
    assert matches(owner, NEW) and not matches(owner, PASSWORD)
    assert open_sessions(owner) == {mine} and other != mine
    assert owner.get("/auth/session").status_code == 200  # this session stays

    (payload,) = [
        dict(r.payload)
        for r in owner.sql(
            "SELECT payload FROM audit_events WHERE action = 'auth.password_changed'"
        )
    ]
    assert payload == {"principal_id": payload["principal_id"], "kept_session_id": mine}
    assert NEW not in str(payload) and PASSWORD not in str(payload)


def test_a_wrong_current_password_or_code_changes_nothing(renv: REnv) -> None:  # noqa: F811
    owner = renv.as_owner()
    before = stored_hash(owner)
    assert change(owner, current="not the password").status_code == 403
    assert change(owner, code="000000").status_code == 403
    assert stored_hash(owner) == before


def test_the_new_password_meets_the_policy(renv: REnv) -> None:  # noqa: F811
    owner = renv.as_owner()
    before = stored_hash(owner)
    short = change(owner, new="short")
    assert short.status_code == 422, short.text
    assert "at least" in short.json()["detail"]
    assert stored_hash(owner) == before


def test_reusing_the_current_password_is_refused(renv: REnv) -> None:  # noqa: F811
    owner = renv.as_owner()
    same = change(owner, new=PASSWORD)
    assert same.status_code == 422 and "differ" in same.json()["detail"]


def test_an_agent_has_no_password_to_change(renv: REnv) -> None:  # noqa: F811
    agent = renv.as_agent(*Scope)
    response = agent.post(
        ROUTE, {"current_password": PASSWORD, "new_password": NEW, "totp_code": "123456"}
    )
    assert response.status_code == 403, response.text


def test_a_validation_error_never_echoes_what_was_sent(renv: REnv) -> None:  # noqa: F811
    owner = renv.as_owner()
    for route, body in (
        (ROUTE, {"current_password": PASSWORD, "new_password": NEW}),  # no totp_code
        ("/risk/kill-switch/release", {"password": PASSWORD}),  # no reason, no code
    ):
        response = owner.post(route, body)
        assert response.status_code == 422, response.text
        assert PASSWORD not in response.text and NEW not in response.text
        errors = response.json()["detail"]
        assert errors and all(set(e) == {"loc", "msg", "type"} for e in errors)
        assert any(e["loc"][-1] == "totp_code" for e in errors)
