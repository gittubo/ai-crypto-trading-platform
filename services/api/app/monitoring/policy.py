"""Monitoring policy v1 (ADR 0011 §4): the owner's conditions for holding a strategy version.

Pure data: no database, network or model. Every threshold is a ``hold_at_*`` value: the
monitor holds a version once the measured value reaches it. The bounds below only refuse
values no plausible policy needs; they are not recommendations. The values are the owner's
to choose (blueprint §5: thresholds are configured and justified before testing), and no
default policy exists.
"""

from __future__ import annotations

import hashlib
import json
from typing import Annotated, Final, Literal

from pydantic import Field

from app.contracts.intents import _Model
from app.risk.policy import Currency, Notional

CONTRACT_VERSION: Final = "1"

Condition = Literal[
    "version_drawdown",
    "consecutive_losses",
    "data_no_trades",
    "decision_gap",
]
CONDITIONS: Final[tuple[Condition, ...]] = (
    "version_drawdown",
    "consecutive_losses",
    "data_no_trades",
    "decision_gap",
)


class MonitoringPolicy(_Model):
    contract_version: Literal["1"]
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

    def canonical_json(self) -> str:
        return json.dumps(
            self.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )

    def content_hash(self) -> str:
        return hashlib.sha256(self.canonical_json().encode()).hexdigest()
