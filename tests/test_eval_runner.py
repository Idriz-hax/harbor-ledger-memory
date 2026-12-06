"""Tests for the eval harness runner.

The runner takes labelled cases and a retrieval callable (query -> ranked note
paths) and aggregates recall@k and MRR.  These tests use a fake retrieval fn so
they stay fast and deterministic -- no database, no embeddings.
"""

from __future__ import annotations

import pytest

from harbor_ledger_memory.evals.runner import EvalCase, score_dataset


def test_score_dataset_aggregates_recall_and_mrr() -> None:
    cases = [
        EvalCase(query="q1", gold=("a.md",)),
        EvalCase(query="q2", gold=("c.md",)),
    ]

    def fake_retrieve(query: str) -> list[str]:
        return {"q1": ["a.md", "b.md"], "q2": ["d.md", "e.md", "c.md"]}[query]

    report = score_dataset(cases, fake_retrieve, ks=(1, 3))
    assert report.num_cases == 2
    # recall@1: q1 hit (1.0), q2 miss (0.0) -> mean 0.5
    assert report.recall_at_k[1] == pytest.approx(0.5)
    # recall@3: q1 hit (1.0), q2 hit at rank 3 (1.0) -> mean 1.0
    assert report.recall_at_k[3] == pytest.approx(1.0)
    # MRR: q1 rr=1.0, q2 rr=1/3 -> mean 2/3
    assert report.mrr == pytest.approx((1.0 + 1.0 / 3.0) / 2.0)


def test_retrieve_called_once_per_query_in_order() -> None:
    calls: list[str] = []

    def fake_retrieve(query: str) -> list[str]:
        calls.append(query)
        return []

    cases = [EvalCase(query="x", gold=("a.md",)), EvalCase(query="y", gold=("b.md",))]
    score_dataset(cases, fake_retrieve, ks=(1,))
    assert calls == ["x", "y"]


def test_empty_dataset_yields_zero_metrics() -> None:
    report = score_dataset([], lambda _q: [], ks=(1,))
    assert report.num_cases == 0
    assert report.mrr == 0.0
    assert report.recall_at_k[1] == 0.0


def test_per_case_report_exposes_rank_of_gold() -> None:
    cases = [EvalCase(query="q1", gold=("c.md",))]

    def fake_retrieve(_query: str) -> list[str]:
        return ["d.md", "e.md", "c.md"]

    report = score_dataset(cases, fake_retrieve, ks=(3,))
    case_score = report.cases[0]
    assert case_score.rank_of_gold == 3  # 1-indexed
    assert case_score.recall[3] == pytest.approx(1.0)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(__import__("pytest").main([__file__, "-v"]))
