"""Embedder implementations and the vector wire format (no database, no downloads)."""

from __future__ import annotations

import math
import os
from pathlib import Path

import pytest

from app.knowledge.embeddings import (
    EMBEDDING_DIMENSIONS,
    EmbeddingConfigError,
    FastEmbedEmbedder,
    HashingEmbedder,
    build_embedder,
    to_pgvector,
)


def _cos(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True))


def test_hashing_embedder_is_deterministic_normalised_and_spelling_aware() -> None:
    e = HashingEmbedder()
    [a, b, c] = e.embed_documents(["breakout volume", "breakouts on volume", "lagos weather"])
    assert len(a) == EMBEDDING_DIMENSIONS
    assert math.isclose(math.sqrt(_cos(a, a)), 1.0)
    assert e.embed_query("breakout volume") == a
    assert _cos(a, b) > 0.6 > _cos(a, c)
    assert e.embed_query("") == [0.0] * EMBEDDING_DIMENSIONS


def test_to_pgvector_rejects_bad_vectors() -> None:
    assert to_pgvector([0.5] * EMBEDDING_DIMENSIONS).startswith("[0.5,0.5")
    with pytest.raises(ValueError, match="dimensions"):
        to_pgvector([0.1] * 3)
    with pytest.raises(ValueError, match="non-finite"):
        to_pgvector([math.nan] * EMBEDDING_DIMENSIONS)


def test_build_embedder(tmp_path: Path) -> None:
    assert build_embedder("none", "x", tmp_path) is None
    with pytest.raises(EmbeddingConfigError, match="unknown embedding provider"):
        build_embedder("openai", "x", tmp_path)


def test_fastembed_refuses_unknown_or_wrong_width_models(tmp_path: Path) -> None:
    with pytest.raises(EmbeddingConfigError, match="unknown embedding model"):
        FastEmbedEmbedder("not/a-model", tmp_path)
    with pytest.raises(EmbeddingConfigError, match="768 dimensions"):
        FastEmbedEmbedder("BAAI/bge-base-en-v1.5", tmp_path)
    # Construction alone downloads nothing: the model loads on first use.
    e = FastEmbedEmbedder("BAAI/bge-small-en-v1.5", tmp_path / "models")
    assert e.model_id.startswith("fastembed-") and e.model_id.endswith(":BAAI/bge-small-en-v1.5")
    assert not (tmp_path / "models").exists()


@pytest.mark.skipif(
    os.environ.get("RUN_MODEL_TESTS") != "1",
    reason="downloads a 65 MB model; set RUN_MODEL_TESTS=1 to run",
)
def test_fastembed_real_model_ranks_meaning(tmp_path: Path) -> None:
    e = FastEmbedEmbedder(
        "BAAI/bge-small-en-v1.5", Path(os.environ.get("MODEL_CACHE_DIR", tmp_path))
    )
    q = e.embed_query("how much capital should I risk per trade")
    [sizing, weather] = e.embed_documents(
        ["Position sizing: risk a fixed fraction of equity on each position.", "Rain in Lagos."]
    )
    assert len(q) == EMBEDDING_DIMENSIONS
    assert _cos(q, sizing) > _cos(q, weather) + 0.1
