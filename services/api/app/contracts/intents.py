"""Trade decisions v1 (ADR 0008): what the decision engine says about one strategy
version, one instrument and one closed bar.

A decision is either a ``TradeIntent`` (a proposal to open or close a long spot position)
or a ``NoTrade`` with its reason. It is never an order. The risk engine computes quantity
and exposure itself from trusted account state (CLAUDE.md §6). So neither contract has a
quantity, leverage, or risk-percentage field, and one sent anyway is refused
(``extra="forbid"``).

v1 allows the modes ``research`` and ``paper`` only. Live use needs a new, reviewed
contract version. Every decision names the strategy version (by spec hash) and the
market snapshot (by content hash) it came from. Each bar gets one deterministic
``decision_key``, so retrying a decision can never give two answers for the same bar.
An intent is valid only until the next bar closes. The contract refuses one that was
already out of date when it was decided.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Final, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    PlainSerializer,
    StringConstraints,
    TypeAdapter,
    model_validator,
)

CONTRACT_VERSION: Final = "1"
MAX_PRICE: Final = Decimal("1e12")

TIMEFRAMES: Final[dict[str, timedelta]] = {
    "5m": timedelta(minutes=5),
    "15m": timedelta(minutes=15),
    "1h": timedelta(hours=1),
    "4h": timedelta(hours=4),
    "1d": timedelta(days=1),
}
Timeframe = Literal["5m", "15m", "1h", "4h", "1d"]
Mode = Literal["research", "paper"]  # never "live" in v1

# Every reason the blueprint (§4.6) names. ADR 0008 says which producer emits each; the
# risk-budget reason belongs to the risk gateway (M6).
NoTradeReason = Literal[
    "no_signal",
    "stale_data",
    "invalid_data",
    "insufficient_history",
    "strategy_not_eligible",
    "outside_strategy_scope",
    "conflicting_signals",
    "excessive_costs",
    "insufficient_edge",
    "risk_budget_exhausted",
]


def _canonical_decimal(value: Decimal) -> Decimal:
    if not value.is_finite():
        raise ValueError("must be a finite number")
    if abs(value) > MAX_PRICE:
        raise ValueError(f"must be at most {MAX_PRICE} in magnitude")
    return Decimal(format(value.normalize(), "f"))


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() != timedelta(0):
        raise ValueError("must be a UTC timestamp")
    return value.astimezone(UTC)


Dec = Annotated[
    Decimal,
    AfterValidator(_canonical_decimal),
    PlainSerializer(lambda d: format(d, "f"), return_type=str, when_used="json"),
]
PositiveDec = Annotated[Dec, Field(gt=0)]
Bps = Annotated[Dec, Field(ge=0, le=500)]
UtcTime = Annotated[datetime, AfterValidator(_utc)]
Sha256 = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
Instrument = Annotated[str, StringConstraints(pattern=r"^[A-Z0-9]{2,10}-[A-Z]{2,6}$")]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
Id = Annotated[int, Field(ge=1)]


def decision_key(
    *,
    strategy_id: int,
    version_number: int,
    instrument: str,
    timeframe: str,
    bar_open_time: datetime,
    mode: str,
) -> str:
    """The one key for a bar's decision, whether intent or no-trade. Later consumers
    (paper and live execution) derive client order ids from it."""
    parts = [
        "decision-v1",
        str(strategy_id),
        str(version_number),
        instrument,
        timeframe,
        _utc(bar_open_time).isoformat(),
        mode,
    ]
    return hashlib.sha256("|".join(parts).encode()).hexdigest()


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class StrategyRef(_Model):
    strategy_id: Id
    version_number: Id
    spec_hash: Sha256


class SnapshotRef(_Model):
    """The market snapshot (slice B) whose closed candles the decision used."""

    snapshot_id: Id
    content_sha256: Sha256


class EvidenceRef(_Model):
    kind: Literal["backtest_run", "hypothesis"]
    id: Id


class Costs(_Model):
    """Per-side costs the decision assumed, in basis points; ``round_trip_bps`` is both
    sides of all three."""

    fee_bps: Bps
    half_spread_bps: Bps
    slippage_bps: Bps
    round_trip_bps: Annotated[Dec, Field(ge=0, le=3000)]

    @model_validator(mode="after")
    def _round_trip(self) -> Costs:
        if self.round_trip_bps != 2 * (self.fee_bps + self.half_spread_bps + self.slippage_bps):
            raise ValueError("round_trip_bps must be twice the sum of the per-side costs")
        return self


class Entry(_Model):
    """A market order at the next bar's open, the only order type in v1. ``worst_price``
    is the most adverse price execution may accept: at or above the reference for a buy,
    at or below it for a sell. Execution does not trade beyond it."""

    order: Literal["market_next_open"]
    reference_price: PositiveDec  # the decision bar's close
    worst_price: PositiveDec


class Level(_Model):
    """A stop or target as a distance from the entry. ``indicative_price`` is measured
    from the reference price. Execution re-measures it from the actual fill."""

    kind: Literal["percent", "atr_multiple", "r_multiple"]
    distance_pct: PositiveDec  # a target may be more than 100% away; a stop may not
    indicative_price: PositiveDec


class ExitPolicy(_Model):
    stop_loss: Level  # mandatory: every position has an invalidation level
    take_profit: Level | None
    exit_rule: bool  # the spec has an exit_when rule
    max_holding_bars: Annotated[int, Field(ge=1, le=10_000)] | None

    @model_validator(mode="after")
    def _stop_below_zero_loss(self) -> ExitPolicy:
        if self.stop_loss.kind == "r_multiple":
            raise ValueError("a stop is a percent or ATR distance, never an R multiple")
        if self.stop_loss.distance_pct >= 100:
            raise ValueError("a long stop must be less than 100% below the entry")
        return self


class RiskBudget(_Model):
    """The spec's research sizing assumption, carried for information only. The risk
    engine never reads it."""

    basis: Literal["spec_sizing_fraction"]
    fraction: Annotated[Dec, Field(gt=0, le=1)]
    advisory: Literal[True]


class AiContribution(_Model):
    """Set only if a model contributed to the decision itself. The v1 decision engine is
    deterministic and never sets it. Explanations are stored separately."""

    provider: Annotated[str, StringConstraints(min_length=1, max_length=50)]
    model: Annotated[str, StringConstraints(min_length=1, max_length=100)]
    prompt_version: Annotated[str, StringConstraints(min_length=1, max_length=50)]


class _Decision(_Model):
    contract_version: Literal["1"]
    mode: Mode
    decision_key: Sha256
    strategy: StrategyRef
    instrument: Instrument
    market_type: Literal["spot"]
    timeframe: Timeframe
    bar_open_time: UtcTime  # the bar the decision is about
    decided_at: UtcTime

    def _check_common(self) -> None:
        epoch = datetime(1970, 1, 1, tzinfo=UTC)
        if (self.bar_open_time - epoch) % TIMEFRAMES[self.timeframe]:
            raise ValueError(f"bar_open_time is not on a {self.timeframe} boundary")
        expected = decision_key(
            strategy_id=self.strategy.strategy_id,
            version_number=self.strategy.version_number,
            instrument=self.instrument,
            timeframe=self.timeframe,
            bar_open_time=self.bar_open_time,
            mode=self.mode,
        )
        if self.decision_key != expected:
            raise ValueError("decision_key does not match the decision's bar")

    @property
    def bar_close_time(self) -> datetime:
        return self.bar_open_time + TIMEFRAMES[self.timeframe]

    def canonical_json(self) -> str:
        return json.dumps(
            self.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )

    def content_hash(self) -> str:
        return hashlib.sha256(self.canonical_json().encode()).hexdigest()


class TradeIntent(_Decision):
    kind: Literal["trade_intent"]
    action: Literal["open_long", "close_long"]
    side: Literal["buy", "sell"]
    entry: Entry
    exit_policy: ExitPolicy | None  # for open_long only
    data_as_of: UtcTime  # close time of the newest candle used
    expires_at: UtcTime  # the next bar's close: execution may not act on it later
    market_snapshot: SnapshotRef
    thesis: Text
    invalidation_conditions: Annotated[list[Text], Field(min_length=1, max_length=20)]
    evidence_refs: Annotated[list[EvidenceRef], Field(max_length=50)]
    proposed_risk_budget: RiskBudget | None  # for open_long only; advisory
    expected_costs: Costs
    expected_holding_bars: Annotated[int, Field(ge=1, le=10_000)] | None
    ai_contribution: AiContribution | None

    @model_validator(mode="after")
    def _consistent(self) -> TradeIntent:
        self._check_common()
        step = TIMEFRAMES[self.timeframe]
        if self.data_as_of != self.bar_close_time:
            raise ValueError("data_as_of must be the close of the decision bar")
        if self.expires_at != self.data_as_of + step:
            raise ValueError("expires_at must be the close of the next bar")
        if not self.data_as_of <= self.decided_at < self.expires_at:
            raise ValueError("an intent must be decided after its bar closed and before it expires")
        ref, worst = self.entry.reference_price, self.entry.worst_price
        if self.action == "open_long":
            if self.side != "buy":
                raise ValueError("open_long is a buy")
            if self.exit_policy is None or self.proposed_risk_budget is None:
                raise ValueError("open_long needs an exit policy and the advisory risk budget")
            if worst < ref:
                raise ValueError("a buy's worst price may not be below its reference price")
            if self.exit_policy.stop_loss.indicative_price >= ref:
                raise ValueError("a long stop must sit below the reference price")
            tp = self.exit_policy.take_profit
            if tp is not None and tp.indicative_price <= ref:
                raise ValueError("a long take-profit must sit above the reference price")
        else:
            if self.side != "sell":
                raise ValueError("close_long is a sell")
            if self.exit_policy is not None or self.proposed_risk_budget is not None:
                raise ValueError("close_long carries no exit policy or risk budget")
            if worst > ref:
                raise ValueError("a sell's worst price may not be above its reference price")
        return self


class NoTrade(_Decision):
    kind: Literal["no_trade"]
    reason: NoTradeReason
    detail: Text
    data_as_of: UtcTime | None  # None when no usable data existed
    market_snapshot: SnapshotRef | None

    @model_validator(mode="after")
    def _consistent(self) -> NoTrade:
        self._check_common()
        if self.decided_at < self.bar_open_time:
            raise ValueError("a decision cannot precede its bar")
        if self.data_as_of is not None and self.data_as_of > self.decided_at:
            raise ValueError("data_as_of cannot be after the decision")
        return self


Decision = Annotated[TradeIntent | NoTrade, Field(discriminator="kind")]
_DECISION: Final[TypeAdapter[TradeIntent | NoTrade]] = TypeAdapter(Decision)


def parse_decision(data: object) -> TradeIntent | NoTrade:
    """Validate a decision received as JSON-like data. Raises pydantic.ValidationError."""
    return _DECISION.validate_python(data)


def json_schema_text() -> str:
    """The published JSON Schema (packages/contracts), byte-stable."""
    schema = _DECISION.json_schema(mode="validation")
    schema["$id"] = "https://trading-platform.local/schemas/trade-decision.v1.json"
    schema["title"] = "Trade decision v1 (TradeIntent or NoTrade)"
    return json.dumps(schema, indent=2, sort_keys=True) + "\n"
