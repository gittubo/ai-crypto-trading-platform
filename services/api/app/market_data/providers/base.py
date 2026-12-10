"""Provider-neutral contract for public market-data sources."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Protocol

from app.market_data.types import Candle, InstrumentRules, Interval


class ProviderError(Exception):
    """Base class for market-data provider failures. Callers must fail closed on it."""


class ProviderUnavailableError(ProviderError):
    """Transport failure, timeout or 5xx that persisted through the retry budget."""


class ProviderRateLimitedError(ProviderUnavailableError):
    """HTTP 429 that persisted through the retry budget."""


class ProviderContractError(ProviderError):
    """The response did not match the documented/observed contract. Never guess around it."""


class UnsupportedIntervalError(ProviderError):
    """The provider has no native candles for this interval (derive it instead)."""


@dataclass(frozen=True, slots=True)
class RulesSnapshot:
    rules: InstrumentRules
    raw: Mapping[str, Any]


class CandleProvider(Protocol):
    @property
    def name(self) -> str: ...

    @property
    def native_intervals(self) -> frozenset[Interval]: ...

    @property
    def settle_delay(self) -> timedelta:
        """Minimum age after a bucket closes before its candle is treated as final."""
        ...

    async def fetch_server_time(self) -> datetime: ...

    async def fetch_rules(self, symbol: str) -> RulesSnapshot: ...

    async def fetch_candles(
        self, symbol: str, interval: Interval, start: datetime, end: datetime
    ) -> list[Candle]: ...
