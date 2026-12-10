"""Knowledge source upload, listing and deletion."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Annotated, Any, Final, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy.ext.asyncio import AsyncEngine
from starlette.datastructures import UploadFile

from app.auth.deps import OwnerPrincipal, get_engine, require_scope, utcnow
from app.auth.service import Principal, Scope
from app.core.logging import get_logger
from app.knowledge import claims, pipeline, sources
from app.knowledge.blobs import BlobStore, BlobTooLargeError
from app.knowledge.embeddings import Embedder
from app.knowledge.llm import StructuredLLM
from app.knowledge.sources import ContentInspector, RightsBasis, SourceMetadata

router = APIRouter(prefix="/knowledge", tags=["knowledge"])
log = get_logger(__name__)

READ_CHUNK: Final = 1024 * 1024
MULTIPART_OVERHEAD: Final = 64 * 1024

KnowledgeReader = Annotated[Principal, Depends(require_scope(Scope.KNOWLEDGE_READ))]


class SourceOut(BaseModel):
    id: int
    title: str
    source_kind: str
    media_type: str
    original_filename: str | None
    blob_sha256: str
    size_bytes: int
    author: str | None
    acquired_from: str | None
    rights_basis: str
    rights_note: str | None
    allow_ai_processing: bool
    status: str
    status_detail: str | None
    created_at: datetime


class ChunkOut(BaseModel):
    id: int
    source_id: int
    ordinal: int
    text: str
    char_start: int
    char_end: int
    page_start: int | None
    page_end: int | None
    line_start: int
    line_end: int
    time_start_ms: int | None  # recordings: where the chunk's speech starts and ends
    time_end_ms: int | None
    extractor: str


class SearchHit(ChunkOut):
    source_title: str
    rank: float  # fused reciprocal-rank score; higher is better
    text_rank: int | None  # position among full-text matches, if it matched
    vector_rank: int | None  # position among semantic neighbours, if it matched


class ClaimRunOut(BaseModel):
    id: int
    source_id: int
    provider: str
    requested_model: str
    prompt_version: str
    effort: str
    input_sha256: str | None
    status: str
    batches: int
    refused_batches: int
    claims_accepted: int
    claims_rejected: int
    input_tokens: int
    output_tokens: int
    error: str | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None


class ClaimOut(BaseModel):
    id: int
    run_id: int
    source_id: int
    chunk_id: int
    origin: str
    kind: str
    statement: str
    quote: str
    instruments: list[str]
    timeframes: list[str]
    served_model: str | None
    prompt_version: str
    review_status: str
    corrected_statement: str | None
    corrected_kind: str | None
    reviewed_at: datetime | None
    created_at: datetime
    # Citation anchors of the quoted chunk.
    page_start: int | None
    line_start: int
    line_end: int
    time_start_ms: int | None
    time_end_ms: int | None


class ReviewIn(BaseModel):
    action: claims.ReviewAction
    statement: str | None = Field(default=None, max_length=claims.MAX_STATEMENT_CHARS)
    kind: claims.ClaimKind | None = None
    note: str | None = Field(default=None, max_length=2000)


class ReviewOut(BaseModel):
    id: int
    claim_id: int
    action: str
    statement: str | None
    kind: str | None
    note: str | None
    reviewed_by: str
    created_at: datetime


class UploadOut(BaseModel):
    source: SourceOut
    duplicate: bool


class UploadForm(BaseModel):
    title: str = Field(min_length=1, max_length=300)
    rights_basis: RightsBasis
    # Must be stated explicitly: no default, so nothing is sent to an LLM by accident.
    allow_ai_processing: Literal["true", "false"]
    rights_note: str | None = Field(default=None, max_length=2000)
    author: str | None = Field(default=None, max_length=200)
    acquired_from: str | None = Field(default=None, max_length=500)


def get_blob_store(request: Request) -> BlobStore:
    store: BlobStore = request.app.state.blob_store
    return store


async def _iter_upload(upload: UploadFile) -> AsyncIterator[bytes]:
    while chunk := await upload.read(READ_CHUNK):
        yield chunk


@router.post("/sources", response_model=UploadOut, status_code=status.HTTP_201_CREATED)
async def upload_source(
    principal: OwnerPrincipal,
    request: Request,
    response: Response,
    engine: Annotated[AsyncEngine, Depends(get_engine)],
    store: Annotated[BlobStore, Depends(get_blob_store)],
) -> UploadOut:
    # The body is parsed only here, after authentication and size checks: anonymous or
    # oversized requests never reach the multipart parser.
    limit: int = request.app.state.settings.max_upload_bytes
    declared = request.headers.get("Content-Length")
    if declared is None:
        raise HTTPException(status.HTTP_411_LENGTH_REQUIRED, "Content-Length required")
    if not declared.isdigit() or int(declared) > limit + MULTIPART_OVERHEAD:
        raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, f"upload exceeds {limit} bytes")

    form = await request.form(max_files=1, max_fields=10, max_part_size=16 * 1024)
    try:
        upload = form.get("file")
        if not isinstance(upload, UploadFile):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "missing 'file' part")
        fields = {k: v for k, v in form.items() if isinstance(v, str)}
        try:
            parsed = UploadForm.model_validate(fields)
        except ValidationError as exc:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                [{"loc": e["loc"], "msg": e["msg"]} for e in exc.errors()],
            ) from exc

        inspector = ContentInspector()
        try:
            blob = await store.put(inspector.watch(_iter_upload(upload)), max_bytes=limit)
        except BlobTooLargeError as exc:
            raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, str(exc)) from exc
        if blob.size == 0:
            await asyncio.to_thread(store.delete, blob.sha256)
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "empty file")
        filename = sources.clean_filename(upload.filename)
    finally:
        await form.close()

    async with engine.begin() as conn:
        existing = await sources.find_by_blob(conn, blob.sha256)
        if existing is not None:
            response.status_code = status.HTTP_200_OK
            return UploadOut(source=SourceOut.model_validate(existing), duplicate=True)
        try:
            kind, media_type = inspector.classify(filename)
        except sources.UnsupportedSourceError as exc:
            # Nothing references the blob yet: fail safely and keep nothing.
            await asyncio.to_thread(store.delete, blob.sha256)
            log.info("knowledge.upload_rejected", reason=str(exc))
            raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, str(exc)) from exc
        meta = SourceMetadata(
            title=parsed.title.strip(),
            rights_basis=parsed.rights_basis,
            allow_ai_processing=parsed.allow_ai_processing == "true",
            rights_note=parsed.rights_note,
            author=parsed.author,
            acquired_from=parsed.acquired_from,
        )
        row = await sources.create_source(
            conn,
            principal,
            meta,
            kind=kind,
            media_type=media_type,
            filename=filename,
            sha256=blob.sha256,
            size=blob.size,
        )
        # Same transaction: a committed source always has its extraction job.
        await pipeline.enqueue_extraction(conn, row["id"])
    log.info("knowledge.source_uploaded", source_id=row["id"], kind=kind.value)
    return UploadOut(source=SourceOut.model_validate(row), duplicate=False)


@router.get("/sources", response_model=list[SourceOut])
async def list_sources(
    _: KnowledgeReader,
    engine: Annotated[AsyncEngine, Depends(get_engine)],
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[dict[str, Any]]:
    async with engine.connect() as conn:
        return await sources.list_sources(conn, limit=limit, offset=offset)


@router.get("/sources/{source_id}", response_model=SourceOut)
async def get_source(
    source_id: int, _: KnowledgeReader, engine: Annotated[AsyncEngine, Depends(get_engine)]
) -> dict[str, Any]:
    async with engine.connect() as conn:
        row = await sources.get_source(conn, source_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "source not found")
    return row


@router.get("/sources/{source_id}/chunks", response_model=list[ChunkOut])
async def list_source_chunks(
    source_id: int,
    _: KnowledgeReader,
    engine: Annotated[AsyncEngine, Depends(get_engine)],
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[dict[str, Any]]:
    async with engine.connect() as conn:
        if await sources.get_source(conn, source_id) is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "source not found")
        return await pipeline.list_chunks(conn, source_id, limit=limit, offset=offset)


@router.get("/search", response_model=list[SearchHit])
async def search_chunks(
    _: KnowledgeReader,
    request: Request,
    engine: Annotated[AsyncEngine, Depends(get_engine)],
    q: Annotated[str, Query(min_length=1, max_length=500)],
    limit: Annotated[int, Query(ge=1, le=50)] = 10,
) -> list[dict[str, Any]]:
    embedder: Embedder | None = request.app.state.embedder
    vector: list[float] | None = None
    if embedder is not None:
        try:
            vector = await asyncio.to_thread(embedder.embed_query, q)
        except Exception as exc:  # model unavailable: degrade to full-text, say so in logs
            log.warning("knowledge.query_embedding_failed", error=type(exc).__name__)
    async with engine.connect() as conn:
        return await pipeline.search(
            conn,
            q,
            limit=limit,
            query_vector=vector,
            model_id=embedder.model_id if embedder else None,
            max_distance=embedder.max_distance if embedder else 1.0,
        )


@router.delete("/sources/{source_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_source(
    source_id: int,
    principal: OwnerPrincipal,
    engine: Annotated[AsyncEngine, Depends(get_engine)],
    store: Annotated[BlobStore, Depends(get_blob_store)],
) -> None:
    async with engine.begin() as conn:
        sha = await sources.delete_source(conn, principal, source_id, now=utcnow())
    if sha is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "source not found")
    # After commit: a crash here leaves an orphan blob (harmless, reclaimable), never a
    # source row pointing at a missing file.
    await asyncio.to_thread(store.delete, sha)


@router.post(
    "/sources/{source_id}/claim-runs",
    response_model=ClaimRunOut,
    status_code=status.HTTP_202_ACCEPTED,
)
async def start_claim_run(
    source_id: int,
    principal: OwnerPrincipal,
    request: Request,
    engine: Annotated[AsyncEngine, Depends(get_engine)],
) -> dict[str, Any]:
    llm: StructuredLLM | None = request.app.state.llm
    if llm is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "no LLM provider is configured")
    effort = request.app.state.settings.llm_effort.value
    try:
        async with engine.begin() as conn:
            return await claims.request_run(conn, principal, source_id, llm, effort)
    except LookupError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "source not found") from exc
    except claims.ClaimRunRefusedError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc


@router.get("/sources/{source_id}/claim-runs", response_model=list[ClaimRunOut])
async def list_claim_runs(
    source_id: int, _: KnowledgeReader, engine: Annotated[AsyncEngine, Depends(get_engine)]
) -> list[dict[str, Any]]:
    async with engine.connect() as conn:
        if await sources.get_source(conn, source_id) is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "source not found")
        return await claims.list_runs(conn, source_id)


@router.get("/claims", response_model=list[ClaimOut])
async def list_claims(
    _: KnowledgeReader,
    engine: Annotated[AsyncEngine, Depends(get_engine)],
    source_id: int | None = None,
    review_status: Literal["unreviewed", "accepted", "rejected", "corrected"] | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[dict[str, Any]]:
    async with engine.connect() as conn:
        return await claims.list_claims(
            conn, source_id=source_id, review_status=review_status, limit=limit, offset=offset
        )


@router.post("/claims/{claim_id}/reviews", response_model=ClaimOut)
async def review_claim(
    claim_id: int,
    body: ReviewIn,
    principal: OwnerPrincipal,
    engine: Annotated[AsyncEngine, Depends(get_engine)],
) -> dict[str, Any]:
    try:
        async with engine.begin() as conn:
            return await claims.review_claim(
                conn,
                principal,
                claim_id,
                action=body.action,
                statement=body.statement,
                kind=body.kind,
                note=body.note,
            )
    except LookupError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "claim not found") from exc
    except claims.ReviewRefusedError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc


@router.get("/claims/{claim_id}/reviews", response_model=list[ReviewOut])
async def list_claim_reviews(
    claim_id: int, _: KnowledgeReader, engine: Annotated[AsyncEngine, Depends(get_engine)]
) -> list[dict[str, Any]]:
    async with engine.connect() as conn:
        if await claims.get_claim(conn, claim_id) is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "claim not found")
        return await claims.list_reviews(conn, claim_id)
