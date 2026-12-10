from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from app.market_data.aggregation import derive_candles
from app.market_data.types import Candle, Interval

T0 = datetime(2024, 3, 1, tzinfo=UTC)  # midnight UTC: a 4h boundary


def h1(hour: int, o: int, h: int, lo: int, cl: int, v: str = "1") -> Candle:
    return Candle(
        Interval.H1,
        T0 + timedelta(hours=hour),
        Decimal(o),
        Decimal(h),
        Decimal(lo),
        Decimal(cl),
        Decimal(v),
    )


def test_four_complete_hours_make_one_4h_candle() -> None:
    src = [
        h1(0, 10, 12, 9, 11, "1.5"),
        h1(1, 11, 15, 10, 14, "2"),
        h1(2, 14, 14, 8, 9, "0.25"),
        h1(3, 9, 13, 9, 12, "3"),
    ]
    r = derive_candles(reversed(src), Interval.H4)
    assert r.incomplete_buckets == ()
    (out,) = r.candles
    assert out.interval is Interval.H4
    assert out.open_time == T0
    assert (out.open, out.high, out.low, out.close) == tuple(map(Decimal, (10, 15, 8, 12)))
    assert out.volume == Decimal("6.75")


def test_incomplete_bucket_not_emitted() -> None:
    src = [h1(0, 1, 1, 1, 1), h1(1, 1, 1, 1, 1), h1(3, 1, 1, 1, 1)]  # hour 2 missing
    r = derive_candles(src, Interval.H4)
    assert r.candles == ()
    assert r.incomplete_buckets == (T0,)


def test_buckets_are_utc_aligned() -> None:
    src = [h1(h, 1, 2, 1, 2) for h in range(2, 10)]  # 02:00..09:00
    r = derive_candles(src, Interval.H4)
    assert [c.open_time.hour for c in r.candles] == [4]
    assert r.incomplete_buckets == (T0, T0 + timedelta(hours=8))


def test_cannot_derive_finer_or_unaligned_interval() -> None:
    with pytest.raises(ValueError, match="cannot derive"):
        derive_candles([h1(0, 1, 1, 1, 1)], Interval.M15)


def test_randomised_aggregation_matches_definition() -> None:
    rng = random.Random(20240301)  # noqa: S311  # seeded for reproducibility, not crypto
    for _ in range(200):
        src = []
        for hour in range(4):
            lo = rng.randint(1, 1000)
            hi = lo + rng.randint(0, 100)
            o, cl = rng.randint(lo, hi), rng.randint(lo, hi)
            src.append(h1(hour, o, hi, lo, cl, str(rng.randint(0, 10**6) / 1000)))
        (out,) = derive_candles(rng.sample(src, 4), Interval.H4).candles
        assert out.open == src[0].open
        assert out.close == src[-1].close
        assert out.high == max(s.high for s in src)
        assert out.low == min(s.low for s in src)
        assert out.volume == sum(s.volume for s in src)
