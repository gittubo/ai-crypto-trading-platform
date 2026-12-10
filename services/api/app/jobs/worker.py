"""Job worker loop: claim, run the handler, record the outcome.

Each step runs in its own transaction: the claim commits before the handler runs, so a
long handler never holds row locks, and a crash leaves the job ``running`` until its lease
expires and another worker reclaims it.
"""

from __future__ import annotations

import asyncio
import contextlib
import traceback
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, Final

from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.logging import get_logger
from app.jobs import queue
from app.jobs.queue import Job

Handler = Callable[[AsyncEngine, Mapping[str, Any]], Awaitable[None]]

DEFAULT_LEASE: Final = timedelta(minutes=10)

log = get_logger(__name__)


class RetryLaterError(Exception):
    """Expected, transient refusal (e.g. clock skew, provider down): retry after a delay."""

    def __init__(self, message: str, *, delay: timedelta = timedelta(minutes=1)) -> None:
        super().__init__(message)
        self.delay = delay


def retry_backoff(attempts: int) -> timedelta:
    return timedelta(seconds=min(30 * 2 ** (attempts - 1), 3600))


@dataclass
class Worker:
    engine: AsyncEngine
    handlers: Mapping[str, Handler]
    worker_id: str
    lease: timedelta = DEFAULT_LEASE
    _kinds: frozenset[str] = field(init=False)

    def __post_init__(self) -> None:
        self._kinds = frozenset(self.handlers)

    async def run_once(self) -> bool:
        """Run at most one job. Returns True if a job was claimed."""
        async with self.engine.begin() as conn:
            job = await queue.claim(
                conn, worker_id=self.worker_id, lease=self.lease, kinds=self._kinds
            )
        if job is None:
            return False
        bound = log.bind(
            job_id=job.id, kind=job.kind, key=job.idempotency_key, attempt=job.attempts
        )
        bound.info("job_started")
        try:
            await self.handlers[job.kind](self.engine, job.payload)
        except RetryLaterError as exc:
            await self._fail(job, f"retry later: {exc}", exc.delay)
            bound.warning("job_deferred", reason=str(exc))
        except Exception as exc:
            await self._fail(job, _describe(exc), retry_backoff(job.attempts))
            bound.error("job_failed", error=_describe(exc))
        else:
            async with self.engine.begin() as conn:
                owned = await queue.complete(conn, job)
            bound.info("job_succeeded") if owned else bound.warning("job_lease_lost")
        return True

    async def run_forever(
        self,
        stop: asyncio.Event,
        *,
        idle_sleep: float = 5.0,
        tick: Callable[[], Awaitable[None]] | None = None,
        tick_every: float = 60.0,
    ) -> None:
        loop = asyncio.get_running_loop()
        next_tick = 0.0
        while not stop.is_set():
            if tick is not None and loop.time() >= next_tick:
                try:
                    await tick()
                except Exception as exc:
                    log.error("scheduler_tick_failed", error=_describe(exc))
                next_tick = loop.time() + tick_every
            try:
                worked = await self.run_once()
            except Exception as exc:  # database unavailable etc.: back off, keep running
                log.error("worker_loop_error", error=_describe(exc))
                worked = False
            if not worked:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), timeout=idle_sleep)

    async def _fail(self, job: Job, error: str, delay: timedelta) -> None:
        async with self.engine.begin() as conn:
            await queue.fail(conn, job, error, retry_delay=delay)


def _describe(exc: BaseException) -> str:
    # Type and message plus the innermost frame; no locals, so no secrets from frames.
    tb = traceback.extract_tb(exc.__traceback__)
    where = f" at {tb[-1].filename.rsplit('/', 1)[-1]}:{tb[-1].lineno}" if tb else ""
    return f"{type(exc).__name__}: {exc}{where}"
