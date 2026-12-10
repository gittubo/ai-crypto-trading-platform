from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.market_data.types import Candle, Interval, bucket_starts, ensure_utc, floor_to_interval
from app.market_data.validation import (
    IssueKind,
    Severity,
    find_missing_buckets,
    validate_batch,
)

T0 = datetime(2024, 1, 1, tzinfo=UTC)
FAR_FUTURE = datetime(2100, 1, 1, tzinfo=UTC)


def c(
    minutes: int,
    o: str = "100",
    h: str = "110",
    lo: str = "90",
    cl: str = "105",
    v: str = "1",
    interval: Interval = Interval.M5,
) -> Candle:
    return Candle(
        interval=interval,
        open_time=T0 + timedelta(minutes=minutes),
        open=Decimal(o),
        high=Decimal(h),
        low=Decimal(lo),
        close=Decimal(cl),
        volume=Decimal(v),
    )


def kinds(result: object) -> list[IssueKind]:
    return [i.kind for i in result.issues]  # type: ignore[attr-defined]


def test_valid_batch_accepted_in_time_order() -> None:
    r = validate_batch([c(10), c(0), c(5)], Interval.M5, settled_before=FAR_FUTURE)
    assert [x.open_time for x in r.accepted] == [T0 + timedelta(minutes=m) for m in (0, 5, 10)]
    assert r.issues == ()


def test_naive_datetime_rejected() -> None:
    with pytest.raises(ValueError, match="UTC"):
        Candle(Interval.M5, datetime(2024, 1, 1), *(Decimal(1),) * 5)  # noqa: DTZ001


def test_non_utc_offset_rejected() -> None:
    with pytest.raises(ValueError, match="UTC"):
        ensure_utc(datetime(2024, 1, 1, tzinfo=timezone(timedelta(hours=1))))


@pytest.mark.parametrize(
    ("candle", "kind"),
    [
        (c(1), IssueKind.MISALIGNED),
        (c(0, h="99"), IssueKind.INVALID_OHLC),  # high below open
        (c(0, lo="106"), IssueKind.INVALID_OHLC),  # low above close
        (c(0, lo="0"), IssueKind.NON_POSITIVE_PRICE),
        (c(0, v="-1"), IssueKind.NEGATIVE_VOLUME),
    ],
)
def test_structurally_bad_candles_rejected(candle: Candle, kind: IssueKind) -> None:
    r = validate_batch([candle], Interval.M5, settled_before=FAR_FUTURE)
    assert r.accepted == ()
    assert kinds(r) == [kind]
    assert r.issues[0].severity is Severity.REJECT


def test_provider_placeholder_not_stored() -> None:
    """Observed live: the provider returns a zero-volume O=H=L=C row for an unstarted bucket."""
    r = validate_batch(
        [c(0, o="5", h="5", lo="5", cl="5", v="0")], Interval.M5, settled_before=FAR_FUTURE
    )
    assert r.accepted == ()
    assert kinds(r) == [IssueKind.PLACEHOLDER]


def test_unsettled_bucket_is_not_accepted() -> None:
    # Bucket [00:05, 00:10) closes at 00:10; cut-off 00:09:59 means it is not final yet.
    cutoff = T0 + timedelta(minutes=9, seconds=59)
    r = validate_batch([c(0), c(5)], Interval.M5, settled_before=cutoff)
    assert [x.open_time for x in r.accepted] == [T0]
    assert kinds(r) == [IssueKind.NOT_SETTLED]


def test_bucket_closing_exactly_at_cutoff_is_accepted() -> None:
    r = validate_batch([c(0)], Interval.M5, settled_before=T0 + timedelta(minutes=5))
    assert len(r.accepted) == 1


def test_identical_duplicates_collapse() -> None:
    r = validate_batch([c(0), c(0)], Interval.M5, settled_before=FAR_FUTURE)
    assert len(r.accepted) == 1
    assert kinds(r) == [IssueKind.DUPLICATE_IDENTICAL]


def test_conflicting_duplicates_rejected_entirely() -> None:
    r = validate_batch([c(0), c(0, cl="106")], Interval.M5, settled_before=FAR_FUTURE)
    assert r.accepted == ()
    assert kinds(r) == [IssueKind.DUPLICATE_CONFLICT]


def test_outlier_flagged_but_kept() -> None:
    r = validate_batch(
        [c(0, cl="100", h="200"), c(5, o="100", h="200", cl="150")],
        Interval.M5,
        settled_before=FAR_FUTURE,
    )
    assert len(r.accepted) == 2
    assert kinds(r) == [IssueKind.OUTLIER_RETURN]
    assert r.issues[0].severity is Severity.WARN


def test_outlier_not_computed_across_a_gap() -> None:
    r = validate_batch(
        [c(0, cl="100", h="200"), c(10, o="100", h="200", cl="150")],
        Interval.M5,
        settled_before=FAR_FUTURE,
    )
    assert r.issues == ()


def test_mixed_interval_batch_is_a_programming_error() -> None:
    with pytest.raises(ValueError, match="mixes intervals"):
        validate_batch([c(0), c(0, interval=Interval.H1)], Interval.M5, settled_before=FAR_FUTURE)


def test_missing_buckets_reported_not_filled() -> None:
    present = [T0, T0 + timedelta(minutes=10)]
    missing = find_missing_buckets(present, Interval.M5, T0, T0 + timedelta(minutes=20))
    assert missing == [T0 + timedelta(minutes=5), T0 + timedelta(minutes=15)]


def test_bucket_helpers() -> None:
    t = T0 + timedelta(minutes=7, seconds=3)
    assert floor_to_interval(t, Interval.M5) == T0 + timedelta(minutes=5)
    assert bucket_starts(t, T0 + timedelta(minutes=20), Interval.M5) == [
        T0 + timedelta(minutes=m) for m in (10, 15)
    ]
