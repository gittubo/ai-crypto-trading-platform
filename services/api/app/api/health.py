"""Liveness and readiness endpoints.

* ``/health/live`` answers whether the process is up. It never touches dependencies,
  so an orchestrator does not restart a healthy process because the database is down.
* ``/health/ready`` answers whether the app can serve real work. It checks each
  dependency and returns 503 if any is unavailable.

Both report the trading mode and that live trading is not permitted, so the operator
can see the safety state at a glance.
"""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Request, Response, status
from pydantic import BaseModel

from app.core.config import Settings
from app.core.logging import get_logger
from app.core.safety import LIVE_TRADING_SUPPORTED, is_live_trading_permitted
from app.db.session import check_database

router = APIRouter(prefix="/health", tags=["health"])
log = get_logger(__name__)


class SafetyStatus(BaseModel):
    trading_mode: str
    live_trading_supported: bool
    live_trading_permitted: bool


class LivenessResponse(BaseModel):
    status: Literal["ok"]
    app_env: str
    safety: SafetyStatus


class DependencyStatus(BaseModel):
    name: str
    status: Literal["ok", "unavailable"]
    detail: str | None = None


class ReadinessResponse(BaseModel):
    status: Literal["ready", "not_ready"]
    dependencies: list[DependencyStatus]
    safety: SafetyStatus


def _safety(settings: Settings) -> SafetyStatus:
    return SafetyStatus(
        trading_mode=settings.trading_mode.value,
        live_trading_supported=LIVE_TRADING_SUPPORTED,
        live_trading_permitted=is_live_trading_permitted(settings.trading_mode),
    )


@router.get("/live", response_model=LivenessResponse)
async def live(request: Request) -> LivenessResponse:
    settings: Settings = request.app.state.settings
    return LivenessResponse(status="ok", app_env=settings.app_env.value, safety=_safety(settings))


@router.get("/ready", response_model=ReadinessResponse)
async def ready(request: Request, response: Response) -> ReadinessResponse:
    settings: Settings = request.app.state.settings
    try:
        await check_database(request.app.state.engine, settings.readiness_timeout_seconds)
        db = DependencyStatus(name="database", status="ok")
    except Exception as exc:
        # Do not echo the exception text: driver errors can contain host/user details.
        log.warning("readiness.database_unavailable", error_type=type(exc).__name__)
        db = DependencyStatus(name="database", status="unavailable", detail=type(exc).__name__)

    dependencies = [db]
    is_ready = all(d.status == "ok" for d in dependencies)
    if not is_ready:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return ReadinessResponse(
        status="ready" if is_ready else "not_ready",
        dependencies=dependencies,
        safety=_safety(settings),
    )
