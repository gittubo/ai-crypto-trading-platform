"""Strategy holds (ADR 0011 §2) against PostgreSQL: the service, the API, the database
guard, the risk check and the executor."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from app.auth.service import Principal, Scope
from app.execution.executor import NotExecutableError
from app.risk import holds
from app.risk.holds import HoldConflictError, HoldStateUnknownError, held_for_entry
from tests.auth.test_auth_api import PASSWORD, _run
from tests.conftest import UNREACHABLE_DATABASE_URL, requires_db
from tests.execution.test_executor import approved, execute, orders
from tests.research.conftest import REnv
from tests.risk.test_checks import (
    check,
    close_intent,
    decide,
    failed,
    hold,
    owner_of,
    position,
    principal_of,
)

pytestmark = requires_db

HOLDS = "/risk/holds"
RELEASE = "/risk/holds/release"


def version_id(env: REnv, strategy_id: int = 1) -> int:
    return int(
        env.sql("SELECT id FROM strategy_versions WHERE strategy_id = :s", s=strategy_id).scalar()
    )


def hold_as(
    env: REnv, who: Principal, vid: int, reason: str = "drawdown", condition: str | None = None
) -> tuple[holds.HoldEvent, bool]:
    result: tuple[holds.HoldEvent, bool] = _run(
        lambda c: holds.hold(c, who, vid, reason=reason, condition=condition), env.url
    )
    return result


def release_as(env: REnv, who: Principal, vid: int) -> holds.HoldEvent:
    event: holds.HoldEvent = _run(
        lambda c: holds.release(c, who, vid, reason="looked at it"), env.url
    )
    return event


def events(env: REnv) -> list[tuple[int, str, str]]:
    rows = env.sql("SELECT version_id, action, source FROM strategy_holds ORDER BY id")
    return [(r.version_id, r.action, r.source) for r in rows]


def _release_api(env: REnv, vid: int, **over: Any) -> Any:
    step, code = env._fresh_code()
    body = {
        "version_id": vid,
        "reason": "checked the strategy",
        "password": PASSWORD,
        "totp_code": code,
    } | over
    response = env.post(RELEASE, body)
    if response.status_code == 200:
        env._used = step
    return response


# -- the service -------------------------------------------------------------------------------


def test_an_owner_hold_is_recorded_once_and_twice_is_harmless(ready: REnv) -> None:
    vid = version_id(ready)
    first, changed = hold_as(ready, owner_of(ready), vid)
    assert changed is True and first.action == "hold" and first.source == "owner"
    assert first.condition is None and first.by == "owner"
    again, changed_again = hold_as(ready, owner_of(ready), vid, reason="pressed again")
    assert changed_again is False and again.id == first.id
    assert events(ready) == [(vid, "hold", "owner")]
    assert ready.audit_actions()[-1] == "risk.strategy_held"


def test_the_monitor_holds_on_a_named_condition(ready: REnv) -> None:
    vid = version_id(ready)
    system = principal_of(ready, "system")
    with pytest.raises(ValueError, match="condition"):
        hold_as(ready, system, vid)
    with pytest.raises(ValueError, match="condition"):
        hold_as(ready, system, vid, condition="Not A Condition")
    event, changed = hold_as(ready, system, vid, condition="max_drawdown")
    assert changed and event.source == "monitor" and event.condition == "max_drawdown"


def test_an_owner_hold_names_no_condition(ready: REnv) -> None:
    with pytest.raises(ValueError, match="no condition"):
        hold_as(ready, owner_of(ready), version_id(ready), condition="max_drawdown")
    assert events(ready) == []


def test_agents_may_not_hold(ready: REnv) -> None:
    agent = principal_of(ready.as_agent(*Scope), "agent")
    with pytest.raises(PermissionError):
        hold_as(ready, agent, version_id(ready))
    assert events(ready) == []


def test_only_the_owner_releases(ready: REnv) -> None:
    vid = version_id(ready)
    system = principal_of(ready, "system")
    hold_as(ready, system, vid, condition="max_drawdown")
    with pytest.raises(PermissionError):
        release_as(ready, system, vid)
    released = release_as(ready, owner_of(ready), vid)
    assert released.action == "release"
    assert events(ready) == [(vid, "hold", "monitor"), (vid, "release", "owner")]
    assert ready.audit_actions()[-1] == "risk.strategy_released"


def test_releasing_a_version_not_held_is_a_conflict(ready: REnv) -> None:
    with pytest.raises(HoldConflictError):
        release_as(ready, owner_of(ready), version_id(ready))


def test_an_unknown_version_cannot_be_held(ready: REnv) -> None:
    with pytest.raises(LookupError):
        hold_as(ready, owner_of(ready), 999_999)


def test_holds_are_per_version(ready: REnv) -> None:
    one, two = version_id(ready, 1), version_id(ready, 2)
    hold_as(ready, owner_of(ready), one)
    held = _run(holds.active_holds, ready.url)
    assert [h.version_id for h in held] == [one]
    assert _run(lambda c: holds.is_held(c, two), ready.url) is None
    release_as(ready, owner_of(ready), one)
    assert _run(holds.active_holds, ready.url) == []


def test_the_executor_check_fails_closed() -> None:
    async def go() -> None:
        engine = create_async_engine(UNREACHABLE_DATABASE_URL)
        try:
            await held_for_entry(engine, 1)
        finally:
            await engine.dispose()

    with pytest.raises(HoldStateUnknownError):
        asyncio.run(go())


# -- the database guard ------------------------------------------------------------------------

INSERT = (
    "INSERT INTO strategy_holds (version_id, action, source, condition, reason, principal_id) "
    "SELECT v.id, :a, :s, :c, 'r', p.id FROM strategy_versions v, principals p "
    "WHERE v.strategy_id = 1 AND p.kind = :k ORDER BY p.id LIMIT 1"
)
OWNER_HOLD = {"a": "hold", "s": "owner", "c": None, "k": "owner"}


@pytest.mark.parametrize(
    ("setup", "statement", "params", "message"),
    [
        ([], INSERT, OWNER_HOLD | {"k": "agent"}, "not allowed for this principal"),
        ([], INSERT, OWNER_HOLD | {"k": "system"}, "not allowed for this principal"),
        ([], INSERT, OWNER_HOLD | {"s": "monitor", "c": "x"}, "not allowed for this principal"),
        ([], INSERT, OWNER_HOLD | {"c": "x"}, "ck_strategy_holds_condition"),
        ([], INSERT, {"a": "hold", "s": "monitor", "c": None, "k": "system"}, "ck_strategy"),
        ([], INSERT, OWNER_HOLD | {"a": "release"}, "already release"),
        ([OWNER_HOLD], INSERT, OWNER_HOLD, "already hold"),
        (
            [{"a": "hold", "s": "monitor", "c": "x", "k": "system"}],
            INSERT,
            {"a": "release", "s": "owner", "c": None, "k": "system"},
            "not allowed for this principal",
        ),
        ([OWNER_HOLD], "UPDATE strategy_holds SET reason = 'x'", {}, "UPDATE is not allowed"),
        ([OWNER_HOLD], "DELETE FROM strategy_holds", {}, "DELETE is not allowed"),
        ([OWNER_HOLD], "TRUNCATE strategy_holds CASCADE", {}, "TRUNCATE is not allowed"),
    ],
)
def test_the_database_guards_holds(
    ready: REnv,
    setup: list[dict[str, Any]],
    statement: str,
    params: dict[str, Any],
    message: str,
) -> None:
    ready.as_agent(*Scope)  # so an agent principal exists
    for row in setup:
        ready.sql(INSERT, **row)
    with pytest.raises(DBAPIError, match=message):
        ready.sql(statement, **params)


# -- what a hold blocks ------------------------------------------------------------------------


def test_a_held_version_cannot_open_a_position(ready: REnv) -> None:
    hold_as(ready, owner_of(ready), version_id(ready, 1), reason="looks wrong")
    result = check(ready, decide(ready).id)
    assert result.outcome == "rejected" and failed(result) == {"strategy_hold"}
    assert "looks wrong" in result.failures[0]["detail"]


def test_a_hold_on_another_version_does_not_block(ready: REnv) -> None:
    hold_as(ready, owner_of(ready), version_id(ready, 2))
    assert check(ready, decide(ready).id).outcome == "approved"


def test_a_held_version_may_still_exit(ready: REnv) -> None:
    entry = decide(ready)
    hold(ready, position("BTC-USD", "1"), cash="9900")
    hold_as(ready, owner_of(ready), version_id(ready, 2))
    result = check(ready, close_intent(ready, entry, strategy_id=2))
    assert result.outcome == "approved", result.failures


def test_an_approval_given_before_the_hold_is_not_executed(ready: REnv) -> None:
    check_id = approved(ready)
    hold_as(ready, owner_of(ready), version_id(ready, 1), reason="paused by hand")
    with pytest.raises(NotExecutableError, match="held by owner: paused by hand"):
        execute(ready, check_id)
    assert orders(ready) == 0

    release_as(ready, owner_of(ready), version_id(ready, 1))
    assert execute(ready, check_id).risk_check_id == check_id


# -- the API -----------------------------------------------------------------------------------


def test_the_owner_holds_and_releases_through_the_api(ready: REnv) -> None:
    owner = ready.as_owner()
    vid = version_id(owner)
    assert owner.get(HOLDS).json() == {"changed": None, "held": [], "history": []}

    held = owner.post(HOLDS, {"version_id": vid, "reason": "odd fills"})
    assert held.status_code == 200, held.text
    body = held.json()
    assert body["changed"] is True and [h["version_id"] for h in body["held"]] == [vid]
    assert body["held"][0]["strategy_id"] == 1 and body["held"][0]["version_number"] == 1
    assert owner.post(HOLDS, {"version_id": vid, "reason": "again"}).json()["changed"] is False

    refused = _release_api(owner, vid, password="not the password")
    assert refused.status_code == 403
    assert owner.get(HOLDS).json()["held"] != []

    released = _release_api(owner, vid)
    assert released.status_code == 200, released.text
    assert released.json()["held"] == []
    assert [h["action"] for h in released.json()["history"]] == ["release", "hold"]
    assert owner.audit_actions()[-2:] == ["auth.reauth_succeeded", "risk.strategy_released"]


def test_api_errors(ready: REnv) -> None:
    owner = ready.as_owner()
    assert owner.post(HOLDS, {"version_id": 999_999, "reason": "x"}).status_code == 404
    assert owner.post(HOLDS, {"version_id": version_id(owner), "reason": ""}).status_code == 422
    assert _release_api(owner, version_id(owner)).status_code == 409


def test_credentials_are_never_echoed(ready: REnv) -> None:
    owner = ready.as_owner()
    vid = version_id(owner)
    owner.post(HOLDS, {"version_id": vid, "reason": "x"})
    secret = "hunter2-do-not-echo"
    for over in ({"reason": ""}, {"totp_code": "12"}, {"extra": 1}):
        response = _release_api(owner, vid, password=secret, **over)
        assert response.status_code in (403, 422), response.text
        assert secret not in response.text


def test_agents_can_neither_read_nor_change_holds(ready: REnv) -> None:
    vid = version_id(ready)
    agent = ready.as_agent(*Scope)
    assert agent.get(HOLDS).status_code == 403
    assert agent.post(HOLDS, {"version_id": vid, "reason": "agent"}).status_code == 403
    body = {"version_id": vid, "reason": "a", "password": PASSWORD, "totp_code": "000000"}
    assert agent.post(RELEASE, body).status_code == 403
    assert ready.client.get(HOLDS).status_code == 401
    assert events(ready) == []
