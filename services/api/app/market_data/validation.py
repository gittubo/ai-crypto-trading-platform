"""Candle validation: decide what may be stored, and record why anything was not.

Nothing is repaired, interpolated or zero-filled. A candle is either accepted as delivered
or rejected with a recorded reason (blueprint §4.2: "never infer missing data as zero").
"""

from __future__ import annotations

import itertools
import math
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from app.market_data.types import Candle, Interval, bucket_starts, ensure_utc, is_aligned


class Severity(StrEnum):
    INFO = "info"  # expected, harmless (e.g. a bucket that has not settled yet)
    WARN = "warn"  # stored or skipped, but worth a human look
    REJECT = "reject"  # data is wrong; not stored


class IssueKind(StrEnum):
    MISALIGNED = "misaligned"
    INVALID_OHLC = "invalid_ohlc"
    NON_POSITIVE_PRICE = "non_positive_price"
    NEGATIVE_VOLUME = "negative_volume"
    PLACEHOLDER = "placeholder"  # zero volume and O=H=L=C: provider filler, not a trade bucket
    NOT_SETTLED = "not_settled"  # bucket closes after the settle cut-off
    DUPLICATE_IDENTICAL = "duplicate_identical"
    DUPLICATE_CONFLICT = "duplicate_conflict"
    OUTLIER_RETURN = "outlier_return"
    MISSING_BUCKET = "missing_bucket"


@dataclass(frozen=True, slots=True)
class Issue:
    kind: IssueKind
    severity: Severity
    open_time: datetime
    detail: str = ""


@dataclass(frozen=True, slots=True)
class ValidationResult:
    accepted: tuple[Candle, ...]
    issues: tuple[Issue, ...]

    def count(self, kind: IssueKind) -> int:
        return sum(1 for i in self.issues if i.kind is kind)


# Close-to-close log-return magnitudes above which a move is flagged (never dropped).
# Crypto does move this much occasionally; the flag asks for a human look.
OUTLIER_LOG_RETURN: dict[Interval, float] = {
    Interval.M5: 0.10,
    Interval.M15: 0.15,
    Interval.H1: 0.20,
    Interval.H4: 0.30,
    Interval.D1: 0.40,
}


def _structural_issue(c: Candle) -> Issue | None:
    if not is_aligned(c.open_time, c.interval):
        return Issue(IssueKind.MISALIGNED, Severity.REJECT, c.open_time)
    if min(c.open, c.high, c.low, c.close) <= 0:
        return Issue(IssueKind.NON_POSITIVE_PRICE, Severity.REJECT, c.open_time)
    if c.volume < 0:
        return Issue(IssueKind.NEGATIVE_VOLUME, Severity.REJECT, c.open_time)
    if not (c.low <= min(c.open, c.close) and max(c.open, c.close) <= c.high):
        return Issue(
            IssueKind.INVALID_OHLC,
            Severity.REJECT,
            c.open_time,
            f"o={c.open} h={c.high} l={c.low} c={c.close}",
        )
    if c.volume == 0 and c.open == c.high == c.low == c.close:
        return Issue(IssueKind.PLACEHOLDER, Severity.WARN, c.open_time)
    return None


def validate_batch(
    candles: Iterable[Candle], interval: Interval, *, settled_before: datetime
) -> ValidationResult:
    """Validate one provider batch for a single instrument and interval.

    ``settled_before``: only candles whose ``close_time <= settled_before`` are accepted.
    The caller sets it to fetch time minus the provider's settle delay, so partial or
    cached in-progress buckets are never stored as final.
    """
    ensure_utc(settled_before)
    issues: list[Issue] = []

    by_time: dict[datetime, list[Candle]] = defaultdict(list)
    for c in candles:
        if c.interval is not interval:
            raise ValueError(f"batch mixes intervals: expected {interval}, got {c.interval}")
        by_time[c.open_time].append(c)

    candidates: list[Candle] = []
    for open_time in sorted(by_time):
        group = by_time[open_time]
        if len(group) > 1:
            if all(g == group[0] for g in group):
                issues.append(Issue(IssueKind.DUPLICATE_IDENTICAL, Severity.INFO, open_time))
            else:
                issues.append(Issue(IssueKind.DUPLICATE_CONFLICT, Severity.REJECT, open_time))
                continue
        c = group[0]
        if c.close_time > settled_before:
            issues.append(Issue(IssueKind.NOT_SETTLED, Severity.INFO, open_time))
            continue
        problem = _structural_issue(c)
        if problem is not None:
            issues.append(problem)
            continue
        candidates.append(c)

    threshold = OUTLIER_LOG_RETURN[interval]
    for prev, cur in itertools.pairwise(candidates):
        if cur.open_time - prev.open_time != interval.delta:
            continue  # only compare adjacent buckets
        move = abs(math.log(float(cur.close) / float(prev.close)))
        if move > threshold:
            issues.append(
                Issue(IssueKind.OUTLIER_RETURN, Severity.WARN, cur.open_time, f"|log r|={move:.4f}")
            )

    return ValidationResult(accepted=tuple(candidates), issues=tuple(issues))


def find_missing_buckets(
    present: Iterable[datetime], interval: Interval, start: datetime, end: datetime
) -> list[datetime]:
    """Aligned buckets in ``[start, end)`` that are absent from ``present``.

    The provider publishes nothing for buckets without trades, so a missing bucket means
    "no trades or not delivered". It is reported, never filled.
    """
    have = set(present)
    return [t for t in bucket_starts(start, end, interval) if t not in have]


def missing_issues(missing: Sequence[datetime]) -> list[Issue]:
    return [Issue(IssueKind.MISSING_BUCKET, Severity.WARN, t) for t in missing]
