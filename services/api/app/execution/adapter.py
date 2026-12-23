"""The venue-neutral execution adapter (ADR 0010 §2) and the paper-only guard.

Everything specific to a venue stays behind ``ExecutionAdapter``. In M7 the only
implementation is the paper venue; no live adapter exists, and ``require_paper`` refuses
one anyway, before every order.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Protocol

from app.core.safety import LiveTradingDisabledError, TradingMode, require_live_trading_permitted
from app.execution.types import OrderRequest, VenueFill, VenueOrder


class OrderOutcomeUnknownError(Exception):
    """The venue may or may not have the order (timeout, dropped connection). Nothing is
    sent again for it until ``lookup`` has answered."""


class OrderRefusedError(Exception):
    """The venue refused the request outright; no order exists. ``code`` is the venue's own
    reason, where it gave one; the venue's capabilities map it to a category."""

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        self.code = code


class ExecutionAdapter(Protocol):
    @property
    def name(self) -> str: ...

    @property
    def account_id(self) -> str:
        """The one account this adapter trades for. Everything it places, finds, cancels or
        reports is that account's (D-A7), as with an exchange key of a sub-account."""
        ...

    @property
    def live(self) -> bool:
        """True if orders reach a real market. Always False in this build."""
        ...

    async def place(self, request: OrderRequest) -> VenueOrder:
        """Idempotent on ``client_order_id``: a repeat returns the first order."""
        ...

    async def lookup(self, client_order_id: str) -> VenueOrder | None:
        """The venue's view of the order, or None if it never received it."""
        ...

    async def cancel(self, client_order_id: str) -> VenueOrder:
        """Cancel what is left; fills already made stay."""
        ...

    async def fills(self, client_order_id: str) -> list[VenueFill]:
        """Every fill of the order, each with a unique, stable venue fill id."""
        ...

    async def open_orders(self) -> list[VenueOrder]:
        """Every order the venue is still working for the account, ours or not
        (reconciliation, slice D)."""
        ...

    async def holdings(self) -> dict[str, Decimal]:
        """The base-asset quantity the venue holds for the account, per instrument traded: what its
        fills bought less what they sold. Instruments at zero may be left out."""
        ...


def require_paper(adapter: ExecutionAdapter, mode: TradingMode) -> None:
    """Called before every order. Fails closed unless the mode is paper and the adapter is
    not live. A live adapter also goes through the live gate, which always raises in this
    build, and is refused even if that gate ever passes: M7 executes on paper only."""
    if adapter.live:
        require_live_trading_permitted(mode)
        raise LiveTradingDisabledError(f"adapter {adapter.name!r} is live; M7 trades on paper")
    if mode is not TradingMode.PAPER:
        raise LiveTradingDisabledError(f"orders are sent only in paper mode, not {mode.value!r}")
