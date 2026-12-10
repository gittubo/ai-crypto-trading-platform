"""Embedding job and hybrid (full-text + vector) retrieval against PostgreSQL + pgvector."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence

from sqlalchemy.ext.asyncio import create_async_engine

from app.jobs.worker import Worker
from app.knowledge.blobs import LocalBlobStore
from app.knowledge.embeddings import Embedder, HashingEmbedder
from app.knowledge.pipeline import KIND_EMBED, KIND_EXTRACT, KnowledgePipeline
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


def run_jobs(env: KEnv, embedder: Embedder | None) -> int:
    async def go() -> int:
        engine = create_async_engine(env.url)
        try:
            pipeline = KnowledgePipeline(LocalBlobStore(env.blobs), embedder)
            worker = Worker(engine, pipeline.handlers(), worker_id="test")
            ran = 0
            while await worker.run_once():
                ran += 1
            return ran
        finally:
            await engine.dispose()

    return asyncio.run(go())


def _search(env: KEnv, q: str) -> list[dict[str, object]]:
    response = env.client.get("/knowledge/search", params={"q": q})
    assert response.status_code == 200, response.text
    hits: list[dict[str, object]] = response.json()
    return hits


def _ingest(env: KEnv, embedder: Embedder | None = None) -> None:
    env.owner_login()
    env.upload(COURSE, "course.pdf")
    run_jobs(env, embedder)


def test_extraction_enqueues_embedding_and_every_chunk_gets_a_vector(kenv: KEnv) -> None:
    embedder = HashingEmbedder()
    _ingest(kenv, embedder)
    jobs = [(r.kind, r.status) for r in kenv.sql("SELECT kind, status FROM jobs ORDER BY id")]
    assert jobs == [(KIND_EXTRACT, "succeeded"), (KIND_EMBED, "succeeded")]
    rows = kenv.sql(
        "SELECT ce.model, vector_dims(ce.embedding) AS dims FROM knowledge_chunk_embeddings ce"
    ).all()
    chunks = kenv.sql("SELECT count(*) FROM knowledge_chunks").scalar_one()
    assert len(rows) == chunks == 2
    assert {(r.model, r.dims) for r in rows} == {(embedder.model_id, 384)}


def test_hybrid_search_fuses_text_and_vector_matches(kenv: KEnv) -> None:
    _ingest(kenv, HashingEmbedder())
    kenv.client.app.state.embedder = HashingEmbedder()  # type: ignore[attr-defined]

    [exact, *_] = _search(kenv, "breakout volume")
    assert exact["page_start"] == 2
    assert exact["text_rank"] == 1 and exact["vector_rank"] == 1

    # A misspelling defeats full-text search; the vector side still finds the passage.
    [fuzzy, *_] = _search(kenv, "breakuots resistanse")
    assert fuzzy["page_start"] == 2
    assert fuzzy["text_rank"] is None and fuzzy["vector_rank"] == 1

    # Nothing related: the distance cut-off keeps the vector side from returning noise.
    assert _search(kenv, "zzqx") == []


def test_without_embedder_search_is_full_text_only(kenv: KEnv) -> None:
    _ingest(kenv, None)
    assert kenv.sql("SELECT count(*) FROM jobs WHERE kind = :k", k=KIND_EMBED).scalar_one() == 0
    [hit] = _search(kenv, "breakout volume")
    assert hit["text_rank"] == 1 and hit["vector_rank"] is None
    assert _search(kenv, "breakuots resistanse") == []


class _BrokenEmbedder(HashingEmbedder):
    def embed_query(self, text: str) -> list[float]:
        raise RuntimeError("model unavailable")


def test_query_embedding_failure_degrades_to_full_text(kenv: KEnv) -> None:
    _ingest(kenv, HashingEmbedder())
    kenv.client.app.state.embedder = _BrokenEmbedder()  # type: ignore[attr-defined]
    [hit] = _search(kenv, "breakout volume")
    assert hit["text_rank"] == 1 and hit["vector_rank"] is None


class _CountingEmbedder(HashingEmbedder):
    def __init__(self) -> None:
        self.calls = 0

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        self.calls += len(texts)
        return super().embed_documents(texts)


def test_embedding_is_idempotent_and_cascades_on_delete(kenv: KEnv) -> None:
    embedder = _CountingEmbedder()
    _ingest(kenv, embedder)
    assert embedder.calls == 2
    kenv.sql("UPDATE jobs SET status = 'queued', run_after = now() WHERE kind = :k", k=KIND_EMBED)
    run_jobs(kenv, embedder)
    assert embedder.calls == 2  # nothing left to embed
    assert kenv.sql("SELECT count(*) FROM knowledge_chunk_embeddings").scalar_one() == 2

    source_id = kenv.sql("SELECT id FROM knowledge_sources").scalar_one()
    gone = kenv.client.delete(
        f"/knowledge/sources/{source_id}", headers={"X-CSRF-Token": kenv.csrf}
    )
    assert gone.status_code == 204
    assert kenv.sql("SELECT count(*) FROM knowledge_chunk_embeddings").scalar_one() == 0
