"""Making and storing decisions (ADR 0008 §4), against PostgreSQL."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.auth.service import Principal, PrincipalKind
from app.contracts.intents import NoTrade, TradeIntent
from app.decisions.jobs import KIND_DECIDE, DecisionScheduler
from app.decisions.service import (
    CorruptDecisionError,
    StoredDecision,
    get_by_key,
    list_decisions,
    make_decision,
)
from app.market_data import repository as repo
from app.market_data.repository import CandleSource
from app.market_data.types import Candle, Interval
from app.research import registry
from tests.conftest import TEST_DATABASE_URL
from tests.quant.test_backtest import above, make_spec

T0 = datetime(2024, 1, 1, tzinfo=UTC)
NOW = T0 + timedelta(hours=10, minutes=7)  # the newest closed 1h bar opened at 09:00
SETTLE = timedelta(seconds=360)
PROVIDER = "test"
pytestmark = [
    pytest.mark.db,
    pytest.mark.skipif(TEST_DATABASE_URL is None, reason="TEST_DATABASE_URL not set"),
]


def h1(hour: int, close: int) -> Candle:
    p = Decimal(close)
    return Candle(Interval.H1, T0 + timedelta(hours=hour), p, p + 1, p - 1, p, Decimal(2))


@dataclass
class Env:
    engine: AsyncEngine

    async def decide(self, **over: Any) -> StoredDecision:
        args: dict[str, Any] = {
            "strategy_id": 1,
            "version_number": 1,
            "instrument": "BTC-USD",
            "mode": "paper",
            "now": NOW,
            "settle_delay": SETTLE,
            "provider": PROVIDER,
        }
        args.update(over)
        async with self.engine.begin() as conn:
            return await make_decision(conn, **args)

    async def scalar(self, sql: str) -> Any:
        async with self.engine.connect() as conn:
            return (await conn.execute(text(sql))).scalar_one()

    async def unguarded(self, table: str, sql: str) -> None:
        """Test shortcut around an immutability trigger, for this one statement only."""
        async with self.engine.begin() as conn:
            await conn.execute(text(f"ALTER TABLE {table} DISABLE TRIGGER USER"))
            await conn.execute(text(sql))
            await conn.execute(text(f"ALTER TABLE {table} ENABLE TRIGGER USER"))


@pytest.fixture
async def env(migrated_db_url: str) -> AsyncIterator[Env]:
    engine = create_async_engine(migrated_db_url)
    try:
        async with engine.begin() as conn:
            pid = (
                await conn.execute(
                    text(
                        "INSERT INTO principals (kind, name) VALUES ('owner', 'owner') RETURNING id"
                    )
                )
            ).scalar_one()
            owner = Principal(pid, PrincipalKind.OWNER, "owner", frozenset())
            await registry.create_strategy(
                conn, owner, name="breakout", spec=make_spec(above(100)), rationale="test"
            )
            iid = await repo.ensure_instrument(
                conn, provider=PROVIDER, symbol="BTC-USD", base_asset="BTC", quote_asset="USD"
            )
            candles = [h1(h, 99) for h in range(9)] + [h1(9, 101)]
            await repo.insert_candles(conn, iid, candles, source=CandleSource.PROVIDER)
        e = Env(engine)
        # Real promotion needs backtest evidence and an owner (M4); not what is tested here.
        await e.unguarded(
            "strategy_versions",
            "UPDATE strategy_versions SET state = 'paper_trading', account_id = 'legacy', "
            "venue_profile = 'legacy_paper'",
        )
        yield e
    finally:
        await engine.dispose()


async def test_a_paper_intent_is_stored_once_with_its_snapshot(env: Env) -> None:
    first = await env.decide()
    d = first.decision
    assert first.created and isinstance(d, TradeIntent) and d.action == "open_long"
    assert d.bar_open_time == T0 + timedelta(hours=9) and d.decided_at == NOW
    assert d.market_snapshot is not None
    assert await env.scalar("SELECT count(*) FROM market_snapshots") == 1
    assert (first.engine_version, first.policy_version) == ("1", "1")
    audits = "SELECT count(*) FROM audit_events WHERE action = 'decision.trade_intent'"
    assert await env.scalar(audits) == 1
    # Asking again about the same bar, later, returns the first answer and audits nothing new.
    again = await env.decide(now=NOW + timedelta(minutes=40))
    assert not again.created and again.id == first.id and again.decision == d
    assert await env.scalar("SELECT count(*) FROM trade_decisions") == 1
    assert await env.scalar(audits) == 1


async def test_paper_needs_a_paper_state_but_research_does_not(env: Env) -> None:
    await env.unguarded("strategy_versions", "UPDATE strategy_versions SET state = 'walk_forward'")
    paper = (await env.decide()).decision
    assert isinstance(paper, NoTrade) and paper.reason == "strategy_not_eligible"
    assert paper.market_snapshot is None
    research = (await env.decide(mode="research")).decision
    assert isinstance(research, TradeIntent) and research.mode == "research"
    assert paper.decision_key != research.decision_key


@pytest.mark.parametrize(
    ("over", "reason"),
    [
        ({"instrument": "ETH-USD"}, "outside_strategy_scope"),
        ({"provider": "elsewhere"}, "stale_data"),  # never ingested
        ({"now": NOW + timedelta(hours=2)}, "stale_data"),  # the 11:00 bar is not stored
    ],
)
async def test_obstacles_are_stored_as_no_trades(
    env: Env, over: dict[str, Any], reason: str
) -> None:
    stored = await env.decide(**over)
    assert stored.created and isinstance(stored.decision, NoTrade)
    assert stored.decision.reason == reason
    assert await env.scalar("SELECT count(*) FROM market_snapshots") == 0
    assert await env.scalar("SELECT count(*) FROM audit_events WHERE action LIKE 'decision.%'") == 0


async def test_listing_is_newest_first_and_filters(env: Env) -> None:
    await env.decide(now=NOW - timedelta(hours=1))
    await env.decide()
    await env.decide(mode="research")
    async with env.engine.connect() as conn:
        everything = await list_decisions(conn, 1)
        paper = await list_decisions(conn, 1, 1, mode="paper")
        other = await list_decisions(conn, 1, 2)
    assert [s.decision.bar_open_time.hour for s in everything] == [9, 9, 8]
    assert [s.decision.mode for s in paper] == ["paper", "paper"]
    assert other == []


@pytest.mark.parametrize(
    "stmt",
    [
        "UPDATE trade_decisions SET reason = 'no_signal'",
        "DELETE FROM trade_decisions",
        # decision_explanations' foreign key refuses a plain TRUNCATE before any trigger
        # runs; CASCADE gets past it, and the trigger must still refuse.
        "TRUNCATE trade_decisions CASCADE",
    ],
)
async def test_decisions_are_append_only(env: Env, stmt: str) -> None:
    await env.decide()
    with pytest.raises(DBAPIError, match="append-only"):
        async with env.engine.begin() as conn:
            await conn.execute(text(stmt))
    assert await env.scalar("SELECT count(*) FROM trade_decisions") == 1


async def test_a_tampered_decision_is_refused_on_read(env: Env) -> None:
    stored = await env.decide()
    await env.unguarded(
        "trade_decisions",
        "UPDATE trade_decisions SET body = jsonb_set(body, '{thesis}', '\"buy!\"')",
    )
    async with env.engine.connect() as conn:
        with pytest.raises(CorruptDecisionError):
            await get_by_key(conn, stored.decision.decision_key)


def scheduler(at: datetime) -> DecisionScheduler:
    return DecisionScheduler(provider=PROVIDER, settle_delay=SETTLE, now=lambda: at)


def test_bars_the_source_cannot_store_in_time_are_not_scheduled() -> None:
    s = scheduler(NOW)
    assert s.servable(Interval.H1) and s.servable(Interval.M15)
    assert not s.servable(Interval.M5)  # 360 s settle + 3 min slack > 5 min


async def test_a_bar_is_scheduled_once_after_it_can_have_been_stored(env: Env) -> None:
    assert KIND_DECIDE == "decide"
    jobs = "SELECT count(*) FROM jobs WHERE kind = 'decide'"
    # 10:07: the 09:00 bar has settled but a poll may not have stored it yet.
    assert await scheduler(NOW).schedule_due(env.engine) == 0
    due = NOW + timedelta(minutes=2)
    assert await scheduler(due).schedule_due(env.engine) == 1
    assert await scheduler(due + timedelta(minutes=30)).schedule_due(env.engine) == 0
    assert await env.scalar(jobs) == 1
    key = await env.scalar("SELECT idempotency_key FROM jobs WHERE kind = 'decide'")
    assert key == "decide:1:1:BTC-USD:20240101T0900"
    await env.unguarded("strategy_versions", "UPDATE strategy_versions SET state = 'retired'")
    assert await scheduler(due + timedelta(hours=1)).schedule_due(env.engine) == 0


async def test_the_job_stores_a_paper_decision(env: Env) -> None:
    payload = {"strategy_id": 1, "version_number": 1, "instrument": "BTC-USD"}
    s = scheduler(NOW + timedelta(minutes=2))
    await s.handle(env.engine, payload)
    await s.handle(env.engine, payload)  # a retry changes nothing
    async with env.engine.connect() as conn:
        (stored,) = await list_decisions(conn, 1)
    assert isinstance(stored.decision, TradeIntent) and stored.decision.mode == "paper"
