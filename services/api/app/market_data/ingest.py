"""Candle ingestion: job handlers, scheduling and the clock-skew gate.

Every handler is idempotent: candles are insert-only with unique keys, so re-running a
job after a crash or a retry stores nothing twice and never overwrites stored values.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.logging import get_logger
from app.jobs import queue
from app.jobs.worker import Handler, RetryLaterError
from app.market_data import repository as repo
from app.market_data.aggregation import derive_candles
from app.market_data.providers.base import CandleProvider, ProviderUnavailableError
from app.market_data.repository import CandleSource
from app.market_data.types import Interval, ensure_utc, floor_to_interval
from app.market_data.validation import validate_batch

log = get_logger(__name__)

PROVIDER: Final = "coinbase_exchange"


@dataclass(frozen=True, slots=True)
class InstrumentSpec:
    symbol: str
    base: str
    quote: str


# ADR 0003 D2: BTC-USD and ETH-USD spot; 4h is derived from 1h.
DEFAULT_INSTRUMENTS: Final = (
    InstrumentSpec("BTC-USD", "BTC", "USD"),
    InstrumentSpec("ETH-USD", "ETH", "USD"),
)
NATIVE_INTERVALS: Final = (Interval.M5, Interval.M15, Interval.H1, Interval.D1)
DERIVED: Final[Mapping[Interval, Interval]] = {Interval.H4: Interval.H1}
HISTORY_START: Final = datetime(2018, 1, 1, tzinfo=UTC)
MAX_CLOCK_SKEW: Final = timedelta(seconds=5)
BACKFILL_CHUNK_BUCKETS: Final = 3000
POLL_MAX_BUCKETS: Final = 3000
POLL_EMPTY_LOOKBACK_BUCKETS: Final = 300

KIND_SYNC: Final = "market_data.sync_instruments"
KIND_BACKFILL: Final = "market_data.backfill_chunk"
KIND_POLL: Final = "market_data.poll"

Now = Callable[[], datetime]


class ClockSkewError(RetryLaterError):
    """Local clock disagrees with the provider: settle/freshness decisions are unsafe."""


@dataclass(frozen=True, slots=True)
class IngestReport:
    symbol: str
    interval: Interval
    fetched: int
    inserted: int
    unchanged: int
    revised: int
    issues: Mapping[str, int]
    derived_inserted: int = 0


def _utcnow() -> datetime:
    return datetime.now(UTC)


class Ingestor:
    def __init__(
        self,
        provider: CandleProvider,
        *,
        instruments: tuple[InstrumentSpec, ...] = DEFAULT_INSTRUMENTS,
        now: Now = _utcnow,
        max_clock_skew: timedelta = MAX_CLOCK_SKEW,
    ) -> None:
        self.provider = provider
        self.instruments = instruments
        self.now = now
        self.max_clock_skew = max_clock_skew

    # -- gates -------------------------------------------------------------------------

    async def check_clock(self) -> timedelta:
        """Fail closed when local time and provider time disagree beyond the threshold."""
        try:
            server = await self.provider.fetch_server_time()
        except ProviderUnavailableError as exc:
            raise RetryLaterError(f"provider unavailable: {exc}") from exc
        skew = self.now() - server
        if abs(skew) > self.max_clock_skew:
            log.error("clock_skew_exceeded", skew_s=skew.total_seconds())
            raise ClockSkewError(
                f"clock skew {skew.total_seconds():.3f}s exceeds "
                f"{self.max_clock_skew.total_seconds():.0f}s; ingestion paused"
            )
        return skew

    # -- work --------------------------------------------------------------------------

    async def sync_instruments(self, engine: AsyncEngine) -> None:
        observed_at = self.now()
        for spec in self.instruments:
            snapshot = await self.provider.fetch_rules(spec.symbol)
            async with engine.begin() as conn:
                iid = await repo.ensure_instrument(
                    conn,
                    provider=PROVIDER,
                    symbol=spec.symbol,
                    base_asset=spec.base,
                    quote_asset=spec.quote,
                )
                changed = await repo.record_rules(
                    conn, iid, snapshot.rules, observed_at=observed_at, raw=dict(snapshot.raw)
                )
            log.info("instrument_synced", symbol=spec.symbol, rules_changed=changed)

    async def ingest_range(
        self, engine: AsyncEngine, symbol: str, interval: Interval, start: datetime, end: datetime
    ) -> IngestReport:
        """Fetch, validate and store settled candles with ``start <= open_time < end``."""
        await self.check_clock()
        async with engine.connect() as conn:
            iid = await repo.get_instrument_id(conn, provider=PROVIDER, symbol=symbol)
        if iid is None:
            raise RetryLaterError(f"instrument {symbol} not synced yet")
        try:
            fetched = await self.provider.fetch_candles(symbol, interval, start, end)
        except ProviderUnavailableError as exc:
            raise RetryLaterError(f"provider unavailable: {exc}") from exc
        fetched_at = self.now()
        result = validate_batch(
            fetched, interval, settled_before=fetched_at - self.provider.settle_delay
        )
        async with engine.begin() as conn:
            summary = await repo.insert_candles(
                conn, iid, list(result.accepted), source=CandleSource.PROVIDER
            )
        derived = 0
        for target, source in DERIVED.items():
            if source is interval and result.accepted:
                derived += await self.derive(engine, iid, target, result.accepted[0].open_time, end)
        issues = dict(Counter(i.kind.value for i in result.issues))
        report = IngestReport(
            symbol=symbol,
            interval=interval,
            fetched=len(fetched),
            inserted=summary.inserted,
            unchanged=summary.unchanged,
            revised=summary.revised,
            issues=issues,
            derived_inserted=derived,
        )
        log.info(
            "candles_ingested",
            symbol=symbol,
            interval=interval.value,
            fetched=report.fetched,
            inserted=report.inserted,
            unchanged=report.unchanged,
            revised=report.revised,
            derived_inserted=derived,
            issues=issues,
        )
        return report

    async def derive(
        self, engine: AsyncEngine, iid: int, target: Interval, start: datetime, end: datetime
    ) -> int:
        """(Re)derive ``target`` buckets overlapping [start, end) from stored source candles."""
        source = DERIVED[target]
        lo = floor_to_interval(start, target)
        hi = floor_to_interval(end, target)
        if hi < end:
            hi += target.delta
        async with engine.begin() as conn:
            rows = await repo.get_candles(conn, iid, source, lo, hi)
            result = derive_candles(rows, target)
            summary = await repo.insert_candles(
                conn, iid, list(result.candles), source=CandleSource.DERIVED
            )
        return summary.inserted

    # -- job handlers --------------------------------------------------------------------

    async def handle_sync(self, engine: AsyncEngine, _: Mapping[str, Any]) -> None:
        await self.sync_instruments(engine)

    async def handle_backfill(self, engine: AsyncEngine, payload: Mapping[str, Any]) -> None:
        await self.ingest_range(
            engine,
            payload["symbol"],
            Interval(payload["interval"]),
            datetime.fromisoformat(payload["start"]),
            datetime.fromisoformat(payload["end"]),
        )

    async def handle_poll(self, engine: AsyncEngine, payload: Mapping[str, Any]) -> None:
        symbol, interval = payload["symbol"], Interval(payload["interval"])
        end = floor_to_interval(self.now() - self.provider.settle_delay, interval)
        async with engine.connect() as conn:
            iid = await repo.get_instrument_id(conn, provider=PROVIDER, symbol=symbol)
            latest = None if iid is None else await repo.latest_open_time(conn, iid, interval)
        if latest is None:
            start = end - interval.delta * POLL_EMPTY_LOOKBACK_BUCKETS
        else:
            start = latest + interval.delta
        # Catch up in bounded steps after downtime; the next poll continues from here.
        end = min(end, start + interval.delta * POLL_MAX_BUCKETS)
        if start >= end:
            return
        await self.ingest_range(engine, symbol, interval, start, end)

    def handlers(self) -> dict[str, Handler]:
        return {
            KIND_SYNC: self.handle_sync,
            KIND_BACKFILL: self.handle_backfill,
            KIND_POLL: self.handle_poll,
        }

    # -- scheduling ----------------------------------------------------------------------

    async def schedule_due(self, engine: AsyncEngine) -> int:
        """Enqueue the polls and the daily rules sync that are due now (idempotent keys)."""
        now = self.now()
        enqueued = 0
        async with engine.begin() as conn:
            enqueued += await queue.enqueue(
                conn,
                kind=KIND_SYNC,
                key=f"sync:{PROVIDER}:{now:%Y-%m-%d}",
                payload={},
            )
            settled = now - self.provider.settle_delay
            for spec in self.instruments:
                for interval in NATIVE_INTERVALS:
                    bucket = floor_to_interval(settled, interval)
                    enqueued += await queue.enqueue(
                        conn,
                        kind=KIND_POLL,
                        key=f"poll:{PROVIDER}:{spec.symbol}:{interval}:{bucket:%Y%m%dT%H%M}",
                        payload={"symbol": spec.symbol, "interval": interval.value},
                        max_attempts=3,
                    )
        return enqueued


async def plan_backfill(
    engine: AsyncEngine,
    symbol: str,
    interval: Interval,
    start: datetime = HISTORY_START,
    end: datetime | None = None,
    *,
    now: Now = _utcnow,
) -> int:
    """Enqueue chunked backfill jobs. Chunk boundaries are fixed multiples of the chunk
    length since HISTORY_START, so re-planning yields the same idempotency keys."""
    if interval not in NATIVE_INTERVALS:
        raise ValueError(f"{interval} is derived, backfill {DERIVED.get(interval)} instead")
    span = interval.delta * BACKFILL_CHUNK_BUCKETS
    # Align down so an unaligned start never silently skips its own bucket.
    start = floor_to_interval(max(ensure_utc(start), HISTORY_START), interval)
    end = floor_to_interval(ensure_utc(end) if end else now(), interval)
    chunk = HISTORY_START + span * ((start - HISTORY_START) // span)
    enqueued = 0
    async with engine.begin() as conn:
        while chunk < end:
            lo, hi = max(chunk, start), min(chunk + span, end)
            # The key is the exact range: full chunks keep one key forever, while a partial
            # first/last chunk gets a new key once a later plan widens it. Re-fetching an
            # already stored range is harmless (insert-only, identical rows are no-ops).
            enqueued += await queue.enqueue(
                conn,
                kind=KIND_BACKFILL,
                key=f"backfill:{PROVIDER}:{symbol}:{interval}:{lo:%Y%m%dT%H%M}-{hi:%Y%m%dT%H%M}",
                payload={
                    "symbol": symbol,
                    "interval": interval.value,
                    "start": lo.isoformat(),
                    "end": hi.isoformat(),
                },
            )
            chunk += span
    return enqueued
