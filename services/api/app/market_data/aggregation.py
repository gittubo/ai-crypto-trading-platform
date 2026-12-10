"""Deterministic derivation of coarser candles from finer ones (e.g. 4h from 1h).

The provider has no 4h granularity (ADR 0003 D2). A derived bucket is emitted only when
every constituent source bucket is present; otherwise the bucket is reported as incomplete
and not emitted. Nothing is filled or guessed.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime

from app.market_data.types import Candle, Interval, floor_to_interval


@dataclass(frozen=True, slots=True)
class DerivationResult:
    candles: tuple[Candle, ...]
    incomplete_buckets: tuple[datetime, ...]


def derive_candles(source: Iterable[Candle], target: Interval) -> DerivationResult:
    rows = list(source)
    if not rows:
        return DerivationResult((), ())
    src = rows[0].interval
    if any(c.interval is not src for c in rows):
        raise ValueError("source candles must share one interval")
    if target.seconds <= src.seconds or target.seconds % src.seconds:
        raise ValueError(f"cannot derive {target} from {src}")
    per_bucket = target.seconds // src.seconds

    groups: dict[datetime, dict[datetime, Candle]] = defaultdict(dict)
    for c in rows:
        groups[floor_to_interval(c.open_time, target)][c.open_time] = c

    out: list[Candle] = []
    incomplete: list[datetime] = []
    for bucket in sorted(groups):
        members = [groups[bucket][t] for t in sorted(groups[bucket])]
        expected = [bucket + src.delta * i for i in range(per_bucket)]
        if [m.open_time for m in members] != expected:
            incomplete.append(bucket)
            continue
        out.append(
            Candle(
                interval=target,
                open_time=bucket,
                open=members[0].open,
                high=max(m.high for m in members),
                low=min(m.low for m in members),
                close=members[-1].close,
                volume=sum((m.volume for m in members), start=members[0].volume * 0),
            )
        )
    return DerivationResult(tuple(out), tuple(incomplete))
