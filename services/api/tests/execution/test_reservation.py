"""The reservation lifecycle of an approval against expiry and late fills (ADR 0009 §8).

An approved entry reserves its cash and risk from approval until either:
- it has no order and has expired: the executor records no order after expiry; or
- its order is terminal and every fill of it is booked into the paper account.

An order that is still working, unknown, or filled at the venue but not yet synced or
booked keeps the reservation, whatever the approval's expiry says, so no capital is ever
free for a second order while the first can still spend it.

Timeline (from ``tests/execution/test_executor``): checked at 10:12, the intent and the
approval expire at 11:00, and the venue matches on M5 bars from 10:15.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.core import accounts
from app.core.safety import TradingMode
from app.execution.accounting import apply_fills
from app.execution.executor import Executor, NotExecutableError
from app.execution.paper import PaperVenue
from app.execution.types import OrderState
from app.risk import checks
from app.risk.account import account_state
from tests.auth.test_auth_api import _run
from tests.conftest import requires_db
from tests.execution.test_executor import (
    EXPIRES,
    FIRST_BAR,
    Clock,
    approved,
    bars,
    execute,
    m5,
    match_and_sync,
    orders,
)
from tests.research.conftest import REnv
from tests.risk.test_checks import CHECK_AT

pytestmark = requires_db

LATE = EXPIRES + timedelta(minutes=5)  # well after the approval and the intent expired


def pending(env: REnv, at: datetime) -> list[Any]:
    found: list[Any] = _run(lambda c: checks._pending(c, "legacy", at), env.url)
    return found


def reserved_cash(env: REnv, at: datetime) -> Decimal:
    return checks._reserved(pending(env, at)).cash


def test_an_approval_without_an_order_is_released_at_expiry(ready: REnv) -> None:
    check_id = approved(ready)
    assert len(pending(ready, EXPIRES - timedelta(seconds=1))) == 1
    assert pending(ready, EXPIRES) == []
    with pytest.raises(NotExecutableError, match="expired"):
        execute(ready, check_id, Clock(EXPIRES))
    assert orders(ready) == 0  # and so nothing can spend what was released


def test_a_working_order_keeps_its_reservation_past_the_approvals_expiry(ready: REnv) -> None:
    order = execute(ready, approved(ready))
    assert order.state is OrderState.OPEN
    # The approval expired at 11:00; its order has not been synced since. Until it is
    # known to be over, its cash stays reserved.
    assert reserved_cash(ready, LATE) == reserved_cash(ready, CHECK_AT) > 0


def test_a_fill_recorded_late_keeps_the_reservation_until_it_is_booked(ready: REnv) -> None:
    order = execute(ready, approved(ready))
    held = reserved_cash(ready, CHECK_AT)
    assert held > 0
    bars(ready, m5(FIRST_BAR))  # the venue filled it at 10:15 ...

    # ... but nothing learnt of it before the approval expired.
    assert reserved_cash(ready, LATE) == held

    synced = match_and_sync(ready, order.client_order_id, Clock(LATE))
    assert synced.state is OrderState.FILLED
    # Terminal, but its fill is not yet in the account: the account cash still shows the
    # money unspent, so the reservation must still hold it back.
    assert reserved_cash(ready, LATE) == held

    assert _run(lambda c: apply_fills(c, "legacy"), ready.url) == 1
    assert pending(ready, LATE) == []  # released only now ...
    state = _run(lambda c: account_state(c, "legacy"), ready.url)
    fill = ready.sql("SELECT quantity, price, fee FROM fills").one()
    # ... and the account holds what the fill spent instead.
    assert state.cash == Decimal(10000) - fill.quantity * fill.price - fill.fee


def test_an_order_that_expires_unfilled_is_released_once_synced(ready: REnv) -> None:
    order = execute(ready, approved(ready))
    assert len(pending(ready, EXPIRES)) == 1  # still open locally at the deadline
    synced = match_and_sync(ready, order.client_order_id, Clock(EXPIRES))
    assert synced.state is OrderState.EXPIRED and synced.local.filled_quantity == 0
    assert pending(ready, EXPIRES) == []


def test_a_partly_filled_order_reserves_until_its_fills_are_booked(ready: REnv) -> None:
    order = execute(ready, approved(ready))
    thin = str((order.request.quantity * 5).quantize(Decimal(1)))
    bars(ready, m5(FIRST_BAR, volume=thin))
    synced = match_and_sync(ready, order.client_order_id, Clock(LATE))
    assert synced.state is OrderState.EXPIRED and synced.local.filled_quantity > 0
    assert len(pending(ready, LATE)) == 1
    _run(lambda c: apply_fills(c, "legacy"), ready.url)
    assert pending(ready, LATE) == []


class Steps:
    """A clock that reads ``first`` once, then ``after``: the approval is valid when the
    executor starts and has expired by the time it records the order."""

    def __init__(self, first: datetime, after: datetime) -> None:
        self.calls = 0
        self.first, self.after = first, after

    def __call__(self) -> datetime:
        self.calls += 1
        return self.first if self.calls == 1 else self.after


def test_the_executor_rechecks_expiry_when_it_records_the_order(ready: REnv) -> None:
    check_id = approved(ready)
    clock = Steps(EXPIRES - timedelta(seconds=1), EXPIRES)

    async def go() -> None:
        engine = create_async_engine(ready.url)
        try:
            ex = Executor(
                engine, PaperVenue(engine, "legacy", now=clock), mode=TradingMode.PAPER, now=clock
            )
            await ex.execute(check_id)
        finally:
            await engine.dispose()

    with pytest.raises(NotExecutableError, match="expired"):
        asyncio.run(go())
    assert orders(ready) == 0


async def _waiting_for_advisory_lock(conn: Any) -> int:
    row = await conn.execute(
        text(  # pg_locks covers the whole server; other databases may be in use beside this one
            "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted "
            "AND database = (SELECT oid FROM pg_database WHERE datname = current_database())"
        )
    )
    return int(row.scalar_one())


def test_the_executor_records_an_order_only_under_the_reservation_lock(ready: REnv) -> None:
    check_id = approved(ready)

    async def go() -> tuple[int, int]:
        engine = create_async_engine(ready.url)
        try:
            ex = Executor(
                engine,
                PaperVenue(engine, "legacy", now=Clock()),
                mode=TradingMode.PAPER,
                now=Clock(),
            )
            async with engine.connect() as gate, engine.connect() as probe:
                await gate.begin()
                await accounts.lock(gate, "risk_checks", "legacy")  # a check in progress
                task = asyncio.create_task(ex.execute(check_id))
                waiting = 0
                for _ in range(100):
                    waiting = await _waiting_for_advisory_lock(probe)
                    await probe.rollback()
                    if waiting:
                        break
                    await asyncio.sleep(0.05)
                during = int(
                    (await probe.execute(text("SELECT count(*) FROM orders"))).scalar_one()
                )
                await probe.rollback()
                await gate.rollback()  # the check finishes: the executor may go on
                await task
            return waiting, during
        finally:
            await engine.dispose()

    waiting, during = asyncio.run(go())
    assert (waiting, during, orders(ready)) == (1, 0, 1)
