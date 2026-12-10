"""Provider-neutral market-data types.

All timestamps are timezone-aware UTC. Prices and volumes are ``Decimal``: binary floats
are never used for market values that later feed accounting or order sizing.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import StrEnum


class Interval(StrEnum):
    M5 = "5m"
    M15 = "15m"
    H1 = "1h"
    H4 = "4h"
    D1 = "1d"

    @property
    def seconds(self) -> int:
        return _INTERVAL_SECONDS[self]

    @property
    def delta(self) -> timedelta:
        return timedelta(seconds=self.seconds)


_INTERVAL_SECONDS: dict[Interval, int] = {
    Interval.M5: 300,
    Interval.M15: 900,
    Interval.H1: 3600,
    Interval.H4: 14400,
    Interval.D1: 86400,
}


class MarketType(StrEnum):
    SPOT = "spot"
    # Futures intentionally absent until the futures milestone (blueprint §6.3).


@dataclass(frozen=True, slots=True)
class Candle:
    """One closed OHLCV bucket. ``open_time`` is the bucket start (inclusive)."""

    interval: Interval
    open_time: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal

    def __post_init__(self) -> None:
        ensure_utc(self.open_time)

    @property
    def close_time(self) -> datetime:
        """Bucket end (exclusive). The candle is final only after this instant."""
        return self.open_time + self.interval.delta


@dataclass(frozen=True, slots=True)
class InstrumentRules:
    """Venue trading rules for one instrument at one point in time."""

    price_increment: Decimal
    size_increment: Decimal
    min_notional: Decimal | None
    status: str
    trading_enabled: bool


def ensure_utc(value: datetime) -> datetime:
    """Reject naive or non-UTC datetimes instead of guessing a timezone."""
    if value.tzinfo is None or value.utcoffset() != timedelta(0):
        raise ValueError(f"datetime must be timezone-aware UTC, got {value!r}")
    return value


def epoch_seconds(value: datetime) -> int:
    return int(ensure_utc(value).timestamp())


def from_epoch_seconds(seconds: int) -> datetime:
    return datetime.fromtimestamp(seconds, tz=UTC)


def is_aligned(value: datetime, interval: Interval) -> bool:
    ts = ensure_utc(value).timestamp()
    return ts == int(ts) and int(ts) % interval.seconds == 0


def floor_to_interval(value: datetime, interval: Interval) -> datetime:
    ts = int(ensure_utc(value).timestamp())
    return from_epoch_seconds(ts - ts % interval.seconds)


def bucket_starts(start: datetime, end: datetime, interval: Interval) -> list[datetime]:
    """Aligned bucket starts in ``[start, end)``; ``start`` is rounded up to alignment."""
    first = floor_to_interval(start, interval)
    if first < start:
        first += interval.delta
    out: list[datetime] = []
    t = first
    while t < ensure_utc(end):
        out.append(t)
        t += interval.delta
    return out
