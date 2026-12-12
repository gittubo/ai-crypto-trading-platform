"""Strategy specification v1 and v2: a closed, typed rule language (ADR 0006).

A spec is data. Its rules are expression trees over a fixed set of price fields and
indicators; free text appears only in descriptive fields and is never evaluated.
Anything a human or model could not state precisely goes into ``open_questions``, and a
spec with open questions is not executable (it cannot leave research).

v1 is deliberately narrow: spot, long-only, one timeframe, a mandatory stop-loss. The
sizing block is a research assumption for backtests; the risk engine never reads it.

v2 is v1 plus an optional ``risk_limits`` block: the strategy's declared maximum paper
drawdown (ADR 0006 §2a). Paper evidence v2 compares the version's measured drawdown with it,
and refuses a version that has none (ADR 0011 §9). Only the owner may introduce or raise it
(``app.research.registry``, with a database trigger behind it). A v1 spec cannot carry the
block, and serialises exactly as it did before v2, so its hash is unchanged.
"""

from __future__ import annotations

import hashlib
import json
from decimal import Decimal
from typing import Annotated, Final, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    PlainSerializer,
    StringConstraints,
    model_validator,
)

SPEC_VERSION: Final = "1"  # what new specs default to; "2" adds risk_limits
SPEC_VERSIONS: Final = ("1", "2")
MAX_PERIOD: Final = 500
MAX_LAG: Final = 500
MAX_DEPTH: Final = 8  # of one rule tree (entry or exit_when)
MAX_NODES: Final = 64  # of one rule tree
MAX_CONST: Final = Decimal("1e12")

PriceField = Literal["open", "high", "low", "close", "volume"]
Timeframe = Literal["5m", "15m", "1h", "4h", "1d"]


def _canonical_decimal(value: Decimal) -> Decimal:
    if not value.is_finite():
        raise ValueError("must be a finite number")
    if abs(value) > MAX_CONST:
        raise ValueError(f"must be at most {MAX_CONST} in magnitude")
    # One spelling per value ("1.50", "1.5" and "15E-1" all become 1.5), so equal specs
    # hash equally.
    return Decimal(format(value.normalize(), "f"))


Num = Annotated[
    Decimal,
    AfterValidator(_canonical_decimal),
    PlainSerializer(lambda d: format(d, "f"), return_type=str, when_used="json"),
]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
Period = Annotated[int, Field(ge=1, le=MAX_PERIOD)]


class _Node(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


# --- numeric series ---------------------------------------------------------------------


class Price(_Node):
    """The bar's own value; bar t is the bar that just closed."""

    kind: Literal["price"]
    field: PriceField


class Const(_Node):
    kind: Literal["const"]
    value: Num


class Lag(_Node):
    """The inner series ``bars`` bars ago. Only the past: there is no negative lag."""

    kind: Literal["lag"]
    of: Series
    bars: Annotated[int, Field(ge=1, le=MAX_LAG)]


class MovingAverage(_Node):
    kind: Literal["sma", "ema"]
    of: Series
    period: Period


class Rsi(_Node):
    kind: Literal["rsi"]
    of: Series
    period: Annotated[int, Field(ge=2, le=MAX_PERIOD)]


class Atr(_Node):
    kind: Literal["atr"]
    period: Period


class Extreme(_Node):
    """Highest or lowest of the last ``period`` values, the current bar included."""

    kind: Literal["highest", "lowest"]
    of: Series
    period: Period


class Arith(_Node):
    kind: Literal["add", "sub", "mul", "div"]
    left: Series
    right: Series


Series = Annotated[
    Price | Const | Lag | MovingAverage | Rsi | Atr | Extreme | Arith,
    Field(discriminator="kind"),
]


# --- conditions -------------------------------------------------------------------------


class Compare(_Node):
    """No equality: exact equality of computed prices is not a meaningful rule."""

    kind: Literal["gt", "ge", "lt", "le"]
    left: Series
    right: Series


class Cross(_Node):
    """``crosses_above``: left <= right on the previous bar and left > right now."""

    kind: Literal["crosses_above", "crosses_below"]
    left: Series
    right: Series


class Combine(_Node):
    kind: Literal["all", "any"]
    of: Annotated[list[Condition], Field(min_length=2, max_length=16)]


class Not(_Node):
    kind: Literal["not"]
    of: Condition


Condition = Annotated[Compare | Cross | Combine | Not, Field(discriminator="kind")]

for _model in (Lag, MovingAverage, Rsi, Extreme, Arith, Compare, Cross, Combine, Not):
    _model.model_rebuild()


# --- exits, market, metadata ------------------------------------------------------------


class PercentDistance(_Node):
    """A fixed distance from the entry price, in percent."""

    kind: Literal["percent"]
    percent: Annotated[Num, Field(gt=0, le=50)]


class AtrDistance(_Node):
    """``multiple`` times the ATR at entry, fixed when the position opens."""

    kind: Literal["atr_multiple"]
    period: Period
    multiple: Annotated[Num, Field(gt=0, le=20)]


class RiskMultiple(_Node):
    """Take profit at ``multiple`` times the stop distance (an R multiple)."""

    kind: Literal["r_multiple"]
    multiple: Annotated[Num, Field(gt=0, le=50)]


StopLoss = Annotated[PercentDistance | AtrDistance, Field(discriminator="kind")]
TakeProfit = Annotated[PercentDistance | AtrDistance | RiskMultiple, Field(discriminator="kind")]


class ExitPolicy(_Node):
    stop_loss: StopLoss  # mandatory: every position has an invalidation level
    take_profit: TakeProfit | None = None
    exit_when: Condition | None = None
    max_holding_bars: Annotated[int, Field(ge=1, le=10_000)] | None = None


class Market(_Node):
    instruments: Annotated[
        list[Annotated[str, StringConstraints(pattern=r"^[A-Z0-9]{2,10}-[A-Z]{2,6}$")]],
        Field(min_length=1, max_length=10),
    ]
    market_type: Literal["spot"]  # futures are research-only and need their own review
    timeframe: Timeframe

    @model_validator(mode="after")
    def _unique(self) -> Market:
        if len(set(self.instruments)) != len(self.instruments):
            raise ValueError("instruments must be unique")
        return self


class Sizing(_Node):
    """Research assumption for backtests only. Live and paper sizing is computed by the
    risk engine from account state and configured limits, never from a spec."""

    method: Literal["fixed_fraction"]
    fraction: Annotated[Num, Field(gt=0, le=1)]  # of equity per position; never leverage


class RiskLimits(_Node):
    """Limits the strategy declares about itself (spec v2). They can only make paper
    evidence harder to meet: the platform's own ceilings still apply (ADR 0011 §9)."""

    # Peak-to-trough fall of the version's paper NAV, in percent, measured mark-to-market.
    max_drawdown_pct: Annotated[Num, Field(gt=0, le=100)]


class TradeFrequency(_Node):
    min_per_month: Annotated[Num, Field(ge=0)]
    max_per_month: Annotated[Num, Field(ge=0)]

    @model_validator(mode="after")
    def _ordered(self) -> TradeFrequency:
        if self.min_per_month > self.max_per_month:
            raise ValueError("min_per_month must not exceed max_per_month")
        return self


class OpenQuestion(_Node):
    """Something the source did not say precisely enough to formalise."""

    path: Annotated[str, StringConstraints(min_length=1, max_length=200)]
    question: Text


class StrategySpec(_Node):
    spec_version: Literal["1", "2"]
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
    summary: Annotated[str, StringConstraints(strip_whitespace=True, max_length=2000)] = ""
    market: Market
    side: Literal["long"]  # spot without borrowing cannot be short
    entry: Condition
    exit: ExitPolicy
    sizing: Sizing
    regime_assumptions: Annotated[list[Text], Field(min_length=1, max_length=10)]
    expected_trades_per_month: TradeFrequency
    known_failure_modes: Annotated[list[Text], Field(min_length=1, max_length=10)]
    open_questions: Annotated[list[OpenQuestion], Field(max_length=50)] = []
    # v2 only. Left out of the serialised spec when absent, so v1 specs hash as before.
    risk_limits: Annotated[RiskLimits | None, Field(exclude_if=lambda v: v is None)] = None

    @model_validator(mode="after")
    def _limits_need_v2(self) -> StrategySpec:
        if self.risk_limits is not None and self.spec_version != "2":
            raise ValueError("risk_limits needs spec_version 2")
        return self

    @model_validator(mode="after")
    def _bounded_rules(self) -> StrategySpec:
        for label, tree in (("entry", self.entry), ("exit.exit_when", self.exit.exit_when)):
            if tree is None:
                continue
            depth, nodes = _shape(tree)
            if depth > MAX_DEPTH:
                raise ValueError(f"{label} is nested {depth} deep; the limit is {MAX_DEPTH}")
            if nodes > MAX_NODES:
                raise ValueError(f"{label} has {nodes} nodes; the limit is {MAX_NODES}")
        return self

    @property
    def is_executable(self) -> bool:
        """False while anything is unresolved: such a spec can be researched, never run."""
        return not self.open_questions

    @property
    def warmup_bars(self) -> int:
        """Index of the first bar on which every rule can be evaluated on gap-free data."""
        trees: list[Series | Condition] = [self.entry]
        if self.exit.exit_when is not None:
            trees.append(self.exit.exit_when)
        lookbacks = [lookback(t) for t in trees]
        if isinstance(self.exit.stop_loss, AtrDistance):
            lookbacks.append(self.exit.stop_loss.period)
        if isinstance(self.exit.take_profit, AtrDistance):
            lookbacks.append(self.exit.take_profit.period)
        return max(lookbacks)

    @property
    def required_fields(self) -> frozenset[str]:
        fields: set[str] = set()
        for tree in (self.entry, self.exit.exit_when):
            if tree is not None:
                fields |= _fields(tree)
        if isinstance(self.exit.stop_loss, AtrDistance) or isinstance(
            self.exit.take_profit, AtrDistance
        ):
            fields |= {"high", "low", "close"}
        return frozenset(fields)

    def canonical_json(self) -> str:
        """One byte string per meaning: sorted keys, no whitespace, canonical numbers."""
        return json.dumps(
            self.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )

    def content_hash(self) -> str:
        return hashlib.sha256(self.canonical_json().encode()).hexdigest()

    @property
    def max_drawdown_pct(self) -> Decimal | None:
        return None if self.risk_limits is None else self.risk_limits.max_drawdown_pct

    def with_risk_limits(self, limits: RiskLimits | None) -> StrategySpec:
        """This spec with ``limits`` in place of its own, as v2 when there are any. Used to
        carry a parent's limits into an AI draft, which may never set them itself."""
        version = "2" if limits is not None else self.spec_version
        return StrategySpec.model_validate(
            self.model_dump(mode="json") | {"spec_version": version, "risk_limits": limits}
        )


def _children(node: Series | Condition) -> list[Series | Condition]:
    match node:
        case Price() | Const() | Atr():
            return []
        case Lag() | MovingAverage() | Rsi() | Extreme() | Not():
            return [node.of]
        case Arith() | Compare() | Cross():
            return [node.left, node.right]
        case Combine():
            return list(node.of)
    raise TypeError(type(node))  # pragma: no cover


def _shape(node: Series | Condition) -> tuple[int, int]:
    """(depth, node count)"""
    kids = [_shape(k) for k in _children(node)]
    return 1 + max((d for d, _ in kids), default=0), 1 + sum(n for _, n in kids)


def _fields(node: Series | Condition) -> set[str]:
    if isinstance(node, Price):
        return {node.field}
    if isinstance(node, Atr):
        return {"high", "low", "close"}
    out: set[str] = set()
    for kid in _children(node):
        out |= _fields(kid)
    return out


def lookback(node: Series | Condition) -> int:
    """Bars of history before the first defined value, on gap-free input (see evaluate)."""
    match node:
        case Price() | Const():
            return 0
        case Lag():
            return lookback(node.of) + node.bars
        case MovingAverage() | Extreme():
            return lookback(node.of) + node.period - 1
        case Rsi():
            return lookback(node.of) + node.period
        case Atr():
            return node.period  # true range needs the previous close
        case Cross():
            return max(lookback(node.left), lookback(node.right)) + 1
        case Arith() | Compare():
            return max(lookback(node.left), lookback(node.right))
        case Combine():
            return max(lookback(k) for k in node.of)
        case Not():
            return lookback(node.of)
    raise TypeError(type(node))  # pragma: no cover


def json_schema_text() -> str:
    """The published JSON Schema (packages/strategy-spec), byte-stable."""
    schema = StrategySpec.model_json_schema(mode="validation")
    schema["$id"] = "https://trading-platform.local/schemas/strategy-spec.v2.json"
    schema["title"] = "StrategySpec v2 (also accepts v1)"
    return json.dumps(schema, indent=2, sort_keys=True) + "\n"
