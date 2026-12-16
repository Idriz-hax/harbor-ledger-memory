# Author: Idriz Haxhimolla — https://github.com/Idriz-hax
"""Retrieval quality metrics for the private-corpus eval harness.

Pure functions over a ranked list of vault-relative note paths -- no I/O, no
third-party dependencies -- so the harness stays a deterministic regression
gate that can run in CI or against a live corpus copy.
"""

from __future__ import annotations

from collections.abc import Sequence

__all__ = ["recall_at_k", "reciprocal_rank"]


def recall_at_k(ranked: Sequence[str], gold: set[str], *, k: int) -> float:
    """Fraction of ``gold`` paths present in the top ``k`` of ``ranked``.

    Returns ``0.0`` when ``gold`` is empty or nothing relevant was retrieved.
    With a single gold note this is simply "was the right note in the top k".
    """
    if not gold:
        return 0.0
    top = set(ranked[:k])
    return len(top & gold) / len(gold)


def reciprocal_rank(ranked: Sequence[str], gold: set[str]) -> float:
    """Reciprocal of the rank (1-indexed) of the first ``gold`` path.

    This is the per-query MRR contribution: ``1.0`` for a hit at rank 1,
    ``0.5`` at rank 2, and ``0.0`` when no gold path was retrieved at all.
    Averaged over a dataset this yields Mean Reciprocal Rank.
    """
    if not gold:
        return 0.0
    for index, path in enumerate(ranked):
        if path in gold:
            return 1.0 / (index + 1)
    return 0.0
