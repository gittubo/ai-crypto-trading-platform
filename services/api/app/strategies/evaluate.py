"""Reference evaluator: the meaning of a StrategySpec's rules, bar by bar (ADR 0006).

Inputs are closed bars in time order; output is, for every bar, whether the entry rule
and the exit rule hold at that bar's close. Execution (next-bar fills, stops, costs) is
the backtester's job; it must agree with this module, which is written for clarity and
used as its test oracle.

Semantics, fixed here and pinned by tests:

- A value at bar t depends only on bars 0..t. There is no negative lag.
- Indicators are undefined (None) until they have enough history, and after any
  undefined input they restart their warm-up. Division by zero is undefined.
- EMA is seeded with the SMA of its first ``period`` values; alpha = 2 / (period + 1).
- RSI and ATR use Wilder's smoothing, seeded with the simple mean of the first
  ``period`` changes or true ranges. True range needs the previous close, so it starts
  at bar 1. RSI is 100 when there were no losses (50 when nothing moved).
- Conditions are three-valued: true, false or unknown (an input undefined). ``all``
  and ``any`` follow Kleene logic, ``not unknown`` stays unknown, and a rule fires only
  when it is true. So no rule fires during warm-up, negated or not.
"""

from __future__ import annotations

import itertools
import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime

from app.strategies.spec import (
    Arith,
    Atr,
    Combine,
    Compare,
    Condition,
    Const,
    Cross,
    Extreme,
    Lag,
    MovingAverage,
    Not,
    Price,
    Rsi,
    Series,
    StrategySpec,
)

Values = list[float | None]
Truth = list[bool | None]


@dataclass(frozen=True, slots=True)
class Bar:
    open_time: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float


@dataclass(frozen=True, slots=True)
class Signals:
    entry: tuple[bool, ...]
    exit: tuple[bool, ...]  # the exit_when rule only; stops are applied by the backtester


def evaluate(spec: StrategySpec, bars: Sequence[Bar]) -> Signals:
    _check(bars)
    entry = _truth(spec.entry, bars)
    exit_ = _truth(spec.exit.exit_when, bars) if spec.exit.exit_when else [False] * len(bars)
    return Signals(tuple(v is True for v in entry), tuple(v is True for v in exit_))


def series(node: Series, bars: Sequence[Bar]) -> Values:
    """The values of one numeric expression at every bar."""
    _check(bars)
    return _values(node, bars)


def _check(bars: Sequence[Bar]) -> None:
    for prev, cur in itertools.pairwise(bars):
        if cur.open_time <= prev.open_time:
            raise ValueError("bars must be in strictly increasing time order")
    for bar in bars:
        if not all(math.isfinite(v) for v in (bar.open, bar.high, bar.low, bar.close)):
            raise ValueError("bar prices must be finite")


def _values(node: Series, bars: Sequence[Bar]) -> Values:
    n = len(bars)
    match node:
        case Price():
            return [float(getattr(b, node.field)) for b in bars]
        case Const():
            return [float(node.value)] * n
        case Lag():
            inner = _values(node.of, bars)
            return [None] * min(node.bars, n) + inner[: max(n - node.bars, 0)]
        case MovingAverage(kind="sma"):
            return _window(_values(node.of, bars), node.period, lambda w: math.fsum(w) / len(w))
        case MovingAverage(kind="ema"):
            return _ema(_values(node.of, bars), node.period)
        case Extreme(kind="highest"):
            return _window(_values(node.of, bars), node.period, max)
        case Extreme(kind="lowest"):
            return _window(_values(node.of, bars), node.period, min)
        case Rsi():
            return _rsi(_values(node.of, bars), node.period)
        case Atr():
            return _atr(bars, node.period)
        case Arith():
            return [
                _arith(node.kind, a, b)
                for a, b in zip(_values(node.left, bars), _values(node.right, bars), strict=True)
            ]
    raise TypeError(type(node))  # pragma: no cover


def _window(xs: Values, period: int, fn: Callable[[list[float]], float]) -> Values:
    out: Values = []
    for t in range(len(xs)):
        window = xs[t - period + 1 : t + 1] if t + 1 >= period else []
        if len(window) == period and all(v is not None for v in window):
            out.append(fn([v for v in window if v is not None]))
        else:
            out.append(None)
    return out


def _ema(xs: Values, period: int) -> Values:
    alpha = 2.0 / (period + 1)
    out: Values = []
    run: list[float] = []  # consecutive defined inputs since the last gap
    ema: float | None = None
    for x in xs:
        if x is None:
            run, ema = [], None
            out.append(None)
            continue
        if ema is None:
            run.append(x)
            if len(run) == period:
                ema = math.fsum(run) / period
        else:
            ema = alpha * x + (1 - alpha) * ema
        out.append(ema)
    return out


def _wilder(xs: Values, period: int) -> Values:
    """Wilder's smoothing of a series, seeded with the mean of its first ``period`` values."""
    out: Values = []
    run: list[float] = []
    avg: float | None = None
    for x in xs:
        if x is None:
            run, avg = [], None
            out.append(None)
            continue
        if avg is None:
            run.append(x)
            if len(run) == period:
                avg = math.fsum(run) / period
        else:
            avg = (avg * (period - 1) + x) / period
        out.append(avg)
    return out


def _rsi(xs: Values, period: int) -> Values:
    changes: Values = [None]
    changes += [None if a is None or b is None else b - a for a, b in itertools.pairwise(xs)]
    gains = _wilder([None if c is None else max(c, 0.0) for c in changes], period)
    losses = _wilder([None if c is None else max(-c, 0.0) for c in changes], period)
    out: Values = []
    for g, loss in zip(gains, losses, strict=True):
        if g is None or loss is None:
            out.append(None)
        elif loss == 0:
            out.append(100.0 if g > 0 else 50.0)
        else:
            out.append(100.0 - 100.0 / (1.0 + g / loss))
    return out


def _atr(bars: Sequence[Bar], period: int) -> Values:
    ranges: Values = [None]
    ranges += [
        max(cur.high - cur.low, abs(cur.high - prev.close), abs(cur.low - prev.close))
        for prev, cur in itertools.pairwise(bars)
    ]
    return _wilder(ranges, period)


def _arith(kind: str, a: float | None, b: float | None) -> float | None:
    if a is None or b is None:
        return None
    if kind == "add":
        r = a + b
    elif kind == "sub":
        r = a - b
    elif kind == "mul":
        r = a * b
    else:
        if b == 0:
            return None
        r = a / b
    return r if math.isfinite(r) else None


def _truth(node: Condition, bars: Sequence[Bar]) -> Truth:
    match node:
        case Compare():
            op: Callable[[float, float], bool] = {
                "gt": lambda a, b: a > b,
                "ge": lambda a, b: a >= b,
                "lt": lambda a, b: a < b,
                "le": lambda a, b: a <= b,
            }[node.kind]
            return [
                None if a is None or b is None else op(a, b)
                for a, b in zip(_values(node.left, bars), _values(node.right, bars), strict=True)
            ]
        case Cross():
            left, right = _values(node.left, bars), _values(node.right, bars)
            out: Truth = [None] * min(1, len(bars))
            for t in range(1, len(bars)):
                p, q, x, y = left[t - 1], right[t - 1], left[t], right[t]
                if p is None or q is None or x is None or y is None:
                    out.append(None)
                elif node.kind == "crosses_above":
                    out.append(p <= q and x > y)
                else:
                    out.append(p >= q and x < y)
            return out
        case Combine():
            parts = [_truth(k, bars) for k in node.of]
            return [_kleene(node.kind, column) for column in zip(*parts, strict=True)]
        case Not():
            return [None if v is None else not v for v in _truth(node.of, bars)]
    raise TypeError(type(node))  # pragma: no cover


def _kleene(kind: str, values: tuple[bool | None, ...]) -> bool | None:
    if kind == "all":
        if False in values:
            return False
        return None if None in values else True
    if True in values:
        return True
    return None if None in values else False
