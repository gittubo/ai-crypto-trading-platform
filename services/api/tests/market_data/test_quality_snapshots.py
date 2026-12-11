"""Gap reports, the freshness gate and snapshot reproducibility (PostgreSQL)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.market_data import repository as repo
from app.market_data.quality import (
    MarketDataBlockedError,
    gap_report,
    max_candle_age,
    missing_runs,
    record_gap_report,
    require_fresh_candles,
)
from app.market_data.repository import CandleSource
from app.market_data.snapshots import (
    SnapshotMismatchError,
    canonical_lines,
    content_hash,
    create_snapshot,
    get_snapshot,
    load_snapshot_candles,
)
from app.market_data.types import Candle, Interval
from tests.conftest import TEST_DATABASE_URL

T0 = datetime(2024, 1, 1, tzinfo=UTC)
SETTLE = timedelta(seconds=360)


def h1(hours: int, close: str = "100") -> Candle:
    p = Decimal(close)
    return Candle(Interval.H1, T0 + timedelta(hours=hours), p, p + 1, p - 1, p, Decimal("1.5"))


# -- pure ------------------------------------------------------------------------------


def test_missing_runs_collapse_contiguous_buckets() -> None:
    missing = [T0 + timedelta(hours=h) for h in (1, 2, 3, 7)]
    assert missing_runs(missing, Interval.H1) == [
        (T0 + timedelta(hours=1), T0 + timedelta(hours=4)),
        (T0 + timedelta(hours=7), T0 + timedelta(hours=8)),
    ]


def test_canonical_form_ignores_decimal_scale() -> None:
    a = Candle(
        Interval.H1,
        T0,
        Decimal("100"),
        Decimal("101.0"),
        Decimal("99"),
        Decimal("1E+2"),
        Decimal("0.00"),
    )
    b = Candle(
        Interval.H1,
        T0,
        Decimal("100.000"),
        Decimal("101"),
        Decimal("99.0"),
        Decimal("100"),
        Decimal("0"),
    )
    assert canonical_lines([a]) == canonical_lines([b])
    assert canonical_lines([a]) == ["2024-01-01T00:00:00+00:00|100|101|99|100|0"]


def test_hash_changes_with_any_value() -> None:
    base = content_hash([h1(0), h1(1)], Interval.H1)
    assert content_hash([h1(0), h1(1, close="100.01")], Interval.H1) != base
    assert content_hash([h1(0)], Interval.H1) != base
    assert content_hash([h1(0), h1(1)], Interval.D1) != base  # interval is part of identity


def test_max_age_budget() -> None:
    assert max_candle_age(Interval.M5, SETTLE) == timedelta(minutes=5 + 6 + 3)


# -- database ------------------------------------------------------------------------------


@pytest.fixture
async def engine(migrated_db_url: str) -> AsyncIterator[AsyncEngine]:
    eng = create_async_engine(migrated_db_url)
    try:
        yield eng
    finally:
        await eng.dispose()


async def _seed(engine: AsyncEngine, hours: list[int]) -> int:
    async with engine.begin() as conn:
        iid = await repo.ensure_instrument(
            conn, provider="test", symbol="BTC-USD", base_asset="BTC", quote_asset="USD"
        )
        await repo.insert_candles(conn, iid, [h1(h) for h in hours], source=CandleSource.PROVIDER)
    return iid


@pytest.mark.db
@pytest.mark.skipif(TEST_DATABASE_URL is None, reason="TEST_DATABASE_URL not set")
async def test_gap_report_counts_and_persists(engine: AsyncEngine) -> None:
    iid = await _seed(engine, [0, 1, 4, 5, 9])
    async with engine.begin() as conn:
        report = await gap_report(conn, iid, Interval.H1, T0, T0 + timedelta(hours=10))
        report_id = await record_gap_report(conn, iid, report)
    assert (report.expected, report.present, report.missing) == (10, 5, 5)
    assert report.missing_runs == (
        (T0 + timedelta(hours=2), T0 + timedelta(hours=4)),
        (T0 + timedelta(hours=6), T0 + timedelta(hours=9)),
    )
    async with engine.connect() as conn:
        row = (
            await conn.execute(
                text("SELECT * FROM data_quality_reports WHERE id = :i"), {"i": report_id}
            )
        ).one()
    assert row.missing_buckets == 5 and row.gap_classification == "no_trades_or_missing"
    assert row.missing_runs[0] == [
        (T0 + timedelta(hours=2)).isoformat(),
        (T0 + timedelta(hours=4)).isoformat(),
    ]


@pytest.mark.db
@pytest.mark.skipif(TEST_DATABASE_URL is None, reason="TEST_DATABASE_URL not set")
async def test_freshness_gate_fails_closed(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        iid = await repo.ensure_instrument(
            conn, provider="test", symbol="ETH-USD", base_asset="ETH", quote_asset="USD"
        )
        with pytest.raises(MarketDataBlockedError, match="no 1h candles"):
            await require_fresh_candles(conn, iid, Interval.H1, now=T0, settle_delay=SETTLE)
        await repo.insert_candles(conn, iid, [h1(0)], source=CandleSource.PROVIDER)
        closed = T0 + timedelta(hours=1)
        limit = max_candle_age(Interval.H1, SETTLE)
        assert (
            await require_fresh_candles(
                conn, iid, Interval.H1, now=closed + limit, settle_delay=SETTLE
            )
            == T0
        )
        with pytest.raises(MarketDataBlockedError, match="stale"):
            await require_fresh_candles(
                conn,
                iid,
                Interval.H1,
                now=closed + limit + timedelta(seconds=1),
                settle_delay=SETTLE,
            )


@pytest.mark.db
@pytest.mark.skipif(TEST_DATABASE_URL is None, reason="TEST_DATABASE_URL not set")
async def test_snapshot_reproduces_after_later_ingestion(engine: AsyncEngine) -> None:
    iid = await _seed(engine, [0, 1, 2])
    async with engine.begin() as conn:
        db_now = (await conn.execute(text("SELECT now()"))).scalar_one()
        snap = await create_snapshot(
            conn,
            name="btc-1h-test",
            instrument_id=iid,
            interval=Interval.H1,
            start=T0,
            end=T0 + timedelta(hours=24),
            as_of=db_now,
        )
    assert snap.row_count == 3
    # Later backfill into the same range must not change what the snapshot sees.
    async with engine.begin() as conn:
        await repo.insert_candles(conn, iid, [h1(3), h1(4)], source=CandleSource.PROVIDER)
    async with engine.connect() as conn:
        loaded = await get_snapshot(conn, "btc-1h-test")
        assert loaded == snap
        candles = await load_snapshot_candles(conn, loaded)
    assert [c.open_time for c in candles] == [T0 + timedelta(hours=h) for h in (0, 1, 2)]


@pytest.mark.db
@pytest.mark.skipif(TEST_DATABASE_URL is None, reason="TEST_DATABASE_URL not set")
async def test_snapshot_detects_tampered_data(engine: AsyncEngine) -> None:
    iid = await _seed(engine, [0, 1])
    async with engine.begin() as conn:
        db_now = (await conn.execute(text("SELECT now()"))).scalar_one()
        snap = await create_snapshot(
            conn,
            name="s",
            instrument_id=iid,
            interval=Interval.H1,
            start=T0,
            end=T0 + timedelta(hours=2),
            as_of=db_now,
        )
    # Simulate out-of-band tampering (bypassing the immutability trigger as a superuser
    # could); verification must notice.
    async with engine.begin() as conn:
        await conn.execute(text("ALTER TABLE market_candles DISABLE TRIGGER USER"))
        await conn.execute(text("UPDATE market_candles SET close = 100.5, high = 101"))
        await conn.execute(text("ALTER TABLE market_candles ENABLE TRIGGER USER"))
    async with engine.connect() as conn:
        with pytest.raises(SnapshotMismatchError):
            await load_snapshot_candles(conn, snap)


@pytest.mark.db
@pytest.mark.skipif(TEST_DATABASE_URL is None, reason="TEST_DATABASE_URL not set")
@pytest.mark.parametrize(
    "stmt",
    [
        "UPDATE dataset_snapshots SET row_count = 0",
        "DELETE FROM dataset_snapshots",
        # CASCADE: a plain TRUNCATE is already refused by backtest_runs' foreign key.
        "TRUNCATE dataset_snapshots CASCADE",
    ],
)
async def test_snapshots_are_immutable(engine: AsyncEngine, stmt: str) -> None:
    iid = await _seed(engine, [0])
    async with engine.begin() as conn:
        db_now = (await conn.execute(text("SELECT now()"))).scalar_one()
        await create_snapshot(
            conn,
            name="s",
            instrument_id=iid,
            interval=Interval.H1,
            start=T0,
            end=T0 + timedelta(hours=1),
            as_of=db_now,
        )
    with pytest.raises(DBAPIError, match="immutable"):
        async with engine.begin() as conn:
            await conn.execute(text(stmt))


@pytest.mark.db
@pytest.mark.skipif(TEST_DATABASE_URL is None, reason="TEST_DATABASE_URL not set")
async def test_empty_snapshot_is_refused(engine: AsyncEngine) -> None:
    iid = await _seed(engine, [0])
    # Default as_of trails the DB clock, so just-ingested rows are not yet visible.
    with pytest.raises(ValueError, match="no candles"):
        async with engine.begin() as conn:
            await create_snapshot(
                conn,
                name="empty",
                instrument_id=iid,
                interval=Interval.H1,
                start=T0,
                end=T0 + timedelta(hours=1),
            )
