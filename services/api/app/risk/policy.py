"""Risk policy v1 (ADR 0009 §1): the owner's limits, as a typed, versioned document.

Pure data: no database, network or model. The bounds below refuse values no plausible
policy needs. They are validation bounds, not recommendations: the values themselves are
the owner's to choose (blueprint §15.6), and no default policy exists.
"""

from __future__ import annotations

import hashlib
import json
from decimal import Decimal
from typing import Annotated, Final, Literal

from pydantic import AfterValidator, Field, StringConstraints, model_validator

from app.contracts.intents import Dec, Instrument, _Model

CONTRACT_VERSION: Final = "1"
MAX_NOTIONAL: Final = Decimal("1e12")


def _at_most_places(places: int) -> AfterValidator:
    def check(value: Decimal) -> Decimal:
        exponent = value.as_tuple().exponent
        if isinstance(exponent, int) and exponent < -places:
            raise ValueError(f"must have at most {places} decimal places")
        return value

    return AfterValidator(check)


TradePct = Annotated[Dec, Field(gt=0, le=5), _at_most_places(4)]
OpenRiskPct = Annotated[Dec, Field(gt=0, le=20), _at_most_places(4)]
DailyLossPct = Annotated[Dec, Field(gt=0, le=20), _at_most_places(4)]
DrawdownPct = Annotated[Dec, Field(gt=0, le=50), _at_most_places(4)]
EquityPct = Annotated[Dec, Field(gt=0, le=100), _at_most_places(4)]
Notional = Annotated[Dec, Field(gt=0, le=MAX_NOTIONAL), _at_most_places(8)]
Currency = Annotated[str, StringConstraints(pattern=r"^[A-Z]{2,6}$")]


class RiskPolicy(_Model):
    contract_version: Literal["1"]
    environment: Literal["paper"]  # a live policy cannot be expressed in v1
    quote_currency: Currency
    allowed_instruments: Annotated[list[Instrument], Field(min_length=1, max_length=50)]
    max_leverage: Literal[1]  # spot only
    max_risk_per_trade_pct: TradePct  # equity lost if a position's stop is hit
    max_open_risk_pct: OpenRiskPct  # that loss summed over open positions
    max_position_notional_pct: EquityPct  # one position, share of equity
    max_position_notional: Notional  # one position, in quote currency
    max_asset_exposure_pct: EquityPct  # all positions in one base asset
    max_concurrent_positions: Annotated[int, Field(ge=1, le=50)]
    max_daily_loss_pct: DailyLossPct  # since 00:00 UTC
    max_drawdown_pct: DrawdownPct  # from the equity high-water mark
    max_state_age_seconds: Annotated[int, Field(ge=1, le=3600)]  # older state = outage

    @model_validator(mode="after")
    def _consistent(self) -> RiskPolicy:
        if len(set(self.allowed_instruments)) != len(self.allowed_instruments):
            raise ValueError("allowed_instruments has duplicates")
        foreign = [i for i in self.allowed_instruments if i.split("-")[1] != self.quote_currency]
        if foreign:
            raise ValueError(f"instruments not quoted in {self.quote_currency}: {foreign}")
        if self.max_risk_per_trade_pct > self.max_open_risk_pct:
            raise ValueError("max_risk_per_trade_pct may not exceed max_open_risk_pct")
        if self.max_daily_loss_pct > self.max_drawdown_pct:
            raise ValueError("max_daily_loss_pct may not exceed max_drawdown_pct")
        return self

    def canonical_json(self) -> str:
        return json.dumps(
            self.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )

    def content_hash(self) -> str:
        return hashlib.sha256(self.canonical_json().encode()).hexdigest()
