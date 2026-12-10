"""Ingestion handlers against PostgreSQL with a deterministic fake provider."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.jobs import queue
from app.jobs.worker import Worker
from app.market_data import repository as repo
from app.market_data.ingest import (
    BACKFILL_CHUNK_BUCKETS,
    DEFAULT_INSTRUMENTS,
    HISTORY_START,
    KIND_BACKFILL,
    KIND_SYNC,
    NATIVE_INTERVALS,
    PROVIDER,
    ClockSkewError,
    Ingestor,
    plan_backfill,
)
from app.market_data.providers.base import RulesSnapshot
from app.market_data.types import Candle, InstrumentRules, Interval, bucket_starts
from tests.conftest import requires_db

pytestmark = requires_db

NOW = datetime(2026, 12, 10, 12, 3, tzinfo=UTC)
RULES = InstrumentRules(Decimal("0.01"), Decimal("0.00000001"), Decimal("1"), "online", True)


class FakeProvider:
    """Serves a flat price series up to ``now`` (in-progress bucket included, like live)."""

    name = "fake"
    native_intervals = frozenset(NATIVE_INTERVALS)
    settle_delay = timedelta(seconds=360)

    def __init__(self, now: datetime, *, server_offset: timedelta = timedelta(0)) -> None:
        self.now = now
        self.server_offset = server_offset
        self.candle_calls: list[tuple[str, Interval, datetime, datetime]] = []

    async def fetch_server_time(self) -> datetime:
        return self.now + self.server_offset

    async def fetch_rules(self, symbol: str) -> RulesSnapshot:
        return RulesSnapshot(RULES, {"id": symbol})

    async def fetch_candles(
        self, symbol: str, interval: Interval, start: datetime, end: datetime
    ) -> list[Candle]:
        self.candle_calls.append((symbol, interval, start, end))
        p = Decimal("100")
        return [
            Candle(interval, t, p, p + 1, p - 1, p, Decimal("2"))
            for t in bucket_starts(start, end, interval)
            if t <= self.now  # the live API returns the in-progress bucket too
        ]


@pytest.fixture
async def engine(migrated_db_url: str) -> AsyncIterator[AsyncEngine]:
    eng = create_async_engine(migrated_db_url)
    try:
        yield eng
    finally:
        await eng.dispose()


def make(provider: FakeProvider) -> Ingestor:
    return Ingestor(provider, now=lambda: provider.now)


async def _iid(engine: AsyncEngine, symbol: str = "BTC-USD") -> int:
    async with engine.connect() as conn:
        iid = await repo.get_instrument_id(conn, provider=PROVIDER, symbol=symbol)
    assert iid is not None
    return iid


async def _count(engine: AsyncEngine, sql: str) -> int:
    async with engine.connect() as conn:
        return int((await conn.execute(text(sql))).scalar_one())


async def test_sync_creates_instruments_and_rules_once(engine: AsyncEngine) -> None:
    ing = make(FakeProvider(NOW))
    await ing.sync_instruments(engine)
    await ing.sync_instruments(engine)
    assert await _count(engine, "SELECT count(*) FROM market_instruments") == len(
        DEFAULT_INSTRUMENTS
    )
    assert await _count(engine, "SELECT count(*) FROM instrument_rules") == len(DEFAULT_INSTRUMENTS)


async def test_clock_skew_fails_closed_and_stores_nothing(engine: AsyncEngine) -> None:
    provider = FakeProvider(NOW, server_offset=timedelta(seconds=30))
    ing = make(provider)
    await ing.sync_instruments(engine)
    with pytest.raises(ClockSkewError):
        await ing.ingest_range(engine, "BTC-USD", Interval.M5, NOW - timedelta(hours=1), NOW)
    assert provider.candle_calls == []
    assert await _count(engine, "SELECT count(*) FROM market_candles") == 0


async def test_only_settled_candles_are_stored_and_rerun_is_idempotent(
    engine: AsyncEngine,
) -> None:
    ing = make(FakeProvider(NOW))
    await ing.sync_instruments(engine)
    start = datetime(2026, 12, 10, 11, 0, tzinfo=UTC)
    end = datetime(2026, 12, 10, 12, 5, tzinfo=UTC)
    first = await ing.ingest_range(engine, "BTC-USD", Interval.M5, start, end)
    # NOW=12:03, settle 6 min -> cutoff 11:57: last stored bucket is 11:50 (closes 11:55).
    assert first.inserted == 11
    assert first.issues == {"not_settled": 2}
    again = await ing.ingest_range(engine, "BTC-USD", Interval.M5, start, end)
    assert (again.inserted, again.unchanged, again.revised) == (0, 11, 0)
    async with engine.connect() as conn:
        latest = await repo.latest_open_time(conn, await _iid(engine), Interval.M5)
    assert latest == datetime(2026, 12, 10, 11, 50, tzinfo=UTC)


async def test_hourly_ingest_derives_only_complete_4h_buckets(engine: AsyncEngine) -> None:
    ing = make(FakeProvider(NOW))
    await ing.sync_instruments(engine)
    start = datetime(2026, 12, 10, 0, 0, tzinfo=UTC)
    report = await ing.ingest_range(engine, "BTC-USD", Interval.H1, start, NOW)
    # Settled 1h buckets: 00:00..10:00 (11 buckets). Complete 4h: 00:00 and 04:00 only.
    assert report.inserted == 11
    assert report.derived_inserted == 2
    async with engine.connect() as conn:
        h4 = await repo.get_candles(conn, await _iid(engine), Interval.H4, start, NOW)
    assert [c.open_time.hour for c in h4] == [0, 4]
    assert await _count(engine, "SELECT count(*) FROM market_candles WHERE source = 'derived'") == 2


async def test_poll_starts_with_lookback_then_continues_from_latest(engine: AsyncEngine) -> None:
    provider = FakeProvider(NOW)
    ing = make(provider)
    await ing.sync_instruments(engine)
    payload = {"symbol": "ETH-USD", "interval": "15m"}
    await ing.handle_poll(engine, payload)
    first_start = provider.candle_calls[-1][2]
    assert first_start == datetime(2026, 12, 10, 11, 45, tzinfo=UTC) - timedelta(minutes=15 * 300)

    provider.now += timedelta(minutes=45)
    await ing.handle_poll(engine, payload)
    _, _, start, end = provider.candle_calls[-1]
    # First poll stored up to the 11:30 bucket (11:45 closes 12:00 > cutoff 11:57).
    assert start == datetime(2026, 12, 10, 11, 45, tzinfo=UTC)
    assert end == datetime(2026, 12, 10, 12, 30, tzinfo=UTC)


async def test_backfill_plan_is_chunked_and_replanning_is_a_no_op(engine: AsyncEngine) -> None:
    end = HISTORY_START + timedelta(days=1) * BACKFILL_CHUNK_BUCKETS * 2 + timedelta(days=5)
    n = await plan_backfill(engine, "BTC-USD", Interval.D1, HISTORY_START, end)
    assert n == 3
    assert await plan_backfill(engine, "BTC-USD", Interval.D1, HISTORY_START, end) == 0
    # Extending the end only adds a job for the widened partial chunk.
    assert await plan_backfill(engine, "BTC-USD", Interval.D1, end=end + timedelta(days=3)) == 1
    with pytest.raises(ValueError, match="derived"):
        await plan_backfill(engine, "BTC-USD", Interval.H4)


async def test_schedule_is_idempotent_within_a_bucket(engine: AsyncEngine) -> None:
    provider = FakeProvider(NOW)
    ing = make(provider)
    first = await ing.schedule_due(engine)
    assert first == 1 + len(DEFAULT_INSTRUMENTS) * len(NATIVE_INTERVALS)
    provider.now += timedelta(seconds=30)
    assert await ing.schedule_due(engine) == 0
    provider.now += timedelta(minutes=5)
    # Settled time crossed 12:00: new 5m, 15m and 1h buckets, same 1d bucket.
    assert await ing.schedule_due(engine) == len(DEFAULT_INSTRUMENTS) * 3


async def test_worker_runs_sync_then_backfill_end_to_end(engine: AsyncEngine) -> None:
    provider = FakeProvider(NOW)
    ing = make(provider)
    async with engine.begin() as conn:
        await queue.enqueue(conn, kind=KIND_SYNC, key="sync", payload={})
    await plan_backfill(
        engine, "BTC-USD", Interval.H1, NOW - timedelta(hours=12), NOW, now=lambda: NOW
    )
    worker = Worker(engine, ing.handlers(), worker_id="w")
    while await worker.run_once():
        pass
    async with engine.connect() as conn:
        done = await conn.execute(
            text("SELECT kind FROM jobs WHERE status = 'succeeded' ORDER BY kind")
        )
        assert done.scalars().all() == sorted([KIND_BACKFILL, KIND_SYNC])
    assert (
        await _count(engine, "SELECT count(*) FROM market_candles WHERE interval = '1h'") == 11
    )  # 00:00..10:00 settled; 11:00 closes 12:00 > cutoff 11:57
