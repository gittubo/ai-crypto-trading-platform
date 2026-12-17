"""Monitoring policy (ADR 0011 §4 and §6): the owner's conditions for holding a strategy
version.

Pure data: no database, network or model. Every threshold is a ``hold_at_*`` value: the
monitor holds a version once the measured value reaches it. Contract 2 adds a ``drift``
section (paper results against the walk-forward expectation); contract 1 policies have none
and still load, with an unchanged hash. Contract 3 adds ``max_strategy_drawdown_pct``, the
platform's ceiling on any strategy's declared maximum drawdown (paper evidence v2, ADR 0011
§9); contracts 1 and 2 have none and still load, with unchanged hashes, but give paper
evidence v2 no ceiling, so no version is eligible under them. The bounds below only refuse
values no plausible policy needs; they are not recommendations. The values are the owner's
to choose (blueprint §5: thresholds are configured and justified before testing), and no
default policy exists.
"""

from __future__ import annotations

import hashlib
import json
from typing import Annotated, Any, Final, Literal, Self

from pydantic import Field, model_validator

from app.contracts.intents import Dec, _Model
from app.risk.policy import Currency, Notional, _at_most_places

CONTRACT_VERSION: Final = "3"  # what is published now; contracts 1 and 2 still load

Condition = Literal[
    "version_drawdown",
    "consecutive_losses",
    "data_no_trades",
    "decision_gap",
    "drift_expectancy",
    "drift_frequency",
    "drift_cost",
    # Not an owner threshold: the monitor holds on it whatever the policy (ADR 0011 §5a).
    "stale_valuation",
]
CONDITIONS: Final[tuple[Condition, ...]] = (
    "version_drawdown",
    "consecutive_losses",
    "data_no_trades",
    "decision_gap",
    "drift_expectancy",
    "drift_frequency",
    "drift_cost",
)
DRIFT_CONDITIONS: Final[tuple[Condition, ...]] = (
    "drift_expectancy",
    "drift_frequency",
    "drift_cost",
)

ShortfallPct = Annotated[Dec, Field(gt=0, le=100), _at_most_places(4)]
DrawdownPct = Annotated[Dec, Field(gt=0, le=100), _at_most_places(4)]
FrequencyRatio = Annotated[Dec, Field(gt=1, le=100), _at_most_places(2)]
CostBps = Annotated[Dec, Field(gt=0, le=1000), _at_most_places(2)]


class DriftPolicy(_Model):
    """When paper results have drifted from the walk-forward expectation. Each threshold
    is optional: one left out is measured and shown but never holds."""

    # No verdict on a sample smaller than this many closed paper trades (for frequency:
    # unless the baseline expected at least this many over the same bars).
    min_trades: Annotated[int, Field(ge=1, le=1000)]
    # Walk-forward expectancy per trade less paper expectancy per trade, in percentage
    # points of what each entry cost.
    hold_at_expectancy_shortfall_pct: ShortfallPct | None = None
    # Paper trade frequency off the expected frequency by this factor, either way.
    hold_at_frequency_ratio: FrequencyRatio | None = None
    # Paper cost per trade above the backtest's modelled round trip, in basis points of
    # what each entry cost.
    hold_at_cost_excess_bps: CostBps | None = None


class MonitoringPolicy(_Model):
    contract_version: Literal["1", "2", "3"]
    environment: Literal["paper"]
    quote_currency: Currency
    # The version's net paper PnL below its own peak, in quote currency.
    hold_at_version_drawdown: Notional
    # Closed trades in a row, most recent last, each with a net loss after fees.
    hold_at_consecutive_losses: Annotated[int, Field(ge=1, le=100)]
    # Newest decisions in a row that were no-trades for want of usable market data.
    hold_at_consecutive_data_no_trades: Annotated[int, Field(ge=1, le=1000)]
    # Closed bars of the version's timeframe since its newest decision.
    hold_at_decision_gap_bars: Annotated[int, Field(ge=1, le=1000)]
    # Contracts 2 and 3, and required there.
    drift: DriftPolicy | None = None
    # Contract 3 only, and required there: the highest maximum drawdown, in percent of the
    # version's paper NAV, that any strategy may declare and still be eligible for review.
    # A strategy's own limit may be lower, never higher; above it, eligibility is refused,
    # not clamped. Separate from the backtest validation threshold (ADR 0007).
    max_strategy_drawdown_pct: DrawdownPct | None = None

    @model_validator(mode="after")
    def _sections_by_contract(self) -> Self:
        if self.contract_version == "1" and self.drift is not None:
            raise ValueError("contract 1 has no drift section")
        if self.contract_version != "1" and self.drift is None:
            raise ValueError(f"contract {self.contract_version} needs a drift section")
        if self.contract_version != "3" and self.max_strategy_drawdown_pct is not None:
            raise ValueError(f"contract {self.contract_version} has no max_strategy_drawdown_pct")
        if self.contract_version == "3" and self.max_strategy_drawdown_pct is None:
            raise ValueError("contract 3 needs max_strategy_drawdown_pct; there is no default")
        return self

    def body(self) -> dict[str, Any]:
        """The stored document, with only the keys its contract has, as when published."""
        exclude: set[str] = set()
        if self.contract_version == "1":
            exclude.add("drift")
        if self.contract_version != "3":
            exclude.add("max_strategy_drawdown_pct")
        return self.model_dump(mode="json", exclude=exclude)

    def canonical_json(self) -> str:
        return json.dumps(self.body(), sort_keys=True, separators=(",", ":"), ensure_ascii=False)

    def content_hash(self) -> str:
        return hashlib.sha256(self.canonical_json().encode()).hexdigest()
