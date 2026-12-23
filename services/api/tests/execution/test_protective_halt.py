"""Protective actions during a stale-price halt (ADR 0010 §10a).

A stale-price halt (`stale_valuation`) stops new exposure, but the executor still places a
stop for a confirmed position, at the stop of the approved instruction, and an exit may
still sell what no working order offers. Every other halt stops protective actions too.
A working stop is never cancelled during a halt, and the platform never reports a position
as protected unless the venue has acknowledged stops covering all of it.

The timeline is that of ``tests/execution/test_protection``: the entry fills at 10:15 and
protection is placed at 10:21.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from app.contracts.intents import AiContribution, TradeIntent
from app.execution import executor as executor_module
from app.execution.accounting import system_principal
from app.execution.adapter import OrderRefusedError
from app.execution.executor import (
    Executor,
    NotExecutableError,
    StoredOrder,
    action_of,
    protection_report,
    protection_status,
)
from app.execution.fill_model import floor_to
from app.execution.paper import VENUE, PaperVenue
from app.execution.types import OrderRequest, OrderState, VenueOrder
from app.market_data.types import Candle, Interval
from app.risk import account, alerts, kill_switch
from app.risk.kill_switch import TradingGate, TradingHaltedError, trading_gate
from tests.auth.test_auth_api import _run
from tests.execution.test_accounting import apply, db, filled
from tests.execution.test_cycle import cycle
from tests.execution.test_executor import (
    FIRST_BAR,
    Clock,
    Flaky,
    approved,
    bars,
    execute,
    m5,
    match_and_sync,
    run,
)
from tests.execution.test_protection import (
    NEXT_BAR,
    PLACED,
    exit_approval,
    match_all,
    protect,
    protected,
    take_profit,  # noqa: F401  (autouse fixture: the strategies take profit 4% up)
)
from tests.execution.test_reconcile import FILLED_AT
from tests.research.conftest import REnv
from tests.risk.test_checks import owner_of

INSTRUMENT = "BTC-USD"
ACTIONS: tuple[kill_switch.Action, ...] = ("entry", "protect", "reduce")


# -- helpers -----------------------------------------------------------------------------------


def raise_alert(env: REnv, kind: alerts.Kind, key: str | None = None) -> int:
    async def go(conn: Any) -> int:
        raised = await alerts.raise_alert(
            conn,
            await system_principal(conn),
            kind=kind,
            subject=f"test {kind}",
            detail="raised by the test",
            dedupe_key=key or f"test:{kind}",
            now=PLACED,
        )
        return raised.alert.id

    alert_id: int = _run(go, env.url)
    return alert_id


def stale(env: REnv) -> int:
    """The stale-price halt the strategy monitor raises (ADR 0011 §5a)."""
    return raise_alert(env, "stale_valuation", "stale_valuation:1")


def acknowledge(env: REnv, alert_id: int) -> None:
    _run(
        lambda c: alerts.acknowledge(c, owner_of(env), alert_id, note="seen", now=PLACED),
        env.url,
    )


def stops(env: REnv) -> list[Any]:
    return list(env.sql("SELECT * FROM orders WHERE purpose = 'stop' ORDER BY id"))


def sells(env: REnv) -> int:
    return int(env.sql("SELECT count(*) FROM orders WHERE side = 'sell'").scalar())


def failures(env: REnv) -> list[Any]:
    return list(
        env.sql(
            "SELECT id, severity, halts, dedupe_key, detail FROM alerts "
            "WHERE kind = 'protection_failed' AND acknowledged_at IS NULL ORDER BY id"
        )
    )


def held(env: REnv) -> Decimal:
    return Decimal(
        env.sql(
            "SELECT coalesce(sum(CASE WHEN o.side = 'buy' THEN f.quantity ELSE -f.quantity END), "
            "0) FROM fills f JOIN orders o ON o.id = f.order_id"
        ).scalar()
    )


def payloads(env: REnv, action: str) -> list[dict[str, Any]]:
    rows = env.sql(
        "SELECT payload FROM audit_events WHERE action = :a ORDER BY occurred_at", a=action
    )
    return [r.payload for r in rows]


def report(env: REnv) -> dict[str, Any]:
    found = _run(lambda c: protection_report(c, VENUE), env.url)
    return {p.instrument: p for p in found}


def fully_covered(env: REnv) -> bool:
    """The venue works stops for all of it and nothing casts doubt. A legacy position is
    never called protected (D-A10), so the figures say it, not the status."""
    p = report(env)[INSTRUMENT]
    assert p.status == "legacy_managed"
    return bool(p.covered == p.held and p.doubt is None)


def position(env: REnv) -> Any:
    (found,) = _run(lambda c: account.account_state(c, "legacy"), env.url).positions
    return found


def protect_with(env: REnv, cid: str, wrap: Callable[[PaperVenue], Any]) -> list[StoredOrder]:
    placed: list[StoredOrder] = run(env, lambda ex, _: ex.protect(cid), Clock(PLACED), wrap=wrap)
    return placed


@dataclass
class Venue(Flaky):
    """The paper venue, with chosen reads or sends changed."""

    extra: list[VenueOrder] | None = None  # orders it also says it works
    holds: Decimal | None = None  # what it says it holds instead
    down: bool = False  # every read fails as if disconnected
    refuse_stops: bool = False
    no_cancel: bool = False

    async def open_orders(self) -> list[VenueOrder]:
        if self.down:
            raise ConnectionError("venue unreachable")
        return [*(await self.inner.open_orders()), *(self.extra or [])]

    async def holdings(self) -> dict[str, Decimal]:
        if self.down:
            raise ConnectionError("venue unreachable")
        found = await self.inner.holdings()
        return found if self.holds is None else {**found, INSTRUMENT: self.holds}

    async def place(self, request: OrderRequest) -> VenueOrder:
        if self.refuse_stops and request.order_type == "stop":
            raise OrderRefusedError("stop price too close to the market")
        return await super().place(request)

    async def cancel(self, client_order_id: str) -> VenueOrder:
        if self.no_cancel:
            raise AssertionError(f"a working order was cancelled: {client_order_id}")
        return await super().cancel(client_order_id)


def venue(**kw: Any) -> Callable[[PaperVenue], Venue]:
    return lambda inner: Venue(inner, **kw)


def gate_of(url: str) -> TradingGate:
    async def go() -> TradingGate:
        engine = create_async_engine(url)
        try:
            return await trading_gate(engine)
        finally:
            await engine.dispose()

    return asyncio.run(go())


# -- the action class and the gate ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("purpose", "side", "action"),
    [
        ("stop", "sell", "protect"),
        ("decision", "sell", "reduce"),
        ("decision", "buy", "entry"),
        ("take_profit", "sell", "entry"),  # not protective: blocked during a halt
        ("stop", "buy", "entry"),
    ],
)
def test_the_action_class_comes_from_the_stored_order(purpose: str, side: str, action: str) -> None:
    assert action_of(purpose, side) == action


@db
@pytest.mark.parametrize(
    ("kinds", "switch", "allowed"),
    [
        ((), False, {"entry", "protect", "reduce"}),
        (("stale_valuation",), False, {"protect", "reduce"}),
        (("protection_failed",), False, {"protect", "reduce"}),
        (("stale_valuation", "protection_failed"), False, {"protect", "reduce"}),
        (("stale_valuation", "order_mismatch"), False, set()),
        (("holdings_mismatch",), False, set()),
        (("reconciliation_failed", "stale_valuation"), False, set()),
        (("stale_valuation",), True, set()),
        ((), True, set()),
    ],
)
def test_only_a_stale_price_or_failed_protection_halt_lets_protection_through(
    ready: REnv, kinds: tuple[alerts.Kind, ...], switch: bool, allowed: set[str]
) -> None:
    for kind in kinds:
        raise_alert(ready, kind)
    if switch:
        _run(lambda c: kill_switch.engage(c, owner_of(ready), reason="x", via="api"), ready.url)
    gate = gate_of(ready.url)
    assert {a for a in ACTIONS if gate.allows(a)} == allowed
    assert (gate.halt is None) == (not kinds and not switch)


def test_unreadable_trading_state_stops_protection_too() -> None:
    gate = gate_of("postgresql+psycopg://nobody:nothing@127.0.0.1:1/nowhere")
    assert gate.halt is not None and gate.halt.startswith("trading state unknown")
    assert not any(gate.allows(a) for a in ACTIONS)


# -- what the halt still blocks ------------------------------------------------------------------


@db
def test_a_stale_price_halt_blocks_entries(ready: REnv) -> None:
    check_id = approved(ready)
    stale(ready)
    with pytest.raises(TradingHaltedError, match="stale_valuation"):
        execute(ready, check_id)
    assert ready.sql("SELECT count(*) FROM orders").scalar() == 0


@db
@pytest.mark.parametrize("other", ["kill_switch", "order_mismatch", "unknown_venue_order"])
def test_any_other_halt_beside_it_stops_protection(ready: REnv, other: str) -> None:
    entry = filled(ready)
    apply(ready)
    stale(ready)
    if other == "kill_switch":
        _run(lambda c: kill_switch.engage(c, owner_of(ready), reason="x", via="api"), ready.url)
    else:
        raise_alert(ready, other)  # type: ignore[arg-type]
    with pytest.raises(TradingHaltedError):
        protect(ready, entry.client_order_id)
    assert stops(ready) == []


@db
def test_an_exit_during_the_halt_never_cancels_a_working_stop(ready: REnv) -> None:
    _, stop, take = protected(ready)
    approval = exit_approval(ready)
    stale(ready)
    with pytest.raises(NotExecutableError, match="covered by working protection"):
        execute(ready, approval, Clock(PLACED), wrap=venue(no_cancel=True))
    states = [
        ready.sql("SELECT state FROM orders WHERE id = :i", i=o.id).scalar() for o in (stop, take)
    ]
    assert states == ["open", "open"]
    assert ready.sql("SELECT count(*) FROM orders WHERE purpose = 'decision'").scalar() == 1


@db
def test_an_exit_during_the_halt_sells_only_what_no_working_order_offers(ready: REnv) -> None:
    entry = filled(ready)
    apply(ready)
    approval = exit_approval(ready)  # no protection yet: nothing is offered
    stale(ready)
    exit_order = execute(ready, approval, Clock(PLACED), wrap=venue(no_cancel=True))
    assert exit_order.request.side == "sell"
    assert exit_order.request.quantity == entry.local.filled_quantity == held(ready)
    assert payloads(ready, "execution.order_recorded")[-1]["under_halt"] is True
    # Everything held is now offered by the exit: protection adds no stop beside it.
    assert protect(ready, entry.client_order_id) == []
    assert stops(ready) == []


@db
def test_an_exit_during_the_halt_needs_the_venue_to_confirm_the_holdings(ready: REnv) -> None:
    filled(ready)
    apply(ready)
    approval = exit_approval(ready)
    stale(ready)
    with pytest.raises(NotExecutableError, match="the venue holds"):
        execute(ready, approval, Clock(PLACED), wrap=venue(holds=Decimal(1)))
    assert sells(ready) == 0


@db
def test_an_exit_a_model_contributed_to_is_not_placed_during_the_halt(
    ready: REnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    filled(ready)
    apply(ready)
    approval = exit_approval(ready)
    stale(ready)
    real = executor_module._intent
    model = AiContribution(provider="test", model="test", prompt_version="1")

    def by_a_model(row: Any) -> TradeIntent:
        return real(row).model_copy(update={"ai_contribution": model})

    monkeypatch.setattr("app.execution.executor._intent", by_a_model)
    with pytest.raises(NotExecutableError, match="model contributed"):
        execute(ready, approval)
    assert sells(ready) == 0


# -- protective stops during the halt -------------------------------------------------------------


@db
def test_a_stale_price_halt_still_protects_a_confirmed_position(ready: REnv) -> None:
    entry = filled(ready)
    apply(ready)
    stale(ready)
    (stop,) = protect(ready, entry.client_order_id)  # no take profit during a halt

    pos = position(ready)
    assert (stop.purpose, stop.request.order_type, stop.state) == ("stop", "stop", OrderState.OPEN)
    # The approved instruction's stop: its distance below the confirmed average fill.
    assert stop.request.stop_price == pos.stop_price
    assert stop.request.quantity == pos.quantity == held(ready)
    (recorded,) = payloads(ready, "execution.protection_recorded")
    assert (recorded["reason"], recorded["stop_price_source"]) == (
        "initial",
        "approved_instruction",
    )
    (confirmed,) = payloads(ready, "execution.protection_confirmed")
    assert confirmed["client_order_id"] == stop.client_order_id
    venue_state = ready.sql(
        "SELECT status FROM paper_venue_orders WHERE client_order_id = :c", c=stop.client_order_id
    ).scalar()
    assert venue_state == "open"
    assert fully_covered(ready)
    assert gate_of(ready.url).halt is not None  # the halt is still in force for the rest


@db
def test_protecting_again_is_idempotent_even_when_two_workers_race(ready: REnv) -> None:
    entry = filled(ready)
    apply(ready)
    stale(ready)

    async def twice(ex: Executor, _: PaperVenue) -> None:
        await asyncio.gather(ex.protect(entry.client_order_id), ex.protect(entry.client_order_id))

    run(ready, twice, Clock(PLACED))
    again = protect(ready, entry.client_order_id)
    (stop,) = stops(ready)
    assert [o.id for o in again] == [stop.id]
    assert Decimal(stop.quantity) == held(ready)
    assert failures(ready) == []


@db
def test_a_partly_filled_entry_is_protected_for_what_filled_only(ready: REnv) -> None:
    order = execute(ready, approved(ready))
    thin = str((order.request.quantity * 5).quantize(Decimal(1)))
    bars(ready, m5(FIRST_BAR, volume=thin))
    entry = match_and_sync(ready, order.client_order_id, Clock(FIRST_BAR + timedelta(minutes=5)))
    assert Decimal(0) < entry.local.filled_quantity < order.request.quantity
    apply(ready)
    stale(ready)
    (stop,) = protect(ready, entry.client_order_id)
    assert stop.request.quantity == entry.local.filled_quantity == held(ready)


@db
def test_a_partly_filled_stop_keeps_working_and_nothing_is_added(ready: REnv) -> None:
    entry, stop, take = protected(ready)
    assert stop.request.stop_price is not None
    low = stop.request.stop_price - 2
    # 10% of a 100-unit bar: the stop sells 10, and the venue cancels the take profit.
    bars(ready, Candle(Interval.M5, NEXT_BAR, low, low + 1, low - 1, low, Decimal(100)))
    stop, take = match_all(ready, stop.client_order_id, take.client_order_id)
    assert stop.state is OrderState.PARTIALLY_FILLED and take.state is OrderState.CANCELLED
    apply(ready)
    stale(ready)
    again = protect(ready, entry.client_order_id)
    assert len(stops(ready)) == 1 and [o.id for o in again] == [stop.id, take.id]
    left = stop.request.quantity - stop.local.filled_quantity
    assert left == held(ready) == entry.local.filled_quantity - 10
    assert fully_covered(ready)


# -- emergencies -----------------------------------------------------------------------------------

STRANGER = VenueOrder(
    client_order_id="c0ffee00-0000-5000-8000-0000000000aa",
    venue_order_id="elsewhere",
    status="open",
    quantity=Decimal(1),
    filled_quantity=Decimal(0),
    reason=None,
    updated_at=PLACED,
)


@db
@pytest.mark.parametrize(
    ("wrap", "detail"),
    [
        (venue(extra=[STRANGER]), "never recorded"),
        (venue(holds=Decimal(1)), "the venue holds 1"),
        (venue(down=True), "ConnectionError"),
    ],
    ids=["unknown_venue_order", "holdings_disagree", "disconnected"],
)
def test_a_venue_that_cannot_confirm_the_state_gets_no_stop_and_an_alert(
    ready: REnv, wrap: Callable[[PaperVenue], Venue], detail: str
) -> None:
    entry = filled(ready)
    apply(ready)
    stale(ready)
    with pytest.raises(NotExecutableError, match="is not protected"):
        protect_with(ready, entry.client_order_id, wrap)
    assert stops(ready) == []
    (failed,) = failures(ready)
    assert (failed.severity, failed.halts) == ("critical", True)
    assert failed.dedupe_key == f"protection:unverified:paper:{INSTRUMENT}"
    assert detail in failed.detail
    assert "execution.protection_failed" in ready.audit_actions()
    status = report(ready)[INSTRUMENT]
    assert status.status == "legacy_managed" and status.doubt and status.covered == 0
    # Once the venue agrees again the next pass protects it: nothing was sent before.
    (stop,) = protect(ready, entry.client_order_id)
    assert stop.state is OrderState.OPEN
    assert report(ready)[INSTRUMENT].doubt is not None  # until the owner has looked
    acknowledge(ready, failed.id)
    assert fully_covered(ready)


@db
def test_a_rejected_stop_alerts_at_once_and_waits_for_the_owner(ready: REnv) -> None:
    entry = filled(ready)
    apply(ready)
    stale(ready)
    (stop,) = protect_with(ready, entry.client_order_id, venue(refuse_stops=True))
    assert stop.state is OrderState.REJECTED
    (failed,) = failures(ready)
    assert failed.dedupe_key == f"protection:rejected:paper:{INSTRUMENT}"
    assert "too close" in failed.detail
    assert report(ready)[INSTRUMENT].doubt is not None

    # No automatic retry while the refusal is open: it would only be refused again.
    with pytest.raises(NotExecutableError, match="waits for the owner"):
        protect(ready, entry.client_order_id)
    assert len(stops(ready)) == 1

    acknowledge(ready, failed.id)  # the owner's authority to try again
    placed = protect(ready, entry.client_order_id)
    replacement = next(o for o in placed if o.id != stop.id)
    assert replacement.state is OrderState.OPEN
    assert replacement.client_order_id != stop.client_order_id
    assert replacement.request.stop_price == stop.request.stop_price  # still the approved stop
    assert replacement.request.quantity == held(ready)
    assert payloads(ready, "execution.protection_recorded")[-1]["reason"] == "replacement"
    assert fully_covered(ready)


@db
def test_a_stop_a_halt_withdrew_unsent_is_replaced_once_trading_resumes(
    ready: REnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = filled(ready)
    apply(ready)
    real = kill_switch.ensure_trading_allowed
    calls = 0

    async def engage_after_first(engine: Any, action: Any = "entry") -> Any:
        nonlocal calls
        calls += 1
        gate = await real(engine, action)
        if calls == 1:  # after the check before recording, before the send
            async with engine.begin() as conn:
                await kill_switch.engage(conn, owner_of(ready), reason="x", via="api")
        return gate

    monkeypatch.setattr("app.execution.executor.ensure_trading_allowed", engage_after_first)
    withdrawn = protect(ready, entry.client_order_id)
    assert {(o.purpose, o.state, o.local.reason) for o in withdrawn} == {
        ("stop", OrderState.CANCELLED, "kill_switch"),
        ("take_profit", OrderState.CANCELLED, "one_cancels_other"),
    }
    monkeypatch.undo()
    bare = report(ready)[INSTRUMENT]
    assert (bare.covered, bare.pending, bare.doubt) == (0, 0, None)

    _run(lambda c: kill_switch.release(c, owner_of(ready), reason="y"), ready.url)
    placed = protect(ready, entry.client_order_id)
    (fresh,) = (o for o in placed if o.state is OrderState.OPEN)
    assert fresh.purpose == "stop" and fresh.request.quantity == held(ready)
    assert fully_covered(ready)


@db
def test_a_gap_through_the_stop_fills_at_the_open_and_is_flagged_once(ready: REnv) -> None:
    _, stop, take = protected(ready)
    assert stop.request.stop_price is not None
    gap = stop.request.stop_price - 10
    bars(ready, Candle(Interval.M5, NEXT_BAR, gap, gap + 1, gap - 1, gap, Decimal(1_000_000)))
    stop, _ = match_all(ready, stop.client_order_id, take.client_order_id)
    assert stop.state is OrderState.FILLED
    (price,) = ready.sql("SELECT price FROM fills WHERE order_id = :o", o=stop.id).scalars()
    rules = _run(lambda c: account.instrument_rules(c, INSTRUMENT, PLACED), ready.url)
    assert price == floor_to(gap * (1 - stop.costs.adverse), rules.price_increment)
    assert price < stop.request.stop_price  # the venue's price is recorded, not the stop's

    match_all(ready, stop.client_order_id)  # synced again: the alert is raised once
    (gapped,) = ready.sql(
        "SELECT severity, halts, occurrences FROM alerts WHERE kind = 'stop_gapped'"
    ).all()
    assert (gapped.severity, gapped.halts, gapped.occurrences) == ("warning", False, 1)


@db
def test_a_stop_that_fills_at_its_level_is_not_a_gap(ready: REnv) -> None:
    _, stop, take = protected(ready)
    assert stop.request.stop_price is not None
    level = stop.request.stop_price
    # Opens above the stop and trades through it: filled at the stop, less modelled costs.
    candle = Candle(Interval.M5, NEXT_BAR, level + 1, level + 2, level - 1, level, Decimal(10**6))
    bars(ready, candle)
    stop, _ = match_all(ready, stop.client_order_id, take.client_order_id)
    assert stop.state is OrderState.FILLED
    assert ready.sql("SELECT count(*) FROM alerts WHERE kind = 'stop_gapped'").scalar() == 0


# -- the cycle and the report ---------------------------------------------------------------------


@db
def test_the_cycle_protects_during_a_stale_price_halt(ready: REnv) -> None:
    approved(ready)
    cycle(ready)  # the entry is sent
    bars(ready, m5(FIRST_BAR))
    stale(ready)
    result = cycle(ready, FILLED_AT)  # filled, applied, then protected despite the halt
    assert result.applied == 1 and result.protected == 1
    (stop,) = stops(ready)
    assert stop.state == "open" and Decimal(stop.quantity) == held(ready)
    assert ready.sql("SELECT count(*) FROM orders WHERE purpose = 'take_profit'").scalar() == 0


@pytest.mark.parametrize(
    ("covered", "pending", "doubt", "status"),
    [
        ("2", "0", None, "protected"),
        ("1", "1", None, "pending"),
        ("1", "0", None, "unprotected"),
        ("0", "0", None, "unprotected"),
        ("2", "0", "order_mismatch: x", "unverified"),
    ],
)
def test_protection_is_claimed_only_from_acknowledged_stops(
    covered: str, pending: str, doubt: str | None, status: str
) -> None:
    amounts = (Decimal(2), Decimal(covered), Decimal(pending))
    assert protection_status(*amounts, doubt, legacy=False) == status
    assert protection_status(*amounts, doubt, legacy=True) == "legacy_managed"  # T108


@db
def test_the_protection_report_is_owner_only_and_labelled(ready: REnv) -> None:
    entry = filled(ready)
    apply(ready)
    assert ready.client.get("/execution/protection").status_code == 401  # no session
    owner = ready.as_owner()
    body = owner.get("/execution/protection").json()
    assert body["basis"] == "simulated (paper)"
    (row,) = body["positions"]
    assert (row["account_id"], row["status"], row["covered"]) == ("legacy", "legacy_managed", "0")
    assert (row["pending"], row["doubt"]) == ("0", None)
    protect(ready, entry.client_order_id)
    (row,) = owner.get("/execution/protection").json()["positions"]
    assert row["status"] == "legacy_managed" and row["covered"] == row["held"]
    assert row["doubt"] is None and row["confirmed_at"] is not None
