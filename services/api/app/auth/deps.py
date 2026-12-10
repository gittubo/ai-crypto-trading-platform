"""FastAPI dependencies that authenticate requests and enforce authorisation.

Credential sources, in order:
1. ``Authorization: Bearer tpa_...``: an agent token (not ambient, so no CSRF risk).
2. The ``__Host-session`` cookie: an owner session. State-changing methods must also send
   ``X-CSRF-Token``, the value returned at login (or by ``GET /auth/session``).

Everything fails closed: no APP_SECRET_KEY means 503, no valid credential means 401.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Annotated, Final

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncEngine

from app.auth.service import AuthKeys, Principal, Scope, resolve_agent_token, resolve_session
from app.core.config import Settings

SESSION_COOKIE: Final = "__Host-session"
CSRF_HEADER: Final = "X-CSRF-Token"
SAFE_METHODS: Final = frozenset({"GET", "HEAD", "OPTIONS"})

_UNAUTHENTICATED = HTTPException(
    status.HTTP_401_UNAUTHORIZED, "authentication required", {"WWW-Authenticate": "Bearer"}
)


def utcnow() -> datetime:
    return datetime.now(UTC)


def get_engine(request: Request) -> AsyncEngine:
    engine: AsyncEngine = request.app.state.engine
    return engine


def get_auth_keys(request: Request) -> AuthKeys:
    keys: AuthKeys | None = getattr(request.app.state, "auth_keys", None)
    if keys is None:
        settings: Settings = request.app.state.settings
        if settings.app_secret_key is None:
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE, "authentication not configured"
            )
        keys = AuthKeys(settings.app_secret_key.get_secret_value())
        request.app.state.auth_keys = keys
    return keys


async def current_principal(
    request: Request,
    engine: Annotated[AsyncEngine, Depends(get_engine)],
    keys: Annotated[AuthKeys, Depends(get_auth_keys)],
) -> Principal:
    now = utcnow()
    authorization = request.headers.get("Authorization", "")
    if authorization:
        scheme, _, token = authorization.partition(" ")
        if scheme.lower() != "bearer" or not token:
            raise _UNAUTHENTICATED
        async with engine.begin() as conn:
            principal = await resolve_agent_token(conn, token.strip(), now=now)
        if principal is None:
            raise _UNAUTHENTICATED
        return principal

    session_token = request.cookies.get(SESSION_COOKIE)
    if not session_token:
        raise _UNAUTHENTICATED
    async with engine.begin() as conn:
        principal = await resolve_session(conn, session_token, now=now)
    if principal is None:
        raise _UNAUTHENTICATED
    if request.method not in SAFE_METHODS and not keys.csrf_valid(
        session_token, request.headers.get(CSRF_HEADER)
    ):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "missing or invalid CSRF token")
    return principal


CurrentPrincipal = Annotated[Principal, Depends(current_principal)]


async def require_owner(principal: CurrentPrincipal) -> Principal:
    if not principal.is_owner:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "owner only")
    return principal


def require_scope(scope: Scope) -> Callable[[Principal], Awaitable[Principal]]:
    async def dependency(principal: CurrentPrincipal) -> Principal:
        if not principal.has_scope(scope):
            raise HTTPException(status.HTTP_403_FORBIDDEN, f"missing scope {scope.value}")
        return principal

    return dependency


OwnerPrincipal = Annotated[Principal, Depends(require_owner)]
