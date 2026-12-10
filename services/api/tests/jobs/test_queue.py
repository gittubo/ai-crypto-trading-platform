"""Job queue and worker semantics against a real PostgreSQL."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.jobs import queue
from app.jobs.queue import Job
from app.jobs.worker import RetryLaterError, Worker
from tests.conftest import requires_db

pytestmark = requires_db

LEASE = timedelta(minutes=10)
KINDS = frozenset({"t"})


@pytest.fixture
async def engine(migrated_db_url: str) -> AsyncIterator[AsyncEngine]:
    eng = create_async_engine(migrated_db_url)
    try:
        yield eng
    finally:
        await eng.dispose()


async def _enqueue(engine: AsyncEngine, key: str, **kw: Any) -> bool:
    async with engine.begin() as conn:
        return await queue.enqueue(conn, kind="t", key=key, payload={"k": key}, **kw)


async def _claim(engine: AsyncEngine, worker: str) -> Job | None:
    async with engine.begin() as conn:
        return await queue.claim(conn, worker_id=worker, lease=LEASE, kinds=KINDS)


async def _row(engine: AsyncEngine, key: str) -> Mapping[str, Any]:
    async with engine.connect() as conn:
        result = await conn.execute(
            text("SELECT * FROM jobs WHERE idempotency_key = :k"), {"k": key}
        )
        return dict(result.mappings().one())


async def _sql(engine: AsyncEngine, sql: str) -> None:
    async with engine.begin() as conn:
        await conn.execute(text(sql))


async def test_enqueue_is_idempotent(engine: AsyncEngine) -> None:
    assert await _enqueue(engine, "a") is True
    assert await _enqueue(engine, "a") is False
    async with engine.connect() as conn:
        assert await queue.status_counts(conn) == {"t": {"queued": 1}}


async def test_claim_respects_run_after_and_kind(engine: AsyncEngine) -> None:
    await _enqueue(engine, "later", delay=timedelta(hours=1))
    async with engine.begin() as conn:
        await queue.enqueue(conn, kind="other", key="o", payload={})
    assert await _claim(engine, "w1") is None


async def test_concurrent_claims_never_share_a_job(engine: AsyncEngine) -> None:
    for i in range(5):
        await _enqueue(engine, f"j{i}")
    got = await asyncio.gather(*(_claim(engine, f"w{i}") for i in range(8)))
    claimed = [j.idempotency_key for j in got if j is not None]
    assert sorted(claimed) == [f"j{i}" for i in range(5)]


async def test_complete_requires_the_lease(engine: AsyncEngine) -> None:
    await _enqueue(engine, "a")
    job = await _claim(engine, "w1")
    assert job is not None and job.attempts == 1
    # Lease expires; another worker reclaims it.
    await _sql(engine, "UPDATE jobs SET locked_at = now() - interval '1 hour'")
    stolen = await _claim(engine, "w2")
    assert stolen is not None and stolen.id == job.id and stolen.attempts == 2
    async with engine.begin() as conn:
        assert await queue.complete(conn, job) is False  # old owner cannot finish it
        assert await queue.complete(conn, stolen) is True
    assert (await _row(engine, "a"))["status"] == "succeeded"


async def test_fail_retries_with_delay_then_goes_dead(engine: AsyncEngine) -> None:
    await _enqueue(engine, "a", max_attempts=2)
    job = await _claim(engine, "w1")
    assert job is not None
    async with engine.begin() as conn:
        await queue.fail(conn, job, "boom", retry_delay=timedelta(hours=1))
    row = await _row(engine, "a")
    assert row["status"] == "queued" and row["last_error"] == "boom"
    assert await _claim(engine, "w1") is None  # not due yet

    await _sql(engine, "UPDATE jobs SET run_after = now()")
    job = await _claim(engine, "w1")
    assert job is not None and job.attempts == 2
    async with engine.begin() as conn:
        await queue.fail(conn, job, "boom again", retry_delay=timedelta(0))
    row = await _row(engine, "a")
    assert row["status"] == "dead" and row["last_error"] == "boom again"
    assert await _claim(engine, "w1") is None


async def test_expired_final_attempt_is_marked_dead_not_rerun(engine: AsyncEngine) -> None:
    await _enqueue(engine, "a", max_attempts=1)
    assert await _claim(engine, "w1") is not None
    await _sql(engine, "UPDATE jobs SET locked_at = now() - interval '1 hour'")
    assert await _claim(engine, "w2") is None
    row = await _row(engine, "a")
    assert row["status"] == "dead" and "lease expired" in row["last_error"]


async def test_db_rejects_running_without_lock(engine: AsyncEngine) -> None:
    await _enqueue(engine, "a")
    with pytest.raises(Exception, match="ck_jobs_lock_matches_status"):
        await _sql(engine, "UPDATE jobs SET status = 'running'")


async def test_worker_records_success_failure_and_deferral(engine: AsyncEngine) -> None:
    ran: list[str] = []

    async def handler(_: AsyncEngine, payload: Mapping[str, Any]) -> None:
        key = payload["k"]
        ran.append(key)
        if key == "bad":
            raise ValueError("handler exploded")
        if key == "later":
            raise RetryLaterError("clock skew", delay=timedelta(minutes=7))

    for key in ("ok", "bad", "later"):
        await _enqueue(engine, key)
    worker = Worker(engine, {"t": handler}, worker_id="w1")
    while await worker.run_once():
        pass

    assert sorted(ran) == ["bad", "later", "ok"]
    assert (await _row(engine, "ok"))["status"] == "succeeded"
    bad = await _row(engine, "bad")
    assert bad["status"] == "queued" and bad["last_error"].startswith("ValueError: handler")
    later = await _row(engine, "later")
    assert later["status"] == "queued" and "clock skew" in later["last_error"]
    async with engine.connect() as conn:
        delay = (
            await conn.execute(
                text("SELECT run_after - updated_at FROM jobs WHERE idempotency_key = 'later'")
            )
        ).scalar_one()
    assert delay == timedelta(minutes=7)


async def test_heartbeat_keeps_a_long_job_from_being_reclaimed(engine: AsyncEngine) -> None:
    short = timedelta(milliseconds=300)
    stolen: list[Job | None] = []

    async def slow(_: AsyncEngine, payload: Mapping[str, Any]) -> None:
        # Run for several lease lengths; meanwhile another worker tries to take the job.
        for _attempt in range(4):
            await asyncio.sleep(0.3)
            async with engine.begin() as conn:
                stolen.append(await queue.claim(conn, worker_id="w2", lease=short, kinds=KINDS))

    await _enqueue(engine, "long")
    worker = Worker(engine, {"t": slow}, worker_id="w1", lease=short)
    assert await worker.run_once()
    assert stolen == [None, None, None, None]
    row = await _row(engine, "long")
    assert (row["status"], row["attempts"]) == ("succeeded", 1)
