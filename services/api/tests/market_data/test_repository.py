"""Repository behaviour against a real PostgreSQL (TEST_DATABASE_URL)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.market_data import repository as repo
from app.market_data.repository import CandleSource
from app.market_data.types import Candle, InstrumentRules, Interval
from tests.conftest import requires_db

pytestmark = requires_db

T0 = datetime(2024, 1, 1, tzinfo=UTC)


def c5(minutes: int, close: str = "105", volume: str = "1") -> Candle:
    return Candle(
        Interval.M5,
        T0 + timedelta(minutes=minutes),
        Decimal("100"),
        Decimal("110"),
        Decimal("90"),
        Decimal(close),
        Decimal(volume),
    )


@pytest.fixture
async def engine(migrated_db_url: str) -> AsyncIterator[AsyncEngine]:
    eng = create_async_engine(migrated_db_url)
    try:
        yield eng
    finally:
        await eng.dispose()


async def _instrument(engine: AsyncEngine) -> int:
    async with engine.begin() as conn:
        return await repo.ensure_instrument(
            conn, provider="test", symbol="BTC-USD", base_asset="BTC", quote_asset="USD"
        )


async def test_ensure_instrument_is_idempotent(engine: AsyncEngine) -> None:
    assert await _instrument(engine) == await _instrument(engine)


async def test_insert_is_idempotent(engine: AsyncEngine) -> None:
    iid = await _instrument(engine)
    batch = [c5(0), c5(5), c5(10)]
    async with engine.begin() as conn:
        first = await repo.insert_candles(conn, iid, batch, source=CandleSource.PROVIDER)
    async with engine.begin() as conn:
        second = await repo.insert_candles(conn, iid, batch, source=CandleSource.PROVIDER)
    assert first == repo.InsertSummary(inserted=3, unchanged=0, revised=0)
    assert second == repo.InsertSummary(inserted=0, unchanged=3, revised=0)


async def test_differing_refetch_is_recorded_not_overwritten(engine: AsyncEngine) -> None:
    iid = await _instrument(engine)
    async with engine.begin() as conn:
        await repo.insert_candles(conn, iid, [c5(0, close="105")], source=CandleSource.PROVIDER)
    async with engine.begin() as conn:
        summary = await repo.insert_candles(
            conn, iid, [c5(0, close="106")], source=CandleSource.PROVIDER
        )
    assert summary.revised == 1
    async with engine.connect() as conn:
        (stored,) = await repo.get_candles(conn, iid, Interval.M5, T0, T0 + timedelta(hours=1))
        rev = (await conn.execute(text("SELECT stored, observed FROM candle_revisions"))).one()
    assert stored.close == Decimal("105")
    assert rev.stored["close"] == "105"
    assert rev.observed["close"] == "106"


async def test_decimal_values_round_trip_exactly(engine: AsyncEngine) -> None:
    iid = await _instrument(engine)
    candle = Candle(
        Interval.M5,
        T0,
        Decimal("48324.58"),
        Decimal("48412.33"),
        Decimal("48303"),
        Decimal("48349.48"),
        Decimal("0.00000001"),
    )
    async with engine.begin() as conn:
        await repo.insert_candles(conn, iid, [candle], source=CandleSource.PROVIDER)
    async with engine.connect() as conn:
        (back,) = await repo.get_candles(conn, iid, Interval.M5, T0, T0 + timedelta(minutes=5))
    assert back == candle


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE market_candles SET close = 1",
        "DELETE FROM market_candles",
        "TRUNCATE market_candles CASCADE",
    ],
)
async def test_stored_candles_are_immutable(engine: AsyncEngine, statement: str) -> None:
    iid = await _instrument(engine)
    async with engine.begin() as conn:
        await repo.insert_candles(conn, iid, [c5(0)], source=CandleSource.PROVIDER)
    with pytest.raises(DBAPIError, match="immutable"):
        async with engine.begin() as conn:
            await conn.execute(text(statement))


async def test_database_rejects_invalid_ohlc(engine: AsyncEngine) -> None:
    """Defence in depth: even a caller that skips validation cannot store a bad candle."""
    iid = await _instrument(engine)
    bad = Candle(
        Interval.M5, T0, Decimal("100"), Decimal("99"), Decimal("90"), Decimal("95"), Decimal("1")
    )
    with pytest.raises(IntegrityError, match="ck_market_candles_ohlc"):
        async with engine.begin() as conn:
            await repo.insert_candles(conn, iid, [bad], source=CandleSource.PROVIDER)


async def test_as_of_reproduces_past_view(engine: AsyncEngine) -> None:
    iid = await _instrument(engine)
    async with engine.begin() as conn:
        await repo.insert_candles(conn, iid, [c5(0)], source=CandleSource.PROVIDER)
    await asyncio.sleep(0.05)
    cutoff = datetime.now(UTC)
    await asyncio.sleep(0.05)
    async with engine.begin() as conn:
        await repo.insert_candles(conn, iid, [c5(5)], source=CandleSource.PROVIDER)
    async with engine.connect() as conn:
        now_view = await repo.get_candles(conn, iid, Interval.M5, T0, T0 + timedelta(hours=1))
        past_view = await repo.get_candles(
            conn, iid, Interval.M5, T0, T0 + timedelta(hours=1), as_of=cutoff
        )
        assert await repo.latest_open_time(conn, iid, Interval.M5) == T0 + timedelta(minutes=5)
    assert len(now_view) == 2
    assert [c.open_time for c in past_view] == [T0]


async def test_rules_are_versioned_point_in_time(engine: AsyncEngine) -> None:
    iid = await _instrument(engine)
    old = InstrumentRules(Decimal("0.01"), Decimal("0.00000001"), Decimal("1"), "online", True)
    new = InstrumentRules(Decimal("0.1"), Decimal("0.00000001"), Decimal("1"), "online", True)
    t1, t2 = T0, T0 + timedelta(days=30)
    async with engine.begin() as conn:
        assert await repo.record_rules(conn, iid, old, observed_at=t1, raw={}) is True
        assert (
            await repo.record_rules(conn, iid, old, observed_at=t1 + timedelta(days=1), raw={})
            is False
        )
        assert await repo.record_rules(conn, iid, new, observed_at=t2, raw={}) is True
    async with engine.connect() as conn:
        assert await repo.rules_at(conn, iid, t1 - timedelta(seconds=1)) is None
        assert await repo.rules_at(conn, iid, t1 + timedelta(days=10)) == old
        assert await repo.rules_at(conn, iid, t2) == new
