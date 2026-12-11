"""The kill switch (ADR 0009 §4, plan amendment A4) against PostgreSQL."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from app import cli
from app.auth.service import Principal, PrincipalKind, Scope
from app.core.config import get_settings
from app.risk import kill_switch
from app.risk.kill_switch import TradingHaltedError, ensure_trading_allowed
from tests.auth.test_auth_api import PASSWORD, _run
from tests.conftest import UNREACHABLE_DATABASE_URL, requires_db
from tests.research.conftest import REnv, renv  # noqa: F401  (fixture)

pytestmark = requires_db

STATE = "/risk/kill-switch"
ENGAGE = "/risk/kill-switch/engage"
RELEASE = "/risk/kill-switch/release"


@pytest.fixture
def owner(renv: REnv) -> REnv:  # noqa: F811
    return renv.as_owner()


def _halted(url: str) -> str | None:
    """None when trading is allowed, else why it is halted."""

    async def go() -> str | None:
        engine = create_async_engine(url)
        try:
            await ensure_trading_allowed(engine)
            return None
        except TradingHaltedError as exc:
            return str(exc)
        finally:
            await engine.dispose()

    return asyncio.run(go())


def _release(env: REnv, **over: Any) -> Any:
    step, code = env._fresh_code()
    body = {"reason": "checked the exchange", "password": PASSWORD, "totp_code": code} | over
    response = env.post(RELEASE, body)
    if response.status_code == 200:
        env._used = step
    return response


def _events(env: REnv) -> list[tuple[str, str]]:
    rows = env.sql("SELECT action, via FROM kill_switch_events ORDER BY id")
    return [(r.action, r.via) for r in rows]


def test_a_switch_never_engaged_allows_trading(owner: REnv) -> None:
    body = owner.get(STATE).json()
    assert body == {"engaged": False, "changed": None, "last": None, "history": []}
    assert _halted(owner.url) is None


def test_engaging_halts_trading_and_twice_is_harmless(owner: REnv) -> None:
    first = owner.post(ENGAGE, {"reason": "exchange incident"})
    assert first.status_code == 200, first.text
    assert first.json()["engaged"] is True and first.json()["changed"] is True
    assert first.json()["last"]["open_positions"] == "leave_open"
    assert first.json()["last"]["by"] == "owner"
    again = owner.post(ENGAGE, {"reason": "pressed again"})
    assert again.status_code == 200 and again.json()["changed"] is False
    assert _events(owner) == [("engage", "api")]
    assert owner.audit_actions()[-1] == "risk.kill_switch_engaged"
    halted = _halted(owner.url)
    assert halted is not None and "exchange incident" in halted


def test_release_needs_reauthentication(owner: REnv) -> None:
    owner.post(ENGAGE, {"reason": "incident"})
    refused = _release(owner, password="not the password")
    assert refused.status_code == 403
    assert refused.json()["detail"] == "re-authentication failed"
    assert owner.get(STATE).json()["engaged"] is True
    assert _halted(owner.url) is not None

    released = _release(owner)
    assert released.status_code == 200, released.text
    assert released.json()["engaged"] is False
    assert [e["action"] for e in released.json()["history"]] == ["release", "engage"]
    assert owner.audit_actions()[-2:] == ["auth.reauth_succeeded", "risk.kill_switch_released"]
    assert _halted(owner.url) is None


def test_releasing_a_switch_that_is_not_engaged_is_a_conflict(owner: REnv) -> None:
    response = _release(owner)
    assert response.status_code == 409
    assert _events(owner) == []


def test_credentials_are_never_echoed(owner: REnv) -> None:
    secret = "hunter2-do-not-echo"
    owner.post(ENGAGE, {"reason": "incident"})
    for over in ({"reason": ""}, {"totp_code": "12"}, {"extra": 1}):
        response = _release(owner, password=secret, **over)
        assert response.status_code in (403, 422), response.text
        assert secret not in response.text
    assert owner.get(STATE).json()["engaged"] is True


def test_agents_can_neither_read_nor_change_the_switch(renv: REnv) -> None:  # noqa: F811
    agent = renv.as_agent(*Scope)
    assert agent.get(STATE).status_code == 403
    assert agent.post(ENGAGE, {"reason": "agent"}).status_code == 403
    response = agent.post(
        RELEASE, {"reason": "agent", "password": PASSWORD, "totp_code": renv.next_code()}
    )
    assert response.status_code == 403
    assert _events(renv) == []


def test_the_cli_engages_without_the_api(
    renv: REnv,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("DATABASE_URL", renv.url)
    get_settings.cache_clear()
    try:
        assert cli.main(["kill-switch", "engage", "--reason", "api is down"]) == 0
        engaged = json.loads(capsys.readouterr().out)
        assert cli.main(["kill-switch", "status"]) == 0
        status = json.loads(capsys.readouterr().out)
    finally:
        get_settings.cache_clear()
    assert engaged["engaged"] is True and engaged["last"]["by"] == "kill-switch-cli"
    assert status == engaged
    assert _events(renv) == [("engage", "cli")]
    assert renv.audit_actions()[-1] == "risk.kill_switch_engaged"


def test_an_unreachable_database_halts_trading() -> None:
    halted = _halted(UNREACHABLE_DATABASE_URL)
    assert halted is not None and "state unknown" in halted


def _principal(env: REnv, kind: str) -> Principal:
    (row,) = env.sql("SELECT id, name FROM principals WHERE kind = :k ORDER BY id LIMIT 1", k=kind)
    return Principal(row.id, PrincipalKind(kind), row.name, frozenset())


def test_the_service_checks_who_may_engage_and_release(renv: REnv) -> None:  # noqa: F811
    renv.as_agent(Scope.STRATEGIES_READ)
    agent, system = _principal(renv, "agent"), _principal(renv, "system")
    with pytest.raises(PermissionError):
        _run(lambda c: kill_switch.engage(c, agent, reason="x", via="api"), renv.url)
    _run(lambda c: kill_switch.engage(c, system, reason="x", via="api"), renv.url)
    with pytest.raises(PermissionError):
        _run(lambda c: kill_switch.release(c, system, reason="x"), renv.url)
    assert _events(renv) == [("engage", "api")]


INSERT = (
    "INSERT INTO kill_switch_events (action, reason, open_positions, via, principal_id) "
    "SELECT :a, 'test', 'leave_open', 'sql', id FROM principals WHERE kind = :k "
    "ORDER BY id LIMIT 1"
)


def test_the_runbook_sql_engages_the_switch(renv: REnv) -> None:  # noqa: F811
    renv.sql(
        "INSERT INTO kill_switch_events (action, reason, open_positions, via, principal_id) "
        "SELECT 'engage', 'runbook', 'leave_open', 'sql', id FROM principals "
        "WHERE name = 'kill-switch-cli'"
    )
    halted = _halted(renv.url)
    assert halted is not None and "kill-switch-cli" in halted


@pytest.mark.parametrize(
    ("setup", "statement", "params", "message"),
    [
        ([], INSERT, {"a": "engage", "k": "agent"}, "not allowed for this principal"),
        ([("engage", "system")], INSERT, {"a": "release", "k": "system"}, "not allowed for"),
        ([], INSERT, {"a": "release", "k": "owner"}, "already release"),
        ([("engage", "owner")], INSERT, {"a": "engage", "k": "system"}, "already engage"),
        ([("engage", "owner")], "UPDATE kill_switch_events SET reason = 'x'", {}, "append-only"),
        ([("engage", "owner")], "DELETE FROM kill_switch_events", {}, "append-only"),
        ([("engage", "owner")], "TRUNCATE kill_switch_events", {}, "append-only"),
    ],
)
def test_the_database_guards_the_switch(
    renv: REnv,  # noqa: F811
    setup: list[tuple[str, str]],
    statement: str,
    params: dict[str, str],
    message: str,
) -> None:
    renv.as_agent(Scope.STRATEGIES_READ)  # so an agent principal exists
    for action, kind in setup:
        renv.sql(INSERT, a=action, k=kind)
    with pytest.raises(DBAPIError, match=message):
        renv.sql(statement, **params)
    assert len(_events(renv)) == len(setup)
