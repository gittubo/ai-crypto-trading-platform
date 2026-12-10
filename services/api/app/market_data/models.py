"""ORM table definitions for market data. Schema source of truth: migration 0002."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import BigInteger, Boolean, DateTime, ForeignKey, Identity, Numeric, String, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.models import Base


class MarketInstrument(Base):
    __tablename__ = "market_instruments"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    provider: Mapped[str] = mapped_column(String(50))
    provider_symbol: Mapped[str] = mapped_column(String(50))
    base_asset: Mapped[str] = mapped_column(String(20))
    quote_asset: Mapped[str] = mapped_column(String(20))
    market_type: Mapped[str] = mapped_column(String(20))
    enabled: Mapped[bool] = mapped_column(Boolean, server_default="true")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class InstrumentRulesRow(Base):
    __tablename__ = "instrument_rules"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    instrument_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("market_instruments.id"))
    valid_from: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    valid_to: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    price_increment: Mapped[Decimal] = mapped_column(Numeric(asdecimal=True))
    size_increment: Mapped[Decimal] = mapped_column(Numeric(asdecimal=True))
    min_notional: Mapped[Decimal | None] = mapped_column(Numeric(asdecimal=True), nullable=True)
    status: Mapped[str] = mapped_column(String(30))
    trading_enabled: Mapped[bool] = mapped_column(Boolean)
    raw: Mapped[dict[str, Any]] = mapped_column(JSONB)


class MarketCandle(Base):
    __tablename__ = "market_candles"

    instrument_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("market_instruments.id"), primary_key=True
    )
    interval: Mapped[str] = mapped_column(String(5), primary_key=True)
    open_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    open: Mapped[Decimal] = mapped_column(Numeric(asdecimal=True))
    high: Mapped[Decimal] = mapped_column(Numeric(asdecimal=True))
    low: Mapped[Decimal] = mapped_column(Numeric(asdecimal=True))
    close: Mapped[Decimal] = mapped_column(Numeric(asdecimal=True))
    volume: Mapped[Decimal] = mapped_column(Numeric(asdecimal=True))
    source: Mapped[str] = mapped_column(String(10))
    ingested_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class CandleRevision(Base):
    __tablename__ = "candle_revisions"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    instrument_id: Mapped[int] = mapped_column(BigInteger)
    interval: Mapped[str] = mapped_column(String(5))
    open_time: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    observed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    stored: Mapped[dict[str, Any]] = mapped_column(JSONB)
    observed: Mapped[dict[str, Any]] = mapped_column(JSONB)
