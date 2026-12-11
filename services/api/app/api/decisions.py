"""Trade decisions (ADR 0008 §4).

A client may ask for a research decision on the newest closed bar. Paper decisions are
made only by the scheduled job, so no client can put a paper decision on record, and no
endpoint accepts a decision's content: the engine derives it from stored market data.

A client may also ask for an AI explanation of a stored decision (ADR 0008 §5). It is
made by the worker, stored apart from the decision and labelled; it cannot change it.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, ConfigDict, StringConstraints
from sqlalchemy.ext.asyncio import AsyncEngine

from app.api.strategies import Reader, Writer
from app.auth.deps import get_engine
from app.decisions.service import (
    CorruptDecisionError,
    StoredDecision,
    list_decisions,
    make_decision,
)
from app.explanations import service as explanations
from app.knowledge.llm import StructuredLLM
from app.market_data.ingest import PROVIDER
from app.market_data.providers.coinbase import SETTLE_DELAY
from app.research import registry

router = APIRouter(prefix="/strategies/{strategy_id}", tags=["decisions"])
Engine = Annotated[AsyncEngine, Depends(get_engine)]
Instrument = Annotated[str, StringConstraints(pattern=r"^[A-Z0-9]{2,10}-[A-Z]{2,6}$")]


class DecisionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    instrument: Instrument


class DecisionOut(BaseModel):
    id: int
    created: bool
    engine_version: str
    policy_version: str
    created_at: datetime
    decision: dict[str, Any]


def _out(s: StoredDecision) -> DecisionOut:
    return DecisionOut(
        id=s.id,
        created=s.created,
        engine_version=s.engine_version,
        policy_version=s.policy_version,
        created_at=s.created_at,
        decision=s.decision.model_dump(mode="json"),
    )


@router.post("/versions/{number}/decisions", response_model=DecisionOut)
async def research_decision(
    strategy_id: int,
    number: int,
    body: DecisionIn,
    response: Response,
    _: Writer,
    engine: Engine,
) -> DecisionOut:
    """Decide the newest closed bar in research mode. 201 when this call stored the
    decision, 200 when the bar already had one (the first answer stands)."""
    try:
        async with engine.begin() as conn:
            stored = await make_decision(
                conn,
                strategy_id=strategy_id,
                version_number=number,
                instrument=body.instrument,
                mode="research",
                now=datetime.now(UTC),
                settle_delay=SETTLE_DELAY,
                provider=PROVIDER,
            )
    except registry.NotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    response.status_code = status.HTTP_201_CREATED if stored.created else status.HTTP_200_OK
    return _out(stored)


@router.get("/decisions", response_model=list[DecisionOut])
async def decisions(
    strategy_id: int,
    _: Reader,
    engine: Engine,
    version: Annotated[int | None, Query(ge=1)] = None,
    mode: Literal["research", "paper"] | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> list[DecisionOut]:
    """Newest first."""
    async with engine.connect() as conn:
        stored = await list_decisions(conn, strategy_id, version, mode=mode, limit=limit)
    return [_out(s) for s in stored]


class ExplanationOut(BaseModel):
    id: int
    decision_id: int
    decision_sha256: str
    label: str
    status: str
    provider: str
    requested_model: str
    served_model: str | None
    prompt_version: str
    effort: str
    input_sha256: str | None
    model_calls: int
    input_tokens: int
    output_tokens: int
    explanation: dict[str, Any] | None
    content_sha256: str | None
    outcome_detail: str | None
    requested_by: str
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None


def _explanation_http(exc: Exception) -> HTTPException:
    if isinstance(exc, registry.NotFoundError):
        return HTTPException(status.HTTP_404_NOT_FOUND, str(exc))
    return HTTPException(status.HTTP_409_CONFLICT, str(exc))  # a corrupt decision: fail closed


@router.post(
    "/decisions/{decision_id}/explanations",
    response_model=ExplanationOut,
    status_code=status.HTTP_202_ACCEPTED,
)
async def request_explanation(
    strategy_id: int, decision_id: int, principal: Writer, request: Request, engine: Engine
) -> dict[str, Any]:
    """Queue an explanation, or return the one already pending or made for this decision
    with the configured model and prompt."""
    llm: StructuredLLM | None = request.app.state.llm
    if llm is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "no LLM provider is configured")
    try:
        async with engine.begin() as conn:
            return await explanations.request_explanation(
                conn,
                principal,
                llm,
                request.app.state.settings.llm_effort.value,
                strategy_id=strategy_id,
                decision_id=decision_id,
            )
    except (registry.NotFoundError, CorruptDecisionError) as exc:
        raise _explanation_http(exc) from exc


@router.get("/decisions/{decision_id}/explanations", response_model=list[ExplanationOut])
async def list_explanations(
    strategy_id: int, decision_id: int, _: Reader, engine: Engine
) -> list[dict[str, Any]]:
    """Newest first."""
    try:
        async with engine.connect() as conn:
            return await explanations.list_explanations(conn, strategy_id, decision_id)
    except (registry.NotFoundError, CorruptDecisionError) as exc:
        raise _explanation_http(exc) from exc
