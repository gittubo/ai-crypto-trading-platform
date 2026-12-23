"""Client order ids and the order state machine (ADR 0010 §3-4). Pure: no I/O.

The venue is authoritative. Local state only ever moves to what a venue snapshot says,
and only forward:

* a snapshot older than the last one applied is ignored (out-of-order delivery);
* an identical one is a no-op (duplicate delivery);
* one that contradicts a terminal state, undoes fills or is impossible in itself raises
  ``ReconciliationMismatchError``, which slice D turns into an alert and a halt.

A send whose outcome is unknown is never retried blind: the order becomes ``unknown`` and
may be sent again, with the same client order id, only once the venue says it has never
seen it.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal
from typing import Final, Literal

from app.core import account_ids
from app.execution.types import OrderState, VenueFill, VenueOrder

MAX_SUBMIT_ATTEMPTS: Final = 3

# Fixed forever: changing it would give an already-placed order a second id.
CLIENT_ORDER_NAMESPACE: Final = uuid.uuid5(
    uuid.NAMESPACE_URL, "ai-crypto-trading-platform/execution/client-order-id/v1"
)

Purpose = Literal["decision", "stop", "take_profit"]

S = OrderState
ALLOWED: Final[Mapping[OrderState, frozenset[OrderState]]] = {
    S.PENDING_SUBMIT: frozenset(
        {S.UNKNOWN, S.OPEN, S.PARTIALLY_FILLED, S.FILLED, S.CANCELLED, S.REJECTED, S.EXPIRED}
    ),
    S.UNKNOWN: frozenset(
        {S.PENDING_SUBMIT, S.OPEN, S.PARTIALLY_FILLED, S.FILLED, S.CANCELLED, S.REJECTED}
        | {S.EXPIRED}
    ),
    S.OPEN: frozenset({S.PARTIALLY_FILLED, S.FILLED, S.CANCELLED, S.EXPIRED}),
    S.PARTIALLY_FILLED: frozenset({S.PARTIALLY_FILLED, S.FILLED, S.CANCELLED, S.EXPIRED}),
    S.FILLED: frozenset(),
    S.CANCELLED: frozenset(),
    S.REJECTED: frozenset(),
    S.EXPIRED: frozenset(),
}


class IllegalTransitionError(Exception):
    """The state machine does not allow this step."""


class ReconciliationMismatchError(Exception):
    """Local and venue state disagree in a way no ordering of events explains."""


def client_order_id(account_id: str, purpose: Purpose, key: str) -> str:
    """The one id an order of the account for ``purpose`` and ``key`` can ever have: the
    decision key for a decision's order, the position's key for its stop or take profit.

    Each account has a namespace of its own (D-A14). The legacy account's is the first one,
    unchanged, so an order it already placed keeps its id (plan M9)."""
    if not key:
        raise ValueError("a key is required")
    namespace = (
        CLIENT_ORDER_NAMESPACE
        if account_id == account_ids.LEGACY
        else uuid.uuid5(CLIENT_ORDER_NAMESPACE, f"account:{account_id}")
    )
    return str(uuid.uuid5(namespace, f"{purpose}:{key}"))


@dataclass(frozen=True, slots=True)
class LocalOrder:
    """The local projection of one order."""

    client_order_id: str
    quantity: Decimal
    state: OrderState = OrderState.PENDING_SUBMIT
    filled_quantity: Decimal = Decimal(0)
    submit_attempts: int = 0
    venue_updated_at: datetime | None = None
    reason: str | None = None


def begin_submit(order: LocalOrder) -> LocalOrder:
    """Count a send, to be recorded before the request leaves. Only a pending order with
    attempts left may be sent."""
    if order.state is not S.PENDING_SUBMIT:
        raise IllegalTransitionError(f"cannot send an order that is {order.state.value}")
    if order.submit_attempts >= MAX_SUBMIT_ATTEMPTS:
        raise IllegalTransitionError("no submit attempts left")
    return replace(order, submit_attempts=order.submit_attempts + 1)


def outcome_unknown(order: LocalOrder) -> LocalOrder:
    """A send timed out or the connection dropped: reconcile before anything else."""
    if order.state is not S.PENDING_SUBMIT or order.submit_attempts == 0:
        raise IllegalTransitionError("only a sent, pending order can have an unknown outcome")
    return replace(order, state=S.UNKNOWN)


def not_at_venue(order: LocalOrder) -> LocalOrder:
    """The venue's lookup found no order with this id. It may be sent again, with the same
    id, while attempts remain; after that it is rejected as never placed."""
    if order.state not in (S.PENDING_SUBMIT, S.UNKNOWN):
        raise ReconciliationMismatchError(
            f"the venue has no record of an order that is {order.state.value}"
        )
    if order.submit_attempts >= MAX_SUBMIT_ATTEMPTS:
        return replace(order, state=S.REJECTED, reason="not_placed")
    return replace(order, state=S.PENDING_SUBMIT)


def never_placed(order: LocalOrder) -> LocalOrder:
    """Give up an order that was sent and that the venue's lookup has not found, when it may
    not be sent again (its account's entries are paused). The ending is the one an order out
    of attempts has."""
    if order.state is not S.PENDING_SUBMIT or order.submit_attempts == 0:
        raise IllegalTransitionError("only a sent order the venue does not know is given up")
    return replace(order, state=S.REJECTED, reason="not_placed")


def refused(order: LocalOrder, reason: str) -> LocalOrder:
    """The venue answered a send with an outright refusal: no order exists there."""
    if order.state is not S.PENDING_SUBMIT or order.submit_attempts == 0:
        raise IllegalTransitionError("only a sent, pending order can be refused")
    return replace(order, state=S.REJECTED, reason=reason)


def cancel_unsent(order: LocalOrder, reason: str) -> LocalOrder:
    """Withdraw an order that was recorded but never sent (e.g. the kill switch engaged in
    between). Once sent, only the venue can say what became of it."""
    if order.state is not S.PENDING_SUBMIT or order.submit_attempts != 0:
        raise IllegalTransitionError("only an order never sent can be withdrawn locally")
    return replace(order, state=S.CANCELLED, reason=reason)


def state_of(venue: VenueOrder) -> OrderState:
    """The local state a venue snapshot means, or a mismatch if it is impossible."""
    filled, quantity = venue.filled_quantity, venue.quantity
    if filled > quantity:
        raise ReconciliationMismatchError(f"filled {filled} exceeds the quantity {quantity}")
    if venue.status == "open":
        if filled == quantity:
            raise ReconciliationMismatchError("the venue reports a fully filled order as open")
        return S.PARTIALLY_FILLED if filled > 0 else S.OPEN
    if venue.status == "filled":
        if filled != quantity:
            raise ReconciliationMismatchError(f"reported filled with {filled} of {quantity}")
        return S.FILLED
    if venue.status == "rejected":
        if filled != 0:
            raise ReconciliationMismatchError("the venue reports a rejected order with fills")
        return S.REJECTED
    return S.CANCELLED if venue.status == "cancelled" else S.EXPIRED


def apply_venue(order: LocalOrder, venue: VenueOrder) -> LocalOrder:
    """Move ``order`` to what ``venue`` says, ignoring stale and repeated snapshots."""
    if venue.client_order_id != order.client_order_id:
        raise ReconciliationMismatchError("the snapshot is for another order")
    if venue.quantity != order.quantity:
        raise ReconciliationMismatchError(
            f"the venue has quantity {venue.quantity}, local has {order.quantity}"
        )
    if order.venue_updated_at is not None and venue.updated_at < order.venue_updated_at:
        return order
    target = state_of(venue)
    filled = venue.filled_quantity
    if filled < order.filled_quantity:
        raise ReconciliationMismatchError(
            f"the venue reports {filled} filled after {order.filled_quantity} was recorded"
        )
    if target is order.state and filled == order.filled_quantity:
        return replace(order, venue_updated_at=venue.updated_at)
    if order.state.terminal:
        raise ReconciliationMismatchError(
            f"the order is {order.state.value} locally but {target.value} at the venue"
        )
    if order.submit_attempts == 0:
        raise ReconciliationMismatchError("the venue has an order that was never sent")
    if target not in ALLOWED[order.state]:
        raise IllegalTransitionError(f"{order.state.value} cannot become {target.value}")
    return replace(
        order,
        state=target,
        filled_quantity=filled,
        venue_updated_at=venue.updated_at,
        reason=venue.reason,
    )


def new_fills(
    order: LocalOrder, known: Mapping[str, VenueFill], reported: Iterable[VenueFill]
) -> list[VenueFill]:
    """The reported fills not yet known, in order. A repeat is skipped; the same venue fill
    id with different content, or a fill for another order, is a mismatch."""
    added: dict[str, VenueFill] = {}
    for fill in reported:
        if fill.client_order_id != order.client_order_id:
            raise ReconciliationMismatchError("a fill for another order was reported")
        seen = known.get(fill.venue_fill_id) or added.get(fill.venue_fill_id)
        if seen is None:
            added[fill.venue_fill_id] = fill
        elif seen != fill:
            raise ReconciliationMismatchError(f"fill {fill.venue_fill_id} changed at the venue")
    return list(added.values())


def filled_by(fills: Iterable[VenueFill]) -> Decimal:
    return sum((f.quantity for f in fills), Decimal(0))
