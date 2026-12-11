"""The conservative paper fill model (ADR 0010 §5, plan amendment A9). Pure: no I/O.

One call decides what one closed bar does to one working order:

* market: fills at the bar's open, crossed by the half spread plus slippage, unless that
  is beyond the order's worst acceptable price;
* stop (sell): triggers when the low reaches the stop; fills at the lower of the open and
  the stop, less spread and slippage, so a gap fills at the open;
* limit (sell): fills only when the high trades through the limit, and then at the limit:
  never at the touch, with no price improvement.

A bar fills at most ``participation`` of its volume, rounded down to the size increment,
which is what makes partial fills. Prices round against the trader and fees round up.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, localcontext
from typing import Final, Literal

from app.execution.types import Liquidity, OrderRequest
from app.market_data.types import Candle, InstrumentRules

BPS: Final = Decimal(10_000)
FEE_STEP: Final = Decimal("1e-8")
MAX_PARTICIPATION: Final = Decimal("0.10")
MAX_COST_BPS: Final = Decimal(1000)
PRECISION: Final = 60

NoFillReason = Literal[
    "not_due",
    "expired",
    "trading_disabled",
    "price_protection",
    "not_triggered",
    "not_traded_through",
    "no_volume",
    "below_min_notional",
]


@dataclass(frozen=True, slots=True)
class PaperCosts:
    """Per-side costs in basis points."""

    fee_bps: Decimal
    half_spread_bps: Decimal
    slippage_bps: Decimal

    def __post_init__(self) -> None:
        for name in ("fee_bps", "half_spread_bps", "slippage_bps"):
            value: Decimal = getattr(self, name)
            if not value.is_finite() or not 0 <= value <= MAX_COST_BPS:
                raise ValueError(f"{name} must be between 0 and {MAX_COST_BPS}, got {value}")

    def at_least(self, floor: PaperCosts) -> PaperCosts:
        """Each component no lower than ``floor``'s."""
        return PaperCosts(
            fee_bps=max(self.fee_bps, floor.fee_bps),
            half_spread_bps=max(self.half_spread_bps, floor.half_spread_bps),
            slippage_bps=max(self.slippage_bps, floor.slippage_bps),
        )

    @property
    def adverse(self) -> Decimal:
        """The fraction a taker's price moves against it."""
        return (self.half_spread_bps + self.slippage_bps) / BPS


# Modelling floors, not risk limits; the fee is high on purpose until D1b names a venue.
COST_FLOOR: Final = PaperCosts(
    fee_bps=Decimal(60), half_spread_bps=Decimal(5), slippage_bps=Decimal(10)
)


@dataclass(frozen=True, slots=True)
class SimFill:
    quantity: Decimal
    price: Decimal
    fee: Decimal
    liquidity: Liquidity
    bar_open_time: datetime


@dataclass(frozen=True, slots=True)
class NoFill:
    reason: NoFillReason


def floor_to(value: Decimal, step: Decimal) -> Decimal:
    """The largest multiple of ``step`` at or below ``value`` (both positive), exactly."""
    whole, _ = divmod(value, step)
    return whole * step


def ceil_to(value: Decimal, step: Decimal) -> Decimal:
    """The smallest multiple of ``step`` at or above ``value`` (both positive), exactly."""
    whole, rest = divmod(value, step)
    return (whole + (1 if rest else 0)) * step


def _price(request: OrderRequest, bar: Candle, adverse: Decimal, tick: Decimal) -> Decimal | None:
    """The fill price this bar gives, or None if the order does not trade on it."""
    if request.order_type == "market":
        if request.side == "buy":
            return ceil_to(bar.open * (1 + adverse), tick)
        return floor_to(bar.open * (1 - adverse), tick)
    if request.order_type == "stop":
        if request.stop_price is None:
            raise ValueError("a stop needs a stop price")
        if bar.low > request.stop_price:
            return None
        return floor_to(min(bar.open, request.stop_price) * (1 - adverse), tick)
    if request.limit_price is None:
        raise ValueError("a limit needs a limit price")
    return request.limit_price if bar.high > request.limit_price else None


def simulate(
    request: OrderRequest,
    remaining: Decimal,
    bar: Candle,
    rules: InstrumentRules,
    costs: PaperCosts,
    participation: Decimal = MAX_PARTICIPATION,
) -> SimFill | NoFill:
    """What ``bar`` does to ``request``, of which ``remaining`` is still unfilled."""
    if not 0 < remaining <= request.quantity:
        raise ValueError(f"remaining must be in (0, {request.quantity}], got {remaining}")
    if not 0 < participation <= 1:
        raise ValueError("participation must be in (0, 1]")
    if bar.open_time < request.not_before:
        return NoFill("not_due")
    if request.expires_at is not None and bar.close_time > request.expires_at:
        return NoFill("expired")
    if not rules.trading_enabled:
        return NoFill("trading_disabled")

    with localcontext() as ctx:
        ctx.prec = PRECISION
        price = _price(request, bar, costs.adverse, rules.price_increment)
        if price is None:
            reason: NoFillReason = (
                "not_triggered" if request.order_type == "stop" else "not_traded_through"
            )
            return NoFill(reason)
        if price <= 0:
            return NoFill("price_protection")
        if request.order_type == "market" and request.limit_price is not None:
            beyond = (
                price > request.limit_price
                if request.side == "buy"
                else price < request.limit_price
            )
            if beyond:
                return NoFill("price_protection")

        quantity = floor_to(min(remaining, bar.volume * participation), rules.size_increment)
        if quantity <= 0:
            return NoFill("no_volume")
        notional = quantity * price
        if rules.min_notional is not None and notional < rules.min_notional:
            return NoFill("below_min_notional")
        fee = ceil_to(notional * costs.fee_bps / BPS, FEE_STEP) if costs.fee_bps else Decimal(0)
    liquidity: Liquidity = "maker" if request.order_type == "limit" else "taker"
    return SimFill(quantity, price, fee, liquidity, bar.open_time)
