"""The strategy monitor (ADR 0011 §5) and its place in the execution cycle, against
PostgreSQL."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from app.auth.service import Principal, PrincipalKind, Scope
from app.decisions.service import make_decision
from app.market_data.ingest import PROVIDER
from app.monitoring.monitor import MonitorReport, run_monitor
from app.monitoring.service import version_health
from app.monitoring.store import MonitoringUnavailableError
from app.risk import alerts, holds
from tests.auth.test_auth_api import _run
from tests.conftest import UNREACHABLE_DATABASE_URL, requires_db
from tests.execution.test_cycle import cycle, orders
from tests.execution.test_executor import approved
from tests.execution.test_notify import Recorder
from tests.monitoring.test_monitoring_db import publish_as
from tests.research.conftest import REnv
from tests.risk.test_checks import CHECK_AT, DECIDED, STRATEGIES, owner_of, principal_of, unguarded
from tests.risk.test_holds import version_id

pytestmark = requires_db

# Test thresholds that only the data condition can reach.
DATA_ONLY: dict[str, Any] = {
    "hold_at_version_drawdown": "1000000",
    "hold_at_consecutive_losses": 100,
    "hold_at_consecutive_data_no_trades": 1,
    "hold_at_decision_gap_bars": 1000,
}


def monitor(env: REnv, at: Any = CHECK_AT, kind: str = "system") -> MonitorReport:
    async def go() -> MonitorReport:
        engine = create_async_engine(env.url)
        try:
            return await run_monitor(engine, principal_of(env, kind), now=at)
        finally:
            await engine.dispose()

    return asyncio.run(go())


def stale_decision(env: REnv, strategy_id: int = 1) -> None:
    """A paper no-trade for want of data: the desk has no candle for the 10:00 bar."""
    stored = _run(
        lambda c: make_decision(
            c,
            strategy_id=strategy_id,
            version_number=1,
            instrument=STRATEGIES[strategy_id],
            mode="paper",
            now=DECIDED + timedelta(hours=1),
            settle_delay=timedelta(seconds=360),
            provider=PROVIDER,
        ),
        env.url,
    )
    assert stored.decision.kind == "no_trade" and stored.decision.reason == "stale_data"


def all_alerts(env: REnv) -> list[Any]:
    return list(
        env.sql("SELECT id, kind, halts, occurrences, acknowledged_at FROM alerts ORDER BY id")
    )


def hold_events(env: REnv) -> list[tuple[int, str, str, str | None]]:
    rows = env.sql("SELECT version_id, action, source, condition FROM strategy_holds ORDER BY id")
    return [(r.version_id, r.action, r.source, r.condition) for r in rows]


def health_now(env: REnv) -> list[Any]:
    found: list[Any] = _run(lambda c: version_health(c, now=CHECK_AT), env.url)
    return found


def acknowledge(env: REnv, alert_id: int) -> None:
    _run(
        lambda c: alerts.acknowledge(c, owner_of(env), alert_id, note="seen", now=CHECK_AT),
        env.url,
    )


# -- without a usable policy -------------------------------------------------------------------


def test_without_a_policy_nothing_is_held_and_the_owner_is_told_once(ready: REnv) -> None:
    stale_decision(ready)
    first = monitor(ready)
    assert first.unconfigured == "no_policy" and first.held == [] and first.evaluated == 0
    monitor(ready)
    (alert,) = all_alerts(ready)
    assert (alert.kind, alert.halts, alert.occurrences) == ("monitoring_unconfigured", False, 2)
    assert hold_events(ready) == []

    acknowledge(ready, alert.id)
    monitor(ready)
    assert len(all_alerts(ready)) == 1  # acknowledged: not raised again for the same cause


def test_a_policy_failing_verification_is_a_new_cause(ready: REnv) -> None:
    monitor(ready)
    acknowledge(ready, all_alerts(ready)[0].id)
    publish_as(ready, owner_of(ready), **DATA_ONLY)
    unguarded(
        ready,
        "monitoring_policies",
        "UPDATE monitoring_policies "
        "SET body = jsonb_set(body, '{hold_at_consecutive_losses}', '5')",
    )
    stale_decision(ready)
    report = monitor(ready)
    assert report.unconfigured == "invalid_policy" and report.held == []
    assert [(a.kind, a.acknowledged_at is None) for a in all_alerts(ready)] == [
        ("monitoring_unconfigured", False),
        ("monitoring_unconfigured", True),
    ]


def test_only_the_system_monitor_runs(ready: REnv) -> None:
    publish_as(ready, owner_of(ready), **DATA_ONLY)
    stale_decision(ready)  # a breach the monitor would hold on
    ready.as_agent(*Scope)
    for kind in ("owner", "agent"):
        with pytest.raises(PermissionError, match="only the system monitor"):
            monitor(ready, kind=kind)
    assert hold_events(ready) == [] and all_alerts(ready) == []


def test_an_unreadable_database_fails_the_pass() -> None:
    async def go() -> None:
        engine = create_async_engine(UNREACHABLE_DATABASE_URL)
        try:
            await run_monitor(
                engine, Principal(1, PrincipalKind.SYSTEM, "s", frozenset()), now=CHECK_AT
            )
        finally:
            await engine.dispose()

    with pytest.raises(MonitoringUnavailableError) as raised:
        asyncio.run(go())
    assert raised.value.reason == "database_unavailable"


# -- holding on a breach -----------------------------------------------------------------------


def test_a_breach_holds_the_version_and_raises_a_warning(ready: REnv) -> None:
    publish_as(ready, owner_of(ready), **DATA_ONLY)
    stale_decision(ready)
    vid = version_id(ready, 1)
    report = monitor(ready)
    assert report.policy_version == 1 and report.evaluated == 3 and report.held == [vid]
    assert hold_events(ready) == [(vid, "hold", "monitor", "data_no_trades")]
    event = _run(lambda c: holds.last_event(c, vid), ready.url)
    assert "simulated (paper)" in event.reason and "threshold 1" in event.reason
    (alert,) = all_alerts(ready)
    assert (alert.kind, alert.halts) == ("strategy_held", False)
    assert _run(alerts.first_halting, ready.url) is None  # other versions keep trading

    again = monitor(ready)
    assert again.held == [] and again.evaluated == 2  # a held version is left alone
    assert len(hold_events(ready)) == 1 and len(all_alerts(ready)) == 1


def test_a_release_starts_the_measurement_afresh(ready: REnv) -> None:
    publish_as(ready, owner_of(ready), **DATA_ONLY)
    stale_decision(ready)
    vid = version_id(ready, 1)
    monitor(ready)
    released = _run(
        lambda c: holds.release(c, owner_of(ready), vid, reason="looked at it"), ready.url
    )
    (measured,) = [h for h in health_now(ready) if h.version_id == vid]
    assert measured.measured_since == released.created_at
    assert measured.consecutive_data_no_trades == 0  # its bar closed before the release
    report = monitor(ready)
    assert report.held == [] and report.evaluated == 3
    assert [e[1] for e in hold_events(ready)] == ["hold", "release"]


def test_a_release_after_the_measurement_is_not_overridden(ready: REnv) -> None:
    vid = version_id(ready, 1)
    system = principal_of(ready, "system")
    _run(lambda c: holds.hold(c, owner_of(ready), vid, reason="by hand"), ready.url)
    _run(lambda c: holds.release(c, owner_of(ready), vid, reason="fine"), ready.url)
    # A monitor that measured before that release (from no release at all) holds nothing.
    event, changed = _run(
        lambda c: holds.hold(
            c, system, vid, reason="old data", condition="decision_gap", measured_since=None
        ),
        ready.url,
    )
    assert changed is False and event.action == "release"
    assert [e[1] for e in hold_events(ready)] == ["hold", "release"]


# -- in the execution cycle --------------------------------------------------------------------


def test_the_cycle_holds_before_it_executes_and_notifies(ready: REnv) -> None:
    approved(ready)  # strategy 1's entry, approved before any breach
    stale_decision(ready)
    publish_as(ready, owner_of(ready), **DATA_ONLY)
    recorder = Recorder()
    report = cycle(ready, notifier=recorder)
    assert report.monitored and report.held == [version_id(ready, 1)]
    assert report.executed == 0 and "held" in report.skipped[0]
    assert orders(ready) == []
    assert len(recorder.texts) == 1 and "monitor held strategy 1" in recorder.texts[0]
    assert "WARNING" in recorder.texts[0] and "New orders are stopped" not in recorder.texts[0]


def test_a_failed_monitor_pass_executes_nothing_but_still_marks(
    ready: REnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    approved(ready)

    async def broken(*_: Any, **__: Any) -> MonitorReport:
        raise RuntimeError("monitor broke")

    marked: list[Any] = []

    async def mark(conn: Any, account_id: str, **kw: Any) -> None:
        marked.append(kw)

    monkeypatch.setattr("app.execution.cycle.run_monitor", broken)
    monkeypatch.setattr("app.execution.cycle.mark", mark)
    with pytest.raises(RuntimeError, match="monitor broke"):
        cycle(ready)
    assert orders(ready) == []  # the approval waits for a monitor pass that completes
    assert len(marked) == 1
