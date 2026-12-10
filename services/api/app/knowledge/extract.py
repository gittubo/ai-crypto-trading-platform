"""Text extraction and chunking. Pure functions: no I/O beyond the bytes passed in.

Every chunk keeps a citation anchor back to the original: page numbers for PDFs, line
numbers (1-based, within the page for PDFs, within the file otherwise) and character
offsets into the normalised full text, so ``full_text[char_start:char_end] == text``.
Chunks never overlap, so a citation names exactly one chunk.
"""

from __future__ import annotations

import hashlib
import io
import re
import unicodedata
from dataclasses import dataclass
from typing import Final

from pypdf import PdfReader
from pypdf.errors import PdfReadError

from app.knowledge.sources import SourceKind

EXTRACTOR_VERSION: Final = "1"
MAX_PDF_PAGES: Final = 3000
MAX_TEXT_CHARS: Final = 20_000_000
TARGET_CHUNK_CHARS: Final = 1200
MAX_CHUNK_CHARS: Final = 2000
PAGE_SEPARATOR: Final = "\n\n"

_TRAILING_WS: Final = re.compile(r"[ \t]+$", re.MULTILINE)


class ExtractionError(Exception):
    """The file cannot yield text (corrupt, encrypted, scanned, too large). Permanent."""


@dataclass(frozen=True, slots=True)
class Page:
    number: int | None  # 1-based PDF page; None for plain text and markdown
    text: str


@dataclass(frozen=True, slots=True)
class Chunk:
    ordinal: int
    text: str
    char_start: int
    char_end: int
    page_start: int | None
    page_end: int | None
    line_start: int
    line_end: int
    # Recordings only: the span of speech the chunk contains, in milliseconds.
    time_start_ms: int | None = None
    time_end_ms: int | None = None


@dataclass(frozen=True, slots=True)
class Extraction:
    extractor: str
    pages: tuple[Page, ...]
    full_text: str
    chunks: tuple[Chunk, ...]

    @property
    def text_sha256(self) -> str:
        return hashlib.sha256(self.full_text.encode()).hexdigest()

    @property
    def page_count(self) -> int | None:
        return len(self.pages) if self.pages and self.pages[0].number is not None else None


def normalise(raw: str) -> str:
    text = unicodedata.normalize("NFC", raw).replace("\r\n", "\n").replace("\r", "\n")
    text = text.replace("\x00", "")
    return _TRAILING_WS.sub("", text).strip("\n")


def extract(kind: SourceKind, data: bytes) -> Extraction:
    if kind is SourceKind.PDF:
        pages, extractor = _pdf_pages(data), f"pypdf/{EXTRACTOR_VERSION}"
    elif kind in (SourceKind.TEXT, SourceKind.MARKDOWN):
        try:
            decoded = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ExtractionError("text is not valid UTF-8") from exc
        pages, extractor = (Page(None, normalise(decoded)),), f"text/{EXTRACTOR_VERSION}"
    else:
        raise ExtractionError(f"no text extractor for {kind.value}")
    full_text = PAGE_SEPARATOR.join(p.text for p in pages)
    if not full_text.strip():
        raise ExtractionError("no extractable text (a scanned PDF needs OCR, not supported)")
    if len(full_text) > MAX_TEXT_CHARS:
        raise ExtractionError(f"extracted text exceeds {MAX_TEXT_CHARS} characters")
    return Extraction(extractor, pages, full_text, tuple(chunk_pages(pages)))


def _pdf_pages(data: bytes) -> tuple[Page, ...]:
    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted and not reader.decrypt(""):
            raise ExtractionError("PDF is password-protected")
        count = len(reader.pages)
        if count > MAX_PDF_PAGES:
            raise ExtractionError(f"PDF has {count} pages; the limit is {MAX_PDF_PAGES}")
        return tuple(
            Page(i, normalise(page.extract_text() or "")) for i, page in enumerate(reader.pages, 1)
        )
    except ExtractionError:
        raise
    except (PdfReadError, ValueError, KeyError, TypeError, OSError) as exc:
        raise ExtractionError(f"unreadable PDF: {type(exc).__name__}") from exc


@dataclass(frozen=True, slots=True)
class _Piece:
    line: int  # 1-based line number within the page
    start: int  # offset within the page text
    end: int


def chunk_pages(pages: tuple[Page, ...]) -> list[Chunk]:
    """Greedy, non-overlapping chunks of whole lines, preferring paragraph breaks.

    A chunk closes at the first blank line once it holds TARGET_CHUNK_CHARS, or before a
    piece that would push it past MAX_CHUNK_CHARS. Chunks never span pages, so each cites
    one page. Lines longer than MAX_CHUNK_CHARS are split at whitespace where possible.
    """
    chunks: list[Chunk] = []
    page_offset = 0
    for page in pages:
        buf: list[_Piece] = []
        pos = 0
        for number, line in enumerate(page.text.split("\n"), 1):
            for rel_start, rel_end in _split_long(line):
                if buf and pos + rel_end - buf[0].start > MAX_CHUNK_CHARS:
                    _close(chunks, page, page_offset, buf)
                buf.append(_Piece(number, pos + rel_start, pos + rel_end))
            if not line.strip() and buf and pos - buf[0].start >= TARGET_CHUNK_CHARS:
                _close(chunks, page, page_offset, buf)
            pos += len(line) + 1
        _close(chunks, page, page_offset, buf)
        page_offset += len(page.text) + len(PAGE_SEPARATOR)
    return chunks


def _close(chunks: list[Chunk], page: Page, page_offset: int, buf: list[_Piece]) -> None:
    """Turn the buffered pieces into one chunk (blank edges trimmed) and empty the buffer."""
    body = [p for p in buf if page.text[p.start : p.end].strip()]
    buf.clear()
    if not body:
        return
    start, end = body[0].start, body[-1].end
    chunks.append(
        Chunk(
            ordinal=len(chunks),
            text=page.text[start:end],
            char_start=page_offset + start,
            char_end=page_offset + end,
            page_start=page.number,
            page_end=page.number,
            line_start=body[0].line,
            line_end=body[-1].line,
        )
    )


def _split_long(line: str) -> list[tuple[int, int]]:
    if len(line) <= MAX_CHUNK_CHARS:
        return [(0, len(line))]
    spans: list[tuple[int, int]] = []
    start = 0
    while start < len(line):
        end = min(start + MAX_CHUNK_CHARS, len(line))
        if end < len(line):
            cut = line.rfind(" ", start + 1, end)
            end = cut if cut > start else end
        spans.append((start, end))
        start = end
    return spans
