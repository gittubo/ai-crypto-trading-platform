"""Data-quality reporting and the fail-closed freshness gate."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.market_data import repository as repo
from app.market_data.types import Interval, bucket_starts, ensure_utc
from app.market_data.validation import find_missing_buckets

MAX_RECORDED_RUNS: Final = 500
# Scheduler tick (60 s) + worker idle sleep + one retry: how late a poll may reasonably be.
POLL_SLACK: Final = timedelta(minutes=3)


class MarketDataBlockedError(Exception):
    """Market data is missing or stale: callers must not act on it (fail closed)."""


@dataclass(frozen=True, slots=True)
class GapReport:
    interval: Interval
    start: datetime
    end: datetime
    expected: int
    present: int
    missing_runs: tuple[tuple[datetime, datetime], ...]

    @property
    def missing(self) -> int:
        return self.expected - self.present


def missing_runs(missing: list[datetime], interval: Interval) -> list[tuple[datetime, datetime]]:
    """Collapse sorted missing bucket starts into contiguous [start, end) runs."""
    runs: list[tuple[datetime, datetime]] = []
    for t in missing:
        if runs and runs[-1][1] == t:
            runs[-1] = (runs[-1][0], t + interval.delta)
        else:
            runs.append((t, t + interval.delta))
    return runs


async def gap_report(
    conn: AsyncConnection, instrument_id: int, interval: Interval, start: datetime, end: datetime
) -> GapReport:
    expected = bucket_starts(ensure_utc(start), ensure_utc(end), interval)
    if not expected:
        raise ValueError("range contains no buckets")
    present = await repo.open_times(conn, instrument_id, interval, expected[0], end)
    missing = find_missing_buckets(present, interval, expected[0], end)
    return GapReport(
        interval=interval,
        start=expected[0],
        end=expected[-1] + interval.delta,
        expected=len(expected),
        present=len(expected) - len(missing),
        missing_runs=tuple(missing_runs(missing, interval)),
    )


async def record_gap_report(conn: AsyncConnection, instrument_id: int, report: GapReport) -> int:
    runs = [[s.isoformat(), e.isoformat()] for s, e in report.missing_runs]
    result = await conn.execute(
        text(
            """
            INSERT INTO data_quality_reports (instrument_id, interval, range_start, range_end,
                expected_buckets, present_buckets, missing_buckets, missing_runs,
                missing_runs_truncated)
            VALUES (:iid, :interval, :start, :end, :expected, :present, :missing,
                CAST(:runs AS jsonb), :truncated)
            RETURNING id
            """
        ),
        {
            "iid": instrument_id,
            "interval": report.interval.value,
            "start": report.start,
            "end": report.end,
            "expected": report.expected,
            "present": report.present,
            "missing": report.missing,
            "runs": json.dumps(runs[:MAX_RECORDED_RUNS]),
            "truncated": len(runs) > MAX_RECORDED_RUNS,
        },
    )
    return int(result.scalar_one())


def max_candle_age(interval: Interval, settle_delay: timedelta) -> timedelta:
    """Oldest acceptable close time of the newest stored candle, relative to now.

    The newest candle becomes storable ``settle_delay`` after it closes and the next one
    closes ``interval`` later, so a healthy pipeline never lags more than
    ``interval + settle_delay + POLL_SLACK``.
    """
    return interval.delta + settle_delay + POLL_SLACK


async def require_fresh_candles(
    conn: AsyncConnection,
    instrument_id: int,
    interval: Interval,
    *,
    now: datetime,
    settle_delay: timedelta,
) -> datetime:
    """Return the newest stored candle's open time, or raise if data is stale/absent.

    Consumers that act on "current" market state (signals, paper trading, risk) must call
    this first. A gap in the stored series right before ``now`` also counts as stale.
    """
    latest = await repo.latest_open_time(conn, instrument_id, interval)
    if latest is None:
        raise MarketDataBlockedError(f"no {interval} candles stored for instrument {instrument_id}")
    age = ensure_utc(now) - (latest + interval.delta)
    limit = max_candle_age(interval, settle_delay)
    if age > limit:
        raise MarketDataBlockedError(
            f"{interval} candles stale for instrument {instrument_id}: newest closed "
            f"{age.total_seconds():.0f}s ago (limit {limit.total_seconds():.0f}s)"
        )
    return latest
