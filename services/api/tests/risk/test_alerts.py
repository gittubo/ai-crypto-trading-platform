"""Alerts (ADR 0010 §10, plan A12 and D11) against PostgreSQL."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy.exc import DBAPIError

from app.auth.service import Principal, PrincipalKind, Scope
from app.risk import alerts
from tests.auth.test_auth_api import PASSWORD, _run
from tests.conftest import requires_db
from tests.research.conftest import REnv, renv  # noqa: F401  (fixture)
from tests.risk.test_kill_switch import ENGAGE, _halted, owner  # noqa: F401  (fixture)

pytestmark = requires_db

ALERTS = "/risk/alerts"


def _principal(env: REnv, kind: str) -> Principal:
    (row,) = env.sql("SELECT id, name FROM principals WHERE kind = :k ORDER BY id LIMIT 1", k=kind)
    return Principal(row.id, PrincipalKind(kind), row.name, frozenset())


def _raise(
    env: REnv,
    kind: alerts.Kind = "order_mismatch",
    key: str = "order:abc",
    now: datetime | None = None,
    by: str = "system",
) -> alerts.Raised:
    principal = _principal(env, by)
    return _run(  # type: ignore[no-any-return]
        lambda c: alerts.raise_alert(
            c,
            principal,
            kind=kind,
            subject=f"{kind} on {key}",
            detail="the venue says filled, we say open",
            dedupe_key=key,
            now=now or datetime.now(UTC),
        ),
        env.url,
    )


def _ack(env: REnv, alert_id: int, **over: Any) -> Any:
    step, code = env._fresh_code()
    body = {"note": "checked the venue", "password": PASSWORD, "totp_code": code} | over
    response = env.post(f"{ALERTS}/{alert_id}/acknowledge", body)
    if response.status_code in (200, 404, 409):  # re-authenticated: the code is spent
        env._used = step
    return response


def test_a_halting_alert_stops_trading_until_acknowledged(owner: REnv) -> None:  # noqa: F811
    assert _halted(owner.url) is None
    raised = _raise(owner)
    assert raised.created and raised.alert.halts and raised.alert.severity == "critical"
    assert owner.audit_actions()[-1] == "alerts.raised"
    halted = _halted(owner.url)
    assert halted is not None
    assert f"alert {raised.alert.id} (order_mismatch)" in halted

    listed = owner.get(ALERTS).json()
    assert listed["halted"] is True and listed["open"] == 1
    assert listed["alerts"][0]["subject"] == "order_mismatch on order:abc"
    assert "dedupe_key" not in listed["alerts"][0]

    refused = _ack(owner, raised.alert.id, password="not the password")
    assert refused.status_code == 403
    assert _halted(owner.url) is not None

    done = _ack(owner, raised.alert.id)
    assert done.status_code == 200, done.text
    assert done.json()["acknowledged_by"] == "owner"
    assert done.json()["ack_note"] == "checked the venue"
    assert owner.audit_actions()[-2:] == ["auth.reauth_succeeded", "alerts.acknowledged"]
    assert _halted(owner.url) is None
    after = owner.get(ALERTS).json()
    assert after["halted"] is False and after["open"] == 0 and len(after["alerts"]) == 1
    assert owner.get(f"{ALERTS}?open_only=true").json()["alerts"] == []


def test_the_same_problem_counts_occurrences_while_open(owner: REnv) -> None:  # noqa: F811
    t0 = datetime.now(UTC)
    first = _raise(owner, now=t0)
    again = _raise(owner, now=t0 + timedelta(minutes=5))
    earlier = _raise(owner, now=t0 + timedelta(minutes=1))  # never moves last_seen back
    assert not again.created and not earlier.created
    assert earlier.alert.id == first.alert.id
    assert earlier.alert.occurrences == 3
    assert earlier.alert.last_seen_at == t0 + timedelta(minutes=5)
    assert owner.audit_actions().count("alerts.raised") == 1

    assert _ack(owner, first.alert.id).status_code == 200
    reraised = _raise(owner, now=t0 + timedelta(minutes=10))
    assert reraised.created and reraised.alert.id != first.alert.id
    assert _halted(owner.url) is not None


def test_a_warning_does_not_halt_trading(owner: REnv) -> None:  # noqa: F811
    raised = _raise(owner, kind="unprotected_position", key="position:BTC-USD")
    assert not raised.alert.halts and raised.alert.severity == "warning"
    assert _halted(owner.url) is None
    body = owner.get(ALERTS).json()
    assert body["halted"] is False and body["open"] == 1


def test_the_kill_switch_and_an_alert_halt_independently(owner: REnv) -> None:  # noqa: F811
    raised = _raise(owner)
    assert owner.post(ENGAGE, {"reason": "incident"}).status_code == 200
    assert _ack(owner, raised.alert.id).status_code == 200
    halted = _halted(owner.url)
    assert halted is not None and "kill switch engaged" in halted


def test_acknowledging_twice_is_a_conflict(owner: REnv) -> None:  # noqa: F811
    raised = _raise(owner)
    # The first acknowledgement directly, so this test re-authenticates once: the login and
    # two more TOTP codes can outrun the server's window near a step boundary.
    principal = _principal(owner, "owner")
    _run(
        lambda c: alerts.acknowledge(
            c, principal, raised.alert.id, note="looked", now=datetime.now(UTC)
        ),
        owner.url,
    )
    assert _ack(owner, raised.alert.id).status_code == 409


def test_acknowledging_an_unknown_alert(owner: REnv) -> None:  # noqa: F811
    assert _ack(owner, 999_999).status_code == 404


def test_credentials_are_never_echoed(owner: REnv) -> None:  # noqa: F811
    raised = _raise(owner)
    secret = "hunter2-do-not-echo"
    for over in ({"note": ""}, {"totp_code": "12"}, {"extra": 1}):
        response = _ack(owner, raised.alert.id, password=secret, **over)
        assert response.status_code in (403, 422), response.text
        assert secret not in response.text
    assert _halted(owner.url) is not None


def test_agents_can_neither_read_nor_acknowledge(renv: REnv) -> None:  # noqa: F811
    raised = _raise(renv)
    agent = renv.as_agent(*Scope)
    assert agent.get(ALERTS).status_code == 403
    body = {"note": "agent", "password": PASSWORD, "totp_code": renv.next_code()}
    assert agent.post(f"{ALERTS}/{raised.alert.id}/acknowledge", body).status_code == 403
    assert _halted(renv.url) is not None


def test_the_service_checks_who_may_raise_and_acknowledge(renv: REnv) -> None:  # noqa: F811
    with pytest.raises(PermissionError):
        _raise(renv, by="owner")
    raised = _raise(renv)
    system = _principal(renv, "system")
    with pytest.raises(PermissionError):
        _run(
            lambda c: alerts.acknowledge(
                c, system, raised.alert.id, note="x", now=datetime.now(UTC)
            ),
            renv.url,
        )
    assert _halted(renv.url) is not None


INSERT = (
    "INSERT INTO alerts (kind, severity, halts, subject, detail, dedupe_key, raised_by, "
    "raised_at, last_seen_at, occurrences) "
    "SELECT :kind, :severity, :halts, 's', 'd', :key, id, now(), now(), 1 "
    "FROM principals WHERE kind = :k ORDER BY id LIMIT 1"
)
OK = {"kind": "order_mismatch", "severity": "critical", "halts": True, "key": "k1", "k": "system"}
ACK = (
    "UPDATE alerts SET acknowledged_at = now(), ack_note = :note, acknowledged_by = "
    "(SELECT id FROM principals WHERE kind = :k ORDER BY id LIMIT 1)"
)
PRE_ACKED = (
    "INSERT INTO alerts (kind, severity, halts, subject, detail, dedupe_key, raised_by, "
    "raised_at, last_seen_at, occurrences, acknowledged_at) "
    "SELECT 'order_mismatch', 'critical', true, 's', 'd', 'k2', id, now(), now(), 1, now() "
    "FROM principals WHERE kind = 'system' ORDER BY id LIMIT 1"
)


@pytest.mark.parametrize(
    ("setup", "statement", "params", "message"),
    [
        ([], INSERT, OK | {"k": "owner"}, "only a system service"),
        ([], INSERT, OK | {"k": "agent"}, "only a system service"),
        ([], INSERT, OK | {"halts": False}, "ck_alerts_kind"),
        ([], INSERT, OK | {"severity": "warning"}, "ck_alerts_kind"),
        ([], INSERT, OK | {"kind": "unprotected_position"}, "ck_alerts_kind"),
        ([], PRE_ACKED, {}, "open and seen once"),
        ([OK], INSERT, OK, "uq_alerts_open"),
        ([OK], "UPDATE alerts SET subject = 'x'", {}, "cannot change"),
        ([OK], "UPDATE alerts SET halts = false, severity = 'warning'", {}, "cannot change"),
        ([OK], "UPDATE alerts SET occurrences = occurrences", {}, "only counts another"),
        ([OK], "UPDATE alerts SET last_seen_at = last_seen_at - interval '1 s'", {}, "only"),
        ([OK], ACK, {"k": "system", "note": "n"}, "only the owner"),
        ([OK], ACK, {"k": "agent", "note": "n"}, "only the owner"),
        ([OK], ACK, {"k": "owner", "note": None}, "sets who, when and a note"),
        ([OK], "DELETE FROM alerts", {}, "DELETE is not allowed"),
        ([OK], "TRUNCATE alerts CASCADE", {}, "TRUNCATE is not allowed"),
    ],
)
def test_the_database_guards_alerts(
    renv: REnv,  # noqa: F811
    setup: list[dict[str, Any]],
    statement: str,
    params: dict[str, Any],
    message: str,
) -> None:
    renv.as_agent(Scope.STRATEGIES_READ)  # so an agent principal exists
    for row in setup:
        renv.sql(INSERT, **row)
    with pytest.raises(DBAPIError, match=message):
        renv.sql(statement, **params)
    assert renv.sql("SELECT count(*) FROM alerts").scalar_one() == len(setup)
    assert renv.sql("SELECT count(*) FROM alerts WHERE acknowledged_at IS NOT NULL").scalar() == 0


def test_an_acknowledged_alert_never_changes_again(renv: REnv) -> None:  # noqa: F811
    renv.sql(INSERT, **OK)
    renv.sql(ACK, k="owner", note="looked")
    with pytest.raises(DBAPIError, match="acknowledged alert cannot change"):
        renv.sql("UPDATE alerts SET ack_note = 'rewritten'")
    with pytest.raises(DBAPIError, match="acknowledged alert cannot change"):
        renv.sql("UPDATE alerts SET occurrences = occurrences + 1")
