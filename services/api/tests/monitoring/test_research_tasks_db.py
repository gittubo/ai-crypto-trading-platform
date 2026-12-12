"""Monitoring findings, the research tasks they open and the recommendations (ADR 0011 §7),
against PostgreSQL."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from app.auth.service import Scope
from app.jobs.worker import Handler, Worker
from app.research import drafting, registry
from app.research.drafting import SpecDrafter
from app.research.tasks import CAVEAT, KIND_FINDING, FindingResearcher, open_task
from tests.auth.test_auth_api import _run
from tests.conftest import requires_db
from tests.monitoring.test_monitor import DATA_ONLY, monitor, stale_decision
from tests.monitoring.test_monitoring_db import publish_as
from tests.research.conftest import REnv, insert_claim
from tests.research.test_drafting import FakeLLM, draft
from tests.risk.test_checks import owner_of
from tests.risk.test_holds import version_id

pytestmark = requires_db

TASKS = "/research/tasks"
RECOMMENDATIONS = "/research/recommendations"


def run_jobs(env: REnv, handlers: dict[str, Handler]) -> int:
    async def go() -> int:
        engine = create_async_engine(env.url)
        try:
            worker = Worker(engine, handlers, worker_id="test")
            ran = 0
            while await worker.run_once():
                ran += 1
            return ran
        finally:
            await engine.dispose()

    return asyncio.run(go())


def held(env: REnv) -> int:
    """Strategy 1's version, held by the monitor on data_no_trades. Returns its id."""
    publish_as(env, owner_of(env), **DATA_ONLY)
    stale_decision(env)
    vid = version_id(env, 1)
    assert monitor(env).held == [vid]
    return vid


def researched(env: REnv) -> int:
    vid = held(env)
    assert run_jobs(env, FindingResearcher().handlers()) == 1
    return vid


def state_of(env: REnv, vid: int) -> str:
    return str(env.sql("SELECT state FROM strategy_versions WHERE id = :v", v=vid).scalar())


def test_a_hold_records_its_finding_and_queues_research(ready: REnv) -> None:
    vid = held(ready)
    (finding,) = ready.sql("SELECT * FROM monitoring_findings")
    assert (finding.version_id, finding.condition, finding.basis) == (
        vid,
        "data_no_trades",
        "simulated (paper)",
    )
    hold = ready.sql("SELECT id FROM strategy_holds WHERE action = 'hold'").scalar()
    assert finding.hold_id == hold
    assert finding.breaches[0]["condition"] == "data_no_trades"
    assert finding.breaches[0]["threshold"] == "1"
    (job,) = ready.sql("SELECT kind, payload FROM jobs WHERE kind = :k", k=KIND_FINDING)
    assert job.payload == {"finding_id": finding.id}
    # A pass that holds nothing new records nothing.
    monitor(ready)
    assert ready.sql("SELECT count(*) FROM monitoring_findings").scalar() == 1


def test_the_research_job_opens_one_hypothesis_and_one_task(ready: REnv) -> None:
    vid = researched(ready)
    (task,) = ready.sql("SELECT * FROM research_tasks")
    assert (task.version_id, task.status, task.outcome) == (vid, "open", None)
    (hypothesis,) = ready.sql(
        "SELECT h.*, p.name FROM strategy_hypotheses h JOIN principals p ON p.id = h.created_by"
    )
    assert hypothesis.id == task.hypothesis_id and hypothesis.name == "research-desk"
    assert hypothesis.statement.endswith(CAVEAT)
    assert "research.task_opened" in ready.audit_actions()
    # Run again (a retried job): nothing more is opened.
    assert _run(lambda c: open_task(c, task.finding_id), ready.url) is None
    assert ready.sql("SELECT count(*) FROM research_tasks").scalar() == 1
    assert ready.sql("SELECT count(*) FROM strategy_hypotheses").scalar() == 1
    # The version under research is not changed.
    assert state_of(ready, vid) == "paper_trading"
    assert ready.sql("SELECT count(*) FROM strategy_versions WHERE strategy_id = 1").scalar() == 1


@pytest.mark.parametrize(
    ("statement", "message"),
    [
        ("UPDATE monitoring_findings SET condition = 'x'", "append-only"),
        ("DELETE FROM monitoring_findings", "append-only"),
        ("TRUNCATE monitoring_findings CASCADE", "append-only"),
        (
            "INSERT INTO monitoring_findings (strategy_id, version_id, hold_id, condition, "
            "breaches, basis, created_by) SELECT strategy_id, version_id, hold_id, "
            "condition, breaches, basis, (SELECT id FROM principals WHERE kind = 'owner') "
            "FROM monitoring_findings",
            "only the system monitor",
        ),
        ("DELETE FROM research_tasks", "not allowed"),
        ("TRUNCATE research_tasks CASCADE", "not allowed"),
        ("UPDATE research_tasks SET hypothesis_id = hypothesis_id", "closed once"),
        (
            "UPDATE research_tasks SET status = 'closed', outcome = 'refuted', "
            "close_reason = 'x', closed_at = now(), "
            "closed_by = (SELECT id FROM principals WHERE name = 'research-desk')",
            "only the owner",
        ),
        (
            "INSERT INTO research_tasks (finding_id, strategy_id, version_id, hypothesis_id, "
            "status, created_by) SELECT finding_id, strategy_id, version_id, hypothesis_id, "
            "'open', (SELECT id FROM principals WHERE kind = 'owner') FROM research_tasks",
            "only the system opens",
        ),
    ],
)
def test_the_tables_guard_themselves(ready: REnv, statement: str, message: str) -> None:
    researched(ready)
    with pytest.raises(DBAPIError, match=message):
        ready.sql(statement)


def test_only_the_owner_closes_a_task_once(ready: REnv) -> None:
    vid = researched(ready)
    # Reading tasks needs strategies:read.
    assert ready.as_agent(Scope.KNOWLEDGE_READ).get(TASKS).status_code == 403
    reader = ready.as_agent(Scope.STRATEGIES_READ)
    (listed,) = reader.get(TASKS).json()
    assert listed["status"] == "open" and listed["caveat"] == CAVEAT
    refuted = {"outcome": "refuted", "reason": "x"}
    assert reader.post(f"{TASKS}/1/close", refuted).status_code == 403
    assert reader.get(RECOMMENDATIONS).status_code == 403

    owner = ready.as_owner()
    assert [r["action"] for r in owner.get(RECOMMENDATIONS).json()] == ["keep_held"]
    closed = owner.post(f"{TASKS}/1/close", {"outcome": "confirmed", "reason": "seen in data"})
    assert closed.status_code == 200, closed.text
    assert (closed.json()["status"], closed.json()["outcome"]) == ("closed", "confirmed")
    assert owner.post(f"{TASKS}/1/close", refuted).status_code == 409
    assert "research.task_closed" in ready.audit_actions()
    (rec,) = owner.get(RECOMMENDATIONS).json()
    assert rec["action"] == "retire" and rec["advisory"].startswith("Advisory only")
    # Advisory: the version is still held and not retired.
    assert state_of(ready, vid) == "paper_trading"
    assert ready.sql("SELECT action FROM strategy_holds ORDER BY id DESC LIMIT 1").scalar() == (
        "hold"
    )
    report = owner.get("/strategies/1/report.md").text
    assert "### Task 1: version 1, data_no_trades" in report and CAVEAT in report


def test_a_draft_from_a_task_is_a_child_of_the_version_under_research(ready: REnv) -> None:
    vid = researched(ready)
    owner_principal = owner_of(ready)
    v1 = _run(lambda c: registry.list_versions(c, 1), ready.url)[0]
    tweaked = v1.spec.model_copy(update={"name": "a later revision"})
    _run(
        lambda c: registry.create_version(
            c, owner_principal, strategy_id=1, spec=tweaked, rationale="t"
        ),
        ready.url,
    )
    owner = ready.as_owner()
    claim = insert_claim(owner)
    llm = FakeLLM(draft(cited=[claim]))
    owner.client.app.state.llm = llm  # type: ignore[attr-defined]
    requested = owner.post(f"{TASKS}/1/draft", {"claim_ids": [claim]})
    assert requested.status_code == 202, requested.text
    body = requested.json()
    assert (body["strategy_id"], body["research_task_id"], body["parent_number"]) == (1, 1, 1)

    assert run_jobs(ready, SpecDrafter(llm).handlers()) == 1
    (prompt,) = llm.calls
    assert "Version 1, the version under research" in prompt and "<monitoring_finding>" in prompt
    assert CAVEAT in prompt
    child = owner.get("/strategies/1/versions/3").json()
    assert (child["state"], child["parent_number"]) == ("draft", 1)
    assert state_of(ready, vid) == "paper_trading"  # the version under research is untouched

    # From a closed task nothing is queued.
    owner.post(f"{TASKS}/1/close", {"outcome": "inconclusive", "reason": "x"})
    assert owner.post(f"{TASKS}/1/draft", {"claim_ids": [claim]}).status_code == 409


def test_a_task_drafts_only_for_its_own_strategy(ready: REnv) -> None:
    researched(ready)
    claim = insert_claim(ready.as_owner())
    owner = owner_of(ready)

    async def other(c: Any) -> Any:
        return await drafting.request_draft(
            c,
            owner,
            FakeLLM(),
            "low",
            claim_ids=[claim],
            strategy_id=2,
            new_strategy_name=None,
            guidance=None,
            research_task_id=1,
        )

    with pytest.raises(ValueError, match="its own strategy"):
        _run(other, ready.url)
