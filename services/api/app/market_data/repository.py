"""Persistence for instruments, trading rules and candles.

Candles are insert-only: the first stored value is kept; a differing re-observation is
written to ``candle_revisions`` (and the database trigger rejects UPDATE/DELETE anyway).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import cast

from sqlalchemy import Table, and_, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncConnection

from app.market_data.models import (
    CandleRevision,
    InstrumentRulesRow,
    MarketCandle,
    MarketInstrument,
)
from app.market_data.types import Candle, InstrumentRules, Interval, MarketType, ensure_utc

_INSTR = cast(Table, MarketInstrument.__table__)
_RULES = cast(Table, InstrumentRulesRow.__table__)
_CANDLES = cast(Table, MarketCandle.__table__)
_REVISIONS = cast(Table, CandleRevision.__table__)

_INSERT_CHUNK = 1000


class CandleSource(StrEnum):
    PROVIDER = "provider"
    DERIVED = "derived"


@dataclass(frozen=True, slots=True)
class InsertSummary:
    inserted: int
    unchanged: int
    revised: int


async def ensure_instrument(
    conn: AsyncConnection,
    *,
    provider: str,
    symbol: str,
    base_asset: str,
    quote_asset: str,
    market_type: MarketType = MarketType.SPOT,
) -> int:
    await conn.execute(
        pg_insert(_INSTR)
        .values(
            provider=provider,
            provider_symbol=symbol,
            base_asset=base_asset,
            quote_asset=quote_asset,
            market_type=market_type.value,
        )
        .on_conflict_do_nothing(index_elements=["provider", "provider_symbol"])
    )
    instrument_id = await get_instrument_id(conn, provider=provider, symbol=symbol)
    if instrument_id is None:  # cannot happen after the upsert; fail loudly if it does
        raise RuntimeError(f"instrument {provider}:{symbol} missing after upsert")
    return instrument_id


async def get_instrument_id(conn: AsyncConnection, *, provider: str, symbol: str) -> int | None:
    result = await conn.execute(
        select(_INSTR.c.id).where(_INSTR.c.provider == provider, _INSTR.c.provider_symbol == symbol)
    )
    return result.scalar_one_or_none()


def _rules_from_row(row: object) -> InstrumentRules:
    return InstrumentRules(
        price_increment=row.price_increment,  # type: ignore[attr-defined]
        size_increment=row.size_increment,  # type: ignore[attr-defined]
        min_notional=row.min_notional,  # type: ignore[attr-defined]
        status=row.status,  # type: ignore[attr-defined]
        trading_enabled=row.trading_enabled,  # type: ignore[attr-defined]
    )


async def record_rules(
    conn: AsyncConnection,
    instrument_id: int,
    rules: InstrumentRules,
    *,
    observed_at: datetime,
    raw: dict[str, object],
) -> bool:
    """Store a new rules version if it differs from the current one. Returns True if stored."""
    ensure_utc(observed_at)
    current = (
        await conn.execute(
            select(_RULES)
            .where(_RULES.c.instrument_id == instrument_id, _RULES.c.valid_to.is_(None))
            .with_for_update()
        )
    ).one_or_none()
    if current is not None:
        if _rules_from_row(current) == rules:
            return False
        await conn.execute(
            _RULES.update().where(_RULES.c.id == current.id).values(valid_to=observed_at)
        )
    await conn.execute(
        _RULES.insert().values(
            instrument_id=instrument_id,
            valid_from=observed_at,
            price_increment=rules.price_increment,
            size_increment=rules.size_increment,
            min_notional=rules.min_notional,
            status=rules.status,
            trading_enabled=rules.trading_enabled,
            raw=raw,
        )
    )
    return True


async def rules_at(
    conn: AsyncConnection, instrument_id: int, at: datetime
) -> InstrumentRules | None:
    """Rules in force at ``at``; None if ``at`` precedes the first observation."""
    ensure_utc(at)
    row = (
        await conn.execute(
            select(_RULES).where(
                _RULES.c.instrument_id == instrument_id,
                _RULES.c.valid_from <= at,
                or_(_RULES.c.valid_to.is_(None), _RULES.c.valid_to > at),
            )
        )
    ).one_or_none()
    return None if row is None else _rules_from_row(row)


def _as_json(c: Candle) -> dict[str, str]:
    return {k: str(getattr(c, k)) for k in ("open", "high", "low", "close", "volume")}


def _same_values(a: Candle, b: Candle) -> bool:
    return (a.open, a.high, a.low, a.close, a.volume) == (b.open, b.high, b.low, b.close, b.volume)


async def insert_candles(
    conn: AsyncConnection,
    instrument_id: int,
    candles: Sequence[Candle],
    *,
    source: CandleSource,
) -> InsertSummary:
    """Insert validated candles of one interval. Idempotent; never overwrites."""
    if not candles:
        return InsertSummary(0, 0, 0)
    interval = candles[0].interval
    if any(c.interval is not interval for c in candles):
        raise ValueError("insert_candles requires a single interval")

    inserted: set[datetime] = set()
    for i in range(0, len(candles), _INSERT_CHUNK):
        chunk = candles[i : i + _INSERT_CHUNK]
        result = await conn.execute(
            pg_insert(_CANDLES)
            .values(
                [
                    {
                        "instrument_id": instrument_id,
                        "interval": c.interval.value,
                        "open_time": c.open_time,
                        "open": c.open,
                        "high": c.high,
                        "low": c.low,
                        "close": c.close,
                        "volume": c.volume,
                        "source": source.value,
                    }
                    for c in chunk
                ]
            )
            .on_conflict_do_nothing(index_elements=["instrument_id", "interval", "open_time"])
            .returning(_CANDLES.c.open_time)
        )
        inserted.update(result.scalars())

    conflicts = [c for c in candles if c.open_time not in inserted]
    revised = 0
    if conflicts:
        stored = {
            c.open_time: c
            for c in await get_candles_at(
                conn, instrument_id, interval, [c.open_time for c in conflicts]
            )
        }
        for observed in conflicts:
            existing = stored[observed.open_time]
            if not _same_values(existing, observed):
                revised += 1
                await conn.execute(
                    _REVISIONS.insert().values(
                        instrument_id=instrument_id,
                        interval=interval.value,
                        open_time=observed.open_time,
                        stored=_as_json(existing),
                        observed=_as_json(observed),
                    )
                )
    return InsertSummary(
        inserted=len(inserted), unchanged=len(conflicts) - revised, revised=revised
    )


def _row_to_candle(row: object) -> Candle:
    return Candle(
        interval=Interval(row.interval),  # type: ignore[attr-defined]
        open_time=row.open_time,  # type: ignore[attr-defined]
        open=row.open,  # type: ignore[attr-defined]
        high=row.high,  # type: ignore[attr-defined]
        low=row.low,  # type: ignore[attr-defined]
        close=row.close,  # type: ignore[attr-defined]
        volume=row.volume,  # type: ignore[attr-defined]
    )


async def get_candles(
    conn: AsyncConnection,
    instrument_id: int,
    interval: Interval,
    start: datetime,
    end: datetime,
    *,
    as_of: datetime | None = None,
) -> list[Candle]:
    """Candles with ``start <= open_time < end`` in time order.

    ``as_of`` restricts to rows ingested at or before that instant, so a past dataset can
    be reproduced exactly even after later backfills (ADR 0003, finding A7).
    """
    conditions = [
        _CANDLES.c.instrument_id == instrument_id,
        _CANDLES.c.interval == interval.value,
        _CANDLES.c.open_time >= ensure_utc(start),
        _CANDLES.c.open_time < ensure_utc(end),
    ]
    if as_of is not None:
        conditions.append(_CANDLES.c.ingested_at <= ensure_utc(as_of))
    result = await conn.execute(
        select(_CANDLES).where(and_(*conditions)).order_by(_CANDLES.c.open_time)
    )
    return [_row_to_candle(r) for r in result]


async def get_candles_at(
    conn: AsyncConnection, instrument_id: int, interval: Interval, open_times: Sequence[datetime]
) -> list[Candle]:
    result = await conn.execute(
        select(_CANDLES).where(
            _CANDLES.c.instrument_id == instrument_id,
            _CANDLES.c.interval == interval.value,
            _CANDLES.c.open_time.in_(list(open_times)),
        )
    )
    return [_row_to_candle(r) for r in result]


async def latest_open_time(
    conn: AsyncConnection, instrument_id: int, interval: Interval
) -> datetime | None:
    result = await conn.execute(
        select(_CANDLES.c.open_time)
        .where(_CANDLES.c.instrument_id == instrument_id, _CANDLES.c.interval == interval.value)
        .order_by(_CANDLES.c.open_time.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()


async def earliest_open_time(
    conn: AsyncConnection, instrument_id: int, interval: Interval
) -> datetime | None:
    result = await conn.execute(
        select(_CANDLES.c.open_time)
        .where(_CANDLES.c.instrument_id == instrument_id, _CANDLES.c.interval == interval.value)
        .order_by(_CANDLES.c.open_time)
        .limit(1)
    )
    return result.scalar_one_or_none()


async def open_times(
    conn: AsyncConnection, instrument_id: int, interval: Interval, start: datetime, end: datetime
) -> list[datetime]:
    result = await conn.execute(
        select(_CANDLES.c.open_time)
        .where(
            _CANDLES.c.instrument_id == instrument_id,
            _CANDLES.c.interval == interval.value,
            _CANDLES.c.open_time >= ensure_utc(start),
            _CANDLES.c.open_time < ensure_utc(end),
        )
        .order_by(_CANDLES.c.open_time)
    )
    return list(result.scalars())


async def latest_close(
    conn: AsyncConnection, instrument_id: int, interval: Interval, *, closed_by: datetime
) -> Decimal | None:
    """The close of the newest candle that had closed by ``closed_by``."""
    price: Decimal | None = (
        await conn.execute(
            select(_CANDLES.c.close)
            .where(
                _CANDLES.c.instrument_id == instrument_id,
                _CANDLES.c.interval == interval.value,
                _CANDLES.c.open_time <= closed_by - interval.delta,
            )
            .order_by(_CANDLES.c.open_time.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    return price
