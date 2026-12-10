"""Upload → extraction job → chunks → search, through the HTTP app and the worker."""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from app.jobs.worker import Worker
from app.knowledge.blobs import LocalBlobStore
from app.knowledge.pipeline import KIND_EXTRACT, KnowledgePipeline
from tests.conftest import requires_db
from tests.knowledge.conftest import KEnv
from tests.knowledge.pdfgen import make_pdf

pytestmark = requires_db

COURSE = make_pdf(
    [
        ["Position sizing", "Risk a fixed fraction of equity per trade."],
        ["Breakouts", "A breakout above resistance on rising volume."],
    ]
)


def run_jobs(env: KEnv, store: LocalBlobStore | None = None) -> int:
    async def go() -> int:
        engine = create_async_engine(env.url)
        try:
            pipeline = KnowledgePipeline(store or LocalBlobStore(env.blobs))
            worker = Worker(engine, pipeline.handlers(), worker_id="test")
            ran = 0
            while await worker.run_once():
                ran += 1
            return ran
        finally:
            await engine.dispose()

    return asyncio.run(go())


def _job_states(env: KEnv) -> list[tuple[str, str]]:
    rows = env.sql("SELECT kind, status FROM jobs ORDER BY id")
    return [(r.kind, r.status) for r in rows]


def test_upload_enqueues_extraction_and_worker_produces_cited_chunks(kenv: KEnv) -> None:
    kenv.owner_login()
    source = kenv.upload(COURSE, "course.pdf").json()["source"]
    assert _job_states(kenv) == [(KIND_EXTRACT, "queued")]
    # A duplicate upload adds no second job.
    kenv.upload(COURSE, "again.pdf")
    assert len(_job_states(kenv)) == 1

    assert run_jobs(kenv) == 1
    assert _job_states(kenv) == [(KIND_EXTRACT, "succeeded")]
    detail = kenv.client.get(f"/knowledge/sources/{source['id']}").json()
    assert detail["status"] == "extracted" and detail["status_detail"] is None

    chunks = kenv.client.get(f"/knowledge/sources/{source['id']}/chunks").json()
    assert [(c["page_start"], c["line_start"]) for c in chunks] == [(1, 1), (2, 1)]
    assert "fixed fraction of equity" in chunks[0]["text"]
    assert chunks[0]["extractor"] == "pypdf/1"

    hits = kenv.client.get("/knowledge/search", params={"q": "breakout volume"}).json()
    assert len(hits) == 1
    assert hits[0]["page_start"] == 2 and hits[0]["source_title"] == "My notes"
    assert hits[0]["rank"] > 0
    assert kenv.client.get("/knowledge/search", params={"q": "martingale"}).json() == []


def test_extraction_is_idempotent(kenv: KEnv) -> None:
    kenv.owner_login()
    kenv.upload(b"Trend following notes\n\nBuy strength.", "notes.md")
    run_jobs(kenv)
    before = kenv.sql("SELECT count(*) FROM knowledge_chunks").scalar_one()
    # Force a re-run of the same job: no duplicate extraction or chunks.
    kenv.sql("UPDATE knowledge_sources SET status = 'uploaded'")
    kenv.sql("UPDATE jobs SET status = 'queued', run_after = now()")
    assert run_jobs(kenv) == 1
    assert kenv.sql("SELECT count(*) FROM knowledge_extractions").scalar_one() == 1
    assert kenv.sql("SELECT count(*) FROM knowledge_chunks").scalar_one() == before
    assert kenv.sql("SELECT status FROM knowledge_sources").scalar_one() == "extracted"


def test_unextractable_pdf_fails_once_without_retrying(kenv: KEnv) -> None:
    kenv.owner_login()
    source = kenv.upload(make_pdf([[]]), "scan.pdf").json()["source"]
    assert run_jobs(kenv) == 1
    assert _job_states(kenv) == [(KIND_EXTRACT, "succeeded")]  # no retry storm
    detail = kenv.client.get(f"/knowledge/sources/{source['id']}").json()
    assert detail["status"] == "failed"
    assert "no extractable text" in detail["status_detail"]
    assert kenv.sql("SELECT count(*) FROM knowledge_chunks").scalar_one() == 0


def test_missing_blob_marks_source_failed(kenv: KEnv) -> None:
    kenv.owner_login()
    source = kenv.upload(b"some notes", "n.txt").json()["source"]
    LocalBlobStore(kenv.blobs).delete(source["blob_sha256"])
    run_jobs(kenv)
    detail = kenv.client.get(f"/knowledge/sources/{source['id']}").json()
    assert (detail["status"], detail["status_detail"]) == ("failed", "stored file is missing")


def test_deleted_source_job_is_a_no_op_and_delete_cascades(kenv: KEnv) -> None:
    kenv.owner_login()
    first = kenv.upload(b"alpha notes", "a.txt").json()["source"]
    second = kenv.upload(b"beta notes", "b.txt").json()["source"]
    kenv.client.delete(f"/knowledge/sources/{first['id']}", headers={"X-CSRF-Token": kenv.csrf})
    assert run_jobs(kenv) == 2
    assert _job_states(kenv) == [(KIND_EXTRACT, "succeeded")] * 2
    assert kenv.sql("SELECT count(*) FROM knowledge_extractions").scalar_one() == 1
    # Deleting an extracted source removes its extraction and chunks with it.
    kenv.client.delete(f"/knowledge/sources/{second['id']}", headers={"X-CSRF-Token": kenv.csrf})
    assert kenv.sql("SELECT count(*) FROM knowledge_extractions").scalar_one() == 0
    assert kenv.sql("SELECT count(*) FROM knowledge_chunks").scalar_one() == 0


def test_chunks_are_immutable(kenv: KEnv) -> None:
    kenv.owner_login()
    kenv.upload(b"original wording", "n.txt")
    run_jobs(kenv)
    with pytest.raises(DBAPIError, match="immutable"):
        kenv.sql("UPDATE knowledge_chunks SET text = 'rewritten'")


def test_chunk_and_search_endpoints_need_read_scope(kenv: KEnv) -> None:
    assert kenv.client.get("/knowledge/search", params={"q": "x"}).status_code == 401
    assert kenv.client.get("/knowledge/sources/1/chunks").status_code == 401
    kenv.owner_login()
    assert kenv.client.get("/knowledge/sources/999/chunks").status_code == 404
    assert kenv.client.get("/knowledge/search", params={"q": ""}).status_code == 422
