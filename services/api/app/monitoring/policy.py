"""Monitoring policy (ADR 0011 §4 and §6): the owner's conditions for holding a strategy
version.

Pure data: no database, network or model. Every threshold is a ``hold_at_*`` value: the
monitor holds a version once the measured value reaches it. Contract 2 adds a ``drift``
section (paper results against the walk-forward expectation); contract 1 policies have none
and still load, with an unchanged hash. The bounds below only refuse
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

CONTRACT_VERSION: Final = "2"  # what is published now; contract 1 still loads

Condition = Literal[
    "version_drawdown",
    "consecutive_losses",
    "data_no_trades",
    "decision_gap",
    "drift_expectancy",
    "drift_frequency",
    "drift_cost",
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
    contract_version: Literal["1", "2"]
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
    # Contract 2 only, and required there.
    drift: DriftPolicy | None = None

    @model_validator(mode="after")
    def _drift_by_contract(self) -> Self:
        if self.contract_version == "1" and self.drift is not None:
            raise ValueError("contract 1 has no drift section")
        if self.contract_version == "2" and self.drift is None:
            raise ValueError("contract 2 needs a drift section")
        return self

    def body(self) -> dict[str, Any]:
        """The stored document. A contract 1 policy has no drift key, as when published."""
        exclude = {"drift"} if self.contract_version == "1" else set()
        return self.model_dump(mode="json", exclude=exclude)

    def canonical_json(self) -> str:
        return json.dumps(self.body(), sort_keys=True, separators=(",", ":"), ensure_ascii=False)

    def content_hash(self) -> str:
        return hashlib.sha256(self.canonical_json().encode()).hexdigest()
