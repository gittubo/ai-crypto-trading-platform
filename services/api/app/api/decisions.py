"""Trade decisions (ADR 0008 §4).

A client may ask for a research decision on the newest closed bar. Paper decisions are
made only by the scheduled job, so no client can put a paper decision on record, and no
endpoint accepts a decision's content: the engine derives it from stored market data.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel, ConfigDict, StringConstraints
from sqlalchemy.ext.asyncio import AsyncEngine

from app.api.strategies import Reader, Writer
from app.auth.deps import get_engine
from app.decisions.service import StoredDecision, list_decisions, make_decision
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
