"""Research tasks opened by monitoring findings, and recommendations (ADR 0011 §7, slice E).

- Reading tasks needs ``strategies:read``. A task's hypothesis is in the research ledger.
- Closing a task is the owner's alone. It changes no version.
- Drafting a child version from an open task is in ``app.api.drafts`` (the routes that
  hold a model client import nothing from risk).
- Recommendations are the owner's to read, and advisory: this API pauses, releases and
  retires nothing. The owner does that at ``/risk/holds`` and in the lifecycle, as before.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field

from app.api.strategies import Engine, Reader
from app.auth.deps import OwnerPrincipal
from app.research import registry, tasks
from app.risk import holds

router = APIRouter(prefix="/research", tags=["research"])


class TaskOut(BaseModel):
    id: int
    finding_id: int
    hold_id: int
    strategy_id: int
    version_id: int
    version_number: int
    version_state: str
    hypothesis_id: int
    condition: str
    breaches: list[dict[str, str]]
    basis: str
    measured_since: datetime | None
    status: str
    outcome: str | None
    close_reason: str | None
    closed_by: str | None
    closed_at: datetime | None
    created_by: str
    created_at: datetime
    caveat: str = tasks.CAVEAT


class CloseIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    outcome: tasks.TaskOutcome
    reason: Annotated[str, Field(min_length=1, max_length=tasks.MAX_CLOSE_REASON)]


class RecommendationOut(BaseModel):
    task_id: int
    strategy_id: int
    version_id: int
    version_number: int
    action: tasks.Action
    reason: str
    caveat: str
    advisory: str


def _out(t: tasks.Task) -> TaskOut:
    return TaskOut(
        id=t.id,
        finding_id=t.finding_id,
        hold_id=t.hold_id,
        strategy_id=t.strategy_id,
        version_id=t.version_id,
        version_number=t.version_number,
        version_state=t.version_state,
        hypothesis_id=t.hypothesis_id,
        condition=t.condition,
        breaches=list(t.breaches),
        basis=t.basis,
        measured_since=t.measured_since,
        status=t.status,
        outcome=t.outcome,
        close_reason=t.close_reason,
        closed_by=t.closed_by,
        closed_at=t.closed_at,
        created_by=t.created_by,
        created_at=t.created_at,
    )


def _http(exc: Exception) -> HTTPException:
    if isinstance(exc, registry.NotFoundError):
        return HTTPException(status.HTTP_404_NOT_FOUND, str(exc))
    if isinstance(exc, registry.ConflictError):
        return HTTPException(status.HTTP_409_CONFLICT, str(exc))
    return HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc))


ERRORS = (registry.RegistryError, ValueError)


@router.get("/tasks", response_model=list[TaskOut])
async def list_tasks(
    _: Reader, engine: Engine, strategy_id: Annotated[int | None, Query()] = None
) -> list[TaskOut]:
    async with engine.connect() as conn:
        return [_out(t) for t in await tasks.list_tasks(conn, strategy_id)]


@router.get("/tasks/{task_id}", response_model=TaskOut)
async def get_task(task_id: int, _: Reader, engine: Engine) -> TaskOut:
    try:
        async with engine.connect() as conn:
            return _out(await tasks.get_task(conn, task_id))
    except ERRORS as exc:
        raise _http(exc) from exc


@router.post("/tasks/{task_id}/close", response_model=TaskOut)
async def close_task(
    task_id: int, body: CloseIn, principal: OwnerPrincipal, engine: Engine
) -> TaskOut:
    try:
        async with engine.begin() as conn:
            return _out(
                await tasks.close_task(
                    conn, principal, task_id, outcome=body.outcome, reason=body.reason
                )
            )
    except ERRORS as exc:
        raise _http(exc) from exc


@router.get("/recommendations", response_model=list[RecommendationOut])
async def recommendations(_: OwnerPrincipal, engine: Engine) -> list[RecommendationOut]:
    async with engine.connect() as conn:
        held = {h.version_id for h in await holds.active_holds(conn)}
        found = tasks.recommend(await tasks.list_tasks(conn), held)
    return [
        RecommendationOut(
            task_id=r.task_id,
            strategy_id=r.strategy_id,
            version_id=r.version_id,
            version_number=r.version_number,
            action=r.action,
            reason=r.reason,
            caveat=r.caveat,
            advisory=r.advisory,
        )
        for r in found
    ]
