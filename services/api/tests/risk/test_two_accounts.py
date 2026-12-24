"""Two paper accounts side by side (plan PH-2B; T112, and the lock part of T109).

The new account cannot trade yet, so the second account here is a test-only one, added past
the register's guard and open for entries (M8). Strategy 1 trades BTC-USD on the legacy
account; strategies 2 (BTC-USD) and 3 (ETH-USD) are bound to the second.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from alembic import command
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

from app.core import accounts
from app.execution import asset_ledger
from app.execution.accounting import apply_fills, mark, pnl_by_version
from app.monitoring.service import version_health
from app.risk import account, allocations, checks, kill_switch
from app.risk.account import AccountConflictError
from app.risk.policy import RiskPolicy
from app.risk.service import PolicyConflictError, active_policy, list_policies, publish_policy
from tests.auth.test_auth_api import _run
from tests.conftest import (
    TEST_DATABASE_URL,
    alembic_config,
    forget_ledger,
    forget_profiles,
    migrate_to_empty,
    requires_db,
)
from tests.execution.test_capabilities import schema
from tests.execution.test_paper_accounts import copy_row, other, traded
from tests.research.conftest import REnv
from tests.risk.test_checks import (
    CHECK_AT,
    T0,
    check,
    decide,
    failed,
    hold,
    owner_of,
    position,
    unguarded,
    version_of,
)
from tests.risk.test_policy import example

pytestmark = requires_db

LEGACY, NEW, SECOND = accounts.LEGACY, accounts.PROTECTIVE_HALT, "second"


def bind(
    env: REnv, strategy_id: int, account_id: str = SECOND, profile: str = "conservative"
) -> int:
    """Bind the strategy's first version to ``account_id``, past the guard."""
    vid = version_of(env, strategy_id)
    unguarded(
        env,
        "strategy_versions",
        "UPDATE strategy_versions SET account_id = :a, venue_profile = :p WHERE id = :v",
        a=account_id,
        p=profile,
        v=vid,
    )
    return vid


def open_second(env: REnv) -> None:
    unguarded(
        env,
        "paper_accounts",
        "INSERT INTO paper_accounts (account_id, accounting_model, entries_state, "
        "quote_currency, venue_account) VALUES (:a, 'protective_halt', 'open', 'USD', :a)",
        a=SECOND,
    )


def venue_cash(env: REnv, account_id: str, amount: str, asset: str = "USD") -> None:
    """Money at the paper venue, labelled as fixture data (M10)."""
    env.sql(
        "INSERT INTO paper_venue_cash (account_id, asset, amount, source, note) "
        "VALUES (:a, :c, :m, 'fixture', 'test money')",
        a=account_id,
        c=asset,
        m=Decimal(amount),
    )


def publish_for(env: REnv, account_id: str, expected: int | None = None, **over: Any) -> None:
    body = example(quote_currency="USD", allowed_instruments=["BTC-USD", "ETH-USD"]) | over
    policy = RiskPolicy.model_validate(body)
    _run(
        lambda c: publish_policy(
            c,
            owner_of(env),
            policy,
            account_id=account_id,
            rationale="t",
            expected_version=expected,
        ),
        env.url,
    )


def fund_for(
    env: REnv, account_id: str, amount: str, currency: str = "USD", at: datetime = T0
) -> None:
    _run(
        lambda c: (account.deposit if account_id == LEGACY else account.add_cash)(
            c,
            owner_of(env),
            account_id=account_id,
            amount=Decimal(amount),
            quote_currency=currency,
            note="fixture",
            now=at,
        ),
        env.url,
    )


def proof_for(env: REnv, age: timedelta = timedelta(0), principal_id: int | None = None) -> UUID:
    """The audit event of a re-authentication by the owner."""
    owner = owner_of(env)
    found: UUID = env.sql(
        "INSERT INTO audit_events (id, actor, action, occurred_at, payload) VALUES "
        "(gen_random_uuid(), :n, 'auth.reauth_succeeded', clock_timestamp() - CAST(:age AS "
        "interval), jsonb_build_object('principal_id', CAST(:p AS bigint))) RETURNING id",
        n=owner.name,
        age=age,
        p=principal_id or owner.id,
    ).scalar_one()
    return found


def enrol_for(env: REnv, account_id: str, amount: str, currency: str = "USD") -> int:
    """The account's opening balance, in its ledger, at the venue and for the risk checks:
    test money."""

    async def go() -> int:
        engine = create_async_engine(env.url)
        try:
            return await asset_ledger.enrol(
                engine,
                owner_of(env),
                account_id,
                amount=Decimal(amount),
                quote_currency=currency,
                reason="test money",
                reauth_id=proof_for(env),
                now=T0,
            )
        finally:
            await engine.dispose()

    return asyncio.run(go())


def allocate_to(env: REnv, version_id: int, amount: str) -> None:
    _run(
        lambda c: allocations.set_allocation(
            c, owner_of(env), version_id, amount=Decimal(amount), note="t", now=T0
        ),
        env.url,
    )


def balance(env: REnv, account_id: str) -> account.AccountState:
    found: account.AccountState = _run(lambda c: account.account_state(c, account_id), env.url)
    return found


@pytest.fixture
def two(ready: REnv) -> REnv:
    """The legacy desk (10 000 USD, all allocated to strategy 1), and the second account with
    its own policy and 4 000 USD, at the venue too, half to each of its strategies."""
    open_second(ready)
    ids = [bind(ready, 2), bind(ready, 3)]
    publish_for(ready, SECOND)
    enrol_for(ready, SECOND, "4000")
    for vid in ids:
        allocate_to(ready, vid, "2000")
    return ready


# -- T112: balances and allocations ------------------------------------------------------------


def test_each_account_has_its_own_balance(two: REnv) -> None:
    for name, cash in ((LEGACY, 10_000), (SECOND, 4_000)):
        state = balance(two, name)
        assert {state.cash, state.equity, state.high_water_mark} == {Decimal(cash)}
    fund_for(two, SECOND, "500")
    assert balance(two, SECOND).cash == 4_500
    assert balance(two, LEGACY).cash == 10_000


def test_the_days_baseline_is_the_accounts_own(two: REnv) -> None:
    def baseline(name: str) -> Any:
        return _run(lambda c: account.daily_baseline(c, name, CHECK_AT), two.url)

    assert (baseline(LEGACY), baseline(SECOND)) == (10_000, 4_000)
    fund_for(two, LEGACY, "500", at=T0 + timedelta(hours=1))  # during the day
    assert (baseline(LEGACY), baseline(SECOND)) == (10_500, 4_000)


def test_allocations_are_counted_against_their_own_accounts_equity(two: REnv) -> None:
    """Both accounts are fully allocated. Money in one makes room in that one only."""
    second, legacy = version_of(two, 2), version_of(two, 1)
    with pytest.raises(AccountConflictError, match="more than the account equity of 4000"):
        allocate_to(two, second, "2001")
    fund_for(two, SECOND, "1000")
    allocate_to(two, second, "3000")
    with pytest.raises(AccountConflictError, match="more than the account equity of 10000"):
        allocate_to(two, legacy, "10001")


def test_the_database_counts_allocations_per_account(two: REnv) -> None:
    raw = (
        "INSERT INTO strategy_allocations (version_id, account_id, environment, "
        "quote_currency, amount, note, principal_id, created_at) "
        "VALUES (:v, :a, 'paper', 'USD', :n, 't', :p, now())"
    )
    owner, vid = owner_of(two).id, version_of(two, 2)
    with pytest.raises(DBAPIError, match="would exceed the account equity of 4000"):
        two.sql(raw, v=vid, a=SECOND, n=2001, p=owner)
    two.sql(raw, v=vid, a=SECOND, n=1999, p=owner)
    with pytest.raises(DBAPIError, match="would exceed the account equity of 10000"):
        two.sql(raw, v=version_of(two, 1), a=LEGACY, n=10_001, p=owner)


SNAPSHOT = (
    "INSERT INTO paper_account_snapshots (account_id, quote_currency, cash, equity, "
    "high_water_mark, positions, as_of, source, amount, note, principal_id) VALUES "
    "(:a, :q, 1, 1, 1, '[]'::jsonb, now(), 'deposit', 1, 't', :p)"
)


def test_an_account_takes_only_its_registered_currency(ready: REnv) -> None:
    """With no balance yet to compare with, the register decides."""
    open_second(ready)
    with pytest.raises(AccountConflictError, match="account second is in USD"):
        fund_for(ready, SECOND, "1", currency="EUR")
    with pytest.raises(DBAPIError, match="account second is in USD"):
        ready.sql(SNAPSHOT, a=SECOND, q="EUR", p=owner_of(ready).id)
    ready.sql(SNAPSHOT, a=SECOND, q="USD", p=owner_of(ready).id)  # the control


def test_a_balance_never_books_another_accounts_fill(ready: REnv) -> None:
    """Even where the sums would agree: the second account has the same balance."""
    open_second(ready)
    fund_for(ready, SECOND, "10000")
    traded(ready)
    assert _run(lambda c: apply_fills(c, LEGACY), ready.url) == 1
    with pytest.raises(DBAPIError, match="account second may not refer to account legacy"):
        copy_row(ready, "paper_account_snapshots", SECOND)


def test_an_inert_account_takes_no_balance(two: REnv) -> None:
    with pytest.raises(AccountConflictError, match="takes no balance"):
        fund_for(two, NEW, "100")
    with pytest.raises(DBAPIError, match="takes no balance until it is enabled"):
        two.sql(SNAPSHOT, a=NEW, q="USD", p=owner_of(two).id)


# -- T112: policies ----------------------------------------------------------------------------


def test_policies_are_versioned_per_account(two: REnv) -> None:
    before = _run(lambda c: active_policy(c, LEGACY, "paper"), two.url)
    publish_for(two, SECOND, expected=1, max_concurrent_positions=2)
    assert _run(lambda c: active_policy(c, LEGACY, "paper"), two.url) == before
    assert before.version == 1 and before.account_id == LEGACY
    newest = _run(lambda c: active_policy(c, SECOND, "paper"), two.url)
    assert (newest.version, newest.account_id) == (2, SECOND)
    assert newest.policy.max_concurrent_positions == 2
    found = _run(lambda c: list_policies(c, SECOND, "paper"), two.url)
    assert [p.version for p in found] == [2, 1]
    assert len(_run(lambda c: list_policies(c, LEGACY, "paper"), two.url)) == 1


def test_a_policy_in_another_currency_than_its_accounts_is_refused(two: REnv) -> None:
    other = {"quote_currency": "EUR", "allowed_instruments": ["BTC-EUR"]}
    for name, expected in ((SECOND, 1), (NEW, None)):
        with pytest.raises(PolicyConflictError, match="the policy is in EUR"):
            publish_for(two, name, expected=expected, **other)
    raw = (
        "INSERT INTO risk_policies (account_id, environment, version, contract_version, body, "
        "content_sha256, rationale, created_by) SELECT :a, environment, :n, contract_version, "
        "CAST(:b AS jsonb), content_sha256, rationale, created_by FROM risk_policies "
        "WHERE account_id = 'legacy'"
    )
    for body in ({"quote_currency": "EUR"}, {}):
        with pytest.raises(DBAPIError, match="not in the quote currency of account second"):
            two.sql(raw, a=SECOND, n=2, b=json.dumps(body))
    two.sql(raw, a=SECOND, n=2, b=json.dumps({"quote_currency": "USD"}))  # the control


def test_a_check_reads_the_policy_of_its_own_account(two: REnv) -> None:
    publish_for(two, SECOND, expected=1, allowed_instruments=["ETH-USD"])
    refused = check(two, decide(two, 2).id)
    assert failed(refused) == {"instrument_allowed"}
    allowed = check(two, decide(two, 1).id)
    assert allowed.outcome == "approved", allowed.failures
    named = two.sql(
        "SELECT c.account_id, p.account_id, s.account_id FROM risk_checks c "
        "JOIN risk_policies p ON p.id = c.policy_id "
        "JOIN paper_account_snapshots s ON s.id = c.account_snapshot_id ORDER BY c.id"
    ).all()
    assert [tuple(r) for r in named] == [(SECOND,) * 3, (LEGACY,) * 3]


def test_an_account_without_a_policy_is_never_judged_by_the_others(two: REnv) -> None:
    unguarded(two, "risk_policies", "DELETE FROM risk_policies WHERE account_id = 'legacy'")
    assert failed(check(two, decide(two, 1).id)) == {"policy"}
    assert check(two, decide(two, 2).id).outcome == "approved"


@pytest.mark.parametrize("policy_of", [LEGACY, SECOND, NEW])
def test_enabling_the_new_account_needs_its_own_policy(two: REnv, policy_of: str) -> None:
    """And is refused with one too: nothing can be enabled before PH-13."""
    if policy_of == NEW:
        publish_for(two, NEW)
    match = "no account can be enabled yet" if policy_of == NEW else "needs a risk policy"
    with pytest.raises(DBAPIError, match=match):
        two.sql(
            "INSERT INTO paper_account_enablements (account_id, risk_policy_id, "
            "opening_balance, silence_alert_received, principal_id) SELECT :a, max(id), 1, true, "
            ":p FROM risk_policies WHERE account_id = :o",
            a=NEW,
            o=policy_of,
            p=owner_of(two).id,
        )
    assert two.sql("SELECT count(*) FROM paper_account_enablements").scalar_one() == 0


# -- T112: one account's trading never uses the other's limits ---------------------------------


def verdict(env: REnv, strategy_id: int) -> dict[str, Any]:
    result = check(env, decide(env, strategy_id).id)
    return {
        "outcome": result.outcome,
        "failures": result.failures,
        "quantity": result.quantity,
        "binding": result.binding_limit,
        "sizing": result.inputs.get("sizing"),
        "baseline": result.inputs.get("daily_baseline"),
    }


@pytest.fixture
def alone(two: REnv) -> dict[str, Any]:
    """The second account's verdict on strategy 2 with the legacy account idle. Computed,
    then undone, so the test can ask again."""
    found = verdict(two, 2)
    assert found["outcome"] == "approved", found
    unguarded(two, "risk_checks", "DELETE FROM risk_checks")
    unguarded(two, "trade_decisions", "DELETE FROM trade_decisions")
    return found


def test_the_others_loss_and_drawdown_trip_nothing_here(two: REnv, alone: dict[str, Any]) -> None:
    hold(two, position("ETH-USD", "1"), cash="4000", hwm="10000")  # legacy is down 59%
    assert {"daily_loss", "drawdown"} <= failed(check(two, decide(two, 1).id))
    assert verdict(two, 2) == alone


def test_the_others_positions_and_open_risk_use_nothing_here(
    two: REnv, alone: dict[str, Any]
) -> None:
    """Legacy holds the very instrument, at a large open risk and exposure."""
    hold(two, position("BTC-USD", "50", stop="50"), position("ETH-USD", "40"), cash="1000")
    assert "duplicate" in failed(check(two, decide(two, 1).id))
    assert verdict(two, 2) == alone


def test_the_others_position_count_uses_nothing_here(two: REnv, alone: dict[str, Any]) -> None:
    publish_for(two, SECOND, expected=1, max_concurrent_positions=1)
    hold(two, position("ETH-USD", "1"), cash="9900")
    assert verdict(two, 2) == alone


def test_the_others_pending_approval_reserves_nothing_here(
    two: REnv, alone: dict[str, Any]
) -> None:
    """Strategy 1's approved entry is in the same instrument, still pending."""
    assert check(two, decide(two, 1).id).outcome == "approved"
    assert verdict(two, 2) == alone


def test_the_kill_switch_stops_both_accounts(two: REnv) -> None:
    _run(lambda c: kill_switch.engage(c, owner_of(two), reason="incident", via="cli"), two.url)
    for sid in (1, 2):
        assert failed(check(two, decide(two, sid).id)) == {"kill_switch"}


# -- the guard on sells ------------------------------------------------------------------------


def sell(env: REnv, n: int, account_id: str, entry: int, quantity: Decimal) -> None:
    """A stop of ``quantity`` for the entry order, written by raw SQL. Outside the legacy
    account it names its exact price and its tick (0044)."""
    env.sql(
        "INSERT INTO orders (client_order_id, venue, purpose, parent_order_id, version_id, "
        "account_id, instrument, side, order_type, quantity, stop_price, stop_price_raw, "
        "stop_tick, not_before, costs, state, filled_quantity, submit_attempts, created_at, "
        "updated_at) SELECT :c, venue, 'stop', id, version_id, :a, instrument, 'sell', 'stop', "
        ":q, 1, :exact, :exact, not_before, costs, 'pending_submit', 0, 0, now(), now() "
        "FROM orders WHERE id = :e",
        c=other(n),
        a=account_id,
        q=quantity,
        exact=None if account_id == LEGACY else Decimal(1),
        e=entry,
    )


def both_enter(env: REnv) -> tuple[Any, int]:
    """A filled legacy entry, and the second account's in the same instrument, not filled."""
    traded(env)
    legacy = env.sql("SELECT id, quantity FROM orders").one()
    approval = check(env, decide(env, 2).id)
    copy_row(
        env,
        "orders",
        SECOND,
        client_order_id=other(1),
        version_id=version_of(env, 2),
        decision_id=approval.decision_id,
        risk_check_id=approval.id,
    )
    return legacy, int(env.sql("SELECT max(id) FROM orders").scalar_one())


def test_a_sell_is_covered_by_what_its_own_account_holds(two: REnv) -> None:
    legacy, entry = both_enter(two)
    with pytest.raises(DBAPIError, match="a sell may not exceed what is held"):
        sell(two, 2, SECOND, entry, legacy.quantity)
    copy_row(two, "fills", SECOND, order_id=entry, venue_fill_id="second")
    sell(two, 3, SECOND, entry, legacy.quantity)  # all it holds
    sell(two, 4, LEGACY, legacy.id, legacy.quantity)  # the legacy stop still has its room
    with pytest.raises(DBAPIError, match="a sell may not exceed what is held"):
        sell(two, 5, LEGACY, legacy.id, legacy.quantity)


# -- D-A11: PnL and health at an account's own marks -------------------------------------------


def book(env: REnv, account_id: str) -> int:
    applied: int = _run(lambda c: apply_fills(c, account_id), env.url)
    return applied


def test_fills_are_booked_and_valued_in_their_own_account(two: REnv) -> None:
    legacy, entry = both_enter(two)
    copy_row(two, "fills", SECOND, order_id=entry, venue_fill_id="second")
    for name in (SECOND, LEGACY):
        assert book(two, name) == 1
        (held,) = balance(two, name).positions
        assert held.quantity == legacy.quantity

    def figures() -> dict[int, Any]:
        rows = _run(lambda c: pnl_by_version(c), two.url)
        named = [(r.version_id, r.account_id, r.accounting_model) for r in rows]
        assert named == [(1, LEGACY, LEGACY), (2, SECOND, NEW)]
        health = {h.version_id: h for h in _run(lambda c: version_health(c, now=T0), two.url)}
        return {r.version_id: (r.unrealised, health[r.version_id].net) for r in rows}

    before = figures()
    cash = balance(two, LEGACY).cash
    hold(two, position("BTC-USD", str(legacy.quantity), mark="50", stop="40"), cash=str(cash))
    after = figures()
    assert after[1][0] < before[1][0] and after[1][1] < before[1][1]
    assert after[2] == before[2]


# -- T109: locks -------------------------------------------------------------------------------

Job = Callable[[AsyncConnection], Awaitable[Any]]
LOCKS: tuple[accounts.Lock, ...] = ("risk_checks", "orders_sell", "paper_account")


def while_locked(env: REnv, busy: str, job: Job) -> Any:
    """Run ``job`` while another session holds every lock of account ``busy``."""

    async def go() -> Any:
        engine = create_async_engine(env.url)
        try:
            async with engine.connect() as holder, engine.begin() as conn:
                await holder.begin()
                for name in LOCKS:
                    await accounts.lock(holder, name, busy)
                await conn.execute(text("SET LOCAL lock_timeout = '500ms'"))
                return await job(conn)
        finally:
            await engine.dispose()

    return asyncio.run(go())


def steps(env: REnv, strategy_id: int, account_id: str) -> dict[str, Job]:
    owner, vid = owner_of(env), version_of(env, strategy_id)
    decision = decide(env, strategy_id).id
    return {
        "allocate": lambda c: allocations.set_allocation(
            c, owner, vid, amount=Decimal(1), note="t", now=T0
        ),
        "deposit": lambda c: account.add_cash(
            c,
            owner,
            account_id=account_id,
            amount=Decimal(1),
            quote_currency="USD",
            note="fixture",
            now=T0,
        ),
        "apply": lambda c: apply_fills(c, account_id),
        "mark": lambda c: mark(c, account_id, now=CHECK_AT),
        # Last: its verdict is stored, and a stored verdict is returned again.
        "check": lambda c: checks.evaluate(c, owner, decision, now=CHECK_AT),
    }


@pytest.mark.parametrize(("sid", "mine", "other"), [(2, SECOND, LEGACY), (1, LEGACY, SECOND)])
def test_no_step_waits_for_the_other_accounts_locks(
    two: REnv, sid: int, mine: str, other: str
) -> None:
    for name, job in steps(two, sid, mine).items():
        with pytest.raises(DBAPIError, match="lock timeout"):
            while_locked(two, mine, job)
            pytest.fail(f"{name} takes no lock of its own account")
        while_locked(two, other, job)  # raises if it had to wait


# -- T98: the migration ------------------------------------------------------------------------


def test_the_downgrade_refuses_while_a_second_account_has_records(two: REnv) -> None:
    engine = create_engine(two.url)
    try:
        with engine.begin() as conn:
            # 0045 and 0042 refuse first; tested in test_asset_ledger and test_profiles
            forget_ledger(conn)
            forget_profiles(conn)
        command.downgrade(alembic_config(two.url), "0041")
        with pytest.raises(RuntimeError, match=r"risk_policies holds 1 row\(s\) of another"):
            command.downgrade(alembic_config(two.url), "0040")
        with engine.connect() as conn:
            assert conn.scalar(text("SELECT version_num FROM alembic_version")) == "0041"
    finally:
        engine.dispose()


def test_the_migration_is_reversible_and_keeps_every_row(ready: REnv) -> None:
    cfg, engine = alembic_config(ready.url), create_engine(ready.url)

    def rows() -> list[Any]:
        with engine.connect() as conn:
            return [
                conn.execute(text(f"SELECT t.*, t.xmin::text AS x FROM {t} t ORDER BY id")).all()  # noqa: S608
                for t in ("risk_policies", "paper_account_snapshots", "strategy_allocations")
            ]

    try:
        command.downgrade(cfg, "0040")
        command.upgrade(cfg, "0041")
        after, kept = schema(engine), rows()
        command.downgrade(cfg, "0040")
        assert rows() == kept
        command.upgrade(cfg, "0041")
        assert schema(engine) == after and rows() == kept
        with pytest.raises(DBAPIError, match="append-only"):
            ready.sql("UPDATE risk_policies SET rationale = 'x'")
    finally:
        engine.dispose()


def test_the_downgrade_restores_the_schema_0040_made() -> None:
    assert TEST_DATABASE_URL is not None
    cfg, engine = alembic_config(TEST_DATABASE_URL), create_engine(TEST_DATABASE_URL)
    try:
        migrate_to_empty(TEST_DATABASE_URL)
        command.upgrade(cfg, "0040")
        before = schema(engine)
        command.upgrade(cfg, "0041")
        assert schema(engine) != before
        command.downgrade(cfg, "0040")
        assert schema(engine) == before
    finally:
        engine.dispose()
        migrate_to_empty(TEST_DATABASE_URL)
