"""Tests for the private-corpus retrieval metrics.

The eval harness scores retrieval quality with two core metrics:

* ``recall_at_k`` -- did the gold note(s) land in the top-k?
* ``reciprocal_rank`` (MRR per query) -- how high was the first gold note?

Both operate on a ranked list of vault-relative note paths and a set of gold
paths.  These are pure functions with no I/O so the harness stays a
deterministic regression gate.
"""

from __future__ import annotations

import pytest

from harbor_ledger_memory.evals.metrics import recall_at_k, reciprocal_rank


class TestRecallAtK:
    def test_gold_in_top_one_scores_one(self) -> None:
        assert recall_at_k(["a.md", "b.md", "c.md"], {"a.md"}, k=1) == 1.0

    def test_gold_outside_top_k_scores_zero(self) -> None:
        assert recall_at_k(["b.md", "a.md", "c.md"], {"a.md"}, k=1) == 0.0

    def test_gold_entered_exactly_at_k_boundary(self) -> None:
        assert recall_at_k(["b.md", "a.md"], {"a.md"}, k=2) == 1.0
        assert recall_at_k(["b.md", "a.md"], {"a.md"}, k=1) == 0.0

    def test_multiple_gold_partial_recall(self) -> None:
        ranked = ["a.md", "c.md", "b.md"]
        assert recall_at_k(ranked, {"a.md", "b.md"}, k=3) == 1.0
        assert recall_at_k(["a.md", "c.md", "d.md"], {"a.md", "b.md"}, k=3) == 0.5

    def test_empty_ranked_scores_zero(self) -> None:
        assert recall_at_k([], {"a.md"}, k=5) == 0.0

    def test_k_larger_than_ranked_is_fine(self) -> None:
        assert recall_at_k(["a.md"], {"a.md"}, k=10) == 1.0


class TestReciprocalRank:
    def test_first_position_scores_one(self) -> None:
        assert reciprocal_rank(["a.md", "b.md"], {"a.md"}) == 1.0

    def test_second_position_scores_half(self) -> None:
        assert reciprocal_rank(["b.md", "a.md", "c.md"], {"a.md"}) == 0.5

    def test_absent_gold_scores_zero(self) -> None:
        assert reciprocal_rank(["b.md", "c.md"], {"a.md"}) == 0.0

    def test_multiple_gold_uses_first_relevant(self) -> None:
        # First gold is "b.md" at rank 2 -> 1/2, not the later "a.md".
        assert reciprocal_rank(["x.md", "b.md", "a.md"], {"a.md", "b.md"}) == 0.5

    def test_empty_ranked_scores_zero(self) -> None:
        assert reciprocal_rank([], {"a.md"}) == 0.0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__, "-v"]))
