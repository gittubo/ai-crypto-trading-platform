"""Extraction and chunking: citation anchors, size bounds, failure modes."""

from __future__ import annotations

import io
import random

import pytest
from pypdf import PdfWriter

from app.knowledge.extract import (
    MAX_CHUNK_CHARS,
    PAGE_SEPARATOR,
    TARGET_CHUNK_CHARS,
    ExtractionError,
    Page,
    chunk_pages,
    extract,
    normalise,
)
from app.knowledge.sources import SourceKind
from tests.knowledge.pdfgen import make_pdf


def _check_invariants(full_text: str, pages: tuple[Page, ...]) -> None:
    chunks = chunk_pages(pages)
    assert [c.ordinal for c in chunks] == list(range(len(chunks)))
    previous_end = 0
    for chunk in chunks:
        assert full_text[chunk.char_start : chunk.char_end] == chunk.text  # exact anchor
        assert 0 < len(chunk.text) <= MAX_CHUNK_CHARS
        assert chunk.text == chunk.text.strip("\n") and chunk.text.strip()
        assert chunk.char_start >= previous_end  # ordered, never overlapping
        previous_end = chunk.char_end
        assert chunk.page_start == chunk.page_end
    # Nothing but whitespace is ever left out.
    covered = "".join(c.text for c in chunks)
    assert "".join(full_text.split()) == "".join(covered.split())


def test_text_chunks_keep_exact_anchors_and_line_numbers() -> None:
    raw = "Title\r\n\r\nFirst paragraph line.\nSecond line.  \n\n\nAnother paragraph."
    result = extract(SourceKind.TEXT, raw.encode())
    expected = "Title\n\nFirst paragraph line.\nSecond line.\n\n\nAnother paragraph."
    assert result.full_text == expected
    assert result.page_count is None and result.extractor == "text/1"
    [chunk] = result.chunks  # small file: one chunk
    assert (chunk.line_start, chunk.line_end) == (1, 7)
    assert chunk.page_start is None


def test_chunks_prefer_paragraph_breaks_and_respect_max() -> None:
    para = ("word " * 60).strip()  # ~300 chars
    text = "\n\n".join(f"P{i} {para}" for i in range(20))
    chunks = chunk_pages((Page(None, text),))
    assert len(chunks) > 1
    for chunk in chunks[:-1]:
        assert TARGET_CHUNK_CHARS <= len(chunk.text) <= MAX_CHUNK_CHARS
        # Closed at a paragraph boundary: the next chunk starts a paragraph.
        assert text[chunk.char_end : chunk.char_end + 2] == "\n\n"
    _check_invariants(text, (Page(None, text),))


def test_very_long_line_is_split_at_whitespace() -> None:
    line = " ".join(f"token{i}" for i in range(2000))  # ~17k chars, one line
    chunks = chunk_pages((Page(None, line),))
    assert len(chunks) >= 8
    assert all(c.line_start == c.line_end == 1 for c in chunks)
    _check_invariants(line, (Page(None, line),))


def test_randomised_texts_satisfy_invariants() -> None:
    rng = random.Random(20261210)  # noqa: S311 - seeded test data, not cryptography
    alphabet = ["a", "b", " ", " ", "\n", "\n\n", "é", "word ", "x" * 50, "y" * 2500]
    for _ in range(200):
        pieces = [rng.choice(alphabet) for _ in range(rng.randint(1, 400))]
        pages = tuple(Page(n, normalise("".join(pieces[i::3]))) for n, i in enumerate(range(3), 1))
        full = PAGE_SEPARATOR.join(p.text for p in pages)
        _check_invariants(full, pages)


def test_pdf_pages_are_numbered_and_cited() -> None:
    data = make_pdf([["Risk management basics", "Never risk more than planned."], ["Page two"]])
    result = extract(SourceKind.PDF, data)
    assert result.page_count == 2 and result.extractor == "pypdf/1"
    assert [c.page_start for c in result.chunks] == [1, 2]
    assert "Never risk more than planned." in result.chunks[0].text
    assert result.chunks[0].line_start == 1
    _check_invariants(result.full_text, result.pages)


@pytest.mark.parametrize(
    ("data", "message"),
    [
        (make_pdf([[], []]), "no extractable text"),  # a scanned PDF has no text layer
        (b"%PDF-1.4\nthis is not a pdf", "unreadable PDF"),
        (b"\xff\xfe", "not valid UTF-8"),
    ],
)
def test_unextractable_files_raise(data: bytes, message: str) -> None:
    kind = SourceKind.TEXT if message == "not valid UTF-8" else SourceKind.PDF
    with pytest.raises(ExtractionError, match=message):
        extract(kind, data)


def test_password_protected_pdf_is_refused() -> None:
    writer = PdfWriter()
    writer.add_blank_page(612, 792)
    writer.encrypt("owner-only-pass", algorithm="AES-128")
    buf = io.BytesIO()
    writer.write(buf)
    with pytest.raises(ExtractionError, match="password-protected"):
        extract(SourceKind.PDF, buf.getvalue())


def test_whitespace_only_text_is_refused() -> None:
    with pytest.raises(ExtractionError, match="no extractable text"):
        extract(SourceKind.MARKDOWN, b" \n\n\t\n")
