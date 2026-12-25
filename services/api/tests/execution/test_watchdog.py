"""The watchdog for a pass that hangs (ADR 0010 §13, plan revision 1.47)."""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.config import Settings
from app.execution import watchdog
from app.execution import worker as worker_module
from app.execution.cycle import KIND
from app.execution.pass_lock import PassLocks, pass_locks
from app.risk import alerts
from app.risk.kill_switch import ensure_trading_allowed
from tests.conftest import requires_db
from tests.execution.test_notify import Recorder
from tests.execution.test_worker import with_engine
from tests.research.conftest import REnv

pytestmark = requires_db


async def began(locks: PassLocks, minutes: float) -> None:
    """As if the pass had begun that long ago."""
    await locks._conn.execute(
        text(
            "SELECT set_config('application_name', 'execution_pass:' || "
            "CAST(extract(epoch FROM clock_timestamp()) AS bigint) - CAST(:s AS bigint), false)"
        ),
        {"s": int(minutes * 60)},
    )


def during_a_pass[T](
    env: REnv, minutes: float | None, go: Callable[[AsyncEngine], Awaitable[T]], *accounts: str
) -> T:
    async def run(engine: AsyncEngine) -> T:
        async with pass_locks(engine) as locks:
            for account in accounts or ("legacy",):
                assert await locks.take(account)
            if minutes is not None:
                await began(locks, minutes)
            return await go(engine)

    return with_engine(env, run)


def open_alerts(env: REnv) -> list[Any]:
    return list(
        env.sql(
            "SELECT kind, severity, halts, subject, dedupe_key, occurrences FROM alerts "
            "WHERE acknowledged_at IS NULL ORDER BY id"
        )
    )


def test_a_pass_that_hangs_is_reported_and_the_owner_told_once(ready: REnv) -> None:
    told = Recorder()

    async def twice(engine: AsyncEngine) -> list[list[str]]:
        return [await watchdog.check(engine, told) for _ in range(2)]

    assert during_a_pass(ready, 6, twice) == [["legacy"], ["legacy"]]
    (alert,) = open_alerts(ready)
    assert tuple(alert) == (
        "pass_stuck",
        "critical",
        False,
        "The paper trading pass for account legacy is stuck",
        "pass_stuck",
        2,
    )
    assert len(told.texts) == 1 and told.texts[0].startswith("CRITICAL: The paper trading pass")
    assert "New orders are stopped" not in told.texts[0]


@pytest.mark.parametrize("minutes", [None, 4])
def test_a_pass_that_is_not_late_is_not_reported(ready: REnv, minutes: float | None) -> None:
    """None: the time the pass itself recorded."""
    assert during_a_pass(ready, minutes, lambda e: watchdog.check(e, None)) == []
    assert open_alerts(ready) == []


def test_the_time_is_the_passs_own(ready: REnv) -> None:
    """Without setting a time: what ``pass_locks`` recorded is what is read."""
    now = timedelta(0)
    assert during_a_pass(ready, None, lambda e: watchdog.check(e, None, after=now)) == ["legacy"]


def test_a_pass_that_ended_is_not_reported(ready: REnv) -> None:
    """Its connection goes back to the pool with the old time on it, and no lock."""

    async def go(engine: AsyncEngine) -> list[str]:
        async with pass_locks(engine) as locks:
            assert await locks.take("legacy")
            await began(locks, 60)
        return await watchdog.check(engine, None)

    assert with_engine(ready, go) == []


def test_only_the_accounts_the_pass_holds_are_named(ready: REnv) -> None:
    other = ready.sql(
        "SELECT account_id FROM paper_accounts WHERE account_id <> 'legacy' LIMIT 1"
    ).scalar_one()
    assert during_a_pass(ready, 6, lambda e: watchdog.check(e, None), other) == [other]
    assert [a.dedupe_key for a in open_alerts(ready)] == [f"account:{other}:pass_stuck"]


def test_the_alert_stops_no_trading(ready: REnv) -> None:
    during_a_pass(ready, 6, lambda e: watchdog.check(e, None))

    async def gate(engine: AsyncEngine) -> None:
        async with engine.connect() as conn:
            assert await alerts.first_halting(conn) is None
        await ensure_trading_allowed(engine)

    with_engine(ready, gate)


def test_a_failed_check_does_not_end_the_watch(
    ready: REnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = 0

    async def check(*_: Any) -> list[str]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("database away")
        if calls == 2:
            await asyncio.sleep(60)  # hangs: the watch gives up on it
        return []

    monkeypatch.setattr(watchdog, "check", check)
    monkeypatch.setattr(watchdog, "TIMEOUT", 0.05)

    async def go(engine: AsyncEngine) -> None:
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(1):
                await watchdog.watch(engine, None, every=0.01)

    with_engine(ready, go)
    assert calls > 2


def test_the_worker_reports_its_own_hung_pass(
    ready: REnv, make_settings: Callable[..., Settings], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The one worker hangs in a pass, so no other pass will ever find the lock taken."""
    watch = watchdog.watch

    async def often(engine: AsyncEngine, notifier: Any) -> None:
        await watch(engine, notifier, every=0.1)

    async def hang(engine: AsyncEngine, _: Any) -> None:
        async with pass_locks(engine) as locks:
            assert await locks.take("legacy")
            await began(locks, 6)
            await asyncio.sleep(60)

    monkeypatch.setattr(worker_module, "watch", often)
    monkeypatch.setattr(worker_module, "handlers", lambda _: {KIND: hang})

    async def run() -> None:
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(3):
                await worker_module._run(
                    argparse.Namespace(command="run"), make_settings(database_url=ready.url)
                )

    asyncio.run(run())
    assert [a.kind for a in open_alerts(ready)] == ["pass_stuck"]
