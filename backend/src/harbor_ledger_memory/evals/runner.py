"""Drive a labelled eval dataset through retrieval and score it.

The runner is transport-agnostic: it takes any callable that maps a query
string to a ranked list of vault-relative note paths.  In production that
callable wraps :class:`~harbor_ledger_memory.services.retrieval.HybridRetrievalService`;
in tests it is a trivial fake, which keeps the harness a fast deterministic
regression gate.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass

from harbor_ledger_memory.evals.metrics import recall_at_k, reciprocal_rank

#: A retrieval function maps a query to a ranked list of vault-relative paths.
RetrievalFn = Callable[[str], Sequence[str]]

_DEFAULT_KS: tuple[int, ...] = (1, 3, 5, 10)


@dataclass(frozen=True)
class EvalCase:
    """One labelled retrieval case: a question and the notes that answer it."""

    query: str
    gold: tuple[str, ...]


@dataclass(frozen=True)
class CaseScore:
    """Per-query scoring result."""

    query: str
    gold: tuple[str, ...]
    rank_of_gold: int | None  #: 1-indexed rank of the first gold path, else None
    recall: dict[int, float]  #: k -> recall@k for this query
    rr: float  #: reciprocal rank (this query's MRR contribution)


@dataclass(frozen=True)
class DatasetReport:
    """Aggregate metrics over a whole dataset."""

    num_cases: int
    recall_at_k: dict[int, float]  #: k -> mean recall@k across the dataset
    mrr: float
    cases: list[CaseScore]


def _rank_of_gold(ranked: Sequence[str], gold: set[str]) -> int | None:
    for index, path in enumerate(ranked):
        if path in gold:
            return index + 1
    return None


def score_case(case: EvalCase, retrieve: RetrievalFn, ks: Sequence[int]) -> CaseScore:
    """Run one case through ``retrieve`` and score it."""
    ranked = list(retrieve(case.query))
    gold = set(case.gold)
    return CaseScore(
        query=case.query,
        gold=case.gold,
        rank_of_gold=_rank_of_gold(ranked, gold),
        recall={k: recall_at_k(ranked, gold, k=k) for k in ks},
        rr=reciprocal_rank(ranked, gold),
    )


def score_dataset(
    cases: Iterable[EvalCase],
    retrieve: RetrievalFn,
    *,
    ks: Sequence[int] = _DEFAULT_KS,
) -> DatasetReport:
    """Score every case and aggregate recall@k and MRR.

    An empty dataset yields zero metrics rather than dividing by zero.
    """
    case_scores = [score_case(case, retrieve, ks) for case in cases]
    num = len(case_scores)
    if num == 0:
        return DatasetReport(
            num_cases=0,
            recall_at_k={k: 0.0 for k in ks},
            mrr=0.0,
            cases=[],
        )
    mean_recall = {k: sum(cs.recall[k] for cs in case_scores) / num for k in ks}
    mean_rr = sum(cs.rr for cs in case_scores) / num
    return DatasetReport(
        num_cases=num,
        recall_at_k=mean_recall,
        mrr=mean_rr,
        cases=case_scores,
    )
