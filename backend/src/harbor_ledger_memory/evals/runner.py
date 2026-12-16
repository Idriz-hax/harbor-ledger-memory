# Author: Idriz Haxhimolla — https://github.com/Idriz-hax
"""Drive a labelled eval dataset through retrieval and score it.

The runner is transport-agnostic: it takes any callable that maps a query
string to a ranked list of vault-relative note paths.  In production that
callable wraps :class:`~harbor_ledger_memory.services.retrieval.HybridRetrievalService`;
in tests it is a trivial fake, which keeps the harness a fast deterministic
regression gate.

Cases may carry a ``category`` (e.g. ``temporal``, ``contradiction``,
``multi_hop``) that breaks the aggregate scores down by capability.  Cases
without a category are grouped under ``"recall"`` so the breakdown always
sums back to the full dataset.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field

from harbor_ledger_memory.evals.metrics import recall_at_k, reciprocal_rank

#: A retrieval function maps a query to a ranked list of vault-relative paths.
RetrievalFn = Callable[[str], Sequence[str]]

_DEFAULT_KS: tuple[int, ...] = (1, 3, 5, 10)

#: Bucket name for cases that do not declare a category.
UNCATEGORISED = "recall"


@dataclass(frozen=True)
class EvalCase:
    """One labelled retrieval case: a question and the notes that answer it."""

    query: str
    gold: tuple[str, ...]
    category: str | None = None  #: capability dimension, e.g. "temporal"


@dataclass(frozen=True)
class CaseScore:
    """Per-query scoring result."""

    query: str
    gold: tuple[str, ...]
    rank_of_gold: int | None  #: 1-indexed rank of the first gold path, else None
    recall: dict[int, float]  #: k -> recall@k for this query
    rr: float  #: reciprocal rank (this query's MRR contribution)
    category: str | None = None


@dataclass(frozen=True)
class CategoryReport:
    """Aggregate metrics over the cases of one category."""

    num_cases: int
    recall_at_k: dict[int, float]  #: k -> mean recall@k within the category
    mrr: float


@dataclass(frozen=True)
class DatasetReport:
    """Aggregate metrics over a whole dataset."""

    num_cases: int
    recall_at_k: dict[int, float]  #: k -> mean recall@k across the dataset
    mrr: float
    cases: list[CaseScore]
    per_category: dict[str, CategoryReport] = field(
        default_factory=lambda: dict[str, CategoryReport]()
    )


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
        category=case.category,
    )


def _aggregate(
    case_scores: Sequence[CaseScore], ks: Sequence[int]
) -> tuple[dict[int, float], float]:
    num = len(case_scores)
    mean_recall = {k: sum(cs.recall[k] for cs in case_scores) / num for k in ks}
    mean_rr = sum(cs.rr for cs in case_scores) / num
    return mean_recall, mean_rr


def score_dataset(
    cases: Iterable[EvalCase],
    retrieve: RetrievalFn,
    *,
    ks: Sequence[int] = _DEFAULT_KS,
) -> DatasetReport:
    """Score every case and aggregate recall@k and MRR.

    Aggregates are reported overall and broken down by ``case.category``
    (uncategorised cases land in the ``"recall"`` bucket).  An empty dataset
    yields zero metrics rather than dividing by zero.
    """
    case_list = list(cases)
    case_scores = [score_case(case, retrieve, ks) for case in case_list]
    num = len(case_scores)
    if num == 0:
        return DatasetReport(
            num_cases=0,
            recall_at_k={k: 0.0 for k in ks},
            mrr=0.0,
            cases=[],
        )
    mean_recall, mean_rr = _aggregate(case_scores, ks)
    buckets: dict[str, list[CaseScore]] = {}
    for case, case_score in zip(case_list, case_scores, strict=True):
        buckets.setdefault(case.category or UNCATEGORISED, []).append(case_score)
    per_category = {
        name: CategoryReport(
            num_cases=len(scores),
            recall_at_k={
                k: sum(cs.recall[k] for cs in scores) / len(scores) for k in ks
            },
            mrr=sum(cs.rr for cs in scores) / len(scores),
        )
        for name, scores in sorted(buckets.items())
    }
    return DatasetReport(
        num_cases=num,
        recall_at_k=mean_recall,
        mrr=mean_rr,
        cases=case_scores,
        per_category=per_category,
    )
