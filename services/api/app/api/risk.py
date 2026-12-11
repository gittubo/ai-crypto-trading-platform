"""The owner's risk policy (ADR 0009 §2).

Every route is owner-only: agent tokens are never the owner, and no scope grants risk
access. Publishing also re-authenticates with the owner's password and a fresh TOTP code.
The credentials are unconstrained strings in the request model, so a validation error can
never echo them; ``authenticate_owner`` does the checking.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy.ext.asyncio import AsyncEngine

from app.api.auth import _client
from app.auth import service as auth_service
from app.auth.deps import OwnerPrincipal, get_auth_keys, get_engine, utcnow
from app.auth.service import AuthError, AuthKeys
from app.core.logging import get_logger
from app.risk.policy import RiskPolicy
from app.risk.service import (
    MAX_RATIONALE,
    PolicyConflictError,
    RiskUnavailableError,
    StoredPolicy,
    list_policies,
    load_active_policy,
    publish_policy,
)

log = get_logger(__name__)
router = APIRouter(prefix="/risk", tags=["risk"])
Engine = Annotated[AsyncEngine, Depends(get_engine)]
EnvironmentQ = Annotated[Literal["paper"], Query()]


class PolicyOut(BaseModel):
    id: int
    environment: str
    version: int
    verified: bool
    content_sha256: str
    policy: dict[str, Any] | None
    rationale: str
    created_by: str
    created_at: datetime


class ActivePolicyOut(BaseModel):
    environment: str
    available: bool  # False: nothing can be approved
    unavailable_reason: str | None
    detail: str | None
    active: PolicyOut | None


class PublishIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    policy: RiskPolicy
    rationale: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_RATIONALE)
    ]
    expected_version: Annotated[int, Field(ge=1)] | None  # null for the first policy
    password: str
    totp_code: str


def _out(s: StoredPolicy) -> PolicyOut:
    return PolicyOut(
        id=s.id,
        environment=s.environment,
        version=s.version,
        verified=s.verified,
        content_sha256=s.content_sha256,
        policy=s.policy.model_dump(mode="json") if s.policy else None,
        rationale=s.rationale,
        created_by=s.created_by,
        created_at=s.created_at,
    )


@router.get("/policy", response_model=ActivePolicyOut)
async def active(_: OwnerPrincipal, engine: Engine, environment: EnvironmentQ = "paper") -> Any:
    """The policy the risk gateway would use now, or why there is none."""
    try:
        stored = await load_active_policy(engine, environment)
    except RiskUnavailableError as exc:
        return ActivePolicyOut(
            environment=environment,
            available=False,
            unavailable_reason=exc.reason,
            detail=exc.detail,
            active=None,
        )
    return ActivePolicyOut(
        environment=environment,
        available=True,
        unavailable_reason=None,
        detail=None,
        active=_out(stored),
    )


@router.get("/policies", response_model=list[PolicyOut])
async def history(_: OwnerPrincipal, engine: Engine, environment: EnvironmentQ = "paper") -> Any:
    """Every published version, newest first."""
    async with engine.connect() as conn:
        return [_out(s) for s in await list_policies(conn, environment)]


@router.post("/policies", response_model=PolicyOut, status_code=status.HTTP_201_CREATED)
async def publish(
    body: PublishIn,
    principal: OwnerPrincipal,
    request: Request,
    engine: Engine,
    keys: Annotated[AuthKeys, Depends(get_auth_keys)],
) -> Any:
    # Re-authenticate in its own transaction, so failure counters and audit rows are kept
    # even though the publish is refused.
    async with engine.begin() as conn:
        outcome = await auth_service.authenticate_owner(
            conn,
            keys,
            name=principal.name,
            password=body.password,
            totp_code=body.totp_code,
            now=utcnow(),
            client=_client(request),
            event="reauth",
        )
    if isinstance(outcome, AuthError) or outcome != principal.id:
        log.warning("risk.policy_reauth_failed")
        raise HTTPException(status.HTTP_403_FORBIDDEN, "re-authentication failed")
    try:
        async with engine.begin() as conn:
            stored = await publish_policy(
                conn,
                principal,
                body.policy,
                rationale=body.rationale,
                expected_version=body.expected_version,
            )
    except PolicyConflictError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    return _out(stored)
