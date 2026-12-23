"""What a venue is asked about an account, and how it answers (design §2.1; plan PH-1).

These reads are apart from ``ExecutionAdapter`` on purpose. The executor and the reconciler
keep using that interface unchanged; a later milestone moves each of them here explicitly.

* Every read that depends on an account takes it, with no default (D-A7). A venue refuses
  an account it does not know.
* Every answer carries the venue's time and the time it was received, separately.
* What a venue cannot say is an error, never a zero or an empty list: a caller must not be
  able to mistake "not reported" for "none".
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Final, Protocol

from app.execution.capabilities import Capabilities
from app.execution.types import Liquidity, OrderType, Side, VenueStatus


@dataclass(frozen=True, slots=True)
class VenueAccount:
    """An account at a venue. A type of its own, so an order id cannot stand in for one."""

    name: str


LEGACY_ACCOUNT: Final = VenueAccount("legacy")


class UnknownVenueAccountError(LookupError):
    """The venue has no such account."""


class BalanceNotReportedError(LookupError):
    """The venue did not report this asset. Its balance is unknown, not zero."""


class TransfersNotReadableError(Exception):
    """This venue does not expose deposits and withdrawals."""


class InconsistentVenueError(Exception):
    """The venue's own records contradict each other; nothing may be concluded from them."""


class VenueCondition(StrEnum):
    NORMAL = "normal"
    CANCEL_ONLY = "cancel_only"
    OFFLINE = "offline"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class Reading[T]:
    """An answer, the venue's time for it, and when it arrived here."""

    value: T
    venue_time: datetime
    received_at: datetime


@dataclass(frozen=True, slots=True)
class AssetBalance:
    asset: str
    free: Decimal
    locked: Decimal

    @property
    def total(self) -> Decimal:
        return self.free + self.locked


@dataclass(frozen=True, slots=True)
class Balances:
    """``complete`` is true only if the venue gives every asset the account holds.
    ``unreported`` names the ones known to be missing: assets the account has dealt in. It
    can be empty while the answer is still incomplete, before the first order for one."""

    by_asset: Mapping[str, AssetBalance]
    unreported: frozenset[str]
    complete: bool

    def of(self, asset: str) -> AssetBalance:
        found = self.by_asset.get(asset)
        if found is None:
            raise BalanceNotReportedError(f"the venue did not report a balance for {asset}")
        return found


@dataclass(frozen=True, slots=True)
class OrderReport:
    """An order as the venue holds it. ``client_order_id`` is ``None`` for one the platform
    did not send. ``linked_to`` is the client order id of the stop it is paired with."""

    client_order_id: str | None
    venue_order_id: str
    instrument: str
    side: Side
    order_type: OrderType
    quantity: Decimal
    filled_quantity: Decimal
    status: VenueStatus
    limit_price: Decimal | None
    stop_price: Decimal | None
    linked_to: str | None
    reserved: Decimal | None
    """What it reserves, in the asset it would spend; ``None`` if the venue does not say."""
    reason: str | None
    created_at: datetime
    updated_at: datetime

    @property
    def remaining(self) -> Decimal:
        return self.quantity - self.filled_quantity


@dataclass(frozen=True, slots=True)
class FillReport:
    """One execution, with the asset its fee was taken in."""

    venue_fill_id: str
    client_order_id: str | None
    instrument: str
    side: Side
    quantity: Decimal
    price: Decimal
    fee: Decimal
    fee_asset: str
    liquidity: Liquidity
    filled_at: datetime


@dataclass(frozen=True, slots=True)
class ClosedOrder:
    order: OrderReport
    fills: tuple[FillReport, ...]


@dataclass(frozen=True, slots=True)
class Transfer:
    """A deposit (positive) or withdrawal (negative)."""

    venue_transfer_id: str
    asset: str
    amount: Decimal
    at: datetime


class VenueReads(Protocol):
    @property
    def capabilities(self) -> Capabilities: ...

    async def balances(self, account: VenueAccount) -> Reading[Balances]: ...

    async def open_orders(self, account: VenueAccount) -> Reading[tuple[OrderReport, ...]]:
        """Every order being worked, ours or not."""
        ...

    async def lookup(
        self, account: VenueAccount, client_order_id: str
    ) -> Reading[OrderReport | None]:
        """The order in any state, closed included, or ``None`` if the venue has none."""
        ...

    async def order_history(
        self, account: VenueAccount, since: datetime
    ) -> Reading[tuple[ClosedOrder, ...]]:
        """Orders closed at or after ``since``, with all their fills, oldest first. An open
        order is not here, even partly filled.

        A venue may show an order a little after the time it closed. A caller that reads on
        from where it stopped must overlap the reads and drop what it has already seen."""
        ...

    async def fills(
        self, account: VenueAccount, client_order_id: str
    ) -> Reading[tuple[FillReport, ...]]: ...

    async def transfers(
        self, account: VenueAccount, since: datetime
    ) -> Reading[tuple[Transfer, ...]]:
        """Raises ``TransfersNotReadableError`` where the venue does not expose them."""
        ...

    async def server_time(self) -> Reading[datetime]: ...

    async def venue_status(self) -> Reading[VenueCondition]: ...
