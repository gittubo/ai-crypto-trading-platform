"""Knowledge source intake: type sniffing, rights metadata, persistence."""

from __future__ import annotations

import codecs
import unicodedata
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from pathlib import PurePosixPath, PureWindowsPath
from typing import Any, Final

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.auth.service import Principal, audit

TEXT_EXTENSIONS: Final = {".txt": "text", ".md": "markdown", ".markdown": "markdown"}


class SourceKind(StrEnum):
    PDF = "pdf"
    TEXT = "text"
    MARKDOWN = "markdown"
    AUDIO = "audio"
    VIDEO = "video"


def sniff_media(head: bytes, suffix: str) -> tuple[SourceKind, str] | None:
    """Audio or video by container signature; the extension alone is never trusted."""
    if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return SourceKind.AUDIO, "audio/wav"
    if head[:4] == b"fLaC":
        return SourceKind.AUDIO, "audio/flac"
    if head[:4] == b"OggS":
        return SourceKind.AUDIO, "audio/ogg"
    if head[:3] == b"ID3" or (
        # A bare MPEG audio frame header is a weak signature: require the extension too.
        suffix == ".mp3" and len(head) > 1 and head[0] == 0xFF and head[1] & 0xE0 == 0xE0
    ):
        return SourceKind.AUDIO, "audio/mpeg"
    if head[4:8] == b"ftyp":
        if head[8:12] == b"M4A ":
            return SourceKind.AUDIO, "audio/mp4"
        return SourceKind.VIDEO, "video/quicktime" if head[8:12] == b"qt  " else "video/mp4"
    if head[:4] == b"\x1a\x45\xdf\xa3":
        return SourceKind.VIDEO, "video/webm" if suffix == ".webm" else "video/x-matroska"
    return None


class RightsBasis(StrEnum):
    """The owner's attestation of why they may store and process this material."""

    OWN_WORK = "own_work"
    LICENSED_PERSONAL_USE = "licensed_personal_use"
    PUBLIC_DOMAIN = "public_domain"
    OPEN_LICENSE = "open_license"
    PERMISSION_GRANTED = "permission_granted"


class UnsupportedSourceError(Exception):
    """The upload is not a supported, well-formed type. Nothing is kept."""


@dataclass
class ContentInspector:
    """Watches an upload stream: keeps the head and checks UTF-8 validity incrementally,
    so classification needs no second pass over a large file."""

    head: bytes = b""
    utf8_ok: bool = True
    has_nul: bool = False
    _decoder: Any = field(default_factory=lambda: codecs.getincrementaldecoder("utf-8")())

    async def watch(self, chunks: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
        async for chunk in chunks:
            if len(self.head) < 16:
                self.head = (self.head + chunk)[:16]
            if b"\x00" in chunk:
                self.has_nul = True
            if self.utf8_ok:
                try:
                    self._decoder.decode(chunk)
                except UnicodeDecodeError:
                    self.utf8_ok = False
            yield chunk
        if self.utf8_ok:
            try:
                self._decoder.decode(b"", final=True)  # truncated multi-byte sequence
            except UnicodeDecodeError:
                self.utf8_ok = False

    def classify(self, filename: str | None) -> tuple[SourceKind, str]:
        if self.head.startswith(b"%PDF-"):
            return SourceKind.PDF, "application/pdf"
        suffix = PurePosixPath(filename or "").suffix.lower()
        media = sniff_media(self.head, suffix)
        if media is not None:
            return media
        if suffix in TEXT_EXTENSIONS:
            if not self.utf8_ok or self.has_nul:
                raise UnsupportedSourceError("text files must be UTF-8 without NUL bytes")
            kind = SourceKind(TEXT_EXTENSIONS[suffix])
            return kind, "text/markdown" if kind is SourceKind.MARKDOWN else "text/plain"
        raise UnsupportedSourceError(
            "unsupported file type: upload a PDF, UTF-8 text as .txt or .md, or audio/video "
            "(WAV, MP3, FLAC, Ogg, M4A, MP4, MOV, WebM, MKV)"
        )


def clean_filename(raw: str | None) -> str | None:
    if not raw:
        return None
    # Browsers may send full client paths; keep the last component of either style.
    name = PureWindowsPath(PurePosixPath(raw).name).name
    name = "".join(ch for ch in name if unicodedata.category(ch)[0] != "C").strip()
    return name[:255] or None


@dataclass(frozen=True, slots=True)
class SourceMetadata:
    title: str
    rights_basis: RightsBasis
    allow_ai_processing: bool
    rights_note: str | None = None
    author: str | None = None
    acquired_from: str | None = None


_COLUMNS: Final = (
    "id, title, source_kind, media_type, original_filename, blob_sha256, size_bytes, "
    "author, acquired_from, rights_basis, rights_note, allow_ai_processing, status, "
    "status_detail, uploaded_by, created_at, updated_at"
)


async def find_by_blob(conn: AsyncConnection, sha256: str) -> dict[str, Any] | None:
    row = (
        (
            await conn.execute(
                text(f"SELECT {_COLUMNS} FROM knowledge_sources WHERE blob_sha256 = :s"),  # noqa: S608
                {"s": sha256},
            )
        )
        .mappings()
        .one_or_none()
    )
    return dict(row) if row else None


async def create_source(
    conn: AsyncConnection,
    principal: Principal,
    meta: SourceMetadata,
    *,
    kind: SourceKind,
    media_type: str,
    filename: str | None,
    sha256: str,
    size: int,
) -> dict[str, Any]:
    row = (
        (
            await conn.execute(
                text(
                    f"""
                INSERT INTO knowledge_sources (title, source_kind, media_type,
                    original_filename, blob_sha256, size_bytes, author, acquired_from,
                    rights_basis, rights_note, allow_ai_processing, uploaded_by)
                VALUES (:title, :kind, :media, :fname, :sha, :size, :author, :acq,
                    :rights, :note, :ai, :by)
                ON CONFLICT (blob_sha256) DO NOTHING
                RETURNING {_COLUMNS}
                """  # noqa: S608 - column list is a constant
                ),
                {
                    "title": meta.title,
                    "kind": kind.value,
                    "media": media_type,
                    "fname": filename,
                    "sha": sha256,
                    "size": size,
                    "author": meta.author,
                    "acq": meta.acquired_from,
                    "rights": meta.rights_basis.value,
                    "note": meta.rights_note,
                    "ai": meta.allow_ai_processing,
                    "by": principal.id,
                },
            )
        )
        .mappings()
        .one_or_none()
    )
    if row is None:  # concurrent upload of identical content won the race
        existing = await find_by_blob(conn, sha256)
        assert existing is not None  # noqa: S101 - unique constraint guarantees it
        return existing
    await audit(
        conn,
        actor=principal.name,
        action="knowledge.source_uploaded",
        payload={
            "source_id": row["id"],
            "sha256": sha256,
            "kind": kind.value,
            "rights_basis": meta.rights_basis.value,
            "allow_ai_processing": meta.allow_ai_processing,
        },
    )
    return dict(row)


async def list_sources(conn: AsyncConnection, *, limit: int, offset: int) -> list[dict[str, Any]]:
    result = await conn.execute(
        text(
            f"SELECT {_COLUMNS} FROM knowledge_sources "  # noqa: S608
            "ORDER BY created_at DESC, id DESC LIMIT :l OFFSET :o"
        ),
        {"l": limit, "o": offset},
    )
    return [dict(r) for r in result.mappings()]


async def get_source(conn: AsyncConnection, source_id: int) -> dict[str, Any] | None:
    row = (
        (
            await conn.execute(
                text(f"SELECT {_COLUMNS} FROM knowledge_sources WHERE id = :id"),  # noqa: S608
                {"id": source_id},
            )
        )
        .mappings()
        .one_or_none()
    )
    return dict(row) if row else None


async def delete_source(
    conn: AsyncConnection, principal: Principal, source_id: int, *, now: datetime
) -> str | None:
    """Delete the source row (dependent rows cascade). Returns its blob id, or None."""
    row = (
        await conn.execute(
            text("DELETE FROM knowledge_sources WHERE id = :id RETURNING blob_sha256, title"),
            {"id": source_id},
        )
    ).one_or_none()
    if row is None:
        return None
    await audit(
        conn,
        actor=principal.name,
        action="knowledge.source_deleted",
        payload={"source_id": source_id, "sha256": row.blob_sha256, "at": now},
    )
    return str(row.blob_sha256)
