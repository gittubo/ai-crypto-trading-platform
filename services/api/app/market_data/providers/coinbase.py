"""Coinbase Exchange public market-data adapter (no authentication, no trading endpoints).

Contract observed against the live API on 2026-12-10 (see ADR 0004):

* ``GET /time`` returns ``{"iso": ..., "epoch": <float seconds>}``.
* ``GET /products/{id}/candles`` rows are
  ``[time, low, high, open, close, volume]``; ``time`` is the bucket START in epoch seconds,
  rows are sorted newest first, at most 300 buckets per request.
* Native granularities: 60, 300, 900, 3600, 21600, 86400 seconds. No 4h (derived locally).
* The in-progress bucket and a zero-volume future placeholder bucket can be returned.
  This adapter only parses and range-filters; settlement and placeholder handling are
  done by ``validation.validate_batch`` with ``settle_delay``.
* Responses are CDN-cached for up to 300 s, which is why ``settle_delay`` is 360 s.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Final

import httpx2

from app.market_data.providers.base import (
    ProviderContractError,
    ProviderRateLimitedError,
    ProviderUnavailableError,
    RulesSnapshot,
    UnsupportedIntervalError,
)
from app.market_data.types import (
    Candle,
    InstrumentRules,
    Interval,
    bucket_starts,
    ensure_utc,
    epoch_seconds,
    from_epoch_seconds,
)

BASE_URL: Final = "https://api.exchange.coinbase.com"
# Generic client name: no personal or account details go to third parties.
USER_AGENT: Final = "trading-platform/0.1"
MAX_BUCKETS_PER_REQUEST: Final = 300
SETTLE_DELAY: Final = timedelta(seconds=360)
_GRANULARITY: Final[Mapping[Interval, int]] = {
    Interval.M5: 300,
    Interval.M15: 900,
    Interval.H1: 3600,
    Interval.D1: 86400,
}
_MAX_RETRY_AFTER_S: Final = 60.0

Sleep = Callable[[float], Awaitable[None]]
Clock = Callable[[], float]


def _decimal(value: Any, field: str) -> Decimal:
    # Ints and Decimals only: floats never reach here because JSON is parsed with
    # parse_float=Decimal. bool is an int subclass and is rejected explicitly.
    if isinstance(value, bool) or not isinstance(value, int | Decimal | str):
        raise ProviderContractError(f"{field}: expected a number, got {value!r}")
    try:
        result = Decimal(value) if not isinstance(value, Decimal) else value
    except InvalidOperation as exc:
        raise ProviderContractError(f"{field}: not a decimal: {value!r}") from exc
    if not result.is_finite():
        raise ProviderContractError(f"{field}: not finite: {value!r}")
    return result


def parse_json(body: bytes) -> Any:
    try:
        return json.loads(body, parse_float=Decimal)
    except ValueError as exc:
        raise ProviderContractError("response is not valid JSON") from exc


def parse_candle_rows(payload: Any, interval: Interval) -> list[Candle]:
    if not isinstance(payload, list):
        raise ProviderContractError(f"candles: expected a list, got {type(payload).__name__}")
    candles: list[Candle] = []
    for row in payload:
        if not isinstance(row, list) or len(row) != 6:
            raise ProviderContractError(f"candles: malformed row {row!r}")
        ts, low, high, open_, close, volume = row
        if isinstance(ts, bool) or not isinstance(ts, int):
            raise ProviderContractError(f"candles: bucket time must be an integer, got {ts!r}")
        candles.append(
            Candle(
                interval=interval,
                open_time=from_epoch_seconds(ts),
                open=_decimal(open_, "open"),
                high=_decimal(high, "high"),
                low=_decimal(low, "low"),
                close=_decimal(close, "close"),
                volume=_decimal(volume, "volume"),
            )
        )
    return candles


def parse_product(payload: Any) -> RulesSnapshot:
    if not isinstance(payload, dict):
        raise ProviderContractError("product: expected an object")
    try:
        status = payload["status"]
        trading_disabled = payload["trading_disabled"]
        rules = InstrumentRules(
            price_increment=_decimal(payload["quote_increment"], "quote_increment"),
            size_increment=_decimal(payload["base_increment"], "base_increment"),
            min_notional=(
                _decimal(payload["min_market_funds"], "min_market_funds")
                if payload.get("min_market_funds") is not None
                else None
            ),
            status=status,
            trading_enabled=not trading_disabled,
        )
    except KeyError as exc:
        raise ProviderContractError(f"product: missing field {exc.args[0]!r}") from exc
    if not isinstance(status, str) or not isinstance(trading_disabled, bool):
        raise ProviderContractError("product: status/trading_disabled have unexpected types")
    if rules.price_increment <= 0 or rules.size_increment <= 0:
        raise ProviderContractError("product: increments must be positive")
    raw = {k: str(v) if isinstance(v, Decimal) else v for k, v in payload.items()}
    return RulesSnapshot(rules=rules, raw=raw)


class MinIntervalLimiter:
    """Spaces requests at least ``min_interval`` seconds apart (single process)."""

    def __init__(self, min_interval: float, *, clock: Clock, sleep: Sleep) -> None:
        self._min_interval = min_interval
        self._clock = clock
        self._sleep = sleep
        self._next_at = 0.0
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        async with self._lock:
            wait = self._next_at - self._clock()
            if wait > 0:
                await self._sleep(wait)
            self._next_at = self._clock() + self._min_interval


class CoinbaseExchangeClient:
    """Read-only public-data client. Owns no credentials and exposes no order methods."""

    name: Final = "coinbase_exchange"
    native_intervals: Final = frozenset(_GRANULARITY)
    settle_delay: Final = SETTLE_DELAY

    def __init__(
        self,
        *,
        base_url: str = BASE_URL,
        transport: httpx2.AsyncBaseTransport | None = None,
        timeout_s: float = 10.0,
        max_attempts: int = 5,
        requests_per_second: float = 3.0,
        sleep: Sleep = asyncio.sleep,
        clock: Clock = time.monotonic,
    ) -> None:
        if max_attempts < 1 or requests_per_second <= 0:
            raise ValueError("max_attempts must be >= 1 and requests_per_second > 0")
        self._client = httpx2.AsyncClient(
            base_url=base_url,
            transport=transport,
            timeout=timeout_s,
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
            follow_redirects=False,
        )
        self._max_attempts = max_attempts
        self._sleep = sleep
        self._limiter = MinIntervalLimiter(1.0 / requests_per_second, clock=clock, sleep=sleep)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> CoinbaseExchangeClient:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    async def _get(self, path: str, params: Mapping[str, str] | None = None) -> Any:
        last_error = "no attempt made"
        for attempt in range(1, self._max_attempts + 1):
            await self._limiter.acquire()
            try:
                response = await self._client.get(path, params=params)
            except httpx2.TransportError as exc:
                last_error = f"{type(exc).__name__}"
                delay = self._backoff(attempt)
            else:
                if response.status_code == 200:
                    return parse_json(response.content)
                if response.status_code == 429:
                    last_error = "HTTP 429"
                    delay = self._retry_after(response) or self._backoff(attempt)
                elif response.status_code >= 500:
                    last_error = f"HTTP {response.status_code}"
                    delay = self._backoff(attempt)
                else:
                    # 4xx other than 429 is a request/contract problem; retrying won't help.
                    raise ProviderContractError(f"GET {path}: HTTP {response.status_code}")
            if attempt < self._max_attempts:
                await self._sleep(delay)
        if last_error == "HTTP 429":
            raise ProviderRateLimitedError(f"GET {path}: rate limited after retries")
        raise ProviderUnavailableError(f"GET {path}: {last_error} after retries")

    @staticmethod
    def _backoff(attempt: int) -> float:
        return float(min(2 ** (attempt - 1), 30))

    @staticmethod
    def _retry_after(response: httpx2.Response) -> float | None:
        value = response.headers.get("Retry-After")
        if value is None:
            return None
        try:
            seconds = float(value)
        except ValueError:
            return None
        return min(max(seconds, 0.0), _MAX_RETRY_AFTER_S)

    async def fetch_server_time(self) -> datetime:
        payload = await self._get("/time")
        if not isinstance(payload, dict) or "epoch" not in payload:
            raise ProviderContractError("time: missing 'epoch'")
        epoch = _decimal(payload["epoch"], "epoch")
        return from_epoch_seconds(0) + timedelta(seconds=float(epoch))

    async def fetch_rules(self, symbol: str) -> RulesSnapshot:
        return parse_product(await self._get(f"/products/{symbol}"))

    async def fetch_candles(
        self, symbol: str, interval: Interval, start: datetime, end: datetime
    ) -> list[Candle]:
        """Candles with ``start <= open_time < end``, ascending, unvalidated.

        ``start``/``end`` must be aligned UTC bucket boundaries. Requests are split so each
        asks for at most ``MAX_BUCKETS_PER_REQUEST`` buckets.
        """
        granularity = _GRANULARITY.get(interval)
        if granularity is None:
            raise UnsupportedIntervalError(f"{self.name} has no native {interval} candles")
        buckets = bucket_starts(ensure_utc(start), ensure_utc(end), interval)
        by_time: dict[datetime, Candle] = {}
        for i in range(0, len(buckets), MAX_BUCKETS_PER_REQUEST):
            window = buckets[i : i + MAX_BUCKETS_PER_REQUEST]
            payload = await self._get(
                f"/products/{symbol}/candles",
                {
                    "granularity": str(granularity),
                    # Both bounds are bucket starts, so the request never spans more than
                    # MAX_BUCKETS_PER_REQUEST however the provider treats `end`; rows
                    # outside the window are filtered below either way.
                    "start": str(epoch_seconds(window[0])),
                    "end": str(epoch_seconds(window[-1])),
                },
            )
            for candle in parse_candle_rows(payload, interval):
                if window[0] <= candle.open_time <= window[-1]:
                    # A provider duplicate keeps the first row; validation flags conflicts
                    # only within one batch, so surface them here instead of hiding them.
                    previous = by_time.setdefault(candle.open_time, candle)
                    if previous != candle:
                        raise ProviderContractError(
                            f"candles: conflicting duplicate rows for {candle.open_time}"
                        )
        return [by_time[t] for t in sorted(by_time)]
