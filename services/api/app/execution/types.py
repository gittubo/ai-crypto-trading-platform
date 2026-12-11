"""Venue-neutral order and fill types (ADR 0010 §2).

Plain, validated data: what is asked of a venue (``OrderRequest``), what a venue reports
about an order (``VenueOrder``) and about each fill (``VenueFill``). Every amount is a
``Decimal`` and every time is UTC. Spot, long-only: stops and limits are sells that
protect or take profit on a held position.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Final, Literal

from app.market_data.types import ensure_utc

Side = Literal["buy", "sell"]
OrderType = Literal["market", "stop", "limit"]
Liquidity = Literal["maker", "taker"]
VenueStatus = Literal["open", "filled", "cancelled", "rejected", "expired"]


class OrderState(StrEnum):
    PENDING_SUBMIT = "pending_submit"
    UNKNOWN = "unknown"
    OPEN = "open"
    PARTIALLY_FILLED = "partially_filled"
    FILLED = "filled"
    CANCELLED = "cancelled"
    REJECTED = "rejected"
    EXPIRED = "expired"

    @property
    def terminal(self) -> bool:
        return self in TERMINAL


TERMINAL: Final = frozenset(
    {OrderState.FILLED, OrderState.CANCELLED, OrderState.REJECTED, OrderState.EXPIRED}
)


def _positive(name: str, value: Decimal | None) -> None:
    if value is not None and (not value.is_finite() or value <= 0):
        raise ValueError(f"{name} must be a positive finite decimal, got {value}")


@dataclass(frozen=True, slots=True)
class OrderRequest:
    """One order as sent to a venue.

    * ``market``: ``limit_price`` is the worst acceptable price (price protection), or
      ``None`` for none.
    * ``stop``: a sell that triggers when the price reaches ``stop_price``.
    * ``limit``: a sell at ``limit_price`` or better.

    A paper venue does not fill from a bar that opens before ``not_before``, nor from one
    that closes after ``expires_at``.

    ``one_cancels_other`` pairs a take-profit limit with the stop protecting the same
    position (the stop's client order id). The venue cancels whichever leg has not traded
    as soon as the other one fills, even in part, so the pair never sells the position
    twice. Only a limit sell carries it; the stop is placed first.
    """

    client_order_id: str
    instrument: str
    side: Side
    order_type: OrderType
    quantity: Decimal
    limit_price: Decimal | None
    stop_price: Decimal | None
    not_before: datetime
    expires_at: datetime | None
    one_cancels_other: str | None = None

    def __post_init__(self) -> None:
        if not self.client_order_id:
            raise ValueError("a client order id is required")
        _positive("quantity", self.quantity)
        _positive("limit_price", self.limit_price)
        _positive("stop_price", self.stop_price)
        ensure_utc(self.not_before)
        if self.expires_at is not None:
            ensure_utc(self.expires_at)
            if self.expires_at <= self.not_before:
                raise ValueError("expires_at must be after not_before")
        if self.order_type == "stop":
            if self.side != "sell" or self.stop_price is None or self.limit_price is not None:
                raise ValueError("a stop is a sell with a stop price and no limit price")
        elif self.order_type == "limit":
            if self.side != "sell" or self.limit_price is None or self.stop_price is not None:
                raise ValueError("a limit is a sell with a limit price and no stop price")
        elif self.stop_price is not None:
            raise ValueError("a market order has no stop price")
        if self.one_cancels_other is not None and (
            self.order_type != "limit" or self.one_cancels_other == self.client_order_id
        ):
            raise ValueError("only a limit sell is paired, and never with itself")


@dataclass(frozen=True, slots=True)
class VenueOrder:
    """A venue's view of an order at ``updated_at``."""

    client_order_id: str
    venue_order_id: str
    status: VenueStatus
    quantity: Decimal
    filled_quantity: Decimal
    reason: str | None
    updated_at: datetime

    def __post_init__(self) -> None:
        _positive("quantity", self.quantity)
        if not self.filled_quantity.is_finite() or self.filled_quantity < 0:
            raise ValueError("filled_quantity must be a finite decimal at or above zero")
        ensure_utc(self.updated_at)


@dataclass(frozen=True, slots=True)
class VenueFill:
    """One execution. ``venue_fill_id`` is unique and stable at the venue; ``fee`` is in
    the quote currency."""

    venue_fill_id: str
    client_order_id: str
    quantity: Decimal
    price: Decimal
    fee: Decimal
    liquidity: Liquidity
    filled_at: datetime

    def __post_init__(self) -> None:
        if not self.venue_fill_id:
            raise ValueError("a venue fill id is required")
        _positive("quantity", self.quantity)
        _positive("price", self.price)
        if not self.fee.is_finite() or self.fee < 0:
            raise ValueError("fee must be a finite decimal at or above zero")
        ensure_utc(self.filled_at)
