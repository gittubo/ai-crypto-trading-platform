"""Live contract check: does the provider still behave as ADR 0004 recorded?

Run before enabling ingestion and whenever ingestion starts failing. Read-only, public
endpoints only. Any failed check means: do not ingest until a human reviews it.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from app.market_data.aggregation import derive_candles
from app.market_data.ingest import MAX_CLOCK_SKEW
from app.market_data.providers.base import CandleProvider, ProviderError
from app.market_data.types import Interval, floor_to_interval, is_aligned


@dataclass(frozen=True, slots=True)
class CheckResult:
    name: str
    ok: bool
    detail: str


async def run_contract_check(
    provider: CandleProvider,
    symbol: str = "BTC-USD",
    *,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> list[CheckResult]:
    results: list[CheckResult] = []

    async def check(name: str, fn: Callable[[], Awaitable[str]]) -> None:
        try:
            results.append(CheckResult(name, True, await fn()))
        except (ProviderError, AssertionError, ValueError) as exc:
            results.append(CheckResult(name, False, f"{type(exc).__name__}: {exc}"))

    async def clock() -> str:
        skew = now() - await provider.fetch_server_time()
        if abs(skew) > MAX_CLOCK_SKEW:
            raise ValueError(f"skew {skew.total_seconds():.3f}s > {MAX_CLOCK_SKEW}")
        return f"skew {skew.total_seconds():.3f}s"

    async def rules() -> str:
        snap = await provider.fetch_rules(symbol)
        if not snap.rules.trading_enabled or snap.rules.status != "online":
            raise ValueError(f"product not online/enabled: {snap.rules}")
        return f"{snap.rules}"

    async def bucket_labelling() -> str:
        # A settled 1h candle must equal the aggregate of its twelve 5m candles, which
        # holds only if `time` is the bucket START (an end label would shift by one).
        settled = now() - provider.settle_delay
        hour = floor_to_interval(settled, Interval.H1) - timedelta(hours=2)
        h1_rows = await provider.fetch_candles(symbol, Interval.H1, hour, hour + Interval.H1.delta)
        if len(h1_rows) != 1:
            raise ValueError(f"expected one 1h candle at {hour}, got {len(h1_rows)}")
        h1 = h1_rows[0]
        m5 = await provider.fetch_candles(symbol, Interval.M5, hour, hour + Interval.H1.delta)
        if len(m5) != 12:
            raise ValueError(f"expected 12 5m candles in {hour}, got {len(m5)}")
        if not all(is_aligned(c.open_time, Interval.M5) for c in m5):
            raise ValueError("misaligned 5m bucket")
        derived = derive_candles(m5, Interval.H1).candles
        if derived != (h1,):
            raise ValueError(f"1h {h1} != aggregate of 5m {derived}")
        return f"1h@{hour.isoformat()} equals aggregate of 12x5m"

    await check("clock_skew", clock)
    await check("product_rules", rules)
    await check("bucket_start_labelling", bucket_labelling)
    return results
