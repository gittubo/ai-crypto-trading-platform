"""Coinbase adapter tests against a mock transport shaped like the observed live API."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx2
import pytest

from app.market_data.providers.base import (
    ProviderContractError,
    ProviderRateLimitedError,
    ProviderUnavailableError,
    UnsupportedIntervalError,
)
from app.market_data.providers.coinbase import (
    MAX_BUCKETS_PER_REQUEST,
    USER_AGENT,
    CoinbaseExchangeClient,
    parse_candle_rows,
    parse_json,
    parse_product,
)
from app.market_data.types import Interval, epoch_seconds
from app.market_data.validation import IssueKind, validate_batch

T0 = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)

Handler = Callable[[httpx2.Request], httpx2.Response]


class FakeTime:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def make_client(
    handler: Handler, fake: FakeTime | None = None, **kw: object
) -> CoinbaseExchangeClient:
    fake = fake or FakeTime()
    return CoinbaseExchangeClient(
        transport=httpx2.MockTransport(handler),
        sleep=fake.sleep,
        clock=fake.clock,
        **kw,  # type: ignore[arg-type]
    )


def row(ts: datetime, o: str, h: str, low: str, c: str, v: str) -> str:
    # Coinbase order: [time, low, high, open, close, volume]; prices as JSON numbers.
    return f"[{epoch_seconds(ts)}, {low}, {h}, {o}, {c}, {v}]"


def candles_body(rows: list[str]) -> bytes:
    return ("[" + ",".join(rows) + "]").encode()


def test_row_order_and_exact_decimals() -> None:
    body = candles_body([row(T0, "100.10", "101.5", "99.95", "100.3", "1.23456789")])
    [c] = parse_candle_rows(parse_json(body), Interval.M5)
    assert c.open_time == T0
    assert (c.open, c.high, c.low, c.close) == (
        Decimal("100.10"),
        Decimal("101.5"),
        Decimal("99.95"),
        Decimal("100.3"),
    )
    assert c.volume == Decimal("1.23456789")  # no float rounding


@pytest.mark.parametrize(
    "payload",
    [
        {"message": "x"},
        [[1, 2, 3]],
        [["1765368000", 1, 2, 1, 1, 1]],  # string time
        [[1765368000, 1, 2, 1, 1, True]],  # bool volume
        [[1765368000, 1, 2, 1, 1, "abc"]],
        [[1765368000, 1, 2, 1, 1, None]],
    ],
)
def test_malformed_rows_fail_closed(payload: object) -> None:
    with pytest.raises(ProviderContractError):
        parse_candle_rows(json.loads(json.dumps(payload)), Interval.M5)


def test_invalid_json_is_contract_error() -> None:
    with pytest.raises(ProviderContractError):
        parse_json(b"<html>")


async def test_fetch_candles_descending_live_shape_is_filtered_and_sorted() -> None:
    """Live responses are newest-first and include the in-progress bucket and a placeholder."""
    start, end = T0, T0 + timedelta(minutes=15)
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        rows = [
            row(T0 + timedelta(minutes=20), "105", "105", "105", "105", "0"),  # placeholder
            row(T0 + timedelta(minutes=15), "104", "106", "103", "105", "3.5"),  # in progress
            row(T0 + timedelta(minutes=10), "103", "104", "102", "104", "2"),
            row(T0 + timedelta(minutes=5), "102", "103", "101", "103", "2"),
            row(T0, "101", "102", "100", "102", "2"),
            row(T0 - timedelta(minutes=5), "100", "101", "99", "101", "2"),
        ]
        return httpx2.Response(200, content=candles_body(rows))

    async with make_client(handler) as client:
        got = await client.fetch_candles("BTC-USD", Interval.M5, start, end)

    assert [c.open_time for c in got] == [T0, T0 + timedelta(minutes=5), T0 + timedelta(minutes=10)]
    [req] = seen
    assert req.url.path == "/products/BTC-USD/candles"
    assert req.url.params["granularity"] == "300"
    assert req.url.params["start"] == str(epoch_seconds(T0))
    assert req.url.params["end"] == str(epoch_seconds(T0 + timedelta(minutes=10)))
    assert req.headers["User-Agent"] == USER_AGENT
    assert "Authorization" not in req.headers


async def test_unsettled_and_placeholder_rows_are_rejected_by_validation() -> None:
    """The adapter does not hide live-edge rows; validation with settle_delay rejects them."""
    now = T0 + timedelta(minutes=17)

    def handler(_: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200,
            content=candles_body(
                [
                    row(T0 + timedelta(minutes=20), "105", "105", "105", "105", "0"),
                    row(T0 + timedelta(minutes=15), "104", "106", "103", "105", "3.5"),
                    row(T0 + timedelta(minutes=10), "103", "104", "102", "104", "2"),
                    row(T0 + timedelta(minutes=5), "102", "103", "101", "103", "2"),
                ]
            ),
        )

    async with make_client(handler) as client:
        got = await client.fetch_candles("BTC-USD", Interval.M5, T0, T0 + timedelta(minutes=25))
        result = validate_batch(got, Interval.M5, settled_before=now - client.settle_delay)

    # Cutoff = now - 6 min = T0+11m: only the bucket closing at T0+10m is settled. The one
    # closing at T0+15m closed only 2 min ago, inside the CDN cache window.
    assert [c.open_time for c in result.accepted] == [T0 + timedelta(minutes=5)]
    assert result.count(IssueKind.NOT_SETTLED) + result.count(IssueKind.PLACEHOLDER) == 3


async def test_long_ranges_are_paginated_within_the_bucket_limit() -> None:
    n = MAX_BUCKETS_PER_REQUEST * 2 + 7
    start = T0
    end = T0 + timedelta(minutes=5 * n)
    windows: list[tuple[int, int]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        s, e = int(request.url.params["start"]), int(request.url.params["end"])
        windows.append((s, e))
        assert (e - s) // 300 + 1 <= MAX_BUCKETS_PER_REQUEST
        rows = [
            row(datetime.fromtimestamp(t, UTC), "1", "1", "1", "1", "1")
            for t in range(e, s - 1, -300)
        ]
        return httpx2.Response(200, content=candles_body(rows))

    async with make_client(handler) as client:
        got = await client.fetch_candles("ETH-USD", Interval.M5, start, end)

    assert len(windows) == 3
    assert len(got) == n
    assert got[0].open_time == start and got[-1].open_time == end - timedelta(minutes=5)


async def test_conflicting_duplicate_rows_fail_closed() -> None:
    def handler(_: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200,
            content=candles_body(
                [row(T0, "1", "2", "1", "2", "1"), row(T0, "1", "2", "1", "1.5", "1")]
            ),
        )

    async with make_client(handler) as client:
        with pytest.raises(ProviderContractError, match="conflicting duplicate"):
            await client.fetch_candles("BTC-USD", Interval.M5, T0, T0 + timedelta(minutes=5))


async def test_4h_is_not_native() -> None:
    async with make_client(lambda _: httpx2.Response(500)) as client:
        with pytest.raises(UnsupportedIntervalError):
            await client.fetch_candles("BTC-USD", Interval.H4, T0, T0 + timedelta(hours=4))


async def test_429_honours_retry_after_then_succeeds() -> None:
    fake = FakeTime()
    calls = iter(
        [
            httpx2.Response(429, headers={"Retry-After": "7"}),
            httpx2.Response(200, json={"iso": "x", "epoch": 1765368000.5}),
        ]
    )
    async with make_client(lambda _: next(calls), fake) as client:
        got = await client.fetch_server_time()
    assert got == T0 + timedelta(seconds=0.5) - (T0 - datetime.fromtimestamp(1765368000, UTC))
    assert 7.0 in fake.sleeps


async def test_persistent_429_raises_rate_limited() -> None:
    async with make_client(lambda _: httpx2.Response(429), max_attempts=3) as client:
        with pytest.raises(ProviderRateLimitedError):
            await client.fetch_server_time()


async def test_5xx_and_transport_errors_retry_then_raise_unavailable() -> None:
    fake = FakeTime()
    attempts = 0

    def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal attempts
        attempts += 1
        if attempts % 2:
            raise httpx2.ConnectError("boom", request=request)
        return httpx2.Response(503)

    async with make_client(handler, fake, max_attempts=4) as client:
        with pytest.raises(ProviderUnavailableError) as exc_info:
            await client.fetch_server_time()
    assert not isinstance(exc_info.value, ProviderRateLimitedError)
    assert attempts == 4
    assert [s for s in fake.sleeps if s >= 1] == [1.0, 2.0, 4.0]


async def test_4xx_is_not_retried() -> None:
    attempts = 0

    def handler(_: httpx2.Request) -> httpx2.Response:
        nonlocal attempts
        attempts += 1
        return httpx2.Response(404, json={"message": "NotFound"})

    async with make_client(handler) as client:
        with pytest.raises(ProviderContractError, match="HTTP 404"):
            await client.fetch_rules("NOPE-USD")
    assert attempts == 1


async def test_requests_are_spaced_by_the_rate_limiter() -> None:
    fake = FakeTime()
    async with make_client(
        lambda _: httpx2.Response(200, json={"epoch": 1}), fake, requests_per_second=2.0
    ) as client:
        for _ in range(3):
            await client.fetch_server_time()
    assert fake.sleeps == [0.5, 0.5]


PRODUCT = {
    "id": "BTC-USD",
    "base_currency": "BTC",
    "quote_currency": "USD",
    "quote_increment": "0.01",
    "base_increment": "0.00000001",
    "min_market_funds": "1",
    "status": "online",
    "trading_disabled": False,
    "cancel_only": False,
}


def test_product_maps_to_rules() -> None:
    snap = parse_product(parse_json(json.dumps(PRODUCT).encode()))
    assert snap.rules.price_increment == Decimal("0.01")
    assert snap.rules.size_increment == Decimal("0.00000001")
    assert snap.rules.min_notional == Decimal("1")
    assert snap.rules.status == "online"
    assert snap.rules.trading_enabled is True
    assert snap.raw["id"] == "BTC-USD"


@pytest.mark.parametrize(
    "mutate",
    [
        lambda p: p.pop("quote_increment"),
        lambda p: p.update(trading_disabled="no"),
        lambda p: p.update(base_increment="0"),
    ],
)
def test_bad_product_fails_closed(mutate: Callable[[dict[str, object]], object]) -> None:
    payload: dict[str, object] = dict(PRODUCT)
    mutate(payload)
    with pytest.raises(ProviderContractError):
        parse_product(payload)


def test_client_has_no_order_or_credential_surface() -> None:
    public = {n for n in dir(CoinbaseExchangeClient) if not n.startswith("_")}
    assert public == {
        "aclose",
        "fetch_candles",
        "fetch_rules",
        "fetch_server_time",
        "name",
        "native_intervals",
        "settle_delay",
    }
