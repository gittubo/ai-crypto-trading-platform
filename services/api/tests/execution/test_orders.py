"""Client order ids and the order state machine (ADR 0010 §3-4). Pure: no database."""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from app.execution.orders import (
    MAX_SUBMIT_ATTEMPTS,
    IllegalTransitionError,
    LocalOrder,
    ReconciliationMismatchError,
    apply_venue,
    begin_submit,
    cancel_unsent,
    client_order_id,
    filled_by,
    new_fills,
    not_at_venue,
    outcome_unknown,
    refused,
    state_of,
)
from app.execution.types import OrderRequest, OrderState, VenueFill, VenueOrder, VenueStatus

D = Decimal
S = OrderState
T0 = datetime(2026, 12, 11, 12, tzinfo=UTC)
CID = client_order_id("legacy", "decision", "ab" * 32)


def order(**over: object) -> LocalOrder:
    base = LocalOrder(client_order_id=CID, quantity=D(10), submit_attempts=1)
    return replace(base, **over)  # type: ignore[arg-type]


def venue(status: VenueStatus, filled: str = "0", at: int = 0, **over: object) -> VenueOrder:
    fields: dict[str, object] = {
        "client_order_id": CID,
        "venue_order_id": "v-1",
        "status": status,
        "quantity": D(10),
        "filled_quantity": D(filled),
        "reason": None,
        "updated_at": T0 + timedelta(seconds=at),
    }
    fields.update(over)
    return VenueOrder(**fields)  # type: ignore[arg-type]


def fill(fid: str, qty: str = "1", price: str = "100", cid: str = CID) -> VenueFill:
    return VenueFill(fid, cid, D(qty), D(price), D("0.6"), "taker", T0)


# -- client order ids -------------------------------------------------------------------


def test_client_order_ids_are_stable_uuids() -> None:
    # Pinned: a change to the namespace would give a placed order a second id.
    assert CID == "a84c690f-1f6c-58c6-918b-ac1ba6dbd8be"
    assert uuid.UUID(CID).version == 5
    assert len(CID) == 36
    assert client_order_id("legacy", "decision", "ab" * 32) == CID


def test_client_order_ids_differ_by_purpose_and_key() -> None:
    ids = {
        client_order_id("legacy", "decision", "k1"),
        client_order_id("legacy", "decision", "k2"),
        client_order_id("legacy", "stop", "k1"),
        client_order_id("legacy", "take_profit", "k1"),
    }
    assert len(ids) == 4


def test_client_order_id_needs_a_key() -> None:
    with pytest.raises(ValueError):
        client_order_id("legacy", "decision", "")


# -- sending ----------------------------------------------------------------------------


def test_a_send_is_counted_before_it_leaves() -> None:
    o = begin_submit(order(submit_attempts=0))
    assert (o.state, o.submit_attempts) == (S.PENDING_SUBMIT, 1)


def test_no_send_beyond_the_attempt_limit_or_from_another_state() -> None:
    with pytest.raises(IllegalTransitionError):
        begin_submit(order(submit_attempts=MAX_SUBMIT_ATTEMPTS))
    with pytest.raises(IllegalTransitionError):
        begin_submit(order(state=S.UNKNOWN))


def test_a_timeout_makes_a_sent_order_unknown() -> None:
    assert outcome_unknown(order()).state is S.UNKNOWN
    with pytest.raises(IllegalTransitionError):
        outcome_unknown(order(submit_attempts=0))
    with pytest.raises(IllegalTransitionError):
        outcome_unknown(order(state=S.OPEN))


def test_an_unknown_order_is_sent_again_only_after_the_venue_says_it_never_saw_it() -> None:
    unknown = order(state=S.UNKNOWN)
    retry = not_at_venue(unknown)
    assert (retry.state, retry.submit_attempts) == (S.PENDING_SUBMIT, 1)
    assert begin_submit(retry).submit_attempts == 2
    # Out of attempts: never placed, and never sent again.
    gave_up = not_at_venue(order(state=S.UNKNOWN, submit_attempts=MAX_SUBMIT_ATTEMPTS))
    assert (gave_up.state, gave_up.reason) == (S.REJECTED, "not_placed")
    with pytest.raises(IllegalTransitionError):
        begin_submit(gave_up)


def test_an_order_the_venue_accepted_cannot_vanish() -> None:
    for state in (S.OPEN, S.PARTIALLY_FILLED, S.FILLED, S.CANCELLED):
        with pytest.raises(ReconciliationMismatchError):
            not_at_venue(order(state=state))


def test_only_an_order_never_sent_can_be_withdrawn_locally() -> None:
    withdrawn = cancel_unsent(order(submit_attempts=0), "kill_switch")
    assert (withdrawn.state, withdrawn.reason) == (S.CANCELLED, "kill_switch")
    with pytest.raises(IllegalTransitionError):
        cancel_unsent(order(), "kill_switch")  # sent: only the venue knows
    with pytest.raises(IllegalTransitionError):
        cancel_unsent(order(state=S.UNKNOWN), "kill_switch")


def test_a_refused_send_rejects_the_order() -> None:
    rejected = refused(order(), "unknown instrument")
    assert (rejected.state, rejected.reason) == (S.REJECTED, "unknown instrument")
    assert rejected.submit_attempts == 1 and rejected.state.terminal


@pytest.mark.parametrize(
    "current",
    [
        order(submit_attempts=0),  # never sent: nothing to refuse
        order(state=S.UNKNOWN),  # the outcome is in doubt: look it up instead
        order(state=S.OPEN),  # accepted: the venue cannot refuse it afterwards
    ],
)
def test_only_a_sent_pending_order_can_be_refused(current: LocalOrder) -> None:
    with pytest.raises(IllegalTransitionError):
        refused(current, "x")


# -- venue snapshots --------------------------------------------------------------------


def test_the_venue_moves_an_order_forward() -> None:
    o = apply_venue(order(), venue("open", at=1))
    assert o.state is S.OPEN
    o = apply_venue(o, venue("open", "4", at=2))
    assert (o.state, o.filled_quantity) == (S.PARTIALLY_FILLED, D(4))
    o = apply_venue(o, venue("open", "7", at=3))
    assert (o.state, o.filled_quantity) == (S.PARTIALLY_FILLED, D(7))
    o = apply_venue(o, venue("filled", "10", at=4))
    assert (o.state, o.filled_quantity, o.venue_updated_at) == (
        S.FILLED,
        D(10),
        T0 + timedelta(seconds=4),
    )


def test_an_unknown_order_adopts_what_the_venue_says() -> None:
    o = apply_venue(order(state=S.UNKNOWN), venue("filled", "10", at=1))
    assert o.state is S.FILLED


def test_stale_and_repeated_snapshots_change_nothing() -> None:
    o = apply_venue(order(), venue("open", "4", at=5))
    assert apply_venue(o, venue("open", "0", at=1)) == o  # older: ignored
    assert apply_venue(o, venue("open", "4", at=5)) == o  # identical: no-op
    done = apply_venue(o, venue("filled", "10", at=9))
    assert apply_venue(done, venue("open", "4", at=5)) == done
    assert apply_venue(done, venue("filled", "10", at=9)) == done


def test_a_partial_fill_survives_cancellation_and_expiry() -> None:
    o = apply_venue(order(), venue("open", "3", at=1))
    assert apply_venue(o, venue("cancelled", "3", at=2)).filled_quantity == D(3)
    assert apply_venue(o, venue("expired", "3", at=2)).state is S.EXPIRED


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (venue("filled", "10", at=1), venue("cancelled", "10", at=2)),  # terminal changed
        (venue("cancelled", "2", at=1), venue("open", "2", at=2)),  # reopened
        (venue("open", "5", at=1), venue("open", "4", at=2)),  # fills undone
        (venue("open", "5", at=1), venue("cancelled", "4", at=2)),
    ],
)
def test_contradictions_are_mismatches(first: VenueOrder, second: VenueOrder) -> None:
    o = apply_venue(order(), first)
    with pytest.raises(ReconciliationMismatchError):
        apply_venue(o, second)


@pytest.mark.parametrize(
    "snapshot",
    [
        venue("open", "10"),  # open yet fully filled
        venue("filled", "9"),  # filled with less than the quantity
        venue("rejected", "1"),  # rejected with fills
        venue("open", "11"),  # more than the quantity
        venue("open", client_order_id="other"),
        venue("open", quantity=D(9)),
    ],
)
def test_impossible_snapshots_are_mismatches(snapshot: VenueOrder) -> None:
    with pytest.raises(ReconciliationMismatchError):
        apply_venue(order(), snapshot)


def test_the_venue_cannot_have_an_order_that_was_never_sent() -> None:
    with pytest.raises(ReconciliationMismatchError):
        apply_venue(order(submit_attempts=0), venue("open"))


def test_an_accepted_order_cannot_be_rejected_afterwards() -> None:
    o = apply_venue(order(), venue("open", at=1))
    with pytest.raises(IllegalTransitionError):
        apply_venue(o, venue("rejected", at=2))


def test_state_of_reads_each_status() -> None:
    assert state_of(venue("open")) is S.OPEN
    assert state_of(venue("open", "1")) is S.PARTIALLY_FILLED
    assert state_of(venue("filled", "10")) is S.FILLED
    assert state_of(venue("cancelled", "2")) is S.CANCELLED
    assert state_of(venue("expired")) is S.EXPIRED
    assert state_of(venue("rejected")) is S.REJECTED


# -- fills ------------------------------------------------------------------------------


def test_repeated_fills_are_counted_once() -> None:
    a, b = fill("f1"), fill("f2", "2")
    added = new_fills(order(), {"f1": a}, [a, b, b])
    assert added == [b]
    assert filled_by([a, *added]) == D(3)


def test_a_changed_or_foreign_fill_is_a_mismatch() -> None:
    with pytest.raises(ReconciliationMismatchError):
        new_fills(order(), {"f1": fill("f1")}, [fill("f1", price="101")])
    with pytest.raises(ReconciliationMismatchError):
        new_fills(order(), {}, [fill("f1"), fill("f1", qty="2")])
    with pytest.raises(ReconciliationMismatchError):
        new_fills(order(), {}, [fill("f9", cid="someone-else")])


# -- requests ---------------------------------------------------------------------------


OTHER = "6f1c2b9e-0000-5000-8000-000000000001"


def request(**over: object) -> OrderRequest:
    fields: dict[str, object] = {
        "client_order_id": CID,
        "instrument": "BTC-USD",
        "side": "buy",
        "order_type": "market",
        "quantity": D(1),
        "limit_price": D(101),
        "stop_price": None,
        "not_before": T0,
        "expires_at": T0 + timedelta(hours=1),
    }
    fields.update(over)
    return OrderRequest(**fields)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "over",
    [
        {"client_order_id": ""},
        {"quantity": D(0)},
        {"quantity": D("NaN")},
        {"limit_price": D(-1)},
        {"expires_at": T0},
        {"not_before": datetime(2026, 12, 11, 12)},  # noqa: DTZ001 - naive on purpose
        {"order_type": "stop", "side": "sell", "limit_price": None},  # no stop price
        {"order_type": "stop", "side": "buy", "limit_price": None, "stop_price": D(90)},
        {"order_type": "limit", "side": "buy"},  # long-only: limits are sells
        {"order_type": "limit", "side": "sell", "stop_price": D(90)},
        {"stop_price": D(90)},  # a market order has no stop
        {"one_cancels_other": OTHER},  # only a take-profit limit is paired
        {"order_type": "stop", "side": "sell", "limit_price": None, "stop_price": D(90)}
        | {"one_cancels_other": OTHER},
        {"order_type": "limit", "side": "sell", "one_cancels_other": CID},  # not with itself
    ],
)
def test_malformed_requests_are_refused(over: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        request(**over)


def test_well_formed_requests() -> None:
    request()
    request(order_type="stop", side="sell", limit_price=None, stop_price=D(90))
    request(order_type="limit", side="sell", limit_price=D(120), expires_at=None)
    request(order_type="limit", side="sell", limit_price=D(120), one_cancels_other=OTHER)


# -- property: any delivery order of a true history ends at its newest snapshot ----------


@st.composite
def history(draw: st.DrawFn) -> list[VenueOrder]:
    steps = draw(st.lists(st.integers(1, 4), max_size=4))
    filled, snaps = 0, [venue("open", "0", at=0)]
    for step in steps:
        if filled + step >= 10:
            break
        filled += step
        snaps.append(venue("open", str(filled), at=len(snaps)))
    ends: list[VenueStatus | None] = ["filled", "cancelled", "expired", None]
    end = draw(st.sampled_from(ends))
    if end == "filled":
        snaps.append(venue("filled", "10", at=len(snaps)))
    elif end is not None:
        snaps.append(venue(end, str(filled), at=len(snaps)))
    return snaps


@settings(max_examples=300, deadline=None)
@given(data=st.data(), snaps=history())
def test_any_delivery_order_with_duplicates_ends_at_the_newest(
    data: st.DataObject, snaps: list[VenueOrder]
) -> None:
    delivered = data.draw(st.lists(st.sampled_from(snaps), min_size=1, max_size=12))
    o = order()
    for snap in delivered:
        o = apply_venue(o, snap)
    newest = max(delivered, key=lambda s: s.updated_at)
    assert (o.state, o.filled_quantity) == (state_of(newest), newest.filled_quantity)
