"""The execution cycle (ADR 0010 §13, slice E) against the paper venue in PostgreSQL.

The desk's approval is made at ``CHECK_AT``; its order may trade from the 10:15 bar, which
closes at 10:20.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest

from app.execution.cycle import CycleReport, Desk, ExecutionCycle
from app.execution.executor import Executor
from app.execution.paper import PaperVenue
from app.risk import kill_switch
from tests.auth.test_auth_api import _run
from tests.conftest import requires_db
from tests.execution.test_executor import EXPIRES, FIRST_BAR, Clock, approved, bars, m5, run
from tests.execution.test_notify import Recorder
from tests.execution.test_reconcile import FILLED_AT, Lying, open_alerts
from tests.research.conftest import REnv
from tests.risk.test_checks import CHECK_AT, owner_of

pytestmark = requires_db


def cycle(
    env: REnv, at: Any = CHECK_AT, *, liar: Lying | None = None, notifier: Recorder | None = None
) -> CycleReport:
    async def step(ex: Executor, venue: PaperVenue) -> CycleReport:
        return await ExecutionCycle([Desk(ex, venue)], notifier=notifier).run()

    def wrap(venue: PaperVenue) -> Any:
        if liar is None:
            return venue
        liar.inner = venue
        return liar

    report: CycleReport = run(env, step, Clock(at), wrap=wrap)
    return report


def orders(env: REnv) -> list[tuple[str, str]]:
    rows = env.sql("SELECT purpose, state FROM orders ORDER BY id")
    return [(r.purpose, r.state) for r in rows]


def test_an_approval_is_executed_once(ready: REnv) -> None:
    approved(ready)
    first = cycle(ready)
    assert first.executed == 1 and first.skipped == [] and first.halted is None
    again = cycle(ready)
    assert again.executed == 0
    assert orders(ready) == [("decision", "open")]


def test_an_expired_approval_is_left_alone(ready: REnv) -> None:
    approved(ready)
    report = cycle(ready, EXPIRES + timedelta(minutes=1))
    assert report.executed == 0 and report.skipped == []  # not even tried
    assert orders(ready) == []


def test_a_fill_is_applied_protected_and_marked_in_one_pass(ready: REnv) -> None:
    approved(ready)
    cycle(ready)
    bars(ready, m5(FIRST_BAR))
    report = cycle(ready, FILLED_AT)
    assert (report.matched, report.synced, report.applied) == (1, 1, 1)
    assert report.protected == 1  # the stop; this strategy takes no profit
    assert report.marked
    assert orders(ready) == [("decision", "filled"), ("stop", "open")]
    snapshot = ready.sql(
        "SELECT source FROM paper_account_snapshots ORDER BY id DESC LIMIT 2"
    ).all()
    assert [r.source for r in snapshot] == ["mark", "fill"]
    later = cycle(ready, FILLED_AT + timedelta(minutes=1))
    assert (later.applied, later.protected, later.executed) == (0, 0, 0)
    # Nothing disagrees. The one alert is the monitor's: no monitoring policy is in force.
    assert [a.kind for a in open_alerts(ready)] == ["monitoring_unconfigured"]


def test_a_halt_skips_new_orders_without_failing_the_pass(ready: REnv) -> None:
    approved(ready)
    _run(lambda c: kill_switch.engage(c, owner_of(ready), reason="x", via="api"), ready.url)
    report = cycle(ready)
    assert report.halted is not None and report.executed == 0
    assert orders(ready) == []
    _run(lambda c: kill_switch.release(c, owner_of(ready), reason="y"), ready.url)
    assert cycle(ready).executed == 1


def test_a_failed_reconciliation_stops_the_pass_but_still_alerts(ready: REnv) -> None:
    approved(ready)
    recorder = Recorder()
    with pytest.raises(OSError):
        cycle(ready, liar=Lying(None, broken=True), notifier=recorder)  # type: ignore[arg-type]
    assert orders(ready) == []  # nothing is executed after a failed reconciliation
    assert [a.kind for a in open_alerts(ready)] == ["reconciliation_failed"]
    assert len(recorder.texts) == 1 and "could not finish" in recorder.texts[0]
