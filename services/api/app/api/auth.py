"""Owner login/logout and session introspection."""

from __future__ import annotations

import ipaddress
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncEngine

from app.auth import service
from app.auth.deps import (
    SESSION_COOKIE,
    CurrentPrincipal,
    OwnerPrincipal,
    get_auth_keys,
    get_engine,
    utcnow,
)
from app.auth.service import AuthError, AuthKeys
from app.core.logging import get_logger

router = APIRouter(prefix="/auth", tags=["auth"])
log = get_logger(__name__)


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=100)
    password: str = Field(min_length=1, max_length=1024)
    totp_code: str = Field(min_length=6, max_length=6, pattern=r"^[0-9]{6}$")


class SessionResponse(BaseModel):
    principal: str
    kind: str
    csrf_token: str | None = None
    expires_at: datetime | None = None


def _client_ip(request: Request) -> str | None:
    """The peer address if it is an IP (test clients and unix sockets report names)."""
    host = request.client.host if request.client else None
    try:
        return str(ipaddress.ip_address(host)) if host else None
    except ValueError:
        return None


def _client(request: Request) -> dict[str, Any]:
    return {
        "client_ip": _client_ip(request),
        "user_agent": (request.headers.get("User-Agent") or "")[:300] or None,
    }


@router.post("/login", response_model=SessionResponse)
async def login(
    body: LoginRequest,
    request: Request,
    response: Response,
    engine: Annotated[AsyncEngine, Depends(get_engine)],
    keys: Annotated[AuthKeys, Depends(get_auth_keys)],
) -> SessionResponse:
    now = utcnow()
    client = _client(request)
    async with engine.begin() as conn:
        outcome = await service.authenticate_owner(
            conn,
            keys,
            name=body.username,
            password=body.password,
            totp_code=body.totp_code,
            now=now,
            client=client,
        )
        session = (
            None
            if isinstance(outcome, AuthError)
            else await service.create_session(
                conn,
                keys,
                outcome,
                now=now,
                user_agent=client["user_agent"],
                client_ip=client["client_ip"],
            )
        )
    if session is None:
        log.warning("auth.login_failed")
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid credentials")

    response.set_cookie(
        SESSION_COOKIE,
        session.token,
        max_age=int(service.SESSION_ABSOLUTE.total_seconds()),
        path="/",
        secure=True,
        httponly=True,
        samesite="strict",
    )
    log.info("auth.login_succeeded")
    return SessionResponse(
        principal=body.username,
        kind=service.PrincipalKind.OWNER.value,
        csrf_token=session.csrf_token,
        expires_at=session.expires_at,
    )


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(
    principal: OwnerPrincipal,
    response: Response,
    engine: Annotated[AsyncEngine, Depends(get_engine)],
) -> None:
    async with engine.begin() as conn:
        await service.revoke_session(conn, principal, now=utcnow())
    response.delete_cookie(SESSION_COOKIE, path="/", secure=True, httponly=True, samesite="strict")


class PasswordChange(BaseModel):
    # Unconstrained strings: a validation error must never echo a password back.
    current_password: str
    new_password: str
    totp_code: str


@router.post("/password", status_code=status.HTTP_204_NO_CONTENT)
async def change_password(
    body: PasswordChange,
    principal: OwnerPrincipal,
    request: Request,
    engine: Annotated[AsyncEngine, Depends(get_engine)],
    keys: Annotated[AuthKeys, Depends(get_auth_keys)],
) -> None:
    """The owner's new password, after the current one and a fresh TOTP code. Every other
    session ends; this one stays."""
    async with engine.begin() as conn:  # its own transaction: failure counters are kept
        outcome = await service.authenticate_owner(
            conn,
            keys,
            name=principal.name,
            password=body.current_password,
            totp_code=body.totp_code,
            now=utcnow(),
            client=_client(request),
            event="reauth",
        )
    if isinstance(outcome, AuthError) or outcome != principal.id:
        log.warning("auth.password_change_refused")
        raise HTTPException(status.HTTP_403_FORBIDDEN, "re-authentication failed")
    try:
        async with engine.begin() as conn:
            await service.change_owner_password(
                conn,
                principal,
                current_password=body.current_password,
                new_password=body.new_password,
            )
    except service.PasswordPolicyError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    log.info("auth.password_changed")


@router.get("/session", response_model=SessionResponse)
async def session_info(
    principal: CurrentPrincipal,
    request: Request,
    keys: Annotated[AuthKeys, Depends(get_auth_keys)],
) -> SessionResponse:
    token = request.cookies.get(SESSION_COOKIE)
    return SessionResponse(
        principal=principal.name,
        kind=principal.kind.value,
        csrf_token=keys.csrf_for(token) if principal.is_owner and token else None,
    )
