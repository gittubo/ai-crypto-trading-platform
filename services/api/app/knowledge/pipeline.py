"""Extraction and embedding jobs, chunk persistence and hybrid retrieval.

Upload enqueues one ``knowledge.extract`` job per source and extractor version, in the
upload's own transaction. The handler is idempotent: an existing extraction for the same
extractor is never rewritten, a deleted source is a no-op, and a file that cannot yield
text marks the source ``failed`` once instead of retrying forever. When an embedder is
configured, a successful extraction enqueues ``knowledge.embed`` in the same transaction.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import asdict
from datetime import timedelta
from typing import Any, Final

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.core.logging import get_logger
from app.jobs import queue
from app.jobs.worker import Handler, RetryLaterError
from app.knowledge.blobs import BlobStore
from app.knowledge.embeddings import Embedder, to_pgvector
from app.knowledge.extract import EXTRACTOR_VERSION, Extraction, ExtractionError, extract
from app.knowledge.sources import SourceKind
from app.knowledge.transcribe import (
    Transcriber,
    TranscriberUnavailableError,
    transcript_extraction,
)

MODEL_RETRY_DELAY: Final = timedelta(minutes=10)
MEDIA_KINDS: Final = frozenset({SourceKind.AUDIO, SourceKind.VIDEO})

KIND_EXTRACT: Final = "knowledge.extract"
KIND_EMBED: Final = "knowledge.embed"
EMBED_BATCH: Final = 64
RRF_K: Final = 60  # reciprocal rank fusion constant (Cormack et al., 2009)
CANDIDATE_POOL: Final = 50
MAX_STATUS_DETAIL: Final = 500

log = get_logger(__name__)


def _extract_key(source_id: int) -> str:
    return f"{KIND_EXTRACT}:{source_id}:v{EXTRACTOR_VERSION}"


async def enqueue_extraction(conn: AsyncConnection, source_id: int) -> bool:
    return await queue.enqueue(
        conn, kind=KIND_EXTRACT, key=_extract_key(source_id), payload={"source_id": source_id}
    )


async def retry_failed_extractions(conn: AsyncConnection) -> int:
    """Queue extraction again for every failed source, e.g. once transcription is configured."""
    ids = (
        (
            await conn.execute(
                text(
                    "UPDATE knowledge_sources SET status = 'uploaded', status_detail = NULL, "
                    "updated_at = now() "
                    "WHERE status = 'failed' RETURNING id"
                )
            )
        )
        .scalars()
        .all()
    )
    count = 0
    for source_id in ids:
        if await queue.requeue(conn, _extract_key(source_id)) or await enqueue_extraction(
            conn, source_id
        ):
            count += 1
    return count


async def enqueue_embedding(conn: AsyncConnection, extraction_id: int, model_id: str) -> bool:
    return await queue.enqueue(
        conn,
        kind=KIND_EMBED,
        key=f"{KIND_EMBED}:{extraction_id}:{model_id}",
        payload={"extraction_id": extraction_id},
    )


async def enqueue_missing_embeddings(conn: AsyncConnection, model_id: str) -> int:
    """Enqueue embedding for every current extraction with chunks lacking this model."""
    ids = (
        await conn.execute(
            text(
                f"SELECT DISTINCT c.extraction_id FROM knowledge_chunks c WHERE {_CURRENT} "  # noqa: S608
                "AND NOT EXISTS (SELECT 1 FROM knowledge_chunk_embeddings ce "
                "WHERE ce.chunk_id = c.id AND ce.model = :m)"
            ),
            {"m": model_id},
        )
    ).scalars()
    return sum([await enqueue_embedding(conn, i, model_id) for i in ids])


class KnowledgePipeline:
    def __init__(
        self,
        store: BlobStore,
        embedder: Embedder | None = None,
        transcriber: Transcriber | None = None,
    ) -> None:
        self.store = store
        self.embedder = embedder
        self.transcriber = transcriber

    def handlers(self) -> dict[str, Handler]:
        handlers: dict[str, Handler] = {KIND_EXTRACT: self.handle_extract}
        if self.embedder is not None:
            handlers[KIND_EMBED] = self.handle_embed
        return handlers

    async def handle_extract(self, engine: AsyncEngine, payload: Mapping[str, Any]) -> None:
        source_id = int(payload["source_id"])
        bound = log.bind(source_id=source_id)
        async with engine.begin() as conn:
            source = (
                await conn.execute(
                    text(
                        "SELECT source_kind, blob_sha256, status FROM knowledge_sources "
                        "WHERE id = :id FOR UPDATE"
                    ),
                    {"id": source_id},
                )
            ).one_or_none()
            if source is None:
                bound.info("knowledge.extract_skipped", reason="source deleted")
                return
            if source.status == "extracted":
                return
            await _set_status(conn, source_id, "extracting", None)

        try:
            result = await self._extract(SourceKind(source.source_kind), source.blob_sha256)
        except TranscriberUnavailableError as exc:
            # The model, not the recording, is the problem: show it, then retry the job.
            reason = f"transcription model unavailable, will retry: {exc}"
            async with engine.begin() as conn:
                await _set_status(conn, source_id, "failed", reason)
            raise RetryLaterError(reason, delay=MODEL_RETRY_DELAY) from exc
        except (ExtractionError, FileNotFoundError, ValueError) as exc:
            reason = "stored file is missing" if isinstance(exc, FileNotFoundError) else str(exc)
            async with engine.begin() as conn:
                await _set_status(conn, source_id, "failed", reason)
            bound.warning("knowledge.extract_failed", reason=reason)
            return

        async with engine.begin() as conn:
            extraction_id = await _insert_extraction(conn, source_id, result)
            if extraction_id is not None:
                await _insert_chunks(conn, source_id, extraction_id, result)
                if self.embedder is not None:
                    await enqueue_embedding(conn, extraction_id, self.embedder.model_id)
            await _set_status(conn, source_id, "extracted", None)
        bound.info(
            "knowledge.extracted",
            extractor=result.extractor,
            pages=result.page_count,
            chunks=len(result.chunks),
        )

    async def _extract(self, kind: SourceKind, sha256: str) -> Extraction:
        if kind not in MEDIA_KINDS:
            data = await asyncio.to_thread(self.store.read, sha256)
            return await asyncio.to_thread(extract, kind, data)
        if self.transcriber is None:
            raise ExtractionError(
                "transcription is not configured: set TRANSCRIPTION_PROVIDER, then run "
                "knowledge-extract --retry-failed"
            )
        path = self.store.path(sha256)
        if not path.is_file():
            raise FileNotFoundError(sha256)
        transcript = await asyncio.to_thread(self.transcriber.transcribe, path)
        return transcript_extraction(transcript)

    async def handle_embed(self, engine: AsyncEngine, payload: Mapping[str, Any]) -> None:
        """Embed the extraction's chunks that lack a vector for this model, in batches.

        Each batch commits on its own, so a crash resumes where it stopped. A deleted
        source leaves no chunks, which makes this a no-op.
        """
        embedder = self.embedder
        assert embedder is not None  # noqa: S101 - handler is registered only with one
        extraction_id = int(payload["extraction_id"])
        total = 0
        while True:
            async with engine.connect() as conn:
                rows = (
                    await conn.execute(
                        text(
                            "SELECT c.id, c.text FROM knowledge_chunks c "
                            "WHERE c.extraction_id = :e AND NOT EXISTS ("
                            "  SELECT 1 FROM knowledge_chunk_embeddings ce "
                            "  WHERE ce.chunk_id = c.id AND ce.model = :m) "
                            "ORDER BY c.ordinal LIMIT :n"
                        ),
                        {"e": extraction_id, "m": embedder.model_id, "n": EMBED_BATCH},
                    )
                ).all()
            if not rows:
                break
            vectors = await asyncio.to_thread(embedder.embed_documents, [r.text for r in rows])
            async with engine.begin() as conn:
                await conn.execute(
                    text(
                        "INSERT INTO knowledge_chunk_embeddings (chunk_id, model, embedding) "
                        "VALUES (:chunk, :model, CAST(:vec AS vector)) "
                        "ON CONFLICT (chunk_id, model) DO NOTHING"
                    ),
                    [
                        {"chunk": r.id, "model": embedder.model_id, "vec": to_pgvector(v)}
                        for r, v in zip(rows, vectors, strict=True)
                    ],
                )
            total += len(rows)
        log.info("knowledge.embedded", extraction_id=extraction_id, chunks=total)


async def _set_status(
    conn: AsyncConnection, source_id: int, status: str, detail: str | None
) -> None:
    await conn.execute(
        text(
            "UPDATE knowledge_sources SET status = :s, status_detail = :d, updated_at = now() "
            "WHERE id = :id"
        ),
        {"s": status, "d": detail[:MAX_STATUS_DETAIL] if detail else None, "id": source_id},
    )


async def _insert_extraction(
    conn: AsyncConnection, source_id: int, result: Extraction
) -> int | None:
    row = (
        await conn.execute(
            text(
                """
                INSERT INTO knowledge_extractions
                    (source_id, extractor, text_sha256, page_count, char_count, chunk_count)
                VALUES (:source, :extractor, :sha, :pages, :chars, :chunks)
                ON CONFLICT (source_id, extractor) DO NOTHING
                RETURNING id
                """
            ),
            {
                "source": source_id,
                "extractor": result.extractor,
                "sha": result.text_sha256,
                "pages": result.page_count,
                "chars": len(result.full_text),
                "chunks": len(result.chunks),
            },
        )
    ).one_or_none()
    return None if row is None else int(row.id)


async def _insert_chunks(
    conn: AsyncConnection, source_id: int, extraction_id: int, result: Extraction
) -> None:
    if not result.chunks:
        return
    await conn.execute(
        text(
            """
            INSERT INTO knowledge_chunks (extraction_id, source_id, ordinal, text, char_start,
                char_end, page_start, page_end, line_start, line_end, time_start_ms, time_end_ms)
            VALUES (:extraction_id, :source_id, :ordinal, :text, :char_start, :char_end,
                :page_start, :page_end, :line_start, :line_end, :time_start_ms, :time_end_ms)
            """
        ),
        [
            {"extraction_id": extraction_id, "source_id": source_id, **asdict(chunk)}
            for chunk in result.chunks
        ],
    )


_CHUNK_COLUMNS: Final = (
    "c.id, c.source_id, c.ordinal, c.text, c.char_start, c.char_end, c.page_start, "
    "c.page_end, c.line_start, c.line_end, c.time_start_ms, c.time_end_ms, e.extractor"
)
# Only the newest extraction of each source is current; older ones stay for old citations.
_CURRENT: Final = (
    "c.extraction_id = (SELECT max(x.id) FROM knowledge_extractions x "
    "WHERE x.source_id = c.source_id)"
)


async def list_chunks(
    conn: AsyncConnection, source_id: int, *, limit: int, offset: int
) -> list[dict[str, Any]]:
    result = await conn.execute(
        text(
            f"SELECT {_CHUNK_COLUMNS} FROM knowledge_chunks c "  # noqa: S608 - constants
            "JOIN knowledge_extractions e ON e.id = c.extraction_id "
            f"WHERE c.source_id = :source AND {_CURRENT} "
            "ORDER BY c.ordinal LIMIT :limit OFFSET :offset"
        ),
        {"source": source_id, "limit": limit, "offset": offset},
    )
    return [dict(r) for r in result.mappings()]


async def search(
    conn: AsyncConnection,
    query: str,
    *,
    limit: int,
    query_vector: list[float] | None = None,
    model_id: str | None = None,
    max_distance: float = 1.0,
) -> list[dict[str, Any]]:
    """Hybrid retrieval over current chunks.

    Full-text matches (websearch syntax, ``ts_rank_cd``) and, when a query vector is
    given, nearest neighbours by cosine distance (only within ``max_distance``) are each
    ranked, then fused by reciprocal rank: ``sum(1 / (60 + rank))``. ``text_rank`` and
    ``vector_rank`` show which side matched; without a vector this is plain full-text
    search ordered by text rank.
    """
    use_vector = query_vector is not None and model_id is not None
    vector_cte = (
        f"""
        vec AS (
            SELECT c.id, row_number() OVER (ORDER BY ce.embedding <=> v.q, c.id) AS r
            FROM knowledge_chunk_embeddings ce
            JOIN knowledge_chunks c ON c.id = ce.chunk_id,
            (SELECT CAST(:v AS vector) AS q) v
            WHERE ce.model = :model AND {_CURRENT}
              AND (ce.embedding <=> v.q) <= :max_distance
            ORDER BY ce.embedding <=> v.q LIMIT :pool
        ),"""  # noqa: S608 - only constant fragments are interpolated
        if use_vector
        else "vec AS (SELECT NULL::bigint AS id, NULL::bigint AS r WHERE false),"
    )
    sql = f"""
        WITH tsq AS (SELECT websearch_to_tsquery('english', :q) AS q),
        fts AS (
            SELECT c.id, row_number() OVER (
                ORDER BY ts_rank_cd(c.search, tsq.q) DESC, c.id) AS r
            FROM knowledge_chunks c, tsq
            WHERE c.search @@ tsq.q AND {_CURRENT}
            ORDER BY r LIMIT :pool
        ),
        {vector_cte}
        fused AS (
            SELECT coalesce(fts.id, vec.id) AS id, fts.r AS text_rank, vec.r AS vector_rank,
                coalesce(1.0 / (:k + fts.r), 0) + coalesce(1.0 / (:k + vec.r), 0) AS score
            FROM fts FULL OUTER JOIN vec ON vec.id = fts.id
        )
        SELECT {_CHUNK_COLUMNS}, s.title AS source_title, f.score AS rank,
            f.text_rank, f.vector_rank
        FROM fused f
        JOIN knowledge_chunks c ON c.id = f.id
        JOIN knowledge_extractions e ON e.id = c.extraction_id
        JOIN knowledge_sources s ON s.id = c.source_id
        ORDER BY f.score DESC, c.id
        LIMIT :limit
    """  # noqa: S608 - only constant fragments are interpolated
    params: dict[str, Any] = {"q": query, "limit": limit, "pool": CANDIDATE_POOL, "k": RRF_K}
    if use_vector:
        assert query_vector is not None  # noqa: S101 - narrowed above
        params |= {"v": to_pgvector(query_vector), "model": model_id, "max_distance": max_distance}
    result = await conn.execute(text(sql), params)
    return [dict(r) for r in result.mappings()]
