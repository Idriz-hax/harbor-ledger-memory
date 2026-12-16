# Author: Idriz Haxhimolla — https://github.com/Idriz-hax
"""Local sentence-transformer embedding service for semantic retrieval."""

from __future__ import annotations

import json
import logging
import math
import struct
import threading
import urllib.request
from collections.abc import Iterable
from importlib import import_module
from typing import Any, cast

logger = logging.getLogger(__name__)

_MODEL_CACHE: dict[str, Any] = {}
_MODEL_AVAILABLE: dict[str, bool] = {}
_MODEL_LOCK = threading.RLock()
_ENCODE_LOCK = threading.RLock()
_EMBEDDABLE_MAX = 2000
_MIN_TEXT_LENGTH = 10


def embeddable_text(
    title: str,
    summary: str | None,
    content: str | None,
    *,
    include_content: bool = True,
) -> str | None:
    """Concatenate title, summary, and first 2000 chars of content.

    Pass ``include_content=False`` to embed only the title and summary —
    used for secure-storage notes, whose body is ciphertext and would
    only add noise to the vector space.

    Returns None if the resulting text is shorter than the minimum length.
    """
    parts = [title]
    if summary:
        parts.append(summary)
    if content and include_content:
        parts.append(content[:_EMBEDDABLE_MAX])
    text = " ".join(parts).strip()
    if len(text) < _MIN_TEXT_LENGTH:
        return None
    return text


def cosine_similarity(a: tuple[float, ...], b: tuple[float, ...]) -> float:
    """Compute cosine similarity between two vectors."""
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(y * y for y in b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


def _optional_numpy() -> Any:
    """Return the :mod:`numpy` module when importable, else ``None``.

    numpy ships with the optional ``embeddings`` extra (via
    sentence-transformers); base installs without it keep working through
    the pure-Python fallback in :func:`batched_cosine_similarity`.
    """
    try:
        import numpy

        return numpy
    except ImportError:
        return None


# Resolved once at import time; tests monkeypatch this to force the fallback.
_NP: Any = _optional_numpy()


def numpy_module() -> Any:
    """Return the resolved :mod:`numpy` module, or ``None`` when absent.

    Public accessor over the private :data:`_NP` so callers read the
    current value at call time — honouring test monkeypatches — without
    reaching into the module's privates.
    """
    return _NP


def batched_cosine_similarity(
    query_vector: tuple[float, ...],
    rows: Iterable[tuple[str, bytes]],
) -> dict[str, float]:
    """Cosine similarities of one query vector against stored embedding rows.

    *rows* yields ``(path, blob)`` pairs where *blob* is a little-endian
    float32 array in :meth:`EmbeddingService.to_blob` format.  Returns
    ``{path: similarity}`` for rows with a positive similarity — the same
    values :func:`cosine_similarity` would return per pair, computed with
    a single numpy matmul when numpy is importable and with the pure-Python
    per-pair loop otherwise.
    """
    materialized = list(rows)
    if not materialized:
        return {}

    dim = len(query_vector)
    numpy = _NP
    if (
        numpy is None
        or dim == 0
        or any(len(blob) != dim * 4 for _path, blob in materialized)
    ):
        # No numpy (base install), an empty query vector, or a degenerate
        # mixed-dimension corpus: keep the per-pair zip semantics.
        similarities: dict[str, float] = {}
        for path, blob in materialized:
            vector = struct.unpack(f"<{len(blob) // 4}f", blob)
            similarity = cosine_similarity(query_vector, vector)
            if similarity > 0.0:
                similarities[path] = similarity
        return similarities

    paths = [path for path, _blob in materialized]
    matrix = (
        numpy.frombuffer(
            b"".join(blob for _path, blob in materialized), dtype="<f4"
        )
        .reshape(len(materialized), dim)
        .astype(numpy.float64)
    )
    query = numpy.asarray(query_vector, dtype=numpy.float64)
    query_norm = float(numpy.linalg.norm(query))
    if query_norm == 0.0:
        return {}

    dots = matrix @ query
    row_norms = numpy.linalg.norm(matrix, axis=1)
    scaled = numpy.zeros_like(dots)
    nonzero = row_norms > 0.0
    scaled[nonzero] = dots[nonzero] / (row_norms[nonzero] * query_norm)
    similarities: dict[str, float] = {}
    for path, similarity in zip(paths, scaled.tolist()):
        if similarity > 0.0:
            similarities[path] = similarity
    return similarities


def embedding_runtime_available() -> bool:
    """Return True if the optional ``sentence-transformers`` runtime is importable."""
    from importlib.util import find_spec

    return find_spec("sentence_transformers") is not None


_runtime_warning_emitted = False


def effective_embedding_model(
    model_name: str | None,
    *,
    backend: str = "local",
    base_url: str | None = None,
) -> str | None:
    """Return the embedding model to use, or ``None`` when embeddings are off.

    Two backends are supported:

    * ``local`` (default): a sentence-transformers model loaded in-process. When
      the optional runtime is missing, degrade to ``None`` (embeddings disabled)
      and emit a one-time, actionable warning instead of raising.
    * ``openai``: an OpenAI-compatible ``/v1/embeddings`` endpoint (e.g. a
      llama-swap GPU stack). No in-process model is loaded, so the Hugging Face
      Hub is never contacted and local CPU stays idle. Degrade to ``None`` when
      no ``base_url`` is configured.
    """
    global _runtime_warning_emitted
    if not model_name:
        return None
    if backend == "openai":
        if not base_url:
            logger.warning(
                "embedding_backend='openai' is configured but no "
                "embedding_base_url is set; semantic search is disabled."
            )
            return None
        return model_name
    if embedding_runtime_available():
        with _MODEL_LOCK:
            if model_name not in _MODEL_AVAILABLE:
                try:
                    EmbeddingService(model_name).encode("embedding initialization")
                except Exception as exc:
                    _MODEL_AVAILABLE[model_name] = False
                    _MODEL_CACHE.pop(model_name, None)
                    logger.warning(
                        "Embedding model %r could not be initialized; semantic search "
                        "is disabled for this process: %s", model_name, exc
                    )
                else:
                    _MODEL_AVAILABLE[model_name] = True
            return model_name if _MODEL_AVAILABLE[model_name] else None
    if not _runtime_warning_emitted:
        _runtime_warning_emitted = True
        logger.warning(
            "Embedding model %r is configured but the optional "
            "'sentence-transformers' runtime is not installed; embeddings are "
            "disabled for this process. To enable semantic search install the "
            "extra, e.g.: uv tool install --with sentence-transformers <wheel> "
            "or: uv pip install -e '.[embeddings]'.",
            model_name,
        )
    return None


def reset_runtime_warning_flag() -> None:
    """Test helper: allow the one-time warning to fire again."""
    global _runtime_warning_emitted
    _runtime_warning_emitted = False


class EmbeddingService:
    """Encode text into embedding vectors using a local model."""

    def __init__(self, model_name: str) -> None:
        self._model_name = model_name

    def _load_model(self) -> Any:
        with _MODEL_LOCK:
            if self._model_name not in _MODEL_CACHE:
                sentence_transformers = cast(
                    Any, import_module("sentence_transformers")
                )
                try:
                    # Prefer the local cache so a warm deployment never depends on
                    # the Hugging Face Hub being reachable or authenticated.
                    _MODEL_CACHE[self._model_name] = (
                        sentence_transformers.SentenceTransformer(
                            self._model_name, local_files_only=True
                        )
                    )
                except Exception:
                    # Not cached yet: fall back to a normal load (may download once).
                    logger.debug(
                        "Embedding model %r not in local cache; loading from the Hub",
                        self._model_name,
                    )
                    _MODEL_CACHE[self._model_name] = (
                        sentence_transformers.SentenceTransformer(self._model_name)
                    )
            return _MODEL_CACHE[self._model_name]

    def encode(self, text: str) -> tuple[float, ...]:
        """Encode a text string into a 384-dimensional vector."""
        model = self._load_model()
        if self._model_name.startswith("intfloat/e5-") or self._model_name.startswith(
            "intfloat/multilingual-e5-"
        ):
            text = f"query: {text}"
        with _ENCODE_LOCK:
            vector = model.encode(text, convert_to_numpy=True)
        return tuple(float(v) for v in vector.flatten())

    def encode_batch(self, texts: list[str]) -> list[tuple[float, ...]]:
        """Encode multiple texts efficiently."""
        model = self._load_model()
        if self._model_name.startswith("intfloat/e5-") or self._model_name.startswith(
            "intfloat/multilingual-e5-"
        ):
            texts = [f"passage: {text}" for text in texts]
        with _ENCODE_LOCK:
            vectors = model.encode(texts, convert_to_numpy=True)
        return [tuple(float(v) for v in vec.flatten()) for vec in vectors]

    def to_blob(self, vector: tuple[float, ...]) -> bytes:
        """Serialize a vector to a SQLite BLOB."""
        return struct.pack(f"<{len(vector)}f", *vector)

    def from_blob(self, blob: bytes) -> tuple[float, ...]:
        """Deserialize a BLOB back to a vector."""
        count = len(blob) // 4
        return struct.unpack(f"<{count}f", blob)


class RemoteEmbeddingService:
    """Encode text via an OpenAI-compatible ``/v1/embeddings`` endpoint.

    Used when ``embedding_backend = "openai"`` (e.g. a llama-swap GPU stack).
    Nothing is loaded in-process, so the Hugging Face Hub is never contacted and
    local CPU stays idle. Batches are chunked to keep individual requests small
    and robust. The interface matches :class:`EmbeddingService` so retrieval and
    scan code can use either interchangeably.
    """

    def __init__(
        self,
        model_name: str,
        base_url: str,
        api_key: str | None = None,
        *,
        timeout: float = 60.0,
        batch_size: int = 64,
    ) -> None:
        if not base_url:
            raise ValueError("RemoteEmbeddingService requires a base_url")
        self._model_name = model_name
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._timeout = timeout
        self._batch_size = max(1, batch_size)

    def _post(self, inputs: list[str]) -> list[tuple[float, ...]]:
        payload: dict[str, Any] = {"model": self._model_name, "input": inputs}
        data = json.dumps(payload).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        request = urllib.request.Request(
            f"{self._base_url}/embeddings",
            data=data,
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=self._timeout) as response:
            body = cast(dict[str, Any], json.load(response))
        items = cast(list[dict[str, Any]], body.get("data") or [])
        items.sort(key=lambda item: cast(int, item.get("index", 0)))
        vectors: list[tuple[float, ...]] = [
            tuple(float(value) for value in cast(list[Any], item["embedding"]))
            for item in items
        ]
        if len(vectors) != len(inputs):
            raise RuntimeError(
                f"embedding endpoint returned {len(vectors)} vectors for "
                f"{len(inputs)} inputs (model={self._model_name!r})"
            )
        return vectors

    def encode(self, text: str) -> tuple[float, ...]:
        return self._post([text])[0]

    def encode_batch(self, texts: list[str]) -> list[tuple[float, ...]]:
        vectors: list[tuple[float, ...]] = []
        for offset in range(0, len(texts), self._batch_size):
            vectors.extend(self._post(texts[offset : offset + self._batch_size]))
        return vectors

    def to_blob(self, vector: tuple[float, ...]) -> bytes:
        return struct.pack(f"<{len(vector)}f", *vector)

    def from_blob(self, blob: bytes) -> tuple[float, ...]:
        count = len(blob) // 4
        return struct.unpack(f"<{count}f", blob)


def build_embedding_service(
    model_name: str,
    *,
    backend: str = "local",
    base_url: str | None = None,
    api_key: str | None = None,
) -> EmbeddingService | RemoteEmbeddingService:
    """Return the embedding service for the configured backend.

    ``local`` (default) loads a sentence-transformers model in-process;
    ``openai`` talks to an OpenAI-compatible ``/v1/embeddings`` endpoint.
    """
    if backend == "openai":
        return RemoteEmbeddingService(model_name, base_url or "", api_key)
    return EmbeddingService(model_name)


__all__ = [
    "EmbeddingService",
    "RemoteEmbeddingService",
    "batched_cosine_similarity",
    "build_embedding_service",
    "cosine_similarity",
    "embeddable_text",
    "effective_embedding_model",
    "embedding_runtime_available",
]
