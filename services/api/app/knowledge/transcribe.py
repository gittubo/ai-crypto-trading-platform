"""Local speech-to-text for audio and video sources (ADR 0005 §7).

faster-whisper (CTranslate2) runs on this machine; recordings never leave it, so, like
embeddings, transcription needs no ``allow_ai_processing`` consent. The model is
downloaded once into MODEL_CACHE_DIR on first use, never at application start.

A transcript becomes an ordinary extraction: one recognised segment per line, chunked
like any text, so line anchors work as everywhere else. Each chunk additionally carries
the start and end time of the speech it contains, which is what a citation of a
recording needs.
"""

from __future__ import annotations

import dataclasses
import threading
from dataclasses import dataclass
from importlib.metadata import version
from pathlib import Path
from typing import TYPE_CHECKING, Final, Protocol

from app.knowledge.extract import (
    EXTRACTOR_VERSION,
    MAX_TEXT_CHARS,
    Extraction,
    ExtractionError,
    Page,
    chunk_pages,
)

if TYPE_CHECKING:
    from faster_whisper import WhisperModel

MAX_MEDIA_SECONDS: Final = 3 * 3600  # decoded audio is held in memory (~230 MB per hour)
MAX_EXTRACTOR_ID: Final = 50  # knowledge_extractions.extractor column width


class TranscriptionConfigError(ValueError):
    """The configured transcription model cannot be used."""


class TranscriberUnavailableError(Exception):
    """The model could not be loaded (download, disk, network). Transient: says nothing
    about the recording, so the source must not be failed for good because of it."""


@dataclass(frozen=True, slots=True)
class Segment:
    start_ms: int
    end_ms: int
    text: str


@dataclass(frozen=True, slots=True)
class Transcript:
    model_id: str
    language: str | None
    duration_s: float | None
    segments: tuple[Segment, ...]


class Transcriber(Protocol):
    @property
    def model_id(self) -> str: ...

    def transcribe(self, path: Path) -> Transcript:
        """Blocking; run it in a thread. Raises ExtractionError for unusable media."""
        ...


def _collapse(text: str) -> str:
    return " ".join(text.split())


def transcript_extraction(transcript: Transcript) -> Extraction:
    """Turn a transcript into chunks whose lines are segments and that carry time spans."""
    cleaned = (dataclasses.replace(s, text=_collapse(s.text)) for s in transcript.segments)
    segments = [s for s in cleaned if s.text]
    if not segments:
        raise ExtractionError("no speech detected")
    full_text = "\n".join(s.text for s in segments)
    if len(full_text) > MAX_TEXT_CHARS:
        raise ExtractionError(f"transcript exceeds {MAX_TEXT_CHARS} characters")
    extractor = f"{transcript.model_id}/{EXTRACTOR_VERSION}"
    if len(extractor) > MAX_EXTRACTOR_ID:
        raise TranscriptionConfigError(f"extractor id too long: {extractor!r}")
    pages = (Page(None, full_text),)
    chunks = tuple(
        dataclasses.replace(
            c,
            time_start_ms=segments[c.line_start - 1].start_ms,
            time_end_ms=segments[c.line_end - 1].end_ms,
        )
        for c in chunk_pages(pages)
    )
    return Extraction(extractor, pages, full_text, chunks)


class FasterWhisperTranscriber:
    """Whisper via CTranslate2 on CPU with int8 weights; loaded lazily on first use."""

    def __init__(self, model_name: str, cache_dir: Path, *, cpu_threads: int = 0) -> None:
        from faster_whisper.utils import available_models

        if model_name not in available_models():
            raise TranscriptionConfigError(f"unknown whisper model {model_name!r}")
        self._name = model_name
        self._cache_dir = cache_dir
        self._cpu_threads = cpu_threads
        self._model: WhisperModel | None = None
        self._lock = threading.Lock()

    @property
    def model_id(self) -> str:
        return f"faster-whisper-{version('faster-whisper')}:{self._name}"

    def _load(self) -> WhisperModel:
        with self._lock:
            if self._model is None:
                from faster_whisper import WhisperModel

                self._cache_dir.mkdir(parents=True, exist_ok=True)
                self._model = WhisperModel(
                    self._name,
                    device="cpu",
                    compute_type="int8",
                    cpu_threads=self._cpu_threads,
                    download_root=str(self._cache_dir),
                )
            return self._model

    def transcribe(self, path: Path) -> Transcript:
        duration = probe_duration(path)
        if duration is not None and duration > MAX_MEDIA_SECONDS:
            raise ExtractionError(
                f"recording is {duration / 3600:.1f} h long; the limit is "
                f"{MAX_MEDIA_SECONDS / 3600:.0f} h"
            )
        try:
            model = self._load()
        except Exception as exc:  # any load failure is about the model, not the file
            raise TranscriberUnavailableError(f"{type(exc).__name__}: {exc}") from exc
        try:
            segments, info = model.transcribe(
                str(path),
                beam_size=5,
                # Skip silence and do not feed earlier text back in: both reduce the
                # repeated or invented lines whisper produces on silence and music.
                vad_filter=True,
                condition_on_previous_text=False,
            )
            collected = tuple(
                Segment(round(s.start * 1000), round(s.end * 1000), s.text) for s in segments
            )
        except (ValueError, OSError, RuntimeError) as exc:
            # PyAV raises its own errors (subclasses of these) for corrupt media.
            raise ExtractionError(f"unreadable media: {type(exc).__name__}") from exc
        return Transcript(self.model_id, info.language, info.duration, collected)


def probe_duration(path: Path) -> float | None:
    """Container duration in seconds without decoding, or None if it does not say."""
    import av

    try:
        with av.open(str(path)) as container:
            if not container.streams.audio:
                raise ExtractionError("the file has no audio track")
            return container.duration / 1_000_000 if container.duration else None
    except ExtractionError:
        raise
    except (ValueError, OSError) as exc:
        raise ExtractionError(f"unreadable media: {type(exc).__name__}") from exc


def build_transcriber(
    provider: str, model: str, cache_dir: Path, *, cpu_threads: int = 0
) -> Transcriber | None:
    if provider == "none":
        return None
    if provider == "faster_whisper":
        return FasterWhisperTranscriber(model, cache_dir, cpu_threads=cpu_threads)
    raise TranscriptionConfigError(f"unknown transcription provider {provider!r}")
