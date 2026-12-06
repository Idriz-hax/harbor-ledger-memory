#!/usr/bin/env python
"""Run the HLM retrieval eval harness against the live corpus.

Scores recall@k and MRR of :meth:`HybridRetrievalService.seeds` over a labelled
dataset (see ``scripts/generate_eval_dataset.py``).  Read-only by construction:
the catalog is snapshotted with SQLite's backup API into a scratch dir, so the
benchmark never writes to the production corpus and is safe to run while the
HLM service is live.

The dataset and any baseline live under ~/.config/harbor-ledger-memory/evals/
(outside the git repo) -- they contain real note paths from Hax's private vault
and must never be committed.

Usage:
    # Score the current retrieval and save a baseline:
    .venv/bin/python scripts/run_retrieval_benchmark.py --save-baseline

    # Re-run after a retrieval change and check for regressions:
    .venv/bin/python scripts/run_retrieval_benchmark.py --compare-baseline
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import make_url

from harbor_ledger_memory.catalog.database import (
    CatalogSession,
    create_database,
)
from harbor_ledger_memory.catalog.models import Note
from harbor_ledger_memory.config import Settings, config_path
from harbor_ledger_memory.evals.dataset import load_dataset
from harbor_ledger_memory.evals.runner import DatasetReport, score_dataset
from harbor_ledger_memory.services.retrieval import HybridRetrievalService
from harbor_ledger_memory.vault.boundary import VaultBoundary

_EVALS_DIR = Path.home() / ".config" / "harbor-ledger-memory" / "evals"
DEFAULT_DATASET = str(_EVALS_DIR / "dataset.jsonl")
DEFAULT_BASELINE = str(_EVALS_DIR / "baseline.json")
DEFAULT_KS = (1, 3, 5, 10)


def snapshot_database(live_url: str, scratch: Path) -> Path:
    """Consistent copy of the live catalog via SQLite's backup API."""
    live_path = make_url(live_url).database
    if not live_path:
        raise SystemExit(
            f"could not resolve a file path from database_url {live_url!r}"
        )
    # database_url may be relative (e.g. "data/memory.db"); the live service
    # resolves it against the config directory, so resolve it the same way.
    resolved = Path(live_path)
    if not resolved.is_absolute():
        resolved = config_path().parent / resolved
    if not resolved.exists():
        raise SystemExit(f"catalog database not found: {resolved}")
    snapshot = scratch / "bench-memory.db"
    source = sqlite3.connect(str(resolved))
    try:
        destination = sqlite3.connect(snapshot)
        try:
            source.backup(destination)
        finally:
            destination.close()
    finally:
        source.close()
    return snapshot


def build_retrieve(snapshot: Path, settings: Settings) -> tuple[Any, int]:
    """Open the snapshot and return (retrieve_fn, note_count)."""
    engine = create_database(f"sqlite:///{snapshot}")
    session = CatalogSession(bind=engine)
    note_count = session.query(Note).count()
    service = HybridRetrievalService(
        session,
        settings=settings.retrieval,
        memory_settings=settings.memory,
        path_filter=VaultBoundary(settings).is_admitted,
    )

    def retrieve(query: str) -> list[str]:
        return [candidate.path for candidate in service.seeds(query)]

    return retrieve, note_count


def format_report(report: DatasetReport, elapsed: float) -> str:
    rate = report.num_cases / elapsed if elapsed > 0 else 0.0
    lines = [
        f"  scored {report.num_cases} queries in {elapsed:.1f}s ({rate:.1f} q/s)",
        "",
    ]
    for k in sorted(report.recall_at_k):
        lines.append(f"  recall@{k:<2}    {report.recall_at_k[k]:.3f}")
    lines.append(f"  MRR         {report.mrr:.3f}")
    return "\n".join(lines)


def worst_cases(report: DatasetReport, cutoff: int, limit: int = 12) -> list[str]:
    misses = [
        c
        for c in report.cases
        if c.rank_of_gold is None or c.rank_of_gold > cutoff
    ]
    out: list[str] = []
    for case in misses[:limit]:
        rank = case.rank_of_gold if case.rank_of_gold is not None else "—"
        out.append(f"    rank {rank:>3} :: {case.query}")
    if len(misses) > limit:
        out.append(f"    … and {len(misses) - limit} more")
    return out


def save_baseline(report: DatasetReport, path: Path) -> None:
    payload = {
        "timestamp": datetime.now(UTC).isoformat(),
        "num_cases": report.num_cases,
        "recall_at_k": {str(k): round(v, 4) for k, v in report.recall_at_k.items()},
        "mrr": round(report.mrr, 4),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def compare_baseline(report: DatasetReport, path: Path) -> int:
    """Print deltas vs a saved baseline; return an exit code (1 = regression)."""
    if not path.exists():
        print(f"  no baseline at {path}; nothing to compare.", file=sys.stderr)
        return 0
    baseline: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    base_recall = {int(k): v for k, v in baseline.get("recall_at_k", {}).items()}
    base_mrr = baseline.get("mrr")
    print(f"  vs baseline ({baseline.get('timestamp', '?')}):")
    regressed = False
    for k in sorted(report.recall_at_k):
        if k not in base_recall:
            continue
        delta = report.recall_at_k[k] - base_recall[k]
        mark = "✓" if delta >= -0.005 else "✗ REGRESSION"
        if delta < -0.005:
            regressed = True
        cur = report.recall_at_k[k]
        print(
            f"    recall@{k:<2}  {base_recall[k]:.3f} -> {cur:.3f}  "
            f"({delta:+.3f}) {mark}"
        )
    if base_mrr is not None:
        delta = report.mrr - base_mrr
        mark = "✓" if delta >= -0.005 else "✗ REGRESSION"
        if delta < -0.005:
            regressed = True
        print(
            f"    MRR       {base_mrr:.3f} -> {report.mrr:.3f}  "
            f"({delta:+.3f}) {mark}"
        )
    return 1 if regressed else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", default=DEFAULT_DATASET)
    parser.add_argument("--ks", default=",".join(str(k) for k in DEFAULT_KS))
    parser.add_argument(
        "--limit", type=int, default=0, help="score only the first N cases"
    )
    parser.add_argument(
        "--save-baseline", nargs="?", const=DEFAULT_BASELINE, default=None
    )
    parser.add_argument(
        "--compare-baseline", nargs="?", const=DEFAULT_BASELINE, default=None
    )
    args = parser.parse_args()

    dataset_path = Path(args.dataset).expanduser()
    if not dataset_path.exists():
        print(
            f"dataset not found: {dataset_path}\n"
            "run scripts/generate_eval_dataset.py first.",
            file=sys.stderr,
        )
        return 2
    ks = tuple(int(k) for k in args.ks.split(",") if k.strip())

    settings = Settings.load()

    cases = load_dataset(dataset_path)
    if args.limit:
        cases = cases[: args.limit]
    print("HLM Retrieval Benchmark")
    print(f"  dataset:   {dataset_path} ({len(cases)} cases)")
    model = getattr(settings.memory, "embedding_model", None)
    print(f"  embedding: {model or '(default)'}")

    with tempfile.TemporaryDirectory(prefix="hlm-bench-") as scratch_dir:
        snapshot = snapshot_database(settings.database_url, Path(scratch_dir))
        retrieve, note_count = build_retrieve(snapshot, settings)
        url = settings.database_url
        print(f"  corpus:    snapshot of {url} ({note_count} notes)")
        print()
        start = time.monotonic()
        report = score_dataset(cases, retrieve, ks=ks)
        elapsed = time.monotonic() - start

    print(format_report(report, elapsed))
    misses = worst_cases(report, cutoff=max(ks))
    if misses:
        print(f"\n  worst cases (gold outside top-{max(ks)}):")
        print("\n".join(misses))

    exit_code = 0
    if args.save_baseline:
        save_baseline(report, Path(args.save_baseline).expanduser())
        print(f"\n  baseline saved -> {args.save_baseline}")
    if args.compare_baseline:
        exit_code = compare_baseline(report, Path(args.compare_baseline).expanduser())
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
