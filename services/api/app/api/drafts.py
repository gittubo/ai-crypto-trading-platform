"""AI drafts of strategy specs (ADR 0006 §6.4). A draft run is asynchronous: the request
is accepted (202) and the worker produces at most one new DRAFT version."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, Request, status
from pydantic import BaseModel, ConfigDict, Field

from app.api.strategies import Engine, Reader, Writer
from app.auth.service import Scope
from app.knowledge.llm import StructuredLLM
from app.research import drafting, registry

router = APIRouter(prefix="/strategy-drafts", tags=["research"])
# A child version drafted from an open research task (ADR 0011 §7).
task_router = APIRouter(prefix="/research/tasks", tags=["research"])


class DraftIn(BaseModel):
    claim_ids: Annotated[list[int], Field(min_length=1, max_length=drafting.MAX_CLAIMS)]
    strategy_id: int | None = None
    new_strategy_name: Annotated[str | None, Field(min_length=1, max_length=120)] = None
    guidance: Annotated[str | None, Field(max_length=drafting.MAX_GUIDANCE)] = None


class DraftOut(BaseModel):
    id: int
    strategy_id: int | None
    new_strategy_name: str | None
    claim_ids: list[int]
    guidance: str | None
    provider: str
    requested_model: str
    served_model: str | None
    prompt_version: str
    effort: str
    input_sha256: str | None
    status: str
    model_calls: int
    input_tokens: int
    output_tokens: int
    cited_claim_ids: list[int] | None
    version_strategy_id: int | None
    version_number: int | None
    outcome_detail: str | None
    research_task_id: int | None = None
    parent_number: int | None = None
    requested_by: str
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None


def _http(exc: Exception) -> HTTPException:
    if isinstance(exc, registry.NotFoundError):
        return HTTPException(status.HTTP_404_NOT_FOUND, str(exc))
    if isinstance(exc, registry.ConflictError):
        return HTTPException(status.HTTP_409_CONFLICT, str(exc))
    return HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc))


ERRORS = (registry.RegistryError, ValueError)


@router.post("", response_model=DraftOut, status_code=status.HTTP_202_ACCEPTED)
async def request_draft(
    body: DraftIn, principal: Writer, request: Request, engine: Engine
) -> dict[str, Any]:
    # The model reads the claims' text, so the requester must be allowed to read it too.
    if not principal.has_scope(Scope.KNOWLEDGE_READ):
        raise HTTPException(status.HTTP_403_FORBIDDEN, f"missing scope {Scope.KNOWLEDGE_READ}")
    llm: StructuredLLM | None = request.app.state.llm
    if llm is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "no LLM provider is configured")
    try:
        async with engine.begin() as conn:
            return await drafting.request_draft(
                conn,
                principal,
                llm,
                request.app.state.settings.llm_effort.value,
                claim_ids=body.claim_ids,
                strategy_id=body.strategy_id,
                new_strategy_name=body.new_strategy_name,
                guidance=body.guidance,
            )
    except ERRORS as exc:
        raise _http(exc) from exc


@router.get("", response_model=list[DraftOut])
async def list_drafts(
    _: Reader, engine: Engine, strategy_id: Annotated[int | None, Query()] = None
) -> list[dict[str, Any]]:
    async with engine.connect() as conn:
        return await drafting.list_drafts(conn, strategy_id)


@router.get("/{run_id}", response_model=DraftOut)
async def get_draft(run_id: int, _: Reader, engine: Engine) -> dict[str, Any]:
    try:
        async with engine.connect() as conn:
            return await drafting.get_draft(conn, run_id)
    except ERRORS as exc:
        raise _http(exc) from exc


class TaskDraftIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    claim_ids: Annotated[list[int], Field(min_length=1, max_length=drafting.MAX_CLAIMS)]
    guidance: Annotated[str | None, Field(max_length=drafting.MAX_GUIDANCE)] = None


@task_router.post("/{task_id}/draft", response_model=DraftOut, status_code=status.HTTP_202_ACCEPTED)
async def draft_from_task(
    task_id: int, body: TaskDraftIn, principal: Writer, request: Request, engine: Engine
) -> dict[str, Any]:
    if not principal.has_scope(Scope.KNOWLEDGE_READ):
        raise HTTPException(status.HTTP_403_FORBIDDEN, f"missing scope {Scope.KNOWLEDGE_READ}")
    llm: StructuredLLM | None = request.app.state.llm
    if llm is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "no LLM provider is configured")
    try:
        async with engine.begin() as conn:
            return await drafting.request_draft(
                conn,
                principal,
                llm,
                request.app.state.settings.llm_effort.value,
                claim_ids=body.claim_ids,
                strategy_id=None,
                new_strategy_name=None,
                guidance=body.guidance,
                research_task_id=task_id,
            )
    except ERRORS as exc:
        raise _http(exc) from exc
