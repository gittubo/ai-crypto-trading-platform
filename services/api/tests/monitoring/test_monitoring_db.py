"""The monitoring policy store, version health and the monitoring API (ADR 0011 §4)
against PostgreSQL."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from app.auth.service import Principal, Scope
from app.monitoring.health import VersionHealth
from app.monitoring.policy import MonitoringPolicy
from app.monitoring.service import version_health
from app.monitoring.store import (
    MonitoringPolicyConflictError,
    MonitoringUnavailableError,
    load_active_policy,
    publish_policy,
)
from tests.auth.test_auth_api import PASSWORD, _run
from tests.conftest import UNREACHABLE_DATABASE_URL, requires_db
from tests.execution.test_executor import FIRST_BAR, Clock, approved, bars, execute, m5
from tests.execution.test_executor import match_and_sync as fill_order
from tests.monitoring.test_health import example
from tests.research.conftest import REnv
from tests.risk.test_checks import DECIDED, owner_of, principal_of, unguarded

pytestmark = requires_db

POLICY = "/monitoring/policy"
POLICIES = "/monitoring/policies"
HEALTH = "/monitoring/health"


def publish_as(env: REnv, who: Principal, expected: int | None = None, **over: Any) -> Any:
    """Through the service, without re-authentication (the API's job)."""
    return _run(
        lambda c: publish_policy(
            c,
            who,
            MonitoringPolicy.model_validate(example(**over)),
            rationale="set up by the test",
            expected_version=expected,
        ),
        env.url,
    )


def publish_api(env: REnv, expected: int | None = None, **over: Any) -> Any:
    step, code = env._fresh_code()
    body = {
        "policy": example(**over.pop("policy", {})),
        "rationale": "first paper thresholds",
        "expected_version": expected,
        "password": PASSWORD,
        "totp_code": code,
    } | over
    response = env.post(POLICIES, body)
    if response.status_code in (201, 409):  # re-authenticated: the step is spent
        env._used = step
    return response


def stored_count(env: REnv) -> int:
    return int(env.sql("SELECT count(*) FROM monitoring_policies").scalar())


def healths(env: REnv, now: Any) -> dict[int, VersionHealth]:
    found: list[VersionHealth] = _run(lambda c: version_health(c, now=now), env.url)
    return {h.strategy_id: h for h in found}


# -- publishing --------------------------------------------------------------------------------


def test_without_a_policy_nothing_is_available(ready: REnv) -> None:
    body = ready.as_owner().get(POLICY).json()
    assert body["available"] is False and body["unavailable_reason"] == "no_policy"
    assert body["active"] is None


def test_the_owner_publishes_after_reauthenticating(ready: REnv) -> None:
    owner = ready.as_owner()
    response = publish_api(owner)
    assert response.status_code == 201, response.text
    stored = response.json()
    assert stored["version"] == 1 and stored["verified"] is True
    assert stored["policy"] == MonitoringPolicy.model_validate(example()).model_dump(mode="json")
    active = owner.get(POLICY).json()
    assert active["available"] is True and active["active"]["version"] == 1
    assert owner.get(POLICIES).json()[0]["content_sha256"] == stored["content_sha256"]
    assert owner.audit_actions()[-2:] == ["auth.reauth_succeeded", "monitoring.policy_published"]

    publish_as(owner, owner_of(owner), expected=1, hold_at_consecutive_losses=4)
    assert [p["version"] for p in owner.get(POLICIES).json()] == [2, 1]


def test_a_failed_reauthentication_publishes_nothing(ready: REnv) -> None:
    owner = ready.as_owner()
    response = publish_api(owner, password="not the password")
    assert response.status_code == 403, response.text
    assert stored_count(owner) == 0 and owner.audit_actions()[-1] == "auth.reauth_failed"


def test_a_stale_or_identical_publish_is_a_conflict(ready: REnv) -> None:
    owner = ready.as_owner()
    publish_as(owner, owner_of(owner))
    # One re-authenticated request only: the login and two fresh codes can cross the
    # server's TOTP window near a step boundary. The API's 409 is checked below.
    with pytest.raises(MonitoringPolicyConflictError):
        publish_as(owner, owner_of(owner), expected=None, hold_at_consecutive_losses=9)
    with pytest.raises(MonitoringPolicyConflictError):
        publish_as(owner, owner_of(owner), expected=2, hold_at_consecutive_losses=9)
    identical = publish_api(owner, expected=1)
    assert identical.status_code == 409 and "identical" in identical.json()["detail"]
    assert stored_count(owner) == 1


def test_only_the_owner_publishes_through_the_service(ready: REnv) -> None:
    ready.as_agent(*Scope)
    for kind in ("system", "agent"):
        with pytest.raises(PermissionError):
            publish_as(ready, principal_of(ready, kind))
    with pytest.raises(MonitoringPolicyConflictError):
        publish_as(ready, owner_of(ready), expected=1)
    assert stored_count(ready) == 0


def test_credentials_are_never_echoed(ready: REnv) -> None:
    owner = ready.as_owner()
    secret = "hunter2-do-not-echo"
    for over in (
        {"policy": {"environment": "live"}},
        {"rationale": ""},
        {"extra": 1},
        {"totp_code": "12"},
    ):
        response = publish_api(owner, password=secret, **over)
        assert response.status_code in (403, 422), response.text
        assert secret not in response.text
    assert stored_count(owner) == 0


def test_agents_and_strangers_are_refused(ready: REnv) -> None:
    assert ready.client.get(HEALTH).status_code == 401
    agent = ready.as_agent(*Scope)
    for path in (POLICY, POLICIES, HEALTH):
        assert agent.get(path).status_code == 403, path
    body = {
        "policy": example(),
        "rationale": "agent",
        "expected_version": None,
        "password": PASSWORD,
        "totp_code": "000000",
    }
    assert agent.post(POLICIES, body).status_code == 403
    assert stored_count(ready) == 0


# -- the database guard and loading ------------------------------------------------------------

INSERT = (
    "INSERT INTO monitoring_policies (environment, version, contract_version, body, "
    "content_sha256, rationale, created_by) SELECT 'paper', :v, '1', '{}'::jsonb, "
    "repeat('a', 64), 'r', id FROM principals WHERE kind = :k ORDER BY id LIMIT 1"
)


@pytest.mark.parametrize(
    ("statement", "params", "message"),
    [
        (INSERT, {"v": 2, "k": "system"}, "only the owner may publish"),
        (INSERT, {"v": 2, "k": "agent"}, "only the owner may publish"),
        (INSERT, {"v": 3, "k": "owner"}, "not the next version"),
        (INSERT, {"v": 1, "k": "owner"}, "not the next version"),
        ("UPDATE monitoring_policies SET rationale = 'x'", {}, "UPDATE is not allowed"),
        ("DELETE FROM monitoring_policies", {}, "DELETE is not allowed"),
        ("TRUNCATE monitoring_policies", {}, "TRUNCATE is not allowed"),
    ],
)
def test_the_database_guards_policies(
    ready: REnv, statement: str, params: dict[str, Any], message: str
) -> None:
    ready.as_agent(*Scope)
    publish_as(ready, owner_of(ready))
    with pytest.raises(DBAPIError, match=message):
        ready.sql(statement, **params)
    assert stored_count(ready) == 1


def test_a_tampered_policy_is_never_used(ready: REnv) -> None:
    publish_as(ready, owner_of(ready))
    unguarded(
        ready,
        "monitoring_policies",
        "UPDATE monitoring_policies SET body = jsonb_set(body, "
        "'{hold_at_consecutive_losses}', '50')",
    )
    owner = ready.as_owner()
    active = owner.get(POLICY).json()
    assert active["available"] is False and active["unavailable_reason"] == "invalid_policy"
    assert owner.get(POLICIES).json()[0]["verified"] is False
    health = owner.get(HEALTH).json()
    assert health["policy_version"] is None
    assert health["policy_unavailable_reason"] == "invalid_policy"
    assert all(v["breaches"] is None for v in health["versions"])


def test_an_unreachable_database_is_reported_as_unavailable() -> None:
    async def go() -> None:
        engine = create_async_engine(UNREACHABLE_DATABASE_URL)
        try:
            await load_active_policy(engine, "paper")
        finally:
            await engine.dispose()

    with pytest.raises(MonitoringUnavailableError) as raised:
        asyncio.run(go())
    assert raised.value.reason == "database_unavailable"


# -- version health ----------------------------------------------------------------------------


def test_every_paper_version_is_measured_from_its_fills_and_decisions(ready: REnv) -> None:
    order = execute(ready, approved(ready))  # one decision for strategy 1, then a buy
    bars(ready, m5(FIRST_BAR), m5(FIRST_BAR + timedelta(minutes=5)))
    clock = Clock(FIRST_BAR + timedelta(minutes=6))
    fill_order(ready, order.client_order_id, clock)

    found = healths(ready, clock.t)
    assert sorted(found) == [1, 2, 3]
    one = found[1]
    assert one.decisions == 1 and one.last_decided_bar == DECIDED.replace(minute=0) - timedelta(
        hours=1
    )
    assert one.open_instruments == ("BTC-USD",) and one.closed_trades == 0
    assert one.fees > 0 and one.realised == Decimal(0)
    assert one.decision_gap_bars == 0 and one.basis == "simulated (paper)"
    assert found[2].decisions == 0 and found[2].open_instruments == ()
    assert found[2].net == Decimal(0)


def test_a_version_out_of_paper_states_is_measured_only_while_it_has_orders(ready: REnv) -> None:
    execute(ready, approved(ready))  # strategy 1 now has an order
    unguarded(ready, "strategy_versions", "UPDATE strategy_versions SET state = 'research'")
    assert sorted(healths(ready, FIRST_BAR)) == [1]


def test_the_health_view_shows_breaches_of_the_active_policy(ready: REnv) -> None:
    owner = ready.as_owner()
    without = owner.get(HEALTH).json()
    assert without["basis"] == "simulated (paper)" and without["policy_version"] is None
    assert without["policy_unavailable_reason"] == "no_policy"
    assert {v["strategy_id"] for v in without["versions"]} == {1, 2, 3}
    assert all(v["breaches"] is None for v in without["versions"])

    publish_as(owner, owner_of(owner), hold_at_decision_gap_bars=1000)
    body = owner.get(HEALTH).json()
    assert body["policy_version"] == 1 and body["policy_unavailable_reason"] is None
    for v in body["versions"]:
        # the desk's strategies entered paper trading on the wall clock and decided nothing
        assert v["held"] is False and v["decisions"] == 0
        assert v["breaches"] == []
