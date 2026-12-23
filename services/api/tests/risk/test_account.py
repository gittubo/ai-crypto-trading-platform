"""The paper account and instrument rules (ADR 0009 §5) against PostgreSQL."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from app.auth.service import Principal, PrincipalKind, Scope
from app.market_data import repository as market_repo
from app.market_data.ingest import PROVIDER
from app.market_data.types import InstrumentRules
from app.risk import account
from app.risk.service import RiskUnavailableError
from tests.auth.test_auth_api import PASSWORD, _run
from tests.conftest import UNREACHABLE_DATABASE_URL, requires_db
from tests.research.conftest import REnv, renv  # noqa: F401  (fixture)

pytestmark = requires_db

ACCOUNT = "/risk/account"
DEPOSITS = "/risk/account/deposits"
NOW = datetime(2026, 12, 11, 12, tzinfo=UTC)


@pytest.fixture
def owner(renv: REnv) -> REnv:  # noqa: F811
    return renv.as_owner()


def _principal(env: REnv, kind: str) -> Principal:
    (row,) = env.sql("SELECT id, name FROM principals WHERE kind = :k ORDER BY id LIMIT 1", k=kind)
    return Principal(row.id, PrincipalKind(kind), row.name, frozenset())


def _deposit_directly(
    env: REnv,
    amount: str,
    currency: str = "USDT",
    principal: Principal | None = None,
    now: datetime = NOW,
) -> Any:
    """Through the service, without re-authentication (the API's job)."""
    who = principal or _principal(env, "owner")
    return _run(
        lambda conn: account.deposit(
            conn,
            who,
            account_id="legacy",
            amount=Decimal(amount),
            quote_currency=currency,
            note="set up by the test",
            now=now,
        ),
        env.url,
    )


def _deposit(env: REnv, **over: Any) -> Any:
    step, code = env._fresh_code()
    body = {
        "amount": "10000",
        "quote_currency": "USDT",
        "note": "starting paper capital",
        "password": PASSWORD,
        "totp_code": code,
    } | over
    response = env.post(DEPOSITS, body)
    if response.status_code == 201:
        env._used = step
    return response


def _load(url: str, **kw: Any) -> account.AccountState:
    async def go() -> account.AccountState:
        engine = create_async_engine(url)
        try:
            return await account.load_account_state(engine, "legacy", **kw)
        finally:
            await engine.dispose()

    return asyncio.run(go())


def _count(env: REnv) -> int:
    return int(env.sql("SELECT count(*) FROM paper_account_snapshots").scalar())


def test_without_a_deposit_there_is_no_account(owner: REnv) -> None:
    body = owner.get(ACCOUNT).json()
    assert body == {
        "available": False,
        "unavailable_reason": "no_account",
        "detail": "the owner has not funded the paper account",
        "account": None,
        "account_id": "legacy",
        "accounting_model": "legacy",
    }


def test_the_owner_funds_the_account_after_reauthenticating(owner: REnv) -> None:
    response = _deposit(owner)
    assert response.status_code == 201, response.text
    funded = response.json()["account"]
    assert funded["quote_currency"] == "USDT" and funded["positions"] == []
    assert funded["cash"] == funded["equity"] == funded["high_water_mark"] == "10000"
    assert owner.get(ACCOUNT).json()["account"] == funded
    assert owner.audit_actions()[-2:] == ["auth.reauth_succeeded", "risk.account_deposit"]


def test_a_later_deposit_raises_cash_equity_and_the_high_water_mark(owner: REnv) -> None:
    _deposit_directly(owner, "1000")
    state = _deposit_directly(owner, "250.5", now=NOW + timedelta(minutes=1))
    balances = (state.cash, state.equity, state.high_water_mark)
    assert balances == (Decimal("1250.5"),) * 3
    assert _count(owner) == 2


@pytest.mark.parametrize("bad", ["password", "code"])
def test_a_failed_reauthentication_funds_nothing(owner: REnv, bad: str) -> None:
    if bad == "password":
        response = _deposit(owner, password="not the password")
    else:
        response = _deposit(owner, totp_code="000000" if owner.next_code() != "000000" else "1")
    assert response.status_code == 403
    assert response.json()["detail"] == "re-authentication failed"
    assert _count(owner) == 0


def test_the_account_currency_is_fixed(owner: REnv) -> None:
    _deposit_directly(owner, "1000")
    response = _deposit(owner, quote_currency="USD")
    assert response.status_code == 409 and "USDT" in response.json()["detail"]
    assert _count(owner) == 1


@pytest.mark.parametrize(
    "over", [{"amount": "0"}, {"amount": "-5"}, {"amount": "1e13"}, {"note": ""}, {"x": 1}]
)
def test_a_malformed_deposit_is_refused_without_echoing_credentials(
    owner: REnv, over: dict[str, Any]
) -> None:
    secret = "hunter2-do-not-echo"
    response = _deposit(owner, password=secret, **over)
    assert response.status_code == 422
    assert secret not in response.text
    assert _count(owner) == 0


def test_agents_can_neither_read_nor_fund_the_account(renv: REnv) -> None:  # noqa: F811
    agent = renv.as_agent(*Scope)
    assert agent.get(ACCOUNT).status_code == 403
    body = {
        "amount": "1",
        "quote_currency": "USDT",
        "note": "agent",
        "password": PASSWORD,
        "totp_code": renv.next_code(),
    }
    assert agent.post(DEPOSITS, body).status_code == 403
    assert _count(renv) == 0


def test_the_service_refuses_anyone_but_the_owner(renv: REnv) -> None:  # noqa: F811
    renv.as_agent(Scope.STRATEGIES_READ)
    for kind in ("agent", "system"):
        with pytest.raises(PermissionError):
            _deposit_directly(renv, "1", principal=_principal(renv, kind))
    assert _count(renv) == 0


def _tamper(env: REnv, *statements: str) -> None:
    env.sql("ALTER TABLE paper_account_snapshots DISABLE TRIGGER USER")
    try:
        for statement in statements:
            env.sql(statement)
    finally:
        env.sql("ALTER TABLE paper_account_snapshots ENABLE TRIGGER USER")


def test_a_snapshot_that_does_not_add_up_makes_the_account_unavailable(owner: REnv) -> None:
    _deposit_directly(owner, "1000")
    _tamper(owner, "UPDATE paper_account_snapshots SET equity = 5000, high_water_mark = 5000")
    body = owner.get(ACCOUNT).json()
    assert body["available"] is False and body["unavailable_reason"] == "invalid_account"
    with pytest.raises(RiskUnavailableError, match="invalid_account"):
        _deposit_directly(owner, "1")


def _with_position(env: REnv, as_of: datetime) -> None:
    """A snapshot holding a position, as if marked by the execution service (bypassing
    the trigger, which would require the fills that built it)."""
    position = (
        '[{"instrument": "BTC-USDT", "quantity": "1", "entry_price": "100", '
        '"stop_price": "90", "mark_price": "100"}]'
    )
    env.sql("ALTER TABLE paper_account_snapshots DISABLE TRIGGER USER")
    try:
        env.sql(
            "INSERT INTO paper_account_snapshots (account_id, quote_currency, cash, equity, "
            "high_water_mark, positions, as_of, source, note, principal_id, venue_profile, "
            "profile_version) VALUES ('legacy', 'USDT', 900, 1000, 1000, CAST(:p AS jsonb), :t, "
            "'mark', 'test', :o, 'legacy_paper', 2)",
            p=position,
            t=as_of,
            o=_principal(env, "owner").id,
        )
    finally:
        env.sql("ALTER TABLE paper_account_snapshots ENABLE TRIGGER USER")


def test_positions_valued_at_old_marks_are_stale(renv: REnv) -> None:  # noqa: F811
    _with_position(renv, NOW)
    fresh = _load(renv.url, now=NOW + timedelta(seconds=120), max_age_seconds=120)
    assert fresh.open_risk == Decimal(10) and fresh.exposure("BTC") == Decimal(100)
    with pytest.raises(RiskUnavailableError, match="stale_account"):
        _load(renv.url, now=NOW + timedelta(seconds=121), max_age_seconds=120)


def test_deposits_wait_for_positions_to_close(renv: REnv) -> None:  # noqa: F811
    _with_position(renv, NOW)
    with pytest.raises(account.AccountConflictError, match="position"):
        _deposit_directly(renv, "1", now=NOW + timedelta(seconds=1))


def test_a_cash_only_account_does_not_go_stale(renv: REnv) -> None:  # noqa: F811
    _deposit_directly(renv, "1000")
    state = _load(renv.url, now=NOW + timedelta(days=30), max_age_seconds=1)
    assert state.cash == Decimal(1000)


def test_an_unreachable_database_makes_the_account_unavailable() -> None:
    with pytest.raises(RiskUnavailableError, match="database_unavailable"):
        _load(UNREACHABLE_DATABASE_URL)


def test_instrument_rules_are_read_as_of_a_time(renv: REnv) -> None:  # noqa: F811
    rules = InstrumentRules(Decimal("0.01"), Decimal("0.00001"), Decimal("1"), "online", True)

    async def setup(conn: Any) -> None:
        iid = await market_repo.ensure_instrument(
            conn, provider=PROVIDER, symbol="BTC-USDT", base_asset="BTC", quote_asset="USDT"
        )
        await market_repo.record_rules(conn, iid, rules, observed_at=NOW, raw={})

    _run(setup, renv.url)
    assert _run(lambda c: account.instrument_rules(c, "BTC-USDT", NOW), renv.url) == rules
    before = NOW - timedelta(seconds=1)
    assert _run(lambda c: account.instrument_rules(c, "BTC-USDT", before), renv.url) is None
    assert _run(lambda c: account.instrument_rules(c, "ETH-USDT", NOW), renv.url) is None


INSERT = (
    "INSERT INTO paper_account_snapshots (account_id, quote_currency, cash, equity, "
    "high_water_mark, as_of, source, amount, note, principal_id) SELECT 'legacy', :q, :c, :e, "
    ":h, :t, 'deposit', :a, 'test', id FROM principals WHERE kind = :k ORDER BY id LIMIT 1"
)


def _row(kind: str = "owner", **over: Any) -> dict[str, Any]:
    values = {"q": "USDT", "c": 100, "e": 100, "h": 100, "a": 100, "t": NOW, "k": kind}
    return values | over


@pytest.mark.parametrize(
    ("setup", "statement", "params", "message"),
    [
        (False, INSERT, _row("agent"), "only the owner"),
        (False, INSERT, _row(c=150, e=150, h=150), "first snapshot is a deposit"),
        (True, INSERT, _row(c=250, e=200, h=200), "must add its amount"),
        (True, INSERT, _row(c=200, e=200, h=100), "must add its amount"),
        (True, INSERT, _row(q="USD", c=200, e=200, h=200), "the account is in USDT"),
        (True, INSERT, _row(c=200, e=200, h=200, t=NOW - timedelta(seconds=1)), "backwards"),
        (True, "UPDATE paper_account_snapshots SET note = 'x'", {}, "append-only"),
        (True, "DELETE FROM paper_account_snapshots", {}, "append-only"),
        (True, "TRUNCATE paper_account_snapshots CASCADE", {}, "append-only"),
    ],
)
def test_the_database_guards_the_account(
    renv: REnv,  # noqa: F811
    setup: bool,
    statement: str,
    params: dict[str, Any],
    message: str,
) -> None:
    renv.as_agent(Scope.STRATEGIES_READ)  # so an agent principal exists
    if setup:
        renv.sql(INSERT, **_row())
    with pytest.raises(DBAPIError, match=message):
        renv.sql(statement, **params)
    assert _count(renv) == int(setup)


def test_the_database_accepts_a_correct_second_deposit(renv: REnv) -> None:  # noqa: F811
    renv.sql(INSERT, **_row())
    renv.sql(INSERT, **_row(c=200, e=200, h=200, t=NOW + timedelta(seconds=1)))
    assert renv.sql("SELECT max(cash) FROM paper_account_snapshots").scalar() == 200
