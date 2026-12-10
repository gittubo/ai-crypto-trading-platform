"""Reproducible dataset snapshots: a content hash over candles visible at ``as_of``.

Candles are immutable and ``as_of`` filters on ingestion time, so re-reading a snapshot's
range at its ``as_of`` must yield byte-identical canonical content. ``verify_snapshot``
proves that; a mismatch means the stored data changed and results built on it are suspect.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Final

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.market_data import repository as repo
from app.market_data.types import Candle, Interval, ensure_utc

HASH_VERSION: Final = 1
# A candle row becomes visible only when its transaction commits, which can be slightly
# after its ingested_at. Snapshotting "now" could later gain rows that committed late, so
# the default as_of trails the database clock by more than any ingest transaction lasts.
DEFAULT_AS_OF_LAG: Final = timedelta(minutes=10)


class SnapshotMismatchError(Exception):
    """A snapshot no longer reproduces: do not trust results derived from it."""


@dataclass(frozen=True, slots=True)
class Snapshot:
    id: int
    name: str
    instrument_id: int
    interval: Interval
    start: datetime
    end: datetime
    as_of: datetime
    row_count: int
    content_sha256: str


def _num(value: Decimal) -> str:
    # Scale-independent: 100, 100.0 and 1E+2 all hash the same.
    text_value = format(value.normalize(), "f")
    return "0" if text_value in ("-0", "0") else text_value


def canonical_lines(candles: Iterable[Candle]) -> list[str]:
    return [
        "|".join(
            (
                c.open_time.isoformat(),
                _num(c.open),
                _num(c.high),
                _num(c.low),
                _num(c.close),
                _num(c.volume),
            )
        )
        for c in candles
    ]


def content_hash(candles: Iterable[Candle], interval: Interval) -> tuple[int, str]:
    lines = canonical_lines(candles)
    digest = hashlib.sha256()
    digest.update(f"v{HASH_VERSION}|{interval.value}\n".encode())
    for line in lines:
        digest.update(line.encode())
        digest.update(b"\n")
    return len(lines), digest.hexdigest()


async def create_snapshot(
    conn: AsyncConnection,
    *,
    name: str,
    instrument_id: int,
    interval: Interval,
    start: datetime,
    end: datetime,
    as_of: datetime | None = None,
) -> Snapshot:
    if as_of is None:
        db_now = (await conn.execute(text("SELECT now()"))).scalar_one()
        as_of = db_now - DEFAULT_AS_OF_LAG
    as_of = ensure_utc(as_of)
    candles = await repo.get_candles(conn, instrument_id, interval, start, end, as_of=as_of)
    count, sha = content_hash(candles, interval)
    if count == 0:
        # Almost always a mistake (wrong range, or data ingested after as_of, which by
        # default trails now by DEFAULT_AS_OF_LAG). An empty dataset proves nothing.
        raise ValueError(
            f"snapshot {name}: no candles in range visible at as_of={as_of.isoformat()}"
        )
    row = (
        await conn.execute(
            text(
                """
                INSERT INTO dataset_snapshots (name, instrument_id, interval, range_start,
                    range_end, as_of, row_count, hash_version, content_sha256)
                VALUES (:name, :iid, :interval, :start, :end, :as_of, :count, :ver, :sha)
                RETURNING id
                """
            ),
            {
                "name": name,
                "iid": instrument_id,
                "interval": interval.value,
                "start": ensure_utc(start),
                "end": ensure_utc(end),
                "as_of": as_of,
                "count": count,
                "ver": HASH_VERSION,
                "sha": sha,
            },
        )
    ).one()
    return Snapshot(row.id, name, instrument_id, interval, start, end, as_of, count, sha)


async def get_snapshot(conn: AsyncConnection, name: str) -> Snapshot | None:
    row = (
        await conn.execute(text("SELECT * FROM dataset_snapshots WHERE name = :n"), {"n": name})
    ).one_or_none()
    if row is None:
        return None
    if row.hash_version != HASH_VERSION:
        raise ValueError(
            f"snapshot {name} uses hash v{row.hash_version}, this code v{HASH_VERSION}"
        )
    return Snapshot(
        row.id,
        row.name,
        row.instrument_id,
        Interval(row.interval),
        row.range_start,
        row.range_end,
        row.as_of,
        row.row_count,
        row.content_sha256,
    )


async def load_snapshot_candles(conn: AsyncConnection, snap: Snapshot) -> list[Candle]:
    """The snapshot's candles, verified against its hash. Raises if they differ."""
    candles = await repo.get_candles(
        conn, snap.instrument_id, snap.interval, snap.start, snap.end, as_of=snap.as_of
    )
    count, sha = content_hash(candles, snap.interval)
    if (count, sha) != (snap.row_count, snap.content_sha256):
        raise SnapshotMismatchError(
            f"snapshot {snap.name}: stored {snap.row_count} rows/{snap.content_sha256[:12]}, "
            f"re-read {count} rows/{sha[:12]}"
        )
    return candles
