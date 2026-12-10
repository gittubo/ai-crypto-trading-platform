"""PostgreSQL job queue.

* ``enqueue`` is idempotent on ``idempotency_key``.
* ``claim`` takes one due job with ``FOR UPDATE SKIP LOCKED`` so concurrent workers never
  run the same job, and reclaims ``running`` jobs whose lease expired (crashed worker).
* ``complete``/``fail`` only act while the caller still holds the lease, so a worker whose
  lease was reclaimed cannot overwrite the new owner's result.
* Failures retry with backoff until ``max_attempts``; then the job is ``dead`` and needs an
  operator. Handlers must be idempotent: a job can run more than once after a crash.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum
from typing import Any, Final

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

MAX_ERROR_CHARS: Final = 2000


class JobStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    DEAD = "dead"


@dataclass(frozen=True, slots=True)
class Job:
    id: int
    kind: str
    idempotency_key: str
    payload: Mapping[str, Any]
    attempts: int
    max_attempts: int
    locked_by: str


async def enqueue(
    conn: AsyncConnection,
    *,
    kind: str,
    key: str,
    payload: Mapping[str, Any],
    delay: timedelta = timedelta(0),
    max_attempts: int = 5,
) -> bool:
    """Insert a job unless one with ``key`` already exists. Returns True if inserted."""
    result = await conn.execute(
        text(
            """
            INSERT INTO jobs (kind, idempotency_key, payload, max_attempts, run_after)
            VALUES (:kind, :key, CAST(:payload AS jsonb), :max_attempts, now() + :delay)
            ON CONFLICT (idempotency_key) DO NOTHING
            RETURNING id
            """
        ),
        {
            "kind": kind,
            "key": key,
            "payload": _json(payload),
            "max_attempts": max_attempts,
            "delay": delay,
        },
    )
    return result.scalar_one_or_none() is not None


async def requeue(conn: AsyncConnection, key: str) -> bool:
    """Run a finished job (succeeded or dead) again from scratch. False if none is finished."""
    result = await conn.execute(
        text(
            """
            UPDATE jobs
            SET status = 'queued', attempts = 0, run_after = now(), last_error = NULL,
                finished_at = NULL, updated_at = now()
            WHERE idempotency_key = :key AND status IN ('succeeded', 'dead')
            """
        ),
        {"key": key},
    )
    return result.rowcount == 1


async def claim(
    conn: AsyncConnection, *, worker_id: str, lease: timedelta, kinds: frozenset[str]
) -> Job | None:
    """Lock and return one due job, or None. Call inside its own short transaction.

    A reclaimed job whose attempts are already exhausted is marked dead, not run again.
    """
    while True:
        row = (
            await conn.execute(
                text(
                    """
                    UPDATE jobs SET status = 'running', locked_at = now(), locked_by = :worker,
                                    attempts = attempts + 1, updated_at = now()
                    WHERE id = (
                        SELECT id FROM jobs
                        WHERE kind = ANY(:kinds) AND (
                            (status = 'queued' AND run_after <= now())
                            OR (status = 'running' AND locked_at < now() - :lease)
                        )
                        ORDER BY run_after, id
                        FOR UPDATE SKIP LOCKED
                        LIMIT 1
                    )
                    RETURNING id, kind, idempotency_key, payload, attempts, max_attempts
                    """
                ),
                {"worker": worker_id, "lease": lease, "kinds": sorted(kinds)},
            )
        ).one_or_none()
        if row is None:
            return None
        job = Job(
            id=row.id,
            kind=row.kind,
            idempotency_key=row.idempotency_key,
            payload=row.payload,
            attempts=row.attempts,
            max_attempts=row.max_attempts,
            locked_by=worker_id,
        )
        if job.attempts <= job.max_attempts:
            return job
        await _finish(conn, job, JobStatus.DEAD, "lease expired after final attempt")


async def renew(conn: AsyncConnection, job: Job) -> bool:
    """Extend the lease of a job the caller still holds. False if it was lost."""
    result = await conn.execute(
        text(
            "UPDATE jobs SET locked_at = now(), updated_at = now() "
            "WHERE id = :id AND status = 'running' AND locked_by = :worker"
        ),
        {"id": job.id, "worker": job.locked_by},
    )
    return result.rowcount == 1


async def complete(conn: AsyncConnection, job: Job) -> bool:
    return await _finish(conn, job, JobStatus.SUCCEEDED, None)


async def fail(conn: AsyncConnection, job: Job, error: str, *, retry_delay: timedelta) -> bool:
    """Requeue with ``retry_delay`` or, when attempts are exhausted, mark dead."""
    if job.attempts >= job.max_attempts:
        return await _finish(conn, job, JobStatus.DEAD, error)
    result = await conn.execute(
        text(
            """
            UPDATE jobs SET status = 'queued', locked_at = NULL, locked_by = NULL,
                            run_after = now() + :delay, last_error = :error, updated_at = now()
            WHERE id = :id AND status = 'running' AND locked_by = :worker
            """
        ),
        {"id": job.id, "worker": job.locked_by, "delay": retry_delay, "error": _clip(error)},
    )
    return result.rowcount == 1


async def status_counts(conn: AsyncConnection) -> dict[str, dict[str, int]]:
    result = await conn.execute(
        text("SELECT kind, status, count(*) AS n FROM jobs GROUP BY kind, status ORDER BY 1, 2")
    )
    out: dict[str, dict[str, int]] = {}
    for kind, status, n in result:
        out.setdefault(kind, {})[status] = n
    return out


async def _finish(conn: AsyncConnection, job: Job, status: JobStatus, error: str | None) -> bool:
    result = await conn.execute(
        text(
            """
            UPDATE jobs SET status = :status, locked_at = NULL, locked_by = NULL,
                            finished_at = now(), updated_at = now(),
                            last_error = COALESCE(:error, last_error)
            WHERE id = :id AND status = 'running' AND locked_by = :worker
            """
        ),
        {"id": job.id, "worker": job.locked_by, "status": status.value, "error": _clip(error)},
    )
    return result.rowcount == 1


def _clip(error: str | None) -> str | None:
    return None if error is None else error[:MAX_ERROR_CHARS]


def _json(payload: Mapping[str, Any]) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))
