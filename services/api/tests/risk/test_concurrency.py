"""Concurrent requests to the risk gateway, against PostgreSQL (ADR 0009 §6, §8).

Every scenario queues its requests behind a "gate" connection that holds the real
reservation lock, the advisory lock ``evaluate``, ``set_allocation`` and the executor take.
``pg_locks`` shows them all waiting before the gate lets go, so they start together, each
on its own connection and transaction, in the order they queued. Nothing about the lock or
the transactions is mocked. Only the read of pending approvals is slowed, so that without
the lock two checks would read the same free capital before either recorded its verdict.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

from app.contracts.intents import TradeIntent
from app.core import accounts
from app.decisions.service import make_decision
from app.market_data.ingest import PROVIDER
from app.research import registry
from app.risk import allocations, checks
from app.risk.account import AccountConflictError
from app.risk.checks import RiskCheck
from app.strategies.spec import StrategySpec
from tests.auth.test_auth_api import _run
from tests.conftest import requires_db
from tests.research.conftest import REnv
from tests.risk.test_checks import (
    CHECK_AT,
    DECIDED,
    allocate,
    decide,
    fund,
    hold,
    make_legacy,
    owner_of,
    position,
    publish,
    spec_for,
    version_of,
)

pytestmark = requires_db

Job = Callable[[AsyncConnection], Awaitable[Any]]
CASH = Decimal(3000)
LOOSE = {  # so that cash and allocations, not the per-trade caps, bind
    "max_risk_per_trade_pct": "2",
    "max_open_risk_pct": "20",
    "max_position_notional_pct": "100",
    "max_position_notional": 20000,
    "max_asset_exposure_pct": "100",
    "max_concurrent_positions": 5,
}


@pytest.fixture(autouse=True)
def slow_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    """Widen the window between reading pending approvals and recording the verdict."""
    original = checks._pending

    async def slow(conn: AsyncConnection, account_id: str, now: Any) -> Any:
        found = await original(conn, account_id, now)
        await asyncio.sleep(0.3)
        return found

    monkeypatch.setattr(checks, "_pending", slow)


async def _waiting(conn: AsyncConnection) -> int:
    row = await conn.execute(
        text(  # pg_locks covers the whole server; other databases may be in use beside this one
            "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted "
            "AND database = (SELECT oid FROM pg_database WHERE datname = current_database())"
        )
    )
    found = int(row.scalar_one())
    await conn.rollback()
    return found


def race(env: REnv, *jobs: Job, ordered: bool = False) -> tuple[list[Any], int]:
    """Run ``jobs`` at once, each in its own transaction, released together by the gate.
    Returns each job's result or exception, and how many were seen waiting on the lock.

    By default all start together, so without the lock they would overlap; the lock grants
    them in no set order. ``ordered`` queues them one by one, so they are granted in turn."""

    async def go() -> tuple[list[Any], int]:
        engine = create_async_engine(env.url, pool_size=len(jobs) + 2)

        async def one(job: Job) -> Any:
            async with engine.begin() as conn:
                return await job(conn)

        try:
            async with engine.connect() as gate, engine.connect() as probe:
                await gate.begin()
                await accounts.lock(gate, "risk_checks", "legacy")
                tasks: list[asyncio.Task[Any]] = []
                queued = 0
                batches = [[j] for j in jobs] if ordered else [list(jobs)]
                for batch in batches:
                    tasks.extend(asyncio.create_task(one(job)) for job in batch)
                    for _ in range(40):
                        queued = await _waiting(probe)
                        if queued == len(tasks):
                            break
                        await asyncio.sleep(0.05)
                await gate.rollback()
                results = await asyncio.gather(*tasks, return_exceptions=True)
            return list(results), queued
        finally:
            await engine.dispose()

    return asyncio.run(go())


def evaluate(env: REnv, decision_id: int) -> Job:
    owner = owner_of(env)
    return lambda conn: checks.evaluate(conn, owner, decision_id, now=CHECK_AT)


def set_allocation(env: REnv, version_id: int, amount: str) -> Job:
    owner = owner_of(env)
    return lambda conn: allocations.set_allocation(
        conn, owner, version_id, amount=Decimal(amount), note="t", now=CHECK_AT
    )


def approved_cash(results: list[Any]) -> Decimal:
    return sum(
        (
            r.cash_required
            for r in results
            if isinstance(r, RiskCheck) and r.approved and r.cash_required is not None
        ),
        Decimal(0),
    )


def checked(results: list[Any]) -> list[RiskCheck]:
    """The verdicts in the order they were recorded."""
    found = [r for r in results if isinstance(r, RiskCheck)]
    assert len(found) == len(results), results
    return sorted(found, key=lambda r: r.id)


# -- shared account cash -----------------------------------------------------------------------


def short_of_cash(env: REnv) -> None:
    """10 000 of equity, all of it allocated, but 7 000 of it is in an unrelated position:
    each strategy's allocation alone would let it spend more than the 3 000 of cash."""
    publish(env, **LOOSE)
    fund(env, "10000")
    allocate(env, 1, "4000")  # BTC-USD
    allocate(env, 2, "3000")  # BTC-USD
    allocate(env, 3, "3000")  # ETH-USD
    hold(env, position("SOL-USD", "70", mark="100", stop="99.9"), cash=str(CASH))


def test_concurrent_checks_never_commit_the_same_cash_twice(desk: REnv) -> None:
    short_of_cash(desk)
    ids = [decide(desk, 1).id, decide(desk, 3).id]
    results, queued = race(desk, *(evaluate(desk, d) for d in ids))
    first, second = checked(results)

    assert queued == 2  # both waited on the real lock
    assert first.approved, first.failures
    assert first.cash_required is not None and first.cash_required > CASH / 2
    # The second saw the first's approval as pending, and sized within what it left.
    assert Decimal(second.inputs["sizing"]["reserved_cash"]) == first.cash_required
    assert approved_cash(results) <= CASH


def test_three_concurrent_checks_stay_within_cash_and_allocations(desk: REnv) -> None:
    short_of_cash(desk)
    ids = [decide(desk, sid).id for sid in (1, 2, 3)]
    results, queued = race(desk, *(evaluate(desk, d) for d in ids))
    found = checked(results)

    assert queued == 3
    reserved = Decimal(0)
    for r in found:  # each saw, as pending, every approval granted before it
        assert Decimal(r.inputs["sizing"]["reserved_cash"]) == reserved
        if r.approved:
            assert r.cash_required is not None
            assert r.cash_required <= Decimal(r.inputs["allocation"]["amount"])
            reserved += r.cash_required
    assert reserved == approved_cash(results) <= CASH


# -- one strategy's allocation ----------------------------------------------------------------


def test_concurrent_entries_of_one_version_stay_within_its_allocation(desk: REnv) -> None:
    owner = owner_of(desk)
    body = spec_for("BTC-USD").model_dump(mode="json")
    body["market"]["instruments"] = ["BTC-USD", "ETH-USD"]
    pair = StrategySpec.model_validate(body)
    created = _run(
        lambda c: registry.create_strategy(c, owner, name="pair", spec=pair, rationale="t"),
        desk.url,
    )
    make_legacy(desk)
    sid = int(created.id)
    publish(desk, **LOOSE)
    fund(desk, "10000")
    allocate(desk, sid, "1000")  # plenty of cash: only the allocation can bind

    def decide_on(instrument: str) -> int:
        stored = _run(
            lambda c: make_decision(
                c,
                strategy_id=sid,
                version_number=1,
                instrument=instrument,
                mode="paper",
                now=DECIDED,
                settle_delay=timedelta(seconds=360),
                provider=PROVIDER,
            ),
            desk.url,
        )
        assert isinstance(stored.decision, TradeIntent), stored.decision
        return int(stored.id)

    ids = [decide_on("BTC-USD"), decide_on("ETH-USD")]
    results, queued = race(desk, *(evaluate(desk, d) for d in ids))
    first, second = checked(results)

    assert queued == 2
    assert first.approved, first.failures
    assert Decimal(second.inputs["allocation"]["reserved_cash"]) == first.cash_required
    assert approved_cash(results) <= Decimal(1000)


# -- allocation changes -----------------------------------------------------------------------


def test_concurrent_allocations_cannot_together_exceed_equity(desk: REnv) -> None:
    publish(desk)
    fund(desk, "10000")
    v1, v3 = version_of(desk, 1), version_of(desk, 3)
    results, queued = race(desk, set_allocation(desk, v1, "6000"), set_allocation(desk, v3, "6000"))

    assert queued == 2
    refused = [r for r in results if isinstance(r, AccountConflictError)]
    assert len(refused) == 1, results
    total = desk.sql(
        "SELECT sum(amount) FROM strategy_allocations a WHERE a.id = ("
        "SELECT max(id) FROM strategy_allocations b WHERE b.version_id = a.version_id)"
    ).scalar()
    assert total == Decimal(6000)


@pytest.mark.parametrize("lowered_first", [True, False])
def test_an_allocation_lowered_during_a_check_is_never_bypassed(
    desk: REnv, lowered_first: bool
) -> None:
    publish(desk, **LOOSE)
    fund(desk, "10000")
    allocate(desk, 1, "10000")
    did = decide(desk, 1).id
    lower = set_allocation(desk, version_of(desk, 1), "100")
    jobs = (lower, evaluate(desk, did)) if lowered_first else (evaluate(desk, did), lower)
    results, queued = race(desk, *jobs, ordered=True)

    assert queued == 2
    assert not any(isinstance(r, BaseException) for r in results), results
    (verdict,) = (r for r in results if isinstance(r, RiskCheck))
    recorded = Decimal(verdict.inputs["allocation"]["amount"])
    # The check sized against the allocation as it stood when it held the lock, never a
    # mix: lowered first, it saw 100; checked first, the lowering came after its verdict
    # (lowering below what is committed is allowed and liquidates nothing, ADR 0009 §5a).
    assert recorded == (Decimal(100) if lowered_first else Decimal(10000))
    if verdict.approved:
        assert verdict.cash_required is not None and verdict.cash_required <= recorded
