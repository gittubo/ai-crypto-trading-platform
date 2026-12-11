"""Market snapshots: the closed candles one decision may read (ADR 0008 §3).

A snapshot is the complete window of ``bar_count`` closed candles ending at a decision
bar, for one instrument and interval. It is taken only while that bar is still the
newest closed bar, and only if the window has no gap and no impossible candle. Otherwise
the caller gets a ``SnapshotRefusal`` naming the no-trade reason. It never gets a
repaired window.

A stored snapshot reproduces exactly. Candles are never overwritten, and the window
holds every bucket, so no candle can join it later. ``load_market_snapshot`` re-reads the
window and checks its hash anyway.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.market_data import repository as repo
from app.market_data.quality import missing_runs
from app.market_data.snapshots import HASH_VERSION, SnapshotMismatchError, content_hash
from app.market_data.types import Candle, Interval, ensure_utc, is_aligned
from app.market_data.validation import Severity, _structural_issue, find_missing_buckets

RefusalReason = Literal["stale_data", "invalid_data", "insufficient_history"]


@dataclass(frozen=True, slots=True)
class SnapshotRefusal:
    reason: RefusalReason
    detail: str


@dataclass(frozen=True, slots=True)
class MarketSnapshot:
    id: int
    instrument_id: int
    interval: Interval
    bar_open_time: datetime
    window_start: datetime
    bar_count: int
    as_of: datetime
    content_sha256: str

    @property
    def bar_close_time(self) -> datetime:
        return self.bar_open_time + self.interval.delta


@dataclass(frozen=True, slots=True)
class CapturedSnapshot:
    snapshot: MarketSnapshot
    candles: tuple[Candle, ...]


def window_start(bar_open_time: datetime, interval: Interval, bar_count: int) -> datetime:
    return bar_open_time - (bar_count - 1) * interval.delta


def assess_window(
    candles: Sequence[Candle],
    *,
    interval: Interval,
    bar_open_time: datetime,
    bar_count: int,
    now: datetime,
    settle_delay: timedelta,
    earliest_open_time: datetime | None,
) -> SnapshotRefusal | None:
    """Why this window may not be used for a decision at ``now``, or None if it may.

    ``candles`` are the stored candles of the window in time order. The checks run in
    order: timeliness, then history, then gaps, then candle validity.
    """
    close = bar_open_time + interval.delta
    expires = close + interval.delta
    if now >= expires:
        # A newer bar has closed: deciding on this one would be acting on old news.
        detail = (
            f"the {interval} bar that closed at {close.isoformat()} is no longer the newest "
            f"closed bar at {now.isoformat()}"
        )
        if settle_delay >= interval.delta:
            detail += (
                f"; {interval} candles are stored {settle_delay.total_seconds():.0f}s after "
                "they close, after their decision window ends, so this source cannot "
                "support decisions on this timeframe"
            )
        return SnapshotRefusal("stale_data", detail)
    if not candles or candles[-1].open_time != bar_open_time:
        return SnapshotRefusal(
            "stale_data",
            f"the {interval} candle for {bar_open_time.isoformat()} is not stored yet",
        )
    start = window_start(bar_open_time, interval, bar_count)
    if earliest_open_time is None or earliest_open_time > start:
        have = "none" if earliest_open_time is None else earliest_open_time.isoformat()
        return SnapshotRefusal(
            "insufficient_history",
            f"needs {bar_count} {interval} bars from {start.isoformat()}; stored history "
            f"starts at {have}",
        )
    missing = find_missing_buckets((c.open_time for c in candles), interval, start, close)
    if missing:
        first = missing_runs(missing, interval)[0]
        return SnapshotRefusal(
            "invalid_data",
            f"{len(missing)} of {bar_count} {interval} bars missing; first gap "
            f"{first[0].isoformat()} to {first[1].isoformat()}",
        )
    for c in candles:
        issue = _structural_issue(c)
        if issue is not None and issue.severity is Severity.REJECT:
            return SnapshotRefusal(
                "invalid_data", f"{issue.kind} candle at {c.open_time.isoformat()}"
            )
    return None


def _from_row(row: object) -> MarketSnapshot:
    return MarketSnapshot(
        id=row.id,  # type: ignore[attr-defined]
        instrument_id=row.instrument_id,  # type: ignore[attr-defined]
        interval=Interval(row.interval),  # type: ignore[attr-defined]
        bar_open_time=row.bar_open_time,  # type: ignore[attr-defined]
        window_start=row.window_start,  # type: ignore[attr-defined]
        bar_count=row.bar_count,  # type: ignore[attr-defined]
        as_of=row.as_of,  # type: ignore[attr-defined]
        content_sha256=row.content_sha256,  # type: ignore[attr-defined]
    )


async def capture_market_snapshot(
    conn: AsyncConnection,
    *,
    instrument_id: int,
    interval: Interval,
    bar_open_time: datetime,
    bar_count: int,
    now: datetime,
    settle_delay: timedelta,
) -> CapturedSnapshot | SnapshotRefusal:
    """Store and return the window ending at ``bar_open_time``, or say why not.

    Idempotent: the same window and content give the same row. Raises ``ValueError`` for
    a request that could never be valid: a bar that has not closed, a misaligned bar, or
    a window of fewer than one bar.
    """
    bar_open_time, now = ensure_utc(bar_open_time), ensure_utc(now)
    if bar_count < 1:
        raise ValueError("bar_count must be at least 1")
    if not is_aligned(bar_open_time, interval):
        raise ValueError(f"{bar_open_time.isoformat()} is not on a {interval} boundary")
    close = bar_open_time + interval.delta
    if now < close:
        raise ValueError(f"the bar closing at {close.isoformat()} has not closed yet")
    start = window_start(bar_open_time, interval, bar_count)
    as_of = (await conn.execute(text("SELECT now()"))).scalar_one()
    candles = await repo.get_candles(conn, instrument_id, interval, start, close, as_of=as_of)
    refusal = assess_window(
        candles,
        interval=interval,
        bar_open_time=bar_open_time,
        bar_count=bar_count,
        now=now,
        settle_delay=settle_delay,
        earliest_open_time=await repo.earliest_open_time(conn, instrument_id, interval),
    )
    if refusal is not None:
        return refusal
    _, sha = content_hash(candles, interval)
    params = {
        "iid": instrument_id,
        "interval": interval.value,
        "bar": bar_open_time,
        "start": start,
        "sha": sha,
    }
    row = (
        await conn.execute(
            text(
                """
                INSERT INTO market_snapshots (instrument_id, interval, bar_open_time,
                    window_start, bar_count, as_of, hash_version, content_sha256)
                VALUES (:iid, :interval, :bar, :start, :count, :as_of, :ver, :sha)
                ON CONFLICT ON CONSTRAINT uq_market_snapshots_window DO NOTHING
                RETURNING *
                """
            ),
            {**params, "count": len(candles), "as_of": as_of, "ver": HASH_VERSION},
        )
    ).one_or_none()
    if row is None:  # captured before: return the stored row, with its original as_of
        row = (
            await conn.execute(
                text(
                    """
                    SELECT * FROM market_snapshots
                    WHERE instrument_id = :iid AND interval = :interval
                      AND bar_open_time = :bar AND window_start = :start
                      AND content_sha256 = :sha
                    """
                ),
                params,
            )
        ).one()
    return CapturedSnapshot(_from_row(row), tuple(candles))


async def load_market_snapshot(conn: AsyncConnection, snapshot_id: int) -> CapturedSnapshot:
    """A stored snapshot with its candles, verified against its hash.

    Raises ``LookupError`` if there is no such snapshot and ``SnapshotMismatchError`` if
    the candles no longer reproduce it.
    """
    row = (
        await conn.execute(
            text("SELECT * FROM market_snapshots WHERE id = :id"), {"id": snapshot_id}
        )
    ).one_or_none()
    if row is None:
        raise LookupError(f"no market snapshot {snapshot_id}")
    if row.hash_version != HASH_VERSION:
        raise SnapshotMismatchError(
            f"market snapshot {snapshot_id} uses hash v{row.hash_version}, "
            f"this code v{HASH_VERSION}"
        )
    snap = _from_row(row)
    candles = await repo.get_candles(
        conn,
        snap.instrument_id,
        snap.interval,
        snap.window_start,
        snap.bar_close_time,
        as_of=snap.as_of,
    )
    count, sha = content_hash(candles, snap.interval)
    if (count, sha) != (snap.bar_count, snap.content_sha256):
        raise SnapshotMismatchError(
            f"market snapshot {snapshot_id}: stored {snap.bar_count} rows/"
            f"{snap.content_sha256[:12]}, re-read {count} rows/{sha[:12]}"
        )
    return CapturedSnapshot(snap, tuple(candles))
