"""Text embeddings behind a small interface (ADR 0005 §4).

All methods block: call them from a worker thread. The production embedder runs a local
ONNX model through fastembed, so chunk text never leaves the machine. The database
column is ``vector(384)``; an embedder with another width is refused at construction,
before anything is written.
"""

from __future__ import annotations

import hashlib
import math
import re
import threading
from collections.abc import Sequence
from importlib.metadata import version
from pathlib import Path
from typing import TYPE_CHECKING, Final, Protocol

if TYPE_CHECKING:
    from fastembed import TextEmbedding

EMBEDDING_DIMENSIONS: Final = 384
_WORD: Final = re.compile(r"[a-z0-9]+")


class EmbeddingConfigError(Exception):
    pass


class Embedder(Protocol):
    @property
    def model_id(self) -> str:
        """Stored with every vector: provider, model and library version."""
        ...

    @property
    def max_distance(self) -> float:
        """Cosine distance above which a vector match is treated as unrelated."""
        ...

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]: ...

    def embed_query(self, text: str) -> list[float]: ...


class FastEmbedEmbedder:
    """Local ONNX model, loaded lazily on first use (no network at application start)."""

    def __init__(self, model_name: str, cache_dir: Path, *, max_distance: float = 0.35) -> None:
        # Imported here: a heavy dependency, loaded only when embeddings are enabled.
        from fastembed import TextEmbedding

        info = {m["model"]: m for m in TextEmbedding.list_supported_models()}
        if model_name not in info:
            raise EmbeddingConfigError(f"unknown embedding model {model_name!r}")
        if info[model_name]["dim"] != EMBEDDING_DIMENSIONS:
            raise EmbeddingConfigError(
                f"{model_name} produces {info[model_name]['dim']} dimensions; "
                f"the schema stores {EMBEDDING_DIMENSIONS}"
            )
        self._name = model_name
        self._cache_dir = cache_dir
        self._max_distance = max_distance
        self._model: TextEmbedding | None = None
        self._lock = threading.Lock()

    @property
    def model_id(self) -> str:
        return f"fastembed-{version('fastembed')}:{self._name}"

    @property
    def max_distance(self) -> float:
        return self._max_distance

    def _load(self) -> TextEmbedding:
        with self._lock:
            if self._model is None:
                from fastembed import TextEmbedding

                self._cache_dir.mkdir(parents=True, exist_ok=True)
                self._model = TextEmbedding(self._name, cache_dir=str(self._cache_dir))
            return self._model

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        return [[float(x) for x in v] for v in self._load().passage_embed(list(texts))]

    def embed_query(self, text: str) -> list[float]:
        return [float(x) for x in next(iter(self._load().query_embed(text)))]


class HashingEmbedder:
    """Deterministic character-trigram hashing. For tests and offline development only:
    it captures spelling similarity, not meaning."""

    model_id = "hashing-trigram:v1"
    max_distance = 0.8

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        return [self._embed(t) for t in texts]

    def embed_query(self, text: str) -> list[float]:
        return self._embed(text)

    @staticmethod
    def _embed(text: str) -> list[float]:
        vec = [0.0] * EMBEDDING_DIMENSIONS
        for word in _WORD.findall(text.lower()):
            padded = f"#{word}#"
            for i in range(len(padded) - 2):
                h = hashlib.blake2b(padded[i : i + 3].encode(), digest_size=4).digest()
                vec[int.from_bytes(h, "big") % EMBEDDING_DIMENSIONS] += 1.0
        norm = math.sqrt(sum(x * x for x in vec))
        return [x / norm for x in vec] if norm else vec


def build_embedder(provider: str, model: str, cache_dir: Path) -> Embedder | None:
    if provider == "none":
        return None
    if provider == "fastembed":
        return FastEmbedEmbedder(model, cache_dir)
    raise EmbeddingConfigError(f"unknown embedding provider {provider!r}")


def to_pgvector(values: Sequence[float]) -> str:
    """Text form accepted by ``CAST(:v AS vector)``; refuses wrong widths and NaN."""
    if len(values) != EMBEDDING_DIMENSIONS:
        raise ValueError(f"expected {EMBEDDING_DIMENSIONS} dimensions, got {len(values)}")
    if not all(math.isfinite(x) for x in values):
        raise ValueError("embedding contains a non-finite value")
    return "[" + ",".join(f"{x:.7g}" for x in values) + "]"
