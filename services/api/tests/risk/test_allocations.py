"""Virtual capital allocations per strategy version (ADR 0009 §5a) against PostgreSQL.

Every figure here is simulated paper trading."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy.exc import DBAPIError

from app.auth.service import Principal, Scope
from app.risk import allocations, checks
from app.risk.account import AccountConflictError
from app.risk.service import RiskUnavailableError
from tests.auth.test_auth_api import PASSWORD, _run
from tests.conftest import requires_db
from tests.research.conftest import REnv
from tests.risk.test_checks import (
    T0,
    allocate,
    check,
    close_intent,
    decide,
    failed,
    fund,
    hold,
    position,
    principal_of,
    publish,
    unguarded,
    version_of,
)

pytestmark = requires_db

PATH = "/strategies/{s}/versions/1/allocation"


def count(env: REnv) -> int:
    return int(env.sql("SELECT count(*) FROM strategy_allocations").scalar())


def retire(env: REnv, strategy_id: int) -> None:
    unguarded(
        env,
        "strategy_versions",
        "UPDATE strategy_versions SET state = 'retired' WHERE id = :v",
        v=version_of(env, strategy_id),
    )


# -- the risk gateway ---------------------------------------------------------------------------


def test_an_entry_without_an_allocation_is_rejected(desk: REnv) -> None:
    publish(desk)
    fund(desk)
    result = check(desk, decide(desk).id)
    assert result.outcome == "rejected" and failed(result) == {"allocation"}
    assert "no_allocation" in result.failures[0]["detail"]
    assert result.inputs["allocation"]["amount"] is None


def test_an_exit_needs_no_allocation(desk: REnv) -> None:
    publish(desk)
    fund(desk)
    entry = decide(desk)
    hold(desk, position("BTC-USD", "1"), cash="9900")
    result = check(desk, close_intent(desk, entry))
    assert result.outcome == "approved", result.failures


def test_the_allocation_caps_the_entry(desk: REnv) -> None:
    # Loose percentages, so that the allocation's cash, not 0.5% of the version's own
    # capital (ADR 0009 §5b), is what binds.
    publish(
        desk,
        max_risk_per_trade_pct="5",
        max_open_risk_pct="20",
        max_position_notional_pct="100",
        max_asset_exposure_pct="100",
    )
    fund(desk)
    allocate(desk, 1, "500")
    result = check(desk, decide(desk).id)
    assert result.outcome == "approved", result.failures
    assert result.binding_limit == "allocation"
    assert result.cash_required is not None and result.cash_required <= Decimal(500)
    assert result.inputs["allocation"]["cash"] == "500"
    assert result.inputs["allocation"]["reserved_cash"] == "0"


def test_a_pending_entry_reserves_only_its_own_versions_allocation() -> None:
    capital = allocations.VersionCapital(
        version_id=7,
        allocation=allocations.Allocation(7, 7, Decimal(1000), "USD", "t", "owner", T0),
        bought=Decimal(300),
        sold=Decimal(0),
        fees=Decimal(1),
    )
    pending = [
        checks._Pending("BTC-USD", "open_long", Decimal(200), Decimal(5), Decimal("200.2"), 7),
        checks._Pending("ETH-USD", "open_long", Decimal(400), Decimal(9), Decimal("400.4"), 8),
        checks._Pending("SOL-USD", "close_long", Decimal(50), Decimal(0), Decimal(0), 7),
    ]
    verdict = checks._Verdict(T0)
    room = checks._allocation_room(verdict, capital, pending)
    # 1 000 allocated, 301 spent on a buy and its fee, 200.2 held by version 7's entry.
    # Version 8's entry and version 7's exit take nothing from it.
    assert room == Decimal("498.8")
    assert verdict.inputs["allocation"]["reserved_cash"] == "200.2"


def _fill(
    env: REnv,
    version_id: int,
    side: str,
    qty: str,
    price: str,
    fee: str,
    via: int,
    fee_currency: str = "USD",
) -> None:
    """A filled order of ``version_id``, booked directly. An order needs a stored decision
    and risk check: they are taken from strategy ``via``, one per order, whatever their
    verdict (the trigger that would compare them is bypassed)."""
    stored = decide(env, via)
    verdict = check(env, stored.id)
    n = verdict.id
    order = f"00000000-0000-4000-8000-{n:012d}"
    unguarded(
        env,
        "orders",
        "INSERT INTO orders (client_order_id, venue, purpose, decision_id, risk_check_id, "
        "version_id, account_id, instrument, side, order_type, quantity, not_before, costs, state, "
        "filled_quantity, submit_attempts, venue_profile, profile_version) "
        "VALUES (:c, 'paper', 'decision', :d, :r, :v, 'legacy', 'BTC-USD', :side, 'market', :q, "
        ":t, '{}'::jsonb, 'filled', :q, 1, 'legacy_paper', 2)",
        c=order,
        d=stored.id,
        r=verdict.id,
        v=version_id,
        side=side,
        q=Decimal(qty),
        t=T0,
    )
    unguarded(
        env,
        "fills",
        "INSERT INTO fills (order_id, account_id, venue_fill_id, quantity, price, fee, "
        "fee_currency, liquidity, filled_at, venue_profile, profile_version) SELECT id, "
        "account_id, :f, :q, :p, :fee, :cur, 'taker', :t, venue_profile, profile_version FROM "
        "orders WHERE client_order_id = :c",
        c=order,
        f=f"fill-{n}",
        q=Decimal(qty),
        p=Decimal(price),
        fee=Decimal(fee),
        cur=fee_currency,
        t=T0 + timedelta(minutes=n),
    )


def _capital(env: REnv, strategy_id: int = 1) -> allocations.VersionCapital:
    vid = version_of(env, strategy_id)
    result: allocations.VersionCapital = _run(lambda c: allocations.capital(c, vid, "USD"), env.url)
    return result


def test_a_versions_cash_comes_from_its_allocation_and_its_own_fills(ready: REnv) -> None:
    allocate(ready, 1, "1000")
    one, two = version_of(ready, 1), version_of(ready, 2)
    _fill(ready, one, "buy", "2", "100", "1", via=2)
    _fill(ready, one, "sell", "1", "110", "0.5", via=3)
    _fill(ready, two, "buy", "5", "100", "2", via=1)  # another version's: not counted
    c = _capital(ready)
    assert (c.bought, c.sold, c.fees) == (Decimal(200), Decimal(110), Decimal("1.5"))
    # 1 000 + 110 - 200 - 1.5. The unit still held is not cash, whatever it is worth now.
    assert c.cash == Decimal("908.5")
    assert _capital(ready, 2).cash is None  # filled, but never allocated


def test_a_fill_in_another_currency_fails_closed(ready: REnv) -> None:
    _fill(ready, version_of(ready, 1), "buy", "1", "100", "0.001", via=2, fee_currency="BTC")
    with pytest.raises(RiskUnavailableError) as raised:
        _capital(ready)
    assert raised.value.reason == "allocation_currency"
    result = check(ready, decide(ready).id)
    assert result.outcome == "rejected" and failed(result) == {"allocation"}


def test_lowering_an_allocation_below_what_was_spent_blocks_entries_only(ready: REnv) -> None:
    _fill(ready, version_of(ready, 1), "buy", "50", "100", "3", via=2)  # 5 003 spent
    # The account holds and marks what was bought, so the version can be valued.
    hold(ready, position("BTC-USD", "50"), cash="4997")
    allocate(ready, 1, "4000")  # now overdrawn by 1 003; nothing is sold to make it up
    assert _capital(ready).cash == Decimal(-1003)
    result = check(ready, decide(ready).id)
    # The open position also makes the entry a duplicate; the allocation blocks it alone.
    assert result.outcome == "rejected" and failed(result) == {"duplicate", "sizing"}
    (sizing,) = (f for f in result.failures if f["check"] == "sizing")
    assert sizing["detail"].startswith("no_capacity")
    assert Decimal(result.inputs["sizing"]["caps"]["allocation"]) == 0
    assert ready.sql("SELECT count(*) FROM orders WHERE side = 'sell'").scalar() == 0


# -- setting an allocation ----------------------------------------------------------------------


def test_allocations_may_not_add_up_to_more_than_the_equity(ready: REnv) -> None:
    # ready gives strategy 1 the whole 10 000.
    with pytest.raises(AccountConflictError, match="more than the account equity"):
        allocate(ready, 3, "1")
    allocate(ready, 1, "6000")
    allocate(ready, 3, "4000")
    with pytest.raises(AccountConflictError):
        allocate(ready, 2, "0.01")
    retire(ready, 3)  # a retired version's allocation no longer counts
    allocate(ready, 2, "4000")
    with pytest.raises(AccountConflictError, match="retired"):
        allocate(ready, 3, "0")


def test_every_change_is_kept(ready: REnv) -> None:
    allocate(ready, 1, "2500", at=T0 + timedelta(hours=1))
    allocate(ready, 1, "0", at=T0 + timedelta(hours=2))
    vid = version_of(ready, 1)
    events = _run(lambda c: allocations.history(c, vid), ready.url)
    assert [e.amount for e in events] == [Decimal(10000), Decimal(2500), Decimal(0)]
    assert ready.audit_actions().count("risk.allocation_set") == 3
    # Zero is an allocation: nothing may be opened, but it is not missing.
    result = check(ready, decide(ready).id)
    assert failed(result) == {"sizing"} and result.inputs["allocation"]["amount"] == "0"


def test_only_the_owner_may_allocate(ready: REnv) -> None:
    ready.as_agent(Scope.STRATEGIES_READ)  # so an agent principal exists
    vid = version_of(ready, 1)
    for kind in ("agent", "system"):
        who: Principal = principal_of(ready, kind)

        async def attempt(conn: Any, who: Principal = who) -> Any:
            return await allocations.set_allocation(
                conn, who, vid, amount=Decimal(1), note="t", now=T0
            )

        with pytest.raises(PermissionError):
            _run(attempt, ready.url)
    assert count(ready) == 1


def test_the_account_must_be_funded_first(desk: REnv) -> None:
    with pytest.raises(RiskUnavailableError):
        allocate(desk)
    assert count(desk) == 0


# -- the database guard -------------------------------------------------------------------------

INSERT = (
    "INSERT INTO strategy_allocations (version_id, account_id, environment, quote_currency, "
    "amount, note, principal_id) SELECT :v, 'legacy', 'paper', :q, :a, 't', id FROM principals "
    "WHERE kind = :k ORDER BY id LIMIT 1"
)


@pytest.mark.parametrize(
    ("statement", "params", "message"),
    [
        (INSERT, {"q": "USD", "a": 1, "k": "agent"}, "only the owner"),
        (INSERT, {"q": "USD", "a": 10001, "k": "owner"}, "exceed the account equity"),
        (INSERT, {"q": "EUR", "a": 1, "k": "owner"}, "the account is in USD"),
        (INSERT, {"q": "USD", "a": -1, "k": "owner"}, "ck_strategy_allocations_amount"),
        ("UPDATE strategy_allocations SET amount = 1", {}, "append-only"),
        ("DELETE FROM strategy_allocations", {}, "append-only"),
        ("TRUNCATE strategy_allocations", {}, "append-only"),
    ],
)
def test_the_database_guards_allocations(
    ready: REnv, statement: str, params: dict[str, Any], message: str
) -> None:
    ready.as_agent(Scope.STRATEGIES_READ)  # so an agent principal exists
    with pytest.raises(DBAPIError, match=message):
        ready.sql(statement, v=version_of(ready, 1), **params)
    assert count(ready) == 1


def test_the_database_refuses_a_retired_version(ready: REnv) -> None:
    retire(ready, 3)
    with pytest.raises(DBAPIError, match="cannot be allocated"):
        ready.sql(INSERT, v=version_of(ready, 3), q="USD", a=0, k="owner")


# -- the API ------------------------------------------------------------------------------------


def _set(env: REnv, strategy_id: int = 1, **over: Any) -> Any:
    step, code = env._fresh_code()
    body = {
        "amount": "2500",
        "note": "first paper trial",
        "password": PASSWORD,
        "totp_code": code,
    } | over
    response = env.post(PATH.format(s=strategy_id), body)
    if response.status_code == 200:
        env._used = step
    return response


def test_the_owner_allocates_after_reauthenticating(ready: REnv) -> None:
    owner = ready.as_owner()
    response = _set(owner, 3, amount="0")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["current"]["amount"] == "0" and body["current"]["quote_currency"] == "USD"
    assert [h["amount"] for h in body["history"]] == ["0"]
    assert body["capital"] == {"bought": "0", "sold": "0", "fees": "0", "cash": "0"}
    assert owner.get(PATH.format(s=3)).json() == body
    assert owner.audit_actions()[-2:] == ["auth.reauth_succeeded", "risk.allocation_set"]


def test_an_over_allocation_is_a_conflict(ready: REnv) -> None:
    response = _set(ready.as_owner(), 3, amount="1")
    assert response.status_code == 409 and "account equity" in response.json()["detail"]
    assert count(ready) == 1


def test_a_failed_reauthentication_allocates_nothing(ready: REnv) -> None:
    response = _set(ready.as_owner(), 3, password="not the password", amount="0")
    assert response.status_code == 403
    assert count(ready) == 1


@pytest.mark.parametrize("over", [{"amount": "-1"}, {"amount": "1e13"}, {"note": ""}, {"x": 1}])
def test_a_malformed_allocation_is_refused_without_echoing_credentials(
    ready: REnv, over: dict[str, Any]
) -> None:
    secret = "hunter2-do-not-echo"
    response = _set(ready.as_owner(), 3, password=secret, **over)
    assert response.status_code == 422
    assert secret not in response.text
    assert count(ready) == 1


def test_agents_can_neither_read_nor_set_allocations(ready: REnv) -> None:
    agent = ready.as_agent(*Scope)
    assert agent.get(PATH.format(s=1)).status_code == 403
    body = {"amount": "0", "note": "agent", "password": PASSWORD, "totp_code": ready.next_code()}
    assert agent.post(PATH.format(s=1), body).status_code == 403
    assert count(ready) == 1


def test_an_unknown_version_is_not_found(ready: REnv) -> None:
    assert ready.as_owner().get(PATH.format(s=99)).status_code == 404
