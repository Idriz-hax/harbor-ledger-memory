"""Equivalence tests for the batched cosine-similarity fast path.

``batched_cosine_similarity`` must return exactly what the old per-candidate
retrieval loop computed — :func:`cosine_similarity` for every ``(path, blob)``
pair, keeping only positive similarities — whether it runs on numpy or on the
pure-Python fallback.
"""

import random
import struct

import pytest

from harbor_ledger_memory.services import embeddings as embeddings_module
from harbor_ledger_memory.services.embeddings import (
    batched_cosine_similarity,
    cosine_similarity,
)


def _blob(values: tuple[float, ...]) -> bytes:
    return struct.pack(f"<{len(values)}f", *values)


def _reference(
    rows: list[tuple[str, bytes]], query: tuple[float, ...]
) -> dict[str, float]:
    """Per-pair reference: what the pre-vectorization retrieval loop computed."""
    expected: dict[str, float] = {}
    for path, blob in rows:
        similarity = cosine_similarity(
            query, struct.unpack(f"<{len(blob) // 4}f", blob)
        )
        if similarity > 0.0:
            expected[path] = similarity
    return expected


def test_matches_per_pair_semantics() -> None:
    rng = random.Random(42)
    dim = 8
    query = tuple(rng.uniform(-1.0, 1.0) for _ in range(dim))
    rows = [
        (
            f"notes/{index}.md",
            _blob(tuple(rng.uniform(-1.0, 1.0) for _ in range(dim))),
        )
        for index in range(25)
    ]
    expected = _reference(rows, query)
    actual = batched_cosine_similarity(query, rows)
    assert set(actual) == set(expected)
    for path, similarity in expected.items():
        assert actual[path] == pytest.approx(similarity, rel=1e-9, abs=1e-12)


def test_excludes_zero_and_negative_similarities() -> None:
    rows = [
        ("same.md", _blob((1.0, 0.0))),
        ("orthogonal.md", _blob((0.0, 1.0))),
        ("opposite.md", _blob((-1.0, 0.0))),
        ("zero.md", _blob((0.0, 0.0))),
    ]
    assert batched_cosine_similarity((1.0, 0.0), rows) == {"same.md": 1.0}


def test_empty_inputs() -> None:
    assert batched_cosine_similarity((1.0, 0.0), []) == {}
    assert batched_cosine_similarity((), [("a.md", _blob(()))]) == {}


def test_zero_query_vector_returns_nothing() -> None:
    rows = [("a.md", _blob((1.0, 0.0)))]
    assert batched_cosine_similarity((0.0, 0.0), rows) == {}


def test_mixed_dimensions_keep_zip_semantics() -> None:
    """A stored vector of a different width falls back to per-pair truncation."""
    query = (1.0, 0.0, 0.5)
    rows = [("short.md", _blob((1.0, 0.0)))]
    expected = cosine_similarity(query, (1.0, 0.0))
    assert batched_cosine_similarity(query, rows) == {"short.md": expected}


def test_numpy_and_pure_python_paths_agree(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The fast path must not change results versus the fallback."""
    rng = random.Random(7)
    dim = 6
    query = tuple(rng.uniform(-1.0, 1.0) for _ in range(dim))
    rows = [
        (
            f"n/{index}.md",
            _blob(tuple(rng.uniform(-1.0, 1.0) for _ in range(dim))),
        )
        for index in range(10)
    ]
    with_numpy = batched_cosine_similarity(query, rows)
    monkeypatch.setattr(embeddings_module, "_NP", None)
    without_numpy = batched_cosine_similarity(query, rows)
    assert set(with_numpy) == set(without_numpy)
    for path, similarity in with_numpy.items():
        assert without_numpy[path] == pytest.approx(
            similarity, rel=1e-9, abs=1e-12
        )
