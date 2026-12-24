"""FastAPI application factory."""

from __future__ import annotations

import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

import structlog
from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.api.asset_ledger import router as asset_ledger_router
from app.api.auth import router as auth_router
from app.api.comparison import router as comparison_router
from app.api.decisions import router as decisions_router
from app.api.drafts import router as drafts_router
from app.api.drafts import task_router as task_drafts_router
from app.api.execution import router as execution_router
from app.api.health import router as health_router
from app.api.knowledge import router as knowledge_router
from app.api.monitoring import router as monitoring_router
from app.api.research import router as research_router
from app.api.research_tasks import router as research_tasks_router
from app.api.risk import router as risk_router
from app.api.strategies import router as strategies_router
from app.core.config import AppEnv, Settings, get_settings
from app.core.logging import configure_logging, get_logger
from app.db.session import create_engine
from app.knowledge.blobs import LocalBlobStore
from app.knowledge.embeddings import build_embedder
from app.knowledge.llm import llm_from_settings

log = get_logger(__name__)

REQUEST_ID_HEADER = "X-Request-ID"


async def _validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
    """A 422 that says where and why, never what was sent. FastAPI's default echoes each
    error's ``input``, which for a missing field is the whole body: with a password beside
    it, that would hand the password back and into any log of the response."""
    errors = [
        {"loc": list(e.get("loc", ())), "msg": e.get("msg", ""), "type": e.get("type", "")}
        for e in exc.errors()
    ]
    return JSONResponse(status_code=422, content={"detail": errors})


def create_app(settings: Settings | None = None) -> FastAPI:
    # Settings are validated here, before anything else runs: an unsafe configuration
    # (e.g. a live trading mode) stops the process at startup.
    settings = settings or get_settings()
    configure_logging(settings.log_level, settings.log_format)
    is_production = settings.app_env is AppEnv.PRODUCTION

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        app.state.engine = create_engine(settings)
        log.info(
            "app.startup",
            app_env=settings.app_env.value,
            trading_mode=settings.trading_mode.value,
        )
        try:
            yield
        finally:
            await app.state.engine.dispose()
            log.info("app.shutdown")

    app = FastAPI(
        title=settings.app_name,
        lifespan=lifespan,
        # Interactive docs are useful locally but are an unnecessary surface in production.
        docs_url=None if is_production else "/docs",
        redoc_url=None,
        openapi_url=None if is_production else "/openapi.json",
    )
    app.state.settings = settings
    app.add_exception_handler(RequestValidationError, _validation_error)  # type: ignore[arg-type]
    app.state.blob_store = LocalBlobStore(settings.blob_storage_dir)
    app.state.embedder = build_embedder(
        settings.embedding_provider.value, settings.embedding_model, settings.model_cache_dir
    )
    app.state.llm = llm_from_settings(settings)

    if settings.cors_allowed_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=settings.cors_allowed_origins,
            allow_methods=["GET"],
            allow_headers=[REQUEST_ID_HEADER],
            # Credentialed cross-origin calls are not supported: the web app reaches the
            # API same-origin through its own proxy (ADR 0005).
            allow_credentials=False,
        )

    @app.middleware("http")
    async def request_context(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        incoming = request.headers.get(REQUEST_ID_HEADER, "")
        # Accept a caller's id only if it is short and plain; otherwise mint one.
        request_id = (
            incoming
            if 0 < len(incoming) <= 64 and incoming.isascii() and incoming.isprintable()
            else str(uuid.uuid4())
        )
        structlog.contextvars.bind_contextvars(request_id=request_id)
        start = time.perf_counter()
        try:
            response = await call_next(request)
            log.info(
                "http.request",
                method=request.method,
                path=request.url.path,
                status_code=response.status_code,
                duration_ms=round((time.perf_counter() - start) * 1000, 2),
            )
        finally:
            structlog.contextvars.unbind_contextvars("request_id")
        response.headers[REQUEST_ID_HEADER] = request_id
        return response

    app.include_router(health_router)
    app.include_router(auth_router)
    app.include_router(knowledge_router)
    app.include_router(strategies_router)
    app.include_router(research_router)
    app.include_router(comparison_router)
    app.include_router(research_tasks_router)
    app.include_router(drafts_router)
    app.include_router(task_drafts_router)
    app.include_router(decisions_router)
    app.include_router(risk_router)
    app.include_router(asset_ledger_router)
    app.include_router(execution_router)
    app.include_router(monitoring_router)
    return app
