"""The legacy entry pause (plan PH-2A; D-A4, D-A5, A17-a, A17-c): T104, T105, T115, and the
inert new account: T113, T116.

The database refuses on its own, so the first half writes raw SQL with the application out of
the way. The second half drives the executor and the whole cycle: a paused buy must end
cleanly and must never keep a legacy stop from being placed (M3).
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from functools import partial
from importlib import import_module
from typing import Any

import pytest
from alembic import command
from psycopg.types.json import Jsonb
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError

from app.auth.service import Scope
from app.core import accounts
from app.execution.executor import Executor, NotExecutableError, StoredOrder, get_order
from app.execution.orders import (
    MAX_SUBMIT_ATTEMPTS,
    IllegalTransitionError,
    LocalOrder,
    never_placed,
)
from app.execution.paper import PaperVenue
from app.execution.types import OrderRequest, OrderState, VenueOrder
from app.monitoring import evidence
from app.research import registry
from app.research.lifecycle import Refusal, Requirement, State, needs_open_entries
from app.risk import allocations, entry_pause, holds, kill_switch
from app.risk.account import AccountConflictError
from app.risk.checks import PAPER_STATES
from app.risk.entry_pause import EntryPause, PauseConflictError
from tests.auth.test_auth_api import _run
from tests.conftest import TEST_DATABASE_URL, alembic_config, migrate_to_empty, requires_db
from tests.execution.test_accounting import apply
from tests.execution.test_capabilities import schema
from tests.execution.test_cycle import cycle
from tests.execution.test_executor import (
    FIRST_BAR,
    Clock,
    Flaky,
    approved,
    bars,
    events,
    execute,
    m5,
    match_and_sync,
    run,
)
from tests.execution.test_paper_accounts import copy_row, derive, other, rebind, traded
from tests.execution.test_protection import (
    PLACED,
    exit_approval,
    protect,
    protected,
    take_profit,  # noqa: F401  (autouse fixture: the strategies take profit 4% up)
)
from tests.execution.test_reconcile import FILLED_AT, lying
from tests.monitoring.test_paper_evidence_db import force_state, fresh
from tests.research.conftest import REnv
from tests.risk.test_checks import (
    CHECK_AT,
    allocate,
    check,
    decide,
    fund,
    owner_of,
    principal_of,
    publish,
    unguarded,
    version_of,
)

pytestmark = requires_db

NEW = accounts.PROTECTIVE_HALT
REFUSED = "may not buy; its entries are"


def engage(env: REnv) -> EntryPause:
    pause, changed = _run(lambda c: entry_pause.engage(c, owner_of(env), reason="A17"), env.url)
    assert changed and pause.state == "draining"
    return pause  # type: ignore[no-any-return]


def declare(env: REnv) -> EntryPause:
    pause: EntryPause = _run(
        lambda c: entry_pause.declare_in_force(c, owner_of(env), reason="drained"), env.url
    )
    return pause


def state(env: REnv, account: str = "legacy") -> str:
    return str(
        env.sql(
            "SELECT entries_state FROM paper_accounts WHERE account_id = :a", a=account
        ).scalar()
    )


def move(env: REnv, old: str, new: str, *, account: str = "legacy", by: str = "owner") -> None:
    env.sql(
        "INSERT INTO paper_account_events (account_id, from_state, to_state, reason, "
        "principal_id) VALUES (:a, :f, :t, 'raw', :p)",
        a=account,
        f=old,
        t=new,
        p=principal_of(env, by).id,
    )


def unsent(env: REnv) -> str:
    """An entry recorded and never sent, as after a crash between the two."""

    async def step(ex: Executor, _: PaperVenue) -> StoredOrder:
        real, ex._send = ex._send, lambda order: _keep(order)  # type: ignore[method-assign]
        try:
            return await ex.execute(check_id)
        finally:
            ex._send = real  # type: ignore[method-assign]

    async def _keep(order: StoredOrder) -> StoredOrder:
        return order

    check_id = approved(env)
    order: StoredOrder = run(env, step)
    assert order.state is OrderState.PENDING_SUBMIT and order.local.submit_attempts == 0
    return order.client_order_id


def sync(env: REnv, cid: str, clock: Clock | None = None, **kw: Any) -> StoredOrder:
    order: StoredOrder = run(env, lambda ex, _: ex.sync(cid), clock, **kw)
    return order


def buys_at_venue(env: REnv) -> int:
    return int(env.sql("SELECT count(*) FROM paper_venue_orders WHERE side = 'buy'").scalar())


# -- engaging, draining, declaring (T105 1 and 2, M2) ------------------------------------------


def test_engaging_holds_every_version_that_trades_and_starts_the_drain(ready: REnv) -> None:
    first = version_of(ready, 1)
    _run(lambda c: holds.hold(c, owner_of(ready), first, reason="mine"), ready.url)
    pause = engage(ready)
    assert pause.paused and pause.since is not None and pause.in_force_since is None
    assert state(ready) == "draining"
    held = {h.version_id: h for h in _run(holds.active_holds, ready.url)}
    assert set(held) == {version_of(ready, s) for s in (1, 2, 3)}
    assert held[first].reason == "mine"  # an earlier hold is left as it was
    others = [h for v, h in held.items() if v != first]
    assert all(h.source == "owner" and h.reason == entry_pause.HOLD_REASON for h in others)
    steps = ready.sql("SELECT from_state, to_state FROM paper_account_events ORDER BY id").all()
    assert [tuple(s) for s in steps] == [("open", "engaged"), ("engaged", "draining")]
    assert "risk.entry_pause_engaged" in ready.audit_actions()


def test_engaging_twice_changes_nothing(ready: REnv) -> None:
    first = engage(ready)
    again, changed = _run(
        lambda c: entry_pause.engage(c, owner_of(ready), reason="again"), ready.url
    )
    assert not changed and again == first
    assert ready.audit_actions().count("risk.entry_pause_engaged") == 1


def test_a_version_that_does_not_trade_is_not_held(ready: REnv) -> None:
    unguarded(ready, "strategy_versions", "UPDATE strategy_versions SET state = 'research'")
    engage(ready)
    assert _run(holds.active_holds, ready.url) == []


@pytest.mark.parametrize("kind", ["agent", "system"])
def test_only_the_owner_pauses(ready: REnv, kind: str) -> None:
    ready.as_agent(Scope.STRATEGIES_READ)
    who = principal_of(ready, kind)
    for action in (entry_pause.engage, entry_pause.declare_in_force):
        with pytest.raises(PermissionError):
            _run(partial(action, principal=who, reason="x"), ready.url)
    with pytest.raises(DBAPIError, match="only the owner"):
        move(ready, "open", "engaged", by=kind)
    assert state(ready) == "open"


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("open", "draining"),
        ("open", "in_force"),
        ("engaged", "in_force"),
        ("draining", "open"),
        ("draining", "engaged"),
        ("in_force", "open"),
    ],
)
def test_no_step_is_skipped_and_none_goes_back(ready: REnv, old: str, new: str) -> None:
    if old != "open":
        engage(ready)
    if old == "in_force":
        declare(ready)
    now = state(ready)
    with pytest.raises(DBAPIError, match="is not allowed"):
        move(ready, old, new)
    assert state(ready) == now


def test_the_drain_waits_until_every_trading_version_is_held(ready: REnv) -> None:
    move(ready, "open", "engaged")
    with pytest.raises(DBAPIError, match=r"3 version\(s\) in a paper-trading state are not held"):
        move(ready, "engaged", "draining")


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE paper_accounts SET entries_state = 'open'",
        "UPDATE paper_accounts SET entries_state = 'in_force' WHERE account_id = 'legacy'",
        "UPDATE paper_accounts SET entries_state = 'open' WHERE account_id = 'protective_halt'",
        "UPDATE paper_accounts SET quote_currency = 'EUR' WHERE account_id = 'protective_halt'",
        "UPDATE paper_account_events SET to_state = 'open'",
        "DELETE FROM paper_account_events",
        "TRUNCATE paper_account_events",
    ],
)
def test_the_pause_cannot_be_edited_away(ready: REnv, statement: str) -> None:
    engage(ready)
    with pytest.raises(DBAPIError, match="is not allowed"):
        ready.sql(statement)
    assert (state(ready), state(ready, NEW)) == ("draining", "inert")


def test_a_buy_accepted_before_the_pause_drains_and_is_never_cancelled(ready: REnv) -> None:
    order = execute(ready, approved(ready))
    engage(ready)
    with pytest.raises(PauseConflictError, match=r"1 buy\(s\) open"):
        declare(ready)
    with pytest.raises(DBAPIError, match=r"1 buy\(s\) are open or of unknown outcome"):
        move(ready, "draining", "in_force")

    bars(ready, m5(FIRST_BAR))
    synced = match_and_sync(ready, order.client_order_id, Clock(FILLED_AT))
    assert synced.state is OrderState.FILLED  # it finished; nothing cancelled it
    with pytest.raises(PauseConflictError, match=r"1 fill\(s\) not booked"):
        declare(ready)
    with pytest.raises(DBAPIError, match=r"1 fill\(s\) of buys are not booked"):
        move(ready, "draining", "in_force")

    apply(ready)
    (stop, _) = protect(ready, order.client_order_id)  # protected as usual
    assert stop.state is OrderState.OPEN
    pause = declare(ready)
    assert pause.state == "in_force" and pause.in_force_since is not None
    assert "risk.entry_pause_in_force" in ready.audit_actions()


def test_a_buy_open_only_at_the_venue_keeps_the_drain_going(ready: REnv) -> None:
    order = execute(ready, approved(ready))
    engage(ready)
    unguarded(ready, "orders", "UPDATE orders SET state = 'rejected'")
    with pytest.raises(PauseConflictError, match=r"1 buy\(s\) open"):
        declare(ready)
    with pytest.raises(DBAPIError, match=r"1 buy\(s\) are open at the venue"):
        move(ready, "draining", "in_force")
    # And a venue fill we never recorded.
    bars(ready, m5(FIRST_BAR))
    run(ready, lambda _, venue: venue.match(), Clock(FILLED_AT))
    assert order.client_order_id
    with pytest.raises(PauseConflictError, match=r"1 fill\(s\) not booked"):
        declare(ready)
    with pytest.raises(DBAPIError, match=r"1 fill\(s\) of buys are not booked"):
        move(ready, "draining", "in_force")


def test_a_recorded_fill_that_is_not_booked_keeps_the_drain_going(ready: REnv) -> None:
    """Also when the venue no longer reports it."""
    traded(ready)
    apply(ready)
    engage(ready)
    copy_row(ready, "fills", "legacy", venue_fill_id="unknown to the venue")
    with pytest.raises(PauseConflictError, match=r"1 fill\(s\) not booked"):
        declare(ready)
    with pytest.raises(DBAPIError, match=r"1 fill\(s\) of buys are not booked"):
        move(ready, "draining", "in_force")


def test_no_step_starts_from_another_state_than_the_accounts(ready: REnv) -> None:
    """Else the drain could begin, or end, with no record of the pause being engaged."""
    _run(lambda c: holds.hold(c, owner_of(ready), version_of(ready, 1), reason="x"), ready.url)
    for old, new in (("engaged", "draining"), ("draining", "in_force")):
        with pytest.raises(DBAPIError, match="is not allowed; the account is open"):
            move(ready, old, new)
    assert state(ready) == "open"


def test_only_a_draining_pause_is_declared_in_force(ready: REnv) -> None:
    with pytest.raises(PauseConflictError, match="the pause is open, not draining"):
        declare(ready)
    engage(ready)
    assert declare(ready).state == "in_force"
    with pytest.raises(PauseConflictError, match="the pause is in_force, not draining"):
        declare(ready)


# -- T104: raw SQL -----------------------------------------------------------------------------


def test_raw_sql_buys_are_refused_from_the_moment_the_pause_is_engaged(ready: REnv) -> None:
    execute(ready, approved(ready))
    engage(ready)
    for table in ("orders", "paper_venue_orders"):
        with pytest.raises(DBAPIError, match=REFUSED):
            copy_row(ready, table, "legacy", client_order_id=other(1))
    declare_blocked = state(ready)
    assert declare_blocked == "draining" and buys_at_venue(ready) == 1


@pytest.mark.parametrize("attempts", [0, 1, 2])
def test_raw_sql_cannot_send_a_recorded_buy(ready: REnv, attempts: int) -> None:
    unsent(ready)
    unguarded(ready, "orders", "UPDATE orders SET submit_attempts = :n", n=attempts)
    engage(ready)
    with pytest.raises(DBAPIError, match=REFUSED):
        ready.sql("UPDATE orders SET submit_attempts = submit_attempts + 1")
    ready.sql("UPDATE orders SET state = 'cancelled', reason = 'x'")  # ending it is allowed


def test_the_same_statements_are_accepted_without_a_pause(ready: REnv) -> None:
    """The control for the refusals above."""
    unsent(ready)
    ready.sql("UPDATE orders SET submit_attempts = submit_attempts + 1")


ENGAGE = (
    "INSERT INTO paper_account_events (account_id, from_state, to_state, reason, principal_id) "
    "VALUES ('legacy', 'open', 'engaged', 'x', :p)"
)
RESEND = "UPDATE orders SET submit_attempts = submit_attempts + 1 WHERE side = 'buy'"


def test_a_pause_waits_for_a_buy_being_written(ready: REnv) -> None:
    """The row lock, taken by the trigger on the buy itself: a buy that is written but not yet
    committed holds the pause back, so it is before the pause, never beside it."""
    unsent(ready)
    engine = create_engine(ready.url)
    try:
        with engine.connect() as buyer, engine.connect() as pauser:
            buyer.execute(text(RESEND))
            pauser.execute(text("SET lock_timeout = '300ms'"))
            with pytest.raises(DBAPIError, match="lock timeout"):
                pauser.execute(text(ENGAGE), {"p": owner_of(ready).id})
    finally:
        engine.dispose()


def test_a_buy_waits_for_a_pause_being_written_and_is_then_refused(ready: REnv) -> None:
    unsent(ready)
    engine = create_engine(ready.url)
    try:
        with engine.connect() as buyer, engine.connect() as pauser:
            pauser.execute(text(ENGAGE), {"p": owner_of(ready).id})
            buyer.execute(text("SET lock_timeout = '300ms'"))
            buyer.commit()
            with pytest.raises(DBAPIError, match="lock timeout"):
                buyer.execute(text(RESEND))
            buyer.rollback()
            pauser.commit()
            with pytest.raises(DBAPIError, match="may not buy"):
                buyer.execute(text(RESEND))
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    "change",
    [
        "side = 'sell'",
        "quantity = quantity * 10",
        "client_order_id = 'another'",
        "expires_at = now()",
        "one_cancels_other = 'another'",
    ],
)
def test_what_the_venue_was_asked_never_changes(ready: REnv, change: str) -> None:
    """Else a sell could become a buy, or a buy grow, past every refusal of new buys."""
    execute(ready, approved(ready))
    with pytest.raises(DBAPIError, match="what was asked cannot change"):
        ready.sql(f"UPDATE paper_venue_orders SET {change}")  # noqa: S608


def test_a_promotion_recorded_before_the_pause_is_not_applied_after_it(ready: REnv) -> None:
    vid = version_of(ready, 1)
    force_state(ready, "walk_forward")
    raw_transition(ready, vid, "walk_forward", "paper_trading")
    engage(ready)
    with pytest.raises(DBAPIError, match="no version enters paper_trading"):
        ready.sql("UPDATE strategy_versions SET state = 'paper_trading' WHERE id = :v", v=vid)


def test_a_paused_version_still_steps_back_from_approval(ready: REnv) -> None:
    vid = version_of(ready, 1)
    force_state(ready, "approved_for_live")
    engage(ready)
    raw_transition(ready, vid, "approved_for_live", "paper_trading")
    ready.sql("UPDATE strategy_versions SET state = 'paper_trading' WHERE id = :v", v=vid)


@pytest.mark.parametrize("side", ["buy", "sell"])
def test_the_inert_account_takes_no_order_at_the_venue(ready: REnv, side: str) -> None:
    """Not even a sell: one could name a legacy stop as its pair, or take up its quantity."""
    execute(ready, approved(ready))
    with pytest.raises(DBAPIError, match=r"is inert and takes no order|may not buy"):
        copy_row(
            ready, "paper_venue_orders", NEW, side=side, client_order_id="x", venue_order_id="x"
        )


def test_the_inert_account_records_no_sell(ready: REnv) -> None:
    """Counted together with the legacy account's, it would leave no room for a legacy stop.
    Nothing else refuses it: the holding is there, and so are a decision and its check."""
    traded(ready)
    vid = rebind(ready)
    decision = decide(ready, 3).id
    copy_row(
        ready,
        "risk_checks",
        NEW,
        decision_id=decision,
        policy_id=None,
        account_snapshot_id=None,
        outcome="rejected",
        failures=Jsonb([{"check": "t", "detail": "t"}]),
        **dict.fromkeys(("quantity", "notional", "risk_amount", "cash_required")),
    )
    check_id = ready.sql("SELECT max(id) FROM risk_checks").scalar_one()
    with pytest.raises(DBAPIError, match="is inert and takes no order"):
        copy_row(
            ready,
            "orders",
            NEW,
            client_order_id="0acc0000-0000-5000-8000-000000000009",
            version_id=vid,
            decision_id=decision,
            risk_check_id=check_id,
            side="sell",
            state="pending_submit",
            filled_quantity=0,
            submit_attempts=0,
        )


# -- T104: every executor path -----------------------------------------------------------------


def test_an_approval_from_before_the_pause_makes_no_order(ready: REnv) -> None:
    check_id = approved(ready)
    engage(ready)
    with pytest.raises(NotExecutableError, match=r"paused \(A17, draining\)"):
        execute(ready, check_id)
    assert ready.sql("SELECT count(*) FROM orders").scalar() == 0
    report = cycle(ready)
    assert report.executed == 0 and len(report.skipped) == 1 and report.halted is None


def test_a_buy_never_sent_is_withdrawn(ready: REnv) -> None:
    cid = unsent(ready)
    engage(ready)
    order = sync(ready, cid)
    assert order.state is OrderState.CANCELLED and order.local.reason == "entries_paused"
    assert order.local.submit_attempts == 0 and events(ready, order) == ["recorded", "withdrawn"]
    assert buys_at_venue(ready) == 0
    assert declare(ready).state == "in_force"


def test_the_regular_pass_withdraws_a_buy_never_sent(ready: REnv) -> None:
    """Found by the drain property test: without this the drain never ended."""
    unsent(ready)
    cycle(ready)
    assert ready.sql("SELECT state FROM orders").scalar() == "pending_submit"  # as before a pause
    engage(ready)
    cycle(ready)
    row = ready.sql("SELECT state, reason FROM orders").one()
    assert tuple(row) == ("cancelled", "entries_paused")
    assert declare(ready).state == "in_force"


def test_a_buy_whose_send_was_lost_ends_as_not_placed(ready: REnv) -> None:
    order = execute(ready, approved(ready), wrap=lambda v: Flaky(v, lost=1))
    assert order.state is OrderState.UNKNOWN
    engage(ready)
    with pytest.raises(PauseConflictError, match=r"1 buy\(s\) open or of unknown outcome"):
        declare(ready)
    ended = sync(ready, order.client_order_id)
    assert ended.state is OrderState.REJECTED and ended.local.reason == "not_placed"
    assert ended.local.submit_attempts == 1  # it was not sent again
    assert buys_at_venue(ready) == 0
    assert declare(ready).state == "in_force"


def test_a_buy_interrupted_while_sending_ends_as_not_placed(ready: REnv) -> None:
    """The process died after counting the send: the order is still ``pending_submit``."""
    cid = unsent(ready)
    ready.sql("UPDATE orders SET submit_attempts = 1")
    engage(ready)
    ended = sync(ready, cid)
    assert ended.state is OrderState.REJECTED and ended.local.reason == "not_placed"
    assert ended.local.submit_attempts == 1 and buys_at_venue(ready) == 0


def test_a_buy_the_venue_took_before_the_pause_is_adopted(ready: REnv) -> None:
    order = execute(ready, approved(ready), wrap=lambda v: Flaky(v, late=1))
    assert order.state is OrderState.UNKNOWN
    engage(ready)
    assert sync(ready, order.client_order_id).state is OrderState.OPEN


@pytest.mark.parametrize(
    ("before", "attempts"),
    [("the lookup", 1), ("the resend", 1), ("the lookup", MAX_SUBMIT_ATTEMPTS)],
)
def test_a_buy_accepted_between_the_lookup_and_the_pause_is_adopted(
    ready: REnv, monkeypatch: pytest.MonkeyPatch, before: str, attempts: int
) -> None:
    """Two passes overlap. This one looks for the buy too early, the other sends it, and the
    owner engages the pause. Giving the order up here would leave a holding without a stop."""
    cid = unsent(ready)
    ready.sql("UPDATE orders SET submit_attempts = :n", n=attempts)
    done = False

    async def accepted_then_paused(engine: Any, venue: Any) -> None:
        nonlocal done
        if done:
            return
        done = True
        async with engine.connect() as conn:
            stored = await get_order(conn, cid)
        assert stored is not None
        await venue.place(stored.request)
        async with engine.begin() as conn:
            await entry_pause.engage(conn, owner_of(ready), reason="now")

    if before == "the lookup":

        class Overlapped(Flaky):
            async def lookup(self, client_order_id: str) -> VenueOrder | None:
                found = await self.inner.lookup(client_order_id)
                await accepted_then_paused(self.inner.engine, self.inner)
                return found

        synced = sync(ready, cid, wrap=Overlapped)
    else:
        real = kill_switch.ensure_trading_allowed

        async def at_the_gate(engine: Any, action: Any = "entry") -> Any:
            gate = await real(engine, action)
            await accepted_then_paused(engine, PaperVenue(engine, "legacy", now=lambda: PLACED))
            return gate

        monkeypatch.setattr("app.execution.executor.ensure_trading_allowed", at_the_gate)
        synced = sync(ready, cid)
    assert done and synced.state is OrderState.OPEN  # not rejected / not_placed
    assert buys_at_venue(ready) == 1


def test_a_paused_buy_is_closed_during_a_freeze_too(ready: REnv) -> None:
    order = execute(ready, approved(ready), wrap=lambda v: Flaky(v, lost=1))
    engage(ready)
    _run(lambda c: kill_switch.engage(c, owner_of(ready), reason="x", via="api"), ready.url)
    assert sync(ready, order.client_order_id).state is OrderState.REJECTED


def test_a_pause_between_the_checks_and_the_send_stops_the_send(
    ready: REnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    check_id = approved(ready)
    real, calls = kill_switch.ensure_trading_allowed, 0

    async def engage_at_the_send(engine: Any, action: Any = "entry") -> Any:
        nonlocal calls
        calls += 1
        gate = await real(engine, action)
        if calls == 2:
            async with engine.begin() as conn:
                await entry_pause.engage(conn, owner_of(ready), reason="now")
        return gate

    monkeypatch.setattr("app.execution.executor.ensure_trading_allowed", engage_at_the_send)
    order = execute(ready, check_id)
    assert order.state is OrderState.CANCELLED and order.local.reason == "entries_paused"
    assert buys_at_venue(ready) == 0


def test_a_pause_while_an_approval_is_recorded_records_nothing(
    ready: REnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    check_id = approved(ready)
    real = kill_switch.ensure_trading_allowed

    async def engage_before_recording(engine: Any, action: Any = "entry") -> Any:
        gate = await real(engine, action)
        async with engine.begin() as conn:
            await entry_pause.engage(conn, owner_of(ready), reason="now")
        return gate

    monkeypatch.setattr("app.execution.executor.ensure_trading_allowed", engage_before_recording)
    # The engage action also holds the version; what is tested is the check at recording.
    monkeypatch.setattr("app.execution.executor.held_for_entry", _not_held)
    with pytest.raises(NotExecutableError, match="paused"):
        execute(ready, check_id)
    assert ready.sql("SELECT count(*) FROM orders").scalar() == 0


async def _not_held(*_: Any) -> None:
    return None


def test_the_venue_refuses_a_buy_that_arrives_after_the_pause(ready: REnv) -> None:
    """The send was counted before the pause, and the request reaches the venue after it."""

    class Slow(Flaky):
        async def place(self, request: OrderRequest) -> VenueOrder:
            async with self.inner.engine.begin() as conn:
                await entry_pause.engage(conn, owner_of(ready), reason="now")
            return await self.inner.place(request)

    order = execute(ready, approved(ready), wrap=Slow)
    assert order.state is OrderState.REJECTED
    assert order.local.reason == "the account's entries are paused"
    assert buys_at_venue(ready) == 0
    assert declare(ready).state == "in_force"


def test_the_venue_still_answers_for_a_buy_it_has(ready: REnv) -> None:
    order = execute(ready, approved(ready))
    engage(ready)
    again = run(ready, lambda _, venue: venue.place(order.request))
    assert again.status == "open" and buys_at_venue(ready) == 1


def test_only_a_sent_order_the_venue_lacks_is_given_up() -> None:
    sent = LocalOrder("c", Decimal(1), submit_attempts=1)
    assert never_placed(sent).state is OrderState.REJECTED
    for wrong in (
        LocalOrder("c", Decimal(1)),
        LocalOrder("c", Decimal(1), state=OrderState.UNKNOWN, submit_attempts=1),
        LocalOrder("c", Decimal(1), state=OrderState.OPEN, submit_attempts=1),
    ):
        with pytest.raises(IllegalTransitionError):
            never_placed(wrong)


# -- T104: what reduces exposure still works ---------------------------------------------------


def in_force(env: REnv) -> None:
    engage(env)
    assert declare(env).state == "in_force"


def test_a_stop_and_a_take_profit_are_placed_while_paused(ready: REnv) -> None:
    order = execute(ready, approved(ready))
    engage(ready)
    bars(ready, m5(FIRST_BAR))
    match_and_sync(ready, order.client_order_id, Clock(FILLED_AT))
    apply(ready)
    assert declare(ready).state == "in_force"
    placed = protect(ready, order.client_order_id)
    assert [(p.purpose, p.state) for p in placed] == [
        ("stop", OrderState.OPEN),
        ("take_profit", OrderState.OPEN),
    ]


def test_an_exit_cancels_the_stop_and_sells_while_paused(ready: REnv) -> None:
    _, stop, take = protected(ready)
    in_force(ready)
    exit_order = execute(ready, exit_approval(ready), Clock(PLACED))
    assert exit_order.request.side == "sell" and exit_order.state is OrderState.OPEN
    for cid in (stop.client_order_id, take.client_order_id):
        assert sync(ready, cid, Clock(PLACED)).state is OrderState.CANCELLED


def test_a_lost_stop_is_sent_again_while_paused(ready: REnv) -> None:
    order = execute(ready, approved(ready))
    bars(ready, m5(FIRST_BAR))
    match_and_sync(ready, order.client_order_id, Clock(FILLED_AT))
    apply(ready)
    in_force(ready)
    stop: StoredOrder = run(
        ready,
        lambda ex, _: ex.protect(order.client_order_id),
        Clock(PLACED),
        wrap=lambda v: Flaky(v, lost=1),
    )[0]
    assert stop.state is OrderState.OPEN and stop.local.submit_attempts == 2


def test_a_stuck_paused_buy_never_keeps_a_stop_from_being_placed(desk: REnv) -> None:
    """M3. One buy's send is interrupted; another position has filled and has no stop yet. The
    pass that finds the first must go on to protect the second, every minute."""
    publish(desk)
    fund(desk)
    allocate(desk, 3, "5000")
    allocate(desk, 1, "5000")
    lost = check(desk, decide(desk, 3).id)
    kept = check(desk, decide(desk, 1).id)
    assert (lost.outcome, kept.outcome) == ("approved", "approved")
    report = cycle(desk, CHECK_AT, liar=lying(lost=1))
    assert report.executed == 2
    engage(desk)
    bars(desk, m5(FIRST_BAR))
    report = cycle(desk, FILLED_AT)
    assert report.protected == 2 and report.halted is None
    rows = desk.sql("SELECT purpose, instrument, state, reason FROM orders ORDER BY id").all()
    assert [tuple(r) for r in rows if r.purpose != "take_profit"] == [
        ("decision", "ETH-USD", "rejected", "not_placed"),
        ("decision", "BTC-USD", "filled", None),
        ("stop", "BTC-USD", "open", None),
    ]
    assert declare(desk).state == "in_force"


# -- allocations (D-A5) ------------------------------------------------------------------------


def set_to(env: REnv, version_id: int, amount: str) -> None:
    _run(
        lambda c: allocations.set_allocation(
            c, owner_of(env), version_id, amount=Decimal(amount), note="t", now=CHECK_AT
        ),
        env.url,
    )


def raw_allocation(env: REnv, version_id: int, account: str, amount: str) -> None:
    env.sql(
        "INSERT INTO strategy_allocations (version_id, account_id, environment, quote_currency, "
        "amount, note, principal_id) VALUES (:v, :a, 'paper', 'USD', :n, 't', :p)",
        v=version_id,
        a=account,
        n=Decimal(amount),
        p=owner_of(env).id,
    )


def test_a_paused_account_takes_no_more_capital_but_gives_it_back(ready: REnv) -> None:
    allocate(ready, 1, "6000")
    engage(ready)
    one, two = version_of(ready, 1), version_of(ready, 2)
    for vid, amount in ((one, "6000.01"), (two, "1")):
        with pytest.raises(AccountConflictError, match="takes no more capital"):
            set_to(ready, vid, amount)
        with pytest.raises(DBAPIError, match="takes no more capital"):
            raw_allocation(ready, vid, "legacy", amount)
    set_to(ready, one, "5000")
    raw_allocation(ready, one, "legacy", "4000")
    with pytest.raises(DBAPIError, match="takes no more capital"):
        raw_allocation(ready, one, "legacy", "5000")  # against the newest, not the highest


# -- T115: holds stay --------------------------------------------------------------------------


def raw_release(env: REnv, version_id: int) -> None:
    env.sql(
        "INSERT INTO strategy_holds (version_id, action, source, reason, principal_id) "
        "VALUES (:v, 'release', 'owner', 't', :p)",
        v=version_id,
        p=owner_of(env).id,
    )


@pytest.mark.parametrize("until", ["engaged", "draining", "in_force"])
def test_no_hold_of_the_paused_account_is_released(ready: REnv, until: str) -> None:
    vid = version_of(ready, 1)
    if until == "engaged":
        _run(lambda c: holds.hold(c, owner_of(ready), vid, reason="mine"), ready.url)
        move(ready, "open", "engaged")
    else:
        engage(ready)
        if until == "in_force":
            declare(ready)
    assert state(ready) == until
    with pytest.raises(holds.HoldConflictError, match="its holds stay"):
        _run(lambda c: holds.release(c, owner_of(ready), vid, reason="t"), ready.url)
    with pytest.raises(DBAPIError, match="a hold is not released"):
        raw_release(ready, vid)
    creds = _fresh(ready)
    response = ready.post("/risk/holds/release", {"version_id": vid, "reason": "t"} | creds)
    assert response.status_code == 409 and "its holds stay" in response.text
    verdict = _run(lambda c: evidence.paper_evidence(c, vid, now=CHECK_AT), ready.url)
    status = {c["name"]: c["status"] for c in verdict.criteria}
    assert status["monitoring_hold"] == "not_met" and not verdict.met


def test_a_hold_on_the_new_account_is_still_released(ready: REnv) -> None:
    vid = derive(ready, 1).id
    _run(lambda c: holds.hold(c, owner_of(ready), vid, reason="t"), ready.url)
    engage(ready)
    released = _run(lambda c: holds.release(c, owner_of(ready), vid, reason="t"), ready.url)
    assert released.action == "release"


def _fresh(env: REnv) -> dict[str, str]:
    env.as_owner()
    return fresh(env)


# -- promotions (M2, T116) ---------------------------------------------------------------------


def raw_transition(env: REnv, version_id: int, old: str, new: str) -> None:
    env.sql(
        "INSERT INTO strategy_transitions (version_id, from_state, to_state, reason, "
        "created_by) VALUES (:v, :f, :t, 'raw', :p)",
        v=version_id,
        f=old,
        t=new,
        p=owner_of(env).id,
    )


INTO_TRADING = [
    ("walk_forward", "paper_trading"),
    ("paused", "paper_trading"),
    ("paper_trading", "eligible_for_review"),
    ("eligible_for_review", "approved_for_live"),
    ("approved_for_live", "live"),
]


@pytest.mark.parametrize(("old", "new"), INTO_TRADING)
def test_no_version_enters_a_trading_state_while_its_account_is_closed(
    ready: REnv, old: str, new: str
) -> None:
    fresh_version, legacy = derive(ready, 1).id, version_of(ready, 1)
    with pytest.raises(DBAPIError, match="no version enters"):
        raw_transition(ready, fresh_version, old, new)  # inert
    engage(ready)
    with pytest.raises(DBAPIError, match="no version enters"):
        raw_transition(ready, legacy, old, new)  # paused


def test_leaving_a_trading_state_stays_possible(ready: REnv) -> None:
    vid = version_of(ready, 1)
    engage(ready)
    for old, new in (
        ("paper_trading", "paused"),
        ("paper_trading", "retired"),
        ("approved_for_live", "eligible_for_review"),
    ):
        raw_transition(ready, vid, old, new)


@pytest.mark.parametrize("paused", [True, False])
def test_the_registry_mirrors_the_database(ready: REnv, paused: bool) -> None:
    """Every pair of states, through the rule the registry uses and through the trigger."""
    if paused:
        engage(ready)
        vid = version_of(ready, 1)
    else:
        vid = derive(ready, 1).id
    for old in State:
        for new in State:
            if old is new:
                continue
            refused = False
            try:
                raw_transition(ready, vid, old.value, new.value)
            except DBAPIError as exc:
                assert "no version enters" in str(exc)
                refused = True
            assert refused is needs_open_entries(old, new, paused=paused), (old, new)


def test_a_refused_promotion_is_answered_and_audited(ready: REnv, monkeypatch: Any) -> None:
    vid = version_of(ready, 1)
    force_state(ready, "walk_forward")
    engage(ready)
    # The evidence is not what is tested.
    monkeypatch.setattr(
        "app.research.registry.satisfied_requirements", lambda *_: frozenset(Requirement)
    )
    outcome = _run(
        lambda c: registry.transition(
            c,
            owner_of(ready),
            strategy_id=1,
            number=1,
            from_state=State.WALK_FORWARD,
            to_state=State.PAPER_TRADING,
            reason="t",
        ),
        ready.url,
    )
    assert not outcome.decision.allowed
    assert outcome.decision.refusal is Refusal.ENTRIES_CLOSED
    assert "strategy.transition_refused" in ready.audit_actions()
    assert (
        ready.sql("SELECT state FROM strategy_versions WHERE id = :v", v=vid).scalar()
        == "walk_forward"
    )


# -- T113, T116: the inert account -------------------------------------------------------------


def test_raw_sql_buys_for_the_new_account_are_refused(ready: REnv) -> None:
    execute(ready, approved(ready))
    vid = derive(ready, 1).id
    for table in ("orders", "paper_venue_orders"):
        over = {"version_id": vid} if table == "orders" else {}
        with pytest.raises(DBAPIError, match=f"account {NEW} may not buy|may not refer"):
            copy_row(ready, table, NEW, client_order_id=other(1), **over)
    # Without a link into the legacy account, the inert state alone refuses it.
    with pytest.raises(DBAPIError, match=f"account {NEW} may not buy; its entries are inert"):
        copy_row(
            ready,
            "orders",
            NEW,
            client_order_id=other(1),
            version_id=vid,
            decision_id=None,
            risk_check_id=None,
        )
    with pytest.raises(DBAPIError, match="its entries are inert"):
        copy_row(ready, "paper_venue_orders", NEW, client_order_id=other(1))


def test_the_new_account_takes_no_capital(ready: REnv) -> None:
    vid = derive(ready, 1).id
    for amount in ("0", "1"):
        with pytest.raises(AccountConflictError, match="takes no more capital"):
            set_to(ready, vid, amount)
        with pytest.raises(DBAPIError, match="takes no more capital"):
            raw_allocation(ready, vid, NEW, amount)


ENABLEMENT: dict[str, Any] = {
    "risk_policy_id": 1,
    "opening_balance": 1000,
    "watchdog_ping_at": "2026-12-23T00:00:00Z",
    "silence_alert_received": True,
    "reauthenticated_at": "2026-12-23T00:00:00Z",
}


@pytest.mark.parametrize("missing", [None, *ENABLEMENT])
def test_the_new_account_cannot_be_enabled(ready: REnv, missing: str | None) -> None:
    """Complete, or without its policy, balance, watchdog, attestation or re-authentication;
    and the same record again (T113). Without a policy of its own that is said first (T112);
    the other conditions come with PH-4 to PH-13."""
    unguarded(ready, "risk_policies", f"UPDATE risk_policies SET account_id = '{NEW}'")  # noqa: S608
    values = {k: None if k == missing else v for k, v in ENABLEMENT.items()}
    match = "needs a risk policy" if missing == "risk_policy_id" else "no account can be enabled"
    names = ", ".join(values)
    for _ in range(2):
        with pytest.raises(DBAPIError, match=match):
            ready.sql(
                f"INSERT INTO paper_account_enablements (account_id, principal_id, {names}) "  # noqa: S608
                f"VALUES ('{NEW}', :p, {', '.join(f':{k}' for k in values)})",
                p=owner_of(ready).id,
                **values,
            )
    with pytest.raises(DBAPIError, match="only the legacy account is paused"):
        move(ready, "inert", "open", account=NEW)
    assert state(ready, NEW) == "inert"


@pytest.mark.parametrize(
    ("field", "value"),
    [*((f, None) for f in ENABLEMENT), ("opening_balance", 0), ("silence_alert_received", False)],
)
def test_an_enablement_record_is_never_incomplete(ready: REnv, field: str, value: Any) -> None:
    """Under the refusal of every record, each field is mandatory in its own right."""
    values = ENABLEMENT | {field: value}
    names = ", ".join(values)
    with pytest.raises(DBAPIError, match=r"null value|ck_paper_account_enablements"):
        unguarded(
            ready,
            "paper_account_enablements",
            f"INSERT INTO paper_account_enablements (account_id, principal_id, {names}) "  # noqa: S608
            f"VALUES ('{NEW}', :p, {', '.join(f':{k}' for k in values)})",
            p=owner_of(ready).id,
            **values,
        )


def test_an_enabled_account_starts_its_evidence_when_it_starts_trading(ready: REnv) -> None:
    """T116's second half, on an account that exists only in this test (M8)."""
    unguarded(
        ready,
        "paper_accounts",
        "INSERT INTO paper_accounts (account_id, accounting_model, entries_state, "
        "quote_currency, venue_account) VALUES ('enabled', 'protective_halt', 'open', 'USD', "
        "'enabled')",
    )
    vid = derive(ready, 1).id
    unguarded(
        ready,
        "strategy_versions",
        "UPDATE strategy_versions SET account_id = 'enabled', state = 'walk_forward' WHERE id = :v",
        v=vid,
    )
    raw_transition(ready, vid, "walk_forward", "paper_trading")
    entered = ready.sql(
        "SELECT created_at FROM strategy_transitions WHERE version_id = :v", v=vid
    ).scalar_one()
    ready.sql("UPDATE strategy_versions SET state = 'paper_trading' WHERE id = :v", v=vid)
    verdict = _run(
        lambda c: evidence.paper_evidence(c, vid, now=entered + timedelta(days=5)), ready.url
    )
    window = next(c for c in verdict.criteria if c["name"] == "window_days")
    assert verdict.since == entered and window["status"] == "not_met"


# -- T98 ---------------------------------------------------------------------------------------


def test_the_migration_restores_the_schema_it_found() -> None:
    assert TEST_DATABASE_URL is not None
    cfg, engine = alembic_config(TEST_DATABASE_URL), create_engine(TEST_DATABASE_URL)
    try:
        migrate_to_empty(TEST_DATABASE_URL)
        command.upgrade(cfg, "0039")
        before = schema(engine)
        command.upgrade(cfg, "0040")
        after = schema(engine)
        command.downgrade(cfg, "0039")
        assert schema(engine) == before
        command.upgrade(cfg, "0040")
        assert schema(engine) == after
    finally:
        engine.dispose()
        migrate_to_empty(TEST_DATABASE_URL)


def test_the_downgrade_waits_for_the_freeze_and_the_holds(ready: REnv) -> None:
    """M4, in the order of the runbook, from a pause in force."""
    cfg = alembic_config(ready.url)

    def refused(match: str) -> None:
        with pytest.raises(RuntimeError, match=match):
            command.downgrade(cfg, "0039")

    order = execute(ready, approved(ready))
    refused("engage Freeze Execution")
    _run(lambda c: kill_switch.engage(c, owner_of(ready), reason="x", via="api"), ready.url)
    refused(r"3 version\(s\) in a paper-trading state are not held")
    engage(ready)
    copied = derive(ready, 1).id
    refused(r"1 version\(s\) belong to another account")
    unguarded(ready, "strategy_versions", "DELETE FROM strategy_versions WHERE id = :v", v=copied)

    def recorded() -> dict[str, Any]:
        """The whole order, less what 0042 and 0044 added."""
        row = dict(ready.sql("SELECT * FROM orders").mappings().one())
        later = ("venue_profile", "profile_version", "stop_price_raw", "stop_tick")
        return {k: v for k, v in row.items() if k not in later}

    kept = recorded()
    command.downgrade(cfg, "0039")
    assert state(ready) == "open"  # what 0039 knows; the holds and the freeze remain
    assert len(_run(holds.active_holds, ready.url)) == 3
    with pytest.raises(DBAPIError, match="is not allowed"):
        ready.sql("UPDATE paper_accounts SET entries_state = 'inert'")
    command.upgrade(cfg, "0040")
    assert state(ready) == "open" and order.client_order_id == kept["client_order_id"]
    assert recorded() == kept


# -- the paper states the database, the checks and the pause agree on --------------------------


def test_the_states_the_database_counts_as_trading_are_the_ones_risk_does() -> None:
    migration = import_module("migrations.versions.20261223_0040_entry_pause")
    assert {s.strip(" '") for s in migration.PAPER_STATES.split(",")} == PAPER_STATES
