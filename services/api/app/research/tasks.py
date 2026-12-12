"""Research tasks opened by monitoring findings, and advisory recommendations (ADR 0011 §7,
slice E).

- When the monitor holds a version it records a finding and queues ``KIND_FINDING``. The
  handler here opens one hypothesis in the research ledger and one research task per
  finding, as the ``research-desk`` system principal. It is idempotent per finding. The
  text is built deterministically from the finding; no model is called.
- A hypothesis states an observed association between the version and the condition it
  reached. It never claims a cause: that is what the task is for.
- The task never changes the version it is about. The owner may request an AI draft of a
  child version from it (``drafting.request_draft(research_task_id=...)``); the draft is a
  new DRAFT version and goes through every gate like any other.
- The owner closes a task once, with an outcome: confirmed (the weakness is real),
  refuted (it is not) or inconclusive.
- ``recommend`` turns tasks and the versions' current state into recommendations to
  pause, keep holding, release or retire. They are advisory: nothing here pauses,
  releases or retires anything. Those stay the owner's own actions, where they always were.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence, Set
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any, Final

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.auth.service import Principal, PrincipalKind, audit
from app.core.logging import get_logger
from app.jobs.worker import Handler
from app.research import ledger
from app.research.registry import ConflictError, NotFoundError

KIND_FINDING: Final = "research.monitoring_finding"  # app.monitoring.findings must match
SYSTEM_PRINCIPAL: Final = "research-desk"
MAX_CLOSE_REASON: Final = 2000
CAVEAT: Final = (
    "An observed association between this version and the monitoring condition; "
    "no cause has been shown."
)
ADVISORY: Final = (
    "Advisory only: nothing has been paused, released or retired. Those are the owner's actions."
)
log = get_logger(__name__)

# What each condition suggests may have weakened, and what would show it has not.
_SUSPECT: Final[Mapping[str, tuple[str, str]]] = {
    "version_drawdown": (
        "its losses on paper exceed what the owner accepts for one version",
        "the drawdown is explained by a single event outside the strategy's rules (a data "
        "fault, a fill error or a cost mistake)",
    ),
    "consecutive_losses": (
        "its losing streak on paper is longer than the owner accepts",
        "a streak of that length is common in the version's own backtest trades",
    ),
    "data_no_trades": (
        "it stopped trading on fresh data although market data kept arriving",
        "its entry conditions were simply not met by the market in that period",
    ),
    "decision_gap": (
        "its decisions stopped arriving although it is monitored",
        "the gap is traced to an operational cause (a stopped job or missing data) and not "
        "to the strategy",
    ),
    "drift_expectancy": (
        "its expectancy per trade on paper is well below what walk-forward testing showed",
        "on a fresh paper period at least as long, its expectancy is back within the "
        "owner's shortfall threshold",
    ),
    "drift_frequency": (
        "it trades far more or far less often on paper than walk-forward testing showed",
        "on a fresh paper period at least as long, its trade frequency is back within the "
        "owner's ratio",
    ),
    "drift_cost": (
        "its costs per round trip on paper are well above what the backtest assumed",
        "the excess is traced to the cost model and not to the strategy's entries and exits",
    ),
}


class TaskOutcome(StrEnum):
    CONFIRMED = "confirmed"
    REFUTED = "refuted"
    INCONCLUSIVE = "inconclusive"


class Action(StrEnum):
    PAUSE = "pause"  # a live version: pause it through the lifecycle
    KEEP_HELD = "keep_held"  # research is open: leave the hold in place
    RELEASE = "release"  # refuted: the hold no longer has a reason
    RETIRE = "retire"  # confirmed: the version should not trade again
    DECIDE = "decide"  # inconclusive and still held: the owner's call


@dataclass(frozen=True, slots=True)
class Task:
    id: int
    finding_id: int
    hold_id: int
    strategy_id: int
    version_id: int
    version_number: int
    version_state: str
    hypothesis_id: int
    condition: str
    breaches: tuple[dict[str, str], ...]
    basis: str
    measured_since: datetime | None
    status: str
    outcome: str | None
    close_reason: str | None
    closed_by: str | None
    closed_at: datetime | None
    created_by: str
    created_at: datetime


@dataclass(frozen=True, slots=True)
class Recommendation:
    task_id: int
    strategy_id: int
    version_id: int
    version_number: int
    action: Action
    reason: str
    caveat: str = CAVEAT
    advisory: str = ADVISORY


# -- pure ---------------------------------------------------------------------------------


def _breach_text(breaches: Sequence[Mapping[str, str]]) -> str:
    return "; ".join(
        f"{b['condition']}: {b['detail']} (threshold {b['threshold']})" for b in breaches
    )


def hypothesis_text(
    *,
    strategy_id: int,
    version_number: int,
    condition: str,
    breaches: Sequence[Mapping[str, str]],
    basis: str,
    measured_since: datetime | None,
) -> tuple[str, str]:
    """The hypothesis statement and its falsification, from the finding alone."""
    suspect, refuted_if = _SUSPECT.get(
        condition, ("it reached a monitoring condition", "the condition does not recur")
    )
    since = measured_since.isoformat() if measured_since else "its first paper trade"
    statement = (
        f"Version {version_number} of strategy {strategy_id} reached the monitoring "
        f"condition {condition} ({basis}, measured since {since}): {_breach_text(breaches)}. "
        f"Hypothesis: {suspect}, and this reflects a weakness of the version rather than "
        f"chance. {CAVEAT}"
    )
    falsification = (
        f"Refuted if {refuted_if}; or if the version, released and measured afresh over a "
        "period at least as long, does not reach the condition again. Paper results are "
        "simulated; a refutation on paper is not evidence for live trading."
    )
    if len(statement) > 2000:  # keep the caveat when the breach details are long
        statement = statement[: 2000 - len(CAVEAT) - 2] + "… " + CAVEAT
    return statement[:2000], falsification[:2000]


def recommend(tasks: Sequence[Task], held_version_ids: Set[int]) -> list[Recommendation]:
    """At most one recommendation per version, from its newest task. Advisory only."""
    newest: dict[int, Task] = {}
    for t in tasks:
        if t.version_id not in newest or t.id > newest[t.version_id].id:
            newest[t.version_id] = t
    out: list[Recommendation] = []
    for t in sorted(newest.values(), key=lambda x: x.id):
        held = t.version_id in held_version_ids
        if t.version_state == "retired":
            continue
        action: Action | None = None
        reason = ""
        if t.status == "open":
            if t.version_state == "live":
                action = Action.PAUSE
                reason = f"research task {t.id} on {t.condition} is open and the version is live"
            elif held:
                action = Action.KEEP_HELD
                reason = f"research task {t.id} on {t.condition} is still open"
        elif t.outcome == TaskOutcome.CONFIRMED:
            action = Action.RETIRE
            reason = f"research task {t.id} confirmed the weakness on {t.condition}"
        elif t.outcome == TaskOutcome.REFUTED and held:
            action = Action.RELEASE
            reason = (
                f"research task {t.id} refuted the weakness on {t.condition}, and the "
                "version is still held"
            )
        elif t.outcome == TaskOutcome.INCONCLUSIVE and held:
            action = Action.DECIDE
            reason = (
                f"research task {t.id} on {t.condition} was inconclusive, and the version "
                "is still held"
            )
        if action is not None:
            out.append(
                Recommendation(t.id, t.strategy_id, t.version_id, t.version_number, action, reason)
            )
    return out


# -- reads --------------------------------------------------------------------------------

_SELECT: Final = """
    SELECT t.id, t.finding_id, f.hold_id, t.strategy_id, t.version_id,
           v.number AS version_number, v.state AS version_state, t.hypothesis_id,
           f.condition, f.breaches, f.basis, f.measured_since, t.status, t.outcome,
           t.close_reason, pc.name AS closed_by, t.closed_at, p.name AS created_by,
           t.created_at
    FROM research_tasks t
    JOIN monitoring_findings f ON f.id = t.finding_id
    JOIN strategy_versions v ON v.id = t.version_id
    JOIN principals p ON p.id = t.created_by
    LEFT JOIN principals pc ON pc.id = t.closed_by
"""


def _breaches(value: Any) -> list[dict[str, str]]:
    return value if isinstance(value, list) else json.loads(value)


def _task(row: Any) -> Task:
    return Task(
        id=row.id,
        finding_id=row.finding_id,
        hold_id=row.hold_id,
        strategy_id=row.strategy_id,
        version_id=row.version_id,
        version_number=row.version_number,
        version_state=row.version_state,
        hypothesis_id=row.hypothesis_id,
        condition=row.condition,
        breaches=tuple(_breaches(row.breaches)),
        basis=row.basis,
        measured_since=row.measured_since,
        status=row.status,
        outcome=row.outcome,
        close_reason=row.close_reason,
        closed_by=row.closed_by,
        closed_at=row.closed_at,
        created_by=row.created_by,
        created_at=row.created_at,
    )


async def list_tasks(conn: AsyncConnection, strategy_id: int | None = None) -> list[Task]:
    rows = await conn.execute(
        text(
            _SELECT + " WHERE CAST(:s AS bigint) IS NULL OR t.strategy_id = :s"
            " ORDER BY t.id DESC LIMIT 500"
        ),
        {"s": strategy_id},
    )
    return [_task(r) for r in rows]


async def get_task(conn: AsyncConnection, task_id: int) -> Task:
    row = (await conn.execute(text(_SELECT + " WHERE t.id = :id"), {"id": task_id})).one_or_none()
    if row is None:
        raise NotFoundError("research task not found")
    return _task(row)


# -- writes -------------------------------------------------------------------------------


async def close_task(
    conn: AsyncConnection,
    principal: Principal,
    task_id: int,
    *,
    outcome: TaskOutcome,
    reason: str,
) -> Task:
    """The owner closes an open task once, with an outcome. It changes no version."""
    if principal.kind is not PrincipalKind.OWNER:
        raise PermissionError("only the owner closes a research task")
    reason = reason.strip()
    if not 1 <= len(reason) <= MAX_CLOSE_REASON:
        raise ValueError(f"reason must be 1 to {MAX_CLOSE_REASON} characters")
    status = (
        await conn.execute(
            text("SELECT status FROM research_tasks WHERE id = :id FOR UPDATE"), {"id": task_id}
        )
    ).scalar_one_or_none()
    if status is None:
        raise NotFoundError("research task not found")
    if status != "open":
        raise ConflictError("this research task is already closed")
    await conn.execute(
        text(
            "UPDATE research_tasks SET status = 'closed', outcome = :o, close_reason = :r, "
            "closed_by = :p, closed_at = now() WHERE id = :id"
        ),
        {"id": task_id, "o": outcome.value, "r": reason, "p": principal.id},
    )
    await audit(
        conn,
        actor=principal.name,
        action="research.task_closed",
        payload={"task_id": task_id, "outcome": outcome.value},
    )
    return await get_task(conn, task_id)


async def _system(conn: AsyncConnection) -> Principal:
    row = (
        await conn.execute(
            text(
                "SELECT id, name FROM principals WHERE name = :n AND kind = 'system' "
                "AND disabled_at IS NULL"
            ),
            {"n": SYSTEM_PRINCIPAL},
        )
    ).one_or_none()
    if row is None:  # fail closed: no task is opened under another name
        raise RuntimeError(f"system principal {SYSTEM_PRINCIPAL!r} is missing or disabled")
    return Principal(row.id, PrincipalKind.SYSTEM, row.name, frozenset())


async def open_task(conn: AsyncConnection, finding_id: int) -> int | None:
    """Open the hypothesis and the task for a finding. Returns the task id, or None if the
    finding has one already (the job ran before) or does not exist."""
    finding = (
        await conn.execute(
            text(
                "SELECT f.id, f.strategy_id, f.version_id, f.condition, f.breaches, f.basis, "
                "f.measured_since, v.number FROM monitoring_findings f "
                "JOIN strategy_versions v ON v.id = f.version_id WHERE f.id = :id FOR SHARE OF f"
            ),
            {"id": finding_id},
        )
    ).one_or_none()
    if finding is None:
        return None
    exists = (
        await conn.execute(
            text("SELECT id FROM research_tasks WHERE finding_id = :f"), {"f": finding_id}
        )
    ).scalar_one_or_none()
    if exists is not None:
        return None
    principal = await _system(conn)
    statement, falsification = hypothesis_text(
        strategy_id=finding.strategy_id,
        version_number=finding.number,
        condition=finding.condition,
        breaches=_breaches(finding.breaches),
        basis=finding.basis,
        measured_since=finding.measured_since,
    )
    hypothesis = await ledger.create_hypothesis(
        conn,
        principal,
        strategy_id=finding.strategy_id,
        statement=statement,
        falsification=falsification,
    )
    # A concurrent run for the same finding fails here on the unique key and rolls back,
    # hypothesis included.
    task_id = (
        await conn.execute(
            text(
                "INSERT INTO research_tasks (finding_id, strategy_id, version_id, "
                "hypothesis_id, status, created_by) VALUES (:f, :s, :v, :h, 'open', :p) "
                "RETURNING id"
            ),
            {
                "f": finding_id,
                "s": finding.strategy_id,
                "v": finding.version_id,
                "h": hypothesis.id,
                "p": principal.id,
            },
        )
    ).scalar_one()
    await audit(
        conn,
        actor=principal.name,
        action="research.task_opened",
        payload={
            "task_id": task_id,
            "finding_id": finding_id,
            "version_id": finding.version_id,
            "hypothesis_id": hypothesis.id,
        },
    )
    return int(task_id)


class FindingResearcher:
    def handlers(self) -> dict[str, Handler]:
        return {KIND_FINDING: self.handle}

    async def handle(self, engine: AsyncEngine, payload: Mapping[str, Any]) -> None:
        finding_id = int(payload["finding_id"])
        async with engine.begin() as conn:
            task_id = await open_task(conn, finding_id)
        if task_id is not None:
            log.info("research.task_opened", finding_id=finding_id, task_id=task_id)
