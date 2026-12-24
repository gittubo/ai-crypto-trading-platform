"""Whether an account's asset ledger explains every balance the venue reports (design §3.2,
§3.7; plan PH-4).

A pure function of what was read. For each asset, what the ledger says is there and what the
venue holds must be the same number: any difference is a finding, however small. Every sum is
exact, and one that could not be raises instead of rounding.

The ledger may be a moment behind the venue. A fill of an order of ours that is still
working is counted as if it were booked, from the venue's own report of it; the next sync
books it. Anything else the venue did that the ledger does not hold is not explained.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Context, Decimal, Inexact, InvalidOperation
from typing import Final, Literal

from app.execution.venue_reads import FillReport, OrderReport, Transfer

EXACT: Final = Context(prec=400, traps=[Inexact, InvalidOperation])
ZERO: Final = Decimal(0)

Reason = Literal[
    "unexplained_difference",
    "unmanaged_balance",
    "unknown_fill",
    "unknown_venue_order",
    "unmatched_transfer",
]
Scope = Literal["asset", "account"]


@dataclass(frozen=True)
class Leg:
    """What one side of a trade, or its fee, does to one asset."""

    source: Literal["fill", "fee"]
    cause: str
    asset: str
    amount: Decimal


def legs(fill: FillReport) -> tuple[Leg, ...]:
    """What a fill moves. ``asset_ledger_legs`` in the database says the same of a booked
    one."""
    base, quote = fill.instrument.split("-")
    sign = Decimal(1 if fill.side == "buy" else -1)
    notional = EXACT.multiply(fill.quantity, fill.price)
    moved = [
        Leg("fill", "trade", base, EXACT.multiply(sign, fill.quantity)),
        Leg("fill", "trade", quote, EXACT.multiply(-sign, notional)),
    ]
    if fill.fee != 0:
        cause = {quote: "quote_fee", base: "base_fee"}.get(fill.fee_asset, "third_asset_fee")
        moved.append(Leg("fee", cause, fill.fee_asset, EXACT.minus(fill.fee)))
    return tuple(moved)


def fill_ref(fill: FillReport) -> str:
    return f"fill:{fill.client_order_id or 'none'}:{fill.venue_fill_id}"


def transfer_ref(transfer: Transfer) -> str:
    return f"transfer:{transfer.venue_transfer_id}"


@dataclass(frozen=True)
class Evidence:
    """One consistent view of the venue and of the ledger."""

    observed: Mapping[str, Decimal]  # free plus locked
    expected: Mapping[str, Decimal]  # the ledger's sums
    unmanaged: Mapping[str, Decimal]  # the part of them that is not the platform's
    cash: frozenset[str]  # quote currencies, and what holds platform cash
    orders: Mapping[str, bool]  # ours, by client order id; true once closed and all booked
    booked: frozenset[tuple[str, str]]  # (client order id, venue fill id)
    classified: frozenset[str]  # venue refs the owner has already explained
    venue_fills: tuple[FillReport, ...]
    working: tuple[OrderReport, ...]
    transfers: tuple[Transfer, ...] = ()


@dataclass(frozen=True)
class Finding:
    reason: Reason
    scope: Scope
    key: str
    detail: str
    asset: str | None = None


@dataclass(frozen=True)
class AssetLine:
    asset: str
    expected: Decimal
    observed: Decimal
    unmanaged: Decimal
    unidentified: Decimal
    """The part of the difference that no unknown fill or unmatched transfer accounts for."""

    @property
    def difference(self) -> Decimal:
        return EXACT.subtract(self.observed, self.expected)


@dataclass(frozen=True)
class Assessment:
    lines: tuple[AssetLine, ...]
    findings: tuple[Finding, ...]
    unknown_fills: Mapping[str, FillReport] = field(default_factory=dict)  # by ref
    unmatched: Mapping[str, Transfer] = field(default_factory=dict)  # by ref

    @property
    def unbooked_assets(self) -> frozenset[str]:
        """What an unknown fill or an unmatched transfer moved, even if it no longer shows."""
        return frozenset(leg.asset for f in self.unknown_fills.values() for leg in legs(f)) | {
            t.asset for t in self.unmatched.values()
        }

    def line(self, asset: str) -> AssetLine:
        for line in self.lines:
            if line.asset == asset:
                return line
        return AssetLine(asset, ZERO, ZERO, ZERO, ZERO)


def assess(seen: Evidence) -> Assessment:
    """Every asset's line, and everything that is not explained."""
    expected = dict(seen.expected)
    unidentified: dict[str, Decimal] = {}

    def move(into: dict[str, Decimal], asset: str, amount: Decimal) -> None:
        into[asset] = EXACT.add(into.get(asset, ZERO), amount)

    unknown: dict[str, FillReport] = {}
    for fill in seen.venue_fills:
        cid = fill.client_order_id
        if cid is not None and (cid, fill.venue_fill_id) in seen.booked:
            continue
        if cid is not None and seen.orders.get(cid) is False:  # ours, and not settled
            for leg in legs(fill):
                move(expected, leg.asset, leg.amount)
        elif fill_ref(fill) not in seen.classified:
            unknown[fill_ref(fill)] = fill
    unmatched = {
        transfer_ref(t): t for t in seen.transfers if transfer_ref(t) not in seen.classified
    }
    for fill in unknown.values():
        for leg in legs(fill):
            move(unidentified, leg.asset, EXACT.minus(leg.amount))
    for transfer in unmatched.values():
        move(unidentified, transfer.asset, EXACT.minus(transfer.amount))

    lines = []
    findings: list[Finding] = []
    for asset in sorted({*expected, *seen.observed, *seen.unmanaged, *unidentified}):
        booked, held = expected.get(asset, ZERO), seen.observed.get(asset, ZERO)
        foreign = seen.unmanaged.get(asset, ZERO)
        difference = EXACT.subtract(held, booked)
        lines.append(
            AssetLine(
                asset,
                booked,
                held,
                foreign,
                EXACT.add(difference, unidentified.get(asset, ZERO)),
            )
        )
        scope: Scope = "account" if asset in seen.cash else "asset"
        if difference != 0:
            findings.append(
                Finding(
                    "unexplained_difference",
                    scope,
                    asset,
                    f"the ledger holds {booked:f} {asset}; the venue holds {held:f}",
                    asset,
                )
            )
        if foreign != 0:
            findings.append(
                Finding(
                    "unmanaged_balance",
                    scope,
                    asset,
                    f"{foreign:f} {asset} in the account is not the platform's",
                    asset,
                )
            )
    findings += [
        Finding(
            "unknown_fill",
            "account",
            ref,
            f"the venue reports a {f.side} of {f.quantity:f} {f.instrument} that is not in our "
            "books",
        )
        for ref, f in unknown.items()
    ]
    findings += [
        Finding(
            "unknown_venue_order",
            "account",
            f"order:{o.venue_order_id}",
            f"the venue is working a {o.side} of {o.quantity:f} {o.instrument} we never placed",
        )
        for o in seen.working
        if o.client_order_id not in seen.orders
    ]
    findings += [
        Finding(
            "unmatched_transfer",
            "account",
            ref,
            f"the venue reports a transfer of {t.amount:f} {t.asset} nobody has explained",
            t.asset,
        )
        for ref, t in unmatched.items()
    ]
    return Assessment(tuple(lines), tuple(findings), unknown, unmatched)
