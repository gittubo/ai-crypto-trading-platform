"""The asset identity as a pure function (design §3.2; T1, T2, T9 and the sums behind them)."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal, Inexact
from typing import Any

import pytest

from app.execution.ledger_identity import EXACT, Evidence, Finding, assess, fill_ref, legs
from app.execution.venue_reads import FillReport, OrderReport, Transfer

AT = datetime(2026, 12, 24, tzinfo=UTC)
ONE_UNIT = Decimal("0.00000001")
D = Decimal


def fill(n: int = 1, instrument: str = "ETH-USDT", side: str = "buy", **over: Any) -> FillReport:
    fields: dict[str, Any] = {
        "venue_fill_id": f"f{n}",
        "client_order_id": "c1",
        "instrument": instrument,
        "side": side,
        "quantity": D("0.12345678"),
        "price": D("3333.33"),
        "fee": D("0.01"),
        "fee_asset": instrument.split("-")[1],
        "liquidity": "taker",
        "filled_at": AT,
    } | over
    return FillReport(**fields)


def moved(fills: list[FillReport], start: dict[str, Decimal]) -> dict[str, Decimal]:
    """Balances after ``fills``, worked out here without the module's own ``legs``."""
    held = dict(start)
    for f in fills:
        base, quote = f.instrument.split("-")
        sign = 1 if f.side == "buy" else -1
        changes = (base, sign * f.quantity), (quote, -sign * f.quantity * f.price)
        for asset, change in (*changes, (f.fee_asset, -f.fee)):
            held[asset] = held.get(asset, D(0)) + change
    return held


def seen(**over: Any) -> Evidence:
    fields: dict[str, Any] = {
        "observed": {},
        "expected": {},
        "unmanaged": {},
        "cash": frozenset({"USDT"}),
        "orders": {"c1": False},
        "booked": frozenset(),
        "classified": frozenset(),
        "venue_fills": (),
        "working": (),
    } | over
    return Evidence(**fields)


def keys(found: tuple[Finding, ...]) -> set[tuple[str, str, str]]:
    return {(f.reason, f.scope, f.key) for f in found}


# Shared quote (ETH-USDT, BTC-USDT), shared base (ETH-USDT, ETH-BTC), quote and base fees.
START = {"USDT": D(10_000), "BTC": D(2)}
FIXTURE = [
    fill(1, "ETH-USDT"),
    fill(2, "BTC-USDT", quantity=D("0.03"), price=D("60000.01"), fee=D("1.8")),
    fill(3, "ETH-BTC", quantity=D("1.5"), price=D("0.05123"), fee_asset="ETH", fee=D("0.0015")),
    fill(4, "ETH-USDT", "sell", quantity=D("0.5"), fee_asset="USDT"),
]


def test_the_identity_is_exact_with_shared_assets_and_either_fee() -> None:
    """T1: a deposit and a withdrawal are in the ledger's sums and in the venue's balance."""
    funded = START | {"USDT": START["USDT"] + D("250.5") - D("99.99")}
    after = moved(FIXTURE, funded)
    booked = frozenset(("c1", f.venue_fill_id) for f in FIXTURE)
    result = assess(seen(observed=after, expected=after, venue_fills=tuple(FIXTURE), booked=booked))
    assert result.findings == ()
    # The same if none of the fills is booked yet: they are of a working order of ours.
    result = assess(seen(observed=after, expected=funded, venue_fills=tuple(FIXTURE)))
    assert result.findings == ()
    assert {line.asset: line.expected for line in result.lines} == after


@pytest.mark.parametrize("asset", ["ETH", "BTC", "USDT"])
@pytest.mark.parametrize("unit", [ONE_UNIT, -ONE_UNIT, D("1e-24")])
def test_the_smallest_difference_in_any_asset_is_found(asset: str, unit: Decimal) -> None:
    """T2: there is no tolerance, and cash freezes the account."""
    after = moved(FIXTURE, START)
    off = after | {asset: after[asset] + unit}
    result = assess(seen(observed=off, expected=START, venue_fills=tuple(FIXTURE)))
    scope = "account" if asset == "USDT" else "asset"
    assert keys(result.findings) == {("unexplained_difference", scope, asset)}
    assert result.line(asset).unidentified == result.line(asset).difference == unit


def test_a_balance_the_venue_omits_or_the_ledger_lacks_is_a_difference() -> None:
    gone = assess(seen(expected={"BTC": D(1)}))
    assert keys(gone.findings) == {("unexplained_difference", "asset", "BTC")}
    extra = assess(seen(observed={"XYZ": D(1)}))
    assert keys(extra.findings) == {("unexplained_difference", "asset", "XYZ")}


def test_what_is_not_the_platforms_is_found_even_when_the_sums_agree() -> None:
    held = {"BTC": D(1), "USDT": D(-5)}
    result = assess(seen(observed=held, expected=held, unmanaged=held))
    assert keys(result.findings) == {
        ("unmanaged_balance", "asset", "BTC"),
        ("unmanaged_balance", "account", "USDT"),
    }


@pytest.mark.parametrize(
    ("cid", "orders"),
    [("stranger", {"c1": False}), (None, {"c1": False}), ("c1", {"c1": True})],
    ids=["not ours", "without an id", "of an order we closed"],
)
def test_a_fill_that_is_not_explained_freezes_the_account(
    cid: str | None, orders: dict[str, bool]
) -> None:
    f = fill(client_order_id=cid)
    result = assess(
        seen(observed=moved([f], START), expected=START, venue_fills=(f,), orders=orders)
    )
    assert ("unknown_fill", "account", fill_ref(f)) in keys(result.findings)
    assert dict(result.unknown_fills) == {fill_ref(f): f}
    # All of the difference is the fill's: nothing of it may be explained in another way.
    assert result.line("USDT").difference != 0
    assert {line.unidentified for line in result.lines} == {D(0)}


def test_a_classified_fill_is_counted_once() -> None:
    f = fill(client_order_id="stranger")
    after = moved([f], START)
    result = assess(
        seen(
            observed=after,
            expected=after,
            venue_fills=(f,),
            classified=frozenset({fill_ref(f)}),
        )
    )
    assert result.findings == ()


def test_an_order_and_a_transfer_nobody_knows_freeze_the_account() -> None:
    order = OrderReport(
        client_order_id="stranger",
        venue_order_id="v9",
        instrument="ETH-USDT",
        side="buy",
        order_type="limit",
        quantity=D(1),
        filled_quantity=D(0),
        status="open",
        limit_price=D(1),
        stop_price=None,
        linked_to=None,
        reserved=D(1),
        reason=None,
        created_at=AT,
        updated_at=AT,
    )
    known = replace(order, client_order_id="c1", venue_order_id="v1")
    deposit = Transfer(venue_transfer_id="t1", asset="BTC", amount=D(1), at=AT)
    result = assess(
        seen(
            observed={"BTC": D(1)},
            working=(order, known, replace(order, client_order_id=None, venue_order_id="v8")),
            transfers=(deposit,),
        )
    )
    assert keys(result.findings) == {
        ("unexplained_difference", "asset", "BTC"),
        ("unknown_venue_order", "account", "order:v9"),
        ("unknown_venue_order", "account", "order:v8"),
        ("unmatched_transfer", "account", "transfer:t1"),
    }
    assert result.line("BTC").unidentified == 0


def test_what_an_unbooked_movement_touched_is_known_though_it_no_longer_shows() -> None:
    f = fill(client_order_id="stranger", fee_asset="BNB")
    sent = Transfer(venue_transfer_id="t1", asset="SOL", amount=D(-1), at=AT)
    result = assess(seen(venue_fills=(f,), transfers=(sent,)))
    assert result.unbooked_assets == {"ETH", "USDT", "BNB", "SOL"}


def test_a_third_asset_fee_is_debited_from_that_asset() -> None:
    fee = [leg for leg in legs(fill(fee_asset="BNB")) if leg.source == "fee"]
    assert [(leg.cause, leg.asset, leg.amount) for leg in fee] == [
        ("third_asset_fee", "BNB", D("-0.01"))
    ]
    assert len(legs(fill(fee=D(0)))) == 2


def test_a_sum_that_would_round_raises() -> None:
    with pytest.raises(Inexact):
        EXACT.add(D("1e400"), D("1e-400"))
