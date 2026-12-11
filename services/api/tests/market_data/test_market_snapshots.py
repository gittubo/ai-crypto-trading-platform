"""Market snapshots for decisions (ADR 0008 §3): closed, fresh, complete windows only."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, get_args

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.contracts.intents import NoTradeReason
from app.market_data import repository as repo
from app.market_data.market_snapshots import (
    CapturedSnapshot,
    RefusalReason,
    SnapshotRefusal,
    assess_window,
    capture_market_snapshot,
    load_market_snapshot,
)
from app.market_data.repository import CandleSource
from app.market_data.snapshots import SnapshotMismatchError, content_hash
from app.market_data.types import Candle, Interval
from tests.conftest import TEST_DATABASE_URL

T0 = datetime(2024, 1, 1, tzinfo=UTC)
SETTLE = timedelta(seconds=360)
BAR = T0 + timedelta(hours=9)  # the decision bar; a 10-bar window starts at T0
NOW = BAR + timedelta(hours=1, minutes=7)  # closed, settled, still the newest bar
needs_db = pytest.mark.skipif(TEST_DATABASE_URL is None, reason="TEST_DATABASE_URL not set")


def h1(hours: int, close: str = "100", high: str | None = None) -> Candle:
    p = Decimal(close)
    hi = Decimal(high) if high is not None else p + 1
    return Candle(Interval.H1, T0 + timedelta(hours=hours), p, hi, p - 1, p, Decimal("1.5"))


def assess(candles: list[Candle], **over: Any) -> SnapshotRefusal | None:
    args: dict[str, Any] = {
        "interval": Interval.H1,
        "bar_open_time": BAR,
        "bar_count": 10,
        "now": NOW,
        "settle_delay": SETTLE,
        "earliest_open_time": T0,
    }
    args.update(over)
    return assess_window(candles, **args)


FULL = [h1(h) for h in range(10)]


# -- pure ------------------------------------------------------------------------------


def test_refusal_reasons_are_no_trade_reasons() -> None:
    assert set(get_args(RefusalReason)) <= set(get_args(NoTradeReason))


def test_a_complete_fresh_window_is_usable() -> None:
    assert assess(FULL) is None
    assert assess(FULL, now=BAR + timedelta(hours=1)) is None  # the instant it closed
    flat = Candle(Interval.H1, BAR, *(Decimal("100"),) * 4, Decimal("0"))
    assert assess([*FULL[:-1], flat]) is None  # a no-trade placeholder is a warning only


def test_a_bar_that_is_no_longer_the_newest_is_stale() -> None:
    refusal = assess(FULL, now=BAR + timedelta(hours=2))
    assert refusal is not None and refusal.reason == "stale_data"
    assert "no longer the newest" in refusal.detail and "cannot support" not in refusal.detail


def test_a_timeframe_shorter_than_the_settle_delay_is_always_stale() -> None:
    bar = T0 + timedelta(minutes=45)
    m5 = [
        Candle(Interval.M5, T0 + timedelta(minutes=5 * i), *(Decimal("100"),) * 4, Decimal("1"))
        for i in range(10)
    ]
    settled = bar + timedelta(minutes=5) + SETTLE  # the first instant the candle is stored
    refusal = assess(m5, interval=Interval.M5, bar_open_time=bar, now=settled)
    assert refusal is not None and refusal.reason == "stale_data"
    assert "cannot support decisions on this timeframe" in refusal.detail


def test_a_missing_decision_candle_is_stale() -> None:
    refusal = assess(FULL[:-1])
    assert refusal is not None and refusal.reason == "stale_data"
    assert "not stored yet" in refusal.detail
    assert assess([]) == refusal


def test_too_little_history_is_named_as_such() -> None:
    later = assess(FULL[3:], earliest_open_time=T0 + timedelta(hours=3))
    assert later is not None and later.reason == "insufficient_history"
    none = assess(FULL, earliest_open_time=None)
    assert none is not None and none.reason == "insufficient_history"


def test_a_gap_is_invalid_data_and_never_filled() -> None:
    refusal = assess([c for c in FULL if c.open_time != T0 + timedelta(hours=4)])
    assert refusal == SnapshotRefusal(
        "invalid_data",
        "1 of 10 1h bars missing; first gap 2024-01-01T04:00:00+00:00 to 2024-01-01T05:00:00+00:00",
    )


def test_an_impossible_candle_is_invalid_data() -> None:
    bad = [*FULL[:5], h1(5, close="100", high="99"), *FULL[6:]]
    refusal = assess(bad)
    assert refusal is not None and refusal.reason == "invalid_data"
    assert "2024-01-01T05:00:00" in refusal.detail


def test_timeliness_is_checked_before_anything_else() -> None:
    refusal = assess(FULL[5:], now=BAR + timedelta(hours=3), earliest_open_time=None)
    assert refusal is not None and refusal.reason == "stale_data"


# -- database --------------------------------------------------------------------------


@pytest.fixture
async def engine(migrated_db_url: str) -> AsyncIterator[AsyncEngine]:
    eng = create_async_engine(migrated_db_url)
    try:
        yield eng
    finally:
        await eng.dispose()


async def _seed(engine: AsyncEngine, candles: list[Candle]) -> int:
    async with engine.begin() as conn:
        iid = await repo.ensure_instrument(
            conn, provider="test", symbol="BTC-USD", base_asset="BTC", quote_asset="USD"
        )
        await repo.insert_candles(conn, iid, candles, source=CandleSource.PROVIDER)
    return iid


async def _capture(
    engine: AsyncEngine, iid: int, **over: Any
) -> CapturedSnapshot | SnapshotRefusal:
    args: dict[str, Any] = {
        "instrument_id": iid,
        "interval": Interval.H1,
        "bar_open_time": BAR,
        "bar_count": 10,
        "now": NOW,
        "settle_delay": SETTLE,
    }
    args.update(over)
    async with engine.begin() as conn:
        return await capture_market_snapshot(conn, **args)


async def _count(engine: AsyncEngine) -> int:
    async with engine.connect() as conn:
        result = await conn.execute(text("SELECT count(*) FROM market_snapshots"))
        return int(result.scalar_one())


@pytest.mark.db
@needs_db
async def test_capture_stores_once_and_reloads_verified(engine: AsyncEngine) -> None:
    iid = await _seed(engine, [*FULL, h1(10)])  # a later candle is outside the window
    first = await _capture(engine, iid)
    assert isinstance(first, CapturedSnapshot)
    snap = first.snapshot
    assert (snap.bar_open_time, snap.window_start, snap.bar_count) == (BAR, T0, 10)
    assert [c.open_time for c in first.candles] == [c.open_time for c in FULL]
    assert snap.content_sha256 == content_hash(FULL, Interval.H1)[1]
    again = await _capture(engine, iid, now=NOW + timedelta(minutes=10))
    assert isinstance(again, CapturedSnapshot) and again.snapshot == snap
    assert await _count(engine) == 1
    async with engine.connect() as conn:
        assert await load_market_snapshot(conn, snap.id) == first
        with pytest.raises(LookupError):
            await load_market_snapshot(conn, snap.id + 1)


@pytest.mark.db
@needs_db
async def test_a_refused_window_stores_nothing(engine: AsyncEngine) -> None:
    iid = await _seed(engine, [c for c in FULL if c.open_time != T0 + timedelta(hours=4)])
    refusal = await _capture(engine, iid)
    assert isinstance(refusal, SnapshotRefusal) and refusal.reason == "invalid_data"
    stale = await _capture(engine, iid, now=BAR + timedelta(hours=2))
    assert isinstance(stale, SnapshotRefusal) and stale.reason == "stale_data"
    assert await _count(engine) == 0


@pytest.mark.db
@needs_db
@pytest.mark.parametrize(
    ("over", "match"),
    [
        ({"now": BAR + timedelta(minutes=59)}, "has not closed"),
        ({"bar_open_time": BAR + timedelta(minutes=30)}, "boundary"),
        ({"bar_count": 0}, "at least 1"),
    ],
)
async def test_impossible_requests_raise(
    engine: AsyncEngine, over: dict[str, Any], match: str
) -> None:
    iid = await _seed(engine, FULL)
    with pytest.raises(ValueError, match=match):
        await _capture(engine, iid, **over)


@pytest.mark.db
@needs_db
async def test_tampered_candles_fail_verification(engine: AsyncEngine) -> None:
    iid = await _seed(engine, FULL)
    captured = await _capture(engine, iid)
    assert isinstance(captured, CapturedSnapshot)
    async with engine.begin() as conn:
        await conn.execute(text("ALTER TABLE market_candles DISABLE TRIGGER USER"))
        await conn.execute(text("UPDATE market_candles SET close = 100.5, high = 101"))
        await conn.execute(text("ALTER TABLE market_candles ENABLE TRIGGER USER"))
    async with engine.connect() as conn:
        with pytest.raises(SnapshotMismatchError):
            await load_market_snapshot(conn, captured.snapshot.id)


@pytest.mark.db
@needs_db
@pytest.mark.parametrize(
    "stmt",
    [
        "UPDATE market_snapshots SET bar_count = 1",
        "DELETE FROM market_snapshots",
        # trade_decisions' foreign key refuses a plain TRUNCATE before any trigger runs;
        # CASCADE gets past it, and the trigger must still refuse.
        "TRUNCATE market_snapshots CASCADE",
    ],
)
async def test_snapshots_are_immutable(engine: AsyncEngine, stmt: str) -> None:
    iid = await _seed(engine, FULL)
    assert isinstance(await _capture(engine, iid), CapturedSnapshot)
    with pytest.raises(DBAPIError, match="immutable"):
        async with engine.begin() as conn:
            await conn.execute(text(stmt))
    assert await _count(engine) == 1
