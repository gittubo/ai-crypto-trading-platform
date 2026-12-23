"""Publishing and loading the owner's risk policy (ADR 0009 §2) against PostgreSQL."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from app.auth.service import Principal, PrincipalKind, Scope
from app.risk.policy import RiskPolicy
from app.risk.service import (
    PolicyConflictError,
    RiskUnavailableError,
    load_active_policy,
    publish_policy,
)
from tests.auth.test_auth_api import PASSWORD, _run
from tests.conftest import UNREACHABLE_DATABASE_URL, requires_db
from tests.research.conftest import REnv, renv  # noqa: F401  (fixture)
from tests.risk.test_policy import example

pytestmark = requires_db

POLICY = "/risk/policy"
POLICIES = "/risk/policies"


@pytest.fixture
def owner(renv: REnv) -> REnv:  # noqa: F811
    return renv.as_owner()


def _owner_principal(env: REnv) -> Principal:
    (row,) = env.sql("SELECT id, name FROM principals WHERE kind = 'owner'")
    return Principal(row.id, PrincipalKind.OWNER, row.name, frozenset())


def _publish_directly(env: REnv, expected: int | None, **overrides: Any) -> Any:
    """Through the service, without re-authentication (the API's job), so a test can set
    up several versions without spending a TOTP step on each."""
    return _run(
        lambda conn: publish_policy(
            conn,
            _owner_principal(env),
            RiskPolicy.model_validate(example(**overrides)),
            account_id="legacy",
            rationale="set up by the test",
            expected_version=expected,
        ),
        env.url,
    )


def _publish(env: REnv, expected: int | None = None, **over: Any) -> Any:
    """Through the API, re-authenticating with a fresh code."""
    step, code = env._fresh_code()
    body = {
        "policy": example(**over.pop("policy", {})),
        "rationale": "first paper limits",
        "expected_version": expected,
        "password": PASSWORD,
        "totp_code": code,
    } | over
    response = env.post(POLICIES, body)
    if response.status_code == 201:
        env._used = step
    return response


def test_without_a_policy_nothing_is_available(owner: REnv) -> None:
    body = owner.get(POLICY).json()
    assert body["available"] is False
    assert body["unavailable_reason"] == "no_policy" and body["active"] is None


def test_the_owner_publishes_a_policy_after_reauthenticating(owner: REnv) -> None:
    response = _publish(owner)
    assert response.status_code == 201, response.text
    stored = response.json()
    assert stored["version"] == 1 and stored["verified"] is True
    assert stored["policy"] == RiskPolicy.model_validate(example()).model_dump(mode="json")
    assert stored["created_by"] == "owner"

    active = owner.get(POLICY).json()
    assert active["available"] is True and active["active"]["version"] == 1
    assert owner.get(POLICIES).json()[0]["content_sha256"] == stored["content_sha256"]
    actions = owner.audit_actions()
    assert actions[-2:] == ["auth.reauth_succeeded", "risk.policy_published"]


@pytest.mark.parametrize("bad", ["password", "code", "replayed_code"])
def test_a_failed_reauthentication_publishes_nothing(owner: REnv, bad: str) -> None:
    override: dict[str, Any] = {}
    if bad == "password":
        override["password"] = "not the password"
    elif bad == "code":
        override["totp_code"] = "000000" if owner.next_code() != "000000" else "111111"
    else:  # the step the sign-in already used
        override["totp_code"] = owner.totp.generate_otp(owner._used)
    response = _publish(owner, **override)
    assert response.status_code == 403, response.text
    assert response.json()["detail"] == "re-authentication failed"
    assert owner.sql("SELECT count(*) FROM risk_policies").scalar() == 0
    assert owner.audit_actions()[-1] == "auth.reauth_failed"


def test_credentials_are_never_echoed(owner: REnv) -> None:
    secret = "hunter2-do-not-echo"
    for override in (
        {"policy": {"max_leverage": 3}},  # a validation error
        {"rationale": ""},  # another
        {"totp_code": "12"},  # a failed re-authentication
    ):
        response = _publish(owner, password=secret, **override)
        assert response.status_code in (403, 422), response.text
        assert secret not in response.text


def test_a_stale_version_is_refused(owner: REnv) -> None:
    _publish_directly(owner, None)
    response = _publish(owner, expected=None, policy={"max_drawdown_pct": "12"})
    assert response.status_code == 409 and "reload first" in response.json()["detail"]
    assert owner.sql("SELECT count(*) FROM risk_policies").scalar() == 1


def test_versions_follow_each_other_and_the_newest_is_active(owner: REnv) -> None:
    _publish_directly(owner, None)
    _publish_directly(owner, 1, max_drawdown_pct="12")
    with pytest.raises(PolicyConflictError, match="nothing to publish"):
        _publish_directly(owner, 2, max_drawdown_pct="12")
    with pytest.raises(PolicyConflictError, match="reload first"):
        _publish_directly(owner, 1, max_drawdown_pct="13")
    active = owner.get(POLICY).json()["active"]
    assert active["version"] == 2 and active["policy"]["max_drawdown_pct"] == "12"
    assert [p["version"] for p in owner.get(POLICIES).json()] == [2, 1]


def test_agents_cannot_read_or_publish(renv: REnv) -> None:  # noqa: F811
    agent = renv.as_agent(*Scope)
    assert agent.get(POLICY).status_code == 403
    assert agent.get(POLICIES).status_code == 403
    response = agent.post(
        POLICIES,
        {
            "policy": example(),
            "rationale": "agent",
            "expected_version": None,
            "password": PASSWORD,
            "totp_code": renv.next_code(),
        },
    )
    assert response.status_code == 403
    assert renv.sql("SELECT count(*) FROM risk_policies").scalar() == 0


def test_the_service_refuses_a_principal_that_is_not_the_owner(owner: REnv) -> None:
    agent = Principal(_owner_principal(owner).id, PrincipalKind.AGENT, "researcher", frozenset())
    with pytest.raises(PermissionError):
        _run(
            lambda conn: publish_policy(
                conn,
                agent,
                RiskPolicy.model_validate(example()),
                account_id="legacy",
                rationale="x",
                expected_version=None,
            ),
            owner.url,
        )


def _tamper(env: REnv, version: int, statement: str) -> None:
    env.sql("ALTER TABLE risk_policies DISABLE TRIGGER USER")
    try:
        env.sql(statement, v=version)
    finally:
        env.sql("ALTER TABLE risk_policies ENABLE TRIGGER USER")


@pytest.mark.parametrize(
    "statement",
    [
        # changed limits, same stored hash
        "UPDATE risk_policies SET body = jsonb_set(body, '{max_drawdown_pct}', '\"49\"') "
        "WHERE version = :v",
        # a body the contract refuses
        "UPDATE risk_policies SET body = body || '{\"max_leverage\": 5}' WHERE version = :v",
        # a hash that is not the body's
        "UPDATE risk_policies SET content_sha256 = repeat('0', 64) WHERE version = :v",
    ],
)
def test_a_tampered_newest_policy_makes_risk_unavailable(owner: REnv, statement: str) -> None:
    _publish_directly(owner, None)
    _publish_directly(owner, 1, max_drawdown_pct="12")
    _tamper(owner, 2, statement)
    body = owner.get(POLICY).json()
    # The intact version 1 is not used in its place.
    assert body["available"] is False and body["unavailable_reason"] == "invalid_policy"
    listed = owner.get(POLICIES).json()
    assert [(p["version"], p["verified"]) for p in listed] == [(2, False), (1, True)]
    assert listed[0]["policy"] is None


def test_an_unreachable_database_makes_risk_unavailable() -> None:
    async def go() -> RiskUnavailableError:
        engine = create_async_engine(UNREACHABLE_DATABASE_URL)
        try:
            with pytest.raises(RiskUnavailableError) as caught:
                await load_active_policy(engine, "legacy", "paper")
            return caught.value
        finally:
            await engine.dispose()

    error = asyncio.run(go())
    assert error.reason == "database_unavailable"


@pytest.mark.parametrize(
    "statement, message",
    [
        ("UPDATE risk_policies SET rationale = 'x'", "append-only"),
        ("DELETE FROM risk_policies", "append-only"),
        ("TRUNCATE risk_policies CASCADE", "append-only"),
        (
            "INSERT INTO risk_policies (account_id, environment, version, contract_version, body, "
            "content_sha256, rationale, created_by) SELECT account_id, 'paper', 3, '1', body, "
            "content_sha256, 'skip', created_by FROM risk_policies",
            "not the next version",
        ),
        (
            "INSERT INTO risk_policies (account_id, environment, version, contract_version, body, "
            "content_sha256, rationale, created_by) SELECT account_id, 'paper', 2, '1', body, "
            "content_sha256, 'agent', (SELECT id FROM principals WHERE kind = 'agent') "
            "FROM risk_policies",
            "only the owner",
        ),
        (
            "INSERT INTO risk_policies (account_id, environment, version, contract_version, body, "
            "content_sha256, rationale, created_by) SELECT account_id, 'live', 1, '1', body, "
            "content_sha256, 'live', created_by FROM risk_policies",
            "ck_risk_policies_environment",
        ),
    ],
)
def test_the_database_keeps_policies_append_only_and_owner_published(
    renv: REnv,  # noqa: F811
    statement: str,
    message: str,
) -> None:
    renv.as_agent(Scope.STRATEGIES_READ)  # creates an agent principal
    _publish_directly(renv, None)
    with pytest.raises(DBAPIError, match=message):
        renv.sql(statement)
    assert renv.sql("SELECT count(*) FROM risk_policies").scalar() == 1
