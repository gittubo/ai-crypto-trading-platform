"""Audio/video sources: sniffing, transcript chunking and the pipeline's media branch."""

from __future__ import annotations

import asyncio
import io
import math
import os
import struct
import wave
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from app.jobs.worker import Worker
from app.knowledge.blobs import LocalBlobStore
from app.knowledge.extract import ExtractionError
from app.knowledge.pipeline import KnowledgePipeline, retry_failed_extractions
from app.knowledge.sources import SourceKind, sniff_media
from app.knowledge.transcribe import (
    FasterWhisperTranscriber,
    Segment,
    Transcriber,
    TranscriberUnavailableError,
    Transcript,
    TranscriptionConfigError,
    build_transcriber,
    probe_duration,
    transcript_extraction,
)
from tests.conftest import requires_db
from tests.knowledge.conftest import KEnv


def db[F: Callable[..., Any]](test: F) -> F:
    for mark in requires_db:
        test = mark(test)
    return test


def make_wav(seconds: float = 1.0, *, tone_hz: float = 440.0, rate: int = 16000) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(rate)
        out.writeframes(
            b"".join(
                struct.pack("<h", int(8000 * math.sin(2 * math.pi * tone_hz * i / rate)))
                for i in range(int(seconds * rate))
            )
        )
    return buffer.getvalue()


# --- sniffing -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("head", "suffix", "expected"),
    [
        (make_wav(0.01)[:16], ".bin", (SourceKind.AUDIO, "audio/wav")),
        (b"fLaC\x00\x00\x00\x22", ".flac", (SourceKind.AUDIO, "audio/flac")),
        (b"OggS\x00\x02", ".ogg", (SourceKind.AUDIO, "audio/ogg")),
        (b"ID3\x04\x00\x00", ".mp3", (SourceKind.AUDIO, "audio/mpeg")),
        (b"\xff\xfb\x90\x64", ".mp3", (SourceKind.AUDIO, "audio/mpeg")),
        (b"\x00\x00\x00\x20ftypM4A ", ".m4a", (SourceKind.AUDIO, "audio/mp4")),
        (b"\x00\x00\x00\x20ftypisom", ".mp4", (SourceKind.VIDEO, "video/mp4")),
        (b"\x00\x00\x00\x14ftypqt  ", ".mov", (SourceKind.VIDEO, "video/quicktime")),
        (b"\x1a\x45\xdf\xa3\x01", ".webm", (SourceKind.VIDEO, "video/webm")),
        (b"\x1a\x45\xdf\xa3\x01", ".mkv", (SourceKind.VIDEO, "video/x-matroska")),
    ],
)
def test_media_is_recognised_by_signature(
    head: bytes, suffix: str, expected: tuple[SourceKind, str]
) -> None:
    assert sniff_media(head, suffix) == expected


def test_media_extension_alone_is_not_trusted() -> None:
    assert sniff_media(b"just some text", ".mp3") is None
    assert sniff_media(b"just some text", ".wav") is None
    # A bare MPEG frame-sync pattern is too weak to trust without the .mp3 extension.
    assert sniff_media(b"\xff\xfb\x90\x64", ".txt") is None


# --- transcript -> chunks -------------------------------------------------------------------


def _transcript(*segments: Segment) -> Transcript:
    return Transcript("fake-whisper", "en", 12.0, segments)


def test_transcript_chunks_carry_time_spans() -> None:
    result = transcript_extraction(
        _transcript(
            Segment(0, 2500, "  Risk a fixed   fraction of equity. "),
            Segment(2500, 2600, "   "),  # silence the model emitted as blank text
            Segment(2600, 9000, "Breakouts need volume."),
        )
    )
    assert result.extractor == "fake-whisper/1"
    assert result.full_text == "Risk a fixed fraction of equity.\nBreakouts need volume."
    assert len(result.chunks) == 1
    chunk = result.chunks[0]
    assert (chunk.page_start, chunk.line_start, chunk.line_end) == (None, 1, 2)
    assert (chunk.time_start_ms, chunk.time_end_ms) == (0, 9000)


def test_long_transcripts_split_into_chunks_with_their_own_spans() -> None:
    sentence = "Position sizing keeps a losing streak survivable for the account. " * 4
    segments = [Segment(i * 10_000, i * 10_000 + 9_000, sentence) for i in range(40)]
    chunks = transcript_extraction(_transcript(*segments)).chunks
    assert len(chunks) > 1
    for chunk in chunks:
        assert chunk.time_start_ms == segments[chunk.line_start - 1].start_ms
        assert chunk.time_end_ms == segments[chunk.line_end - 1].end_ms
    starts = [c.time_start_ms or 0 for c in chunks]
    assert starts == sorted(starts)


def test_silent_transcript_is_an_extraction_error() -> None:
    with pytest.raises(ExtractionError, match="no speech detected"):
        transcript_extraction(_transcript(Segment(0, 1000, " \n ")))


def test_transcriber_configuration_is_validated(tmp_path: Path) -> None:
    assert build_transcriber("none", "base", tmp_path) is None
    with pytest.raises(TranscriptionConfigError, match="unknown transcription provider"):
        build_transcriber("cloud", "base", tmp_path)
    with pytest.raises(TranscriptionConfigError, match="unknown whisper model"):
        FasterWhisperTranscriber("not-a-model", tmp_path)
    # Construction is cheap: nothing is downloaded until the first transcription.
    transcriber = build_transcriber("faster_whisper", "tiny", tmp_path)
    assert transcriber is not None and transcriber.model_id.endswith(":tiny")
    assert not any(tmp_path.iterdir())


def test_probe_duration_reads_the_container_and_rejects_non_media(tmp_path: Path) -> None:
    wav = tmp_path / "a.wav"
    wav.write_bytes(make_wav(1.5))
    assert probe_duration(wav) == pytest.approx(1.5, abs=0.05)
    junk = tmp_path / "junk.mp3"
    junk.write_bytes(b"\xff\xfb\x90\x64" + b"not really audio" * 10)
    with pytest.raises(ExtractionError):
        probe_duration(junk)


def test_model_load_failure_is_not_blamed_on_the_recording(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wav = tmp_path / "a.wav"
    wav.write_bytes(make_wav(0.5))
    transcriber = FasterWhisperTranscriber("tiny", tmp_path)

    def offline() -> None:
        raise OSError("network unreachable")

    monkeypatch.setattr(transcriber, "_load", offline)
    with pytest.raises(TranscriberUnavailableError, match="network unreachable"):
        transcriber.transcribe(wav)


def test_video_without_audio_track_is_rejected(tmp_path: Path) -> None:
    import av
    import numpy as np

    silent = tmp_path / "screen.mp4"
    with av.open(str(silent), mode="w") as out:
        stream = out.add_stream("mpeg4", rate=5)
        stream.width, stream.height, stream.pix_fmt = 32, 32, "yuv420p"
        for _ in range(5):
            frame = av.VideoFrame.from_ndarray(np.zeros((32, 32, 3), np.uint8), format="rgb24")
            out.mux(stream.encode(frame))
        out.mux(stream.encode())
    assert sniff_media(silent.read_bytes()[:16], ".mp4") == (SourceKind.VIDEO, "video/mp4")
    with pytest.raises(ExtractionError, match="no audio track"):
        probe_duration(silent)


# --- pipeline -------------------------------------------------------------------------------


class FakeTranscriber:
    model_id = "fake-whisper"

    def __init__(
        self, *segments: Segment, error: str | None = None, unavailable: bool = False
    ) -> None:
        self.segments = segments
        self.error = error
        self.unavailable = unavailable
        self.calls: list[Path] = []

    def transcribe(self, path: Path) -> Transcript:
        self.calls.append(path)
        if self.unavailable:
            raise TranscriberUnavailableError("OSError: model download failed")
        if self.error is not None:
            raise ExtractionError(self.error)
        return Transcript(self.model_id, "en", 3.0, self.segments)


def run_media_jobs(env: KEnv, transcriber: Transcriber | None) -> int:
    async def go() -> int:
        engine = create_async_engine(env.url)
        try:
            pipeline = KnowledgePipeline(LocalBlobStore(env.blobs), transcriber=transcriber)
            worker = Worker(engine, pipeline.handlers(), worker_id="test")
            ran = 0
            while await worker.run_once():
                ran += 1
            return ran
        finally:
            await engine.dispose()

    return asyncio.run(go())


def retry_failed(env: KEnv) -> int:
    async def go() -> int:
        engine = create_async_engine(env.url)
        try:
            async with engine.begin() as conn:
                return await retry_failed_extractions(conn)
        finally:
            await engine.dispose()

    return asyncio.run(go())


@pytest.fixture
def wav_source(kenv: KEnv) -> dict[str, Any]:
    kenv.owner_login()
    response = kenv.upload(make_wav(0.1, rate=8000), "lesson.wav")  # test upload cap: 4 KiB
    assert response.status_code == 201, response.text
    source: dict[str, Any] = response.json()["source"]
    assert (source["source_kind"], source["media_type"]) == ("audio", "audio/wav")
    return source


@db
def test_recording_is_transcribed_into_timed_chunks(kenv: KEnv, wav_source: dict[str, Any]) -> None:
    fake = FakeTranscriber(
        Segment(0, 1200, "Cut losers quickly."), Segment(1200, 2900, "Let winners run.")
    )
    assert run_media_jobs(kenv, fake) == 1
    assert len(fake.calls) == 1 and fake.calls[0].is_file()
    sid = wav_source["id"]
    assert kenv.client.get(f"/knowledge/sources/{sid}").json()["status"] == "extracted"
    chunks = kenv.client.get(f"/knowledge/sources/{sid}/chunks").json()
    assert [(c["time_start_ms"], c["time_end_ms"], c["page_start"]) for c in chunks] == [
        (0, 2900, None)
    ]
    assert chunks[0]["text"] == "Cut losers quickly.\nLet winners run."
    assert chunks[0]["extractor"] == "fake-whisper/1"
    hits = kenv.client.get("/knowledge/search", params={"q": "winners"}).json()
    assert hits[0]["time_start_ms"] == 0


@db
def test_recording_without_transcription_fails_with_a_hint_then_retries(
    kenv: KEnv, wav_source: dict[str, Any]
) -> None:
    assert run_media_jobs(kenv, None) == 1
    sid = wav_source["id"]
    detail = kenv.client.get(f"/knowledge/sources/{sid}").json()
    assert detail["status"] == "failed"
    assert "TRANSCRIPTION_PROVIDER" in detail["status_detail"]
    assert "--retry-failed" in detail["status_detail"]

    assert retry_failed(kenv) == 1
    assert kenv.client.get(f"/knowledge/sources/{sid}").json()["status"] == "uploaded"
    assert retry_failed(kenv) == 0  # nothing is failed any more
    assert run_media_jobs(kenv, FakeTranscriber(Segment(0, 500, "Hello."))) == 1
    assert kenv.client.get(f"/knowledge/sources/{sid}").json()["status"] == "extracted"
    assert kenv.sql("SELECT count(*) FROM jobs").scalar_one() == 1  # the same job, re-run


@db
def test_unusable_recording_fails_without_retry_storm(
    kenv: KEnv, wav_source: dict[str, Any]
) -> None:
    assert run_media_jobs(kenv, FakeTranscriber(error="the file has no audio track")) == 1
    detail = kenv.client.get(f"/knowledge/sources/{wav_source['id']}").json()
    assert (detail["status"], detail["status_detail"]) == ("failed", "the file has no audio track")
    assert kenv.sql("SELECT status FROM jobs").scalar_one() == "succeeded"


@db
def test_unavailable_model_defers_the_job_and_the_source_recovers(
    kenv: KEnv, wav_source: dict[str, Any]
) -> None:
    assert run_media_jobs(kenv, FakeTranscriber(unavailable=True)) == 1
    detail = kenv.client.get(f"/knowledge/sources/{wav_source['id']}").json()
    assert detail["status"] == "failed"
    assert detail["status_detail"].startswith("transcription model unavailable, will retry")
    job = kenv.sql("SELECT status, run_after > now() AS later FROM jobs").one()
    assert (job.status, job.later) == ("queued", True)  # deferred, not given up

    kenv.sql("UPDATE jobs SET run_after = now()")
    assert run_media_jobs(kenv, FakeTranscriber(Segment(0, 800, "Back online."))) == 1
    assert kenv.client.get(f"/knowledge/sources/{wav_source['id']}").json()["status"] == (
        "extracted"
    )


@db
def test_missing_recording_blob_marks_source_failed(kenv: KEnv, wav_source: dict[str, Any]) -> None:
    LocalBlobStore(kenv.blobs).delete(str(wav_source["blob_sha256"]))
    fake = FakeTranscriber(Segment(0, 1, "x"))
    run_media_jobs(kenv, fake)
    detail = kenv.client.get(f"/knowledge/sources/{wav_source['id']}").json()
    assert (detail["status"], detail["status_detail"]) == ("failed", "stored file is missing")
    assert fake.calls == []


# --- real model (opt-in) --------------------------------------------------------------------


@pytest.mark.skipif(
    os.environ.get("RUN_MODEL_TESTS") != "1",
    reason="downloads a 75 MB whisper model; set RUN_MODEL_TESTS=1 to run",
)
def test_real_model_finds_no_speech_in_a_pure_tone(tmp_path: Path) -> None:
    tone = tmp_path / "tone.wav"
    tone.write_bytes(make_wav(3.0))
    transcript = FasterWhisperTranscriber("tiny", tmp_path / "models").transcribe(tone)
    assert transcript.duration_s == pytest.approx(3.0, abs=0.1)
    with pytest.raises(ExtractionError, match="no speech detected"):
        transcript_extraction(transcript)
