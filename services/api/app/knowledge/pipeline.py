"""Extraction job, chunk persistence and full-text retrieval.

Upload enqueues one ``knowledge.extract`` job per source and extractor version, in the
upload's own transaction. The handler is idempotent: an existing extraction for the same
extractor is never rewritten, a deleted source is a no-op, and a file that cannot yield
text marks the source ``failed`` once instead of retrying forever.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import asdict
from typing import Any, Final

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.core.logging import get_logger
from app.jobs import queue
from app.jobs.worker import Handler
from app.knowledge.blobs import BlobStore
from app.knowledge.extract import EXTRACTOR_VERSION, Extraction, ExtractionError, extract
from app.knowledge.sources import SourceKind

KIND_EXTRACT: Final = "knowledge.extract"
MAX_STATUS_DETAIL: Final = 500

log = get_logger(__name__)


async def enqueue_extraction(conn: AsyncConnection, source_id: int) -> bool:
    return await queue.enqueue(
        conn,
        kind=KIND_EXTRACT,
        key=f"{KIND_EXTRACT}:{source_id}:v{EXTRACTOR_VERSION}",
        payload={"source_id": source_id},
    )


class KnowledgePipeline:
    def __init__(self, store: BlobStore) -> None:
        self.store = store

    def handlers(self) -> dict[str, Handler]:
        return {KIND_EXTRACT: self.handle_extract}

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
            data = await asyncio.to_thread(self.store.read, source.blob_sha256)
            result = await asyncio.to_thread(extract, SourceKind(source.source_kind), data)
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
            await _set_status(conn, source_id, "extracted", None)
        bound.info(
            "knowledge.extracted",
            extractor=result.extractor,
            pages=result.page_count,
            chunks=len(result.chunks),
        )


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
                char_end, page_start, page_end, line_start, line_end)
            VALUES (:extraction_id, :source_id, :ordinal, :text, :char_start, :char_end,
                :page_start, :page_end, :line_start, :line_end)
            """
        ),
        [
            {"extraction_id": extraction_id, "source_id": source_id, **asdict(chunk)}
            for chunk in result.chunks
        ],
    )


_CHUNK_COLUMNS: Final = (
    "c.id, c.source_id, c.ordinal, c.text, c.char_start, c.char_end, c.page_start, "
    "c.page_end, c.line_start, c.line_end, e.extractor"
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


async def search(conn: AsyncConnection, query: str, *, limit: int) -> list[dict[str, Any]]:
    """Full-text search over current chunks, best match first (websearch syntax)."""
    result = await conn.execute(
        text(
            f"SELECT {_CHUNK_COLUMNS}, s.title AS source_title, "  # noqa: S608 - constants
            "ts_rank_cd(c.search, q) AS rank "
            "FROM knowledge_chunks c "
            "JOIN knowledge_extractions e ON e.id = c.extraction_id "
            "JOIN knowledge_sources s ON s.id = c.source_id, "
            "websearch_to_tsquery('english', :q) q "
            f"WHERE c.search @@ q AND {_CURRENT} "
            "ORDER BY rank DESC, c.id LIMIT :limit"
        ),
        {"q": query, "limit": limit},
    )
    return [dict(r) for r in result.mappings()]
