"""Position sizing for a long spot entry (ADR 0009 §5).

Pure and deterministic: no database, clock or model. The quantity comes only from the
trusted account state, the owner's policy and the venue's rules. Nothing an intent proposes
about size is read: only its entry price, stop distance and assumed costs.

Each limit gives a cap on quantity. The quantity is the smallest cap, rounded *down* to the
venue's size increment. Divisions round toward zero and every other step is exact, so the
rounded quantity never breaks a limit. The property tests check that with exact fractions.

Prices used are deliberately adverse:
- ``entry_price`` should be the intent's worst acceptable price;
- the stop is re-measured from that price, as execution does from the fill;
- the risk of a stopped trade includes the round-trip costs;
- the cash a buy needs includes the entry side of those costs.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_FLOOR, Context, Decimal, localcontext
from typing import Final, Literal

from app.market_data.types import InstrumentRules
from app.risk.account import AccountState
from app.risk.policy import RiskPolicy

Limit = Literal[
    "risk_per_trade",  # max_risk_per_trade_pct of equity
    "open_risk",  # what is left of max_open_risk_pct after open positions
    "position_notional_pct",  # max_position_notional_pct of equity
    "position_notional",  # max_position_notional
    "asset_exposure",  # what is left of max_asset_exposure_pct in the base asset
    "cash",  # no leverage: the buy and its entry cost must fit in cash
    "allocation",  # what is left of the strategy version's own capital (ADR 0009 §5a)
    "version_risk_per_trade",  # max_risk_per_trade_pct of the version's capital base
    "version_position_notional_pct",  # max_position_notional_pct of that base
    "version_open_risk",  # what is left of max_open_risk_pct of that base (ADR 0009 §5c)
    "version_asset_exposure",  # what is left of max_asset_exposure_pct of that base
]
LIMITS: Final[tuple[Limit, ...]] = (
    "risk_per_trade",
    "open_risk",
    "position_notional_pct",
    "position_notional",
    "asset_exposure",
    "cash",
    "allocation",
    "version_risk_per_trade",
    "version_position_notional_pct",
    "version_open_risk",
    "version_asset_exposure",
)
Refusal = Literal[
    "currency_mismatch",
    "trading_disabled",
    "no_equity",
    "no_allocation",  # the owner has not allocated capital to the strategy version
    "no_capacity",  # a limit leaves no room at all
    "below_size_increment",  # room for less than one size increment
    "below_min_notional",
]

# Enough digits that sums and products of bounded inputs are exact; only divisions round,
# and they round toward zero.
_CONTEXT: Final = Context(prec=100, rounding=ROUND_FLOOR)
_ZERO: Final = Decimal(0)


@dataclass(frozen=True)
class SizingInput:
    instrument: str
    entry_price: Decimal  # the worst price execution may accept
    stop_distance_pct: Decimal  # below the entry, 0 < d < 100
    round_trip_bps: Decimal  # fees, spread and slippage, both sides

    def __post_init__(self) -> None:
        if self.entry_price <= 0:
            raise ValueError("entry_price must be positive")
        if not 0 < self.stop_distance_pct < 100:
            raise ValueError("stop_distance_pct must be between 0 and 100")
        if self.round_trip_bps < 0:
            raise ValueError("round_trip_bps may not be negative")


@dataclass(frozen=True)
class Sized:
    quantity: Decimal
    notional: Decimal  # quantity at the entry price
    risk_amount: Decimal  # lost, with costs, if the stop is hit
    cash_required: Decimal  # notional plus the entry side of the costs
    binding: Limit  # the limit that set the quantity
    caps: dict[Limit, Decimal]  # every limit's cap on quantity, before rounding


@dataclass(frozen=True)
class Unsized:
    reason: Refusal
    detail: str
    caps: dict[Limit, Decimal]


@dataclass(frozen=True)
class Reserved:
    """Capacity held by approved entries not yet filled (slice D). They are not positions
    yet, but they will be, so they count against the room the limits leave."""

    open_risk: Decimal = _ZERO
    cash: Decimal = _ZERO
    exposure: tuple[tuple[str, Decimal], ...] = ()  # (base asset, notional)

    def exposure_in(self, base_asset: str) -> Decimal:
        return sum((n for asset, n in self.exposure if asset == base_asset), _ZERO)


NOTHING_RESERVED: Final = Reserved()


@dataclass(frozen=True)
class VersionBook:
    """The strategy version's own capital and commitments (ADR 0009 §5b, §5c). The policy's
    percentages apply to ``base`` as well as to the account's equity, so one version can
    never use more of the account's risk or exposure than its own capital supports.

    ``open_risk`` and ``exposure`` come from the version's own open positions at the
    account's marks; ``reserved`` from its own approved entries still pending (no order
    yet, or an order not yet terminal and fully booked)."""

    base: Decimal  # min(allocation, version cash + its holdings at marks)
    open_risk: Decimal = _ZERO
    exposure: tuple[tuple[str, Decimal], ...] = ()  # (base asset, value at the mark)
    reserved: Reserved = NOTHING_RESERVED

    def exposure_in(self, base_asset: str) -> Decimal:
        return sum((v for asset, v in self.exposure if asset == base_asset), _ZERO)


def unit_risk(entry_price: Decimal, stop_distance_pct: Decimal, round_trip_bps: Decimal) -> Decimal:
    """Loss per unit if the stop is hit, round-trip costs included."""
    with localcontext(_CONTEXT):
        return entry_price * stop_distance_pct / 100 + entry_price * round_trip_bps / 10000


def unit_cash(entry_price: Decimal, round_trip_bps: Decimal) -> Decimal:
    """Cash per unit bought: the price plus the entry side of the costs."""
    with localcontext(_CONTEXT):
        return entry_price + entry_price * round_trip_bps / 20000


def size_long(
    policy: RiskPolicy,
    account: AccountState,
    rules: InstrumentRules,
    request: SizingInput,
    reserved: Reserved = NOTHING_RESERVED,
    *,
    allocation_room: Decimal | None,
    version: VersionBook | None,
) -> Sized | Unsized:
    """``allocation_room`` is the version's cash less its pending entries' cash
    (``allocations.VersionCapital``), or None when the version has no allocation: then
    nothing is opened. It is required, so no caller can forget the cap.

    ``version`` is the version's own book (``VersionBook``): its capital base, the smaller
    of its allocation and its equity at the account's marks (ADR 0009 §5b), and what it
    already holds and has pending. Every percentage limit applies to that base as well as
    to the account (§5c), so a small allocation is never sized as if it owned the whole
    account's equity, and the versions together still fit the account's limits. None
    means no allocation."""
    quote = request.instrument.split("-")[1]
    if not quote == account.quote_currency == policy.quote_currency:
        return Unsized(
            "currency_mismatch",
            f"instrument in {quote}, account in {account.quote_currency}, "
            f"policy in {policy.quote_currency}",
            {},
        )
    if not rules.trading_enabled:
        return Unsized("trading_disabled", f"the venue has disabled {request.instrument}", {})
    equity = account.equity
    if equity <= 0:
        return Unsized("no_equity", "the account has no equity", {})
    if allocation_room is None or version is None:
        return Unsized("no_allocation", "the strategy version has no capital allocated", {})

    price = request.entry_price
    base = request.instrument.split("-")[0]
    with localcontext(_CONTEXT):
        risk_unit = unit_risk(price, request.stop_distance_pct, request.round_trip_bps)
        cash_unit = unit_cash(price, request.round_trip_bps)
        rooms: dict[Limit, Decimal] = {
            "risk_per_trade": equity * policy.max_risk_per_trade_pct / 100,
            "open_risk": equity * policy.max_open_risk_pct / 100
            - account.open_risk
            - reserved.open_risk,
            "position_notional_pct": equity * policy.max_position_notional_pct / 100,
            "position_notional": policy.max_position_notional,
            "asset_exposure": equity * policy.max_asset_exposure_pct / 100
            - account.exposure(base)
            - reserved.exposure_in(base),
            "cash": account.cash - reserved.cash,
            "allocation": allocation_room,
            "version_risk_per_trade": version.base * policy.max_risk_per_trade_pct / 100,
            "version_position_notional_pct": version.base * policy.max_position_notional_pct / 100,
            "version_open_risk": version.base * policy.max_open_risk_pct / 100
            - version.open_risk
            - version.reserved.open_risk,
            "version_asset_exposure": version.base * policy.max_asset_exposure_pct / 100
            - version.exposure_in(base)
            - version.reserved.exposure_in(base),
        }
        per_unit: dict[Limit, Decimal] = {
            "risk_per_trade": risk_unit,
            "open_risk": risk_unit,
            "position_notional_pct": price,
            "position_notional": price,
            "asset_exposure": price,
            "cash": cash_unit,
            "allocation": cash_unit,
            "version_risk_per_trade": risk_unit,
            "version_position_notional_pct": price,
            "version_open_risk": risk_unit,
            "version_asset_exposure": price,
        }
        caps: dict[Limit, Decimal] = {
            limit: max(rooms[limit], _ZERO) / per_unit[limit] for limit in LIMITS
        }
        binding = min(LIMITS, key=lambda limit: caps[limit])  # first listed wins a tie
        raw = caps[binding]
        if raw <= 0:
            return Unsized("no_capacity", f"{binding} leaves no room", caps)
        increment = rules.size_increment
        quantity = (raw / increment).to_integral_value(rounding=ROUND_FLOOR) * increment
        if quantity <= 0:
            return Unsized(
                "below_size_increment",
                f"{binding} allows {raw:f}, less than one increment of {increment:f}",
                caps,
            )
        notional = quantity * price
        if rules.min_notional is not None and notional < rules.min_notional:
            return Unsized(
                "below_min_notional",
                f"{notional:f} is below the venue minimum of {rules.min_notional:f}",
                caps,
            )
        return Sized(
            quantity=quantity,
            notional=notional,
            risk_amount=quantity * risk_unit,
            cash_required=quantity * cash_unit,
            binding=binding,
            caps=caps,
        )
