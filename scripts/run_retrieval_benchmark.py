#!/usr/bin/env python
"""Run the HLM retrieval eval harness against the live corpus.

Scores recall@k and MRR of :meth:`HybridRetrievalService.seeds` over a labelled
dataset (see ``scripts/generate_eval_dataset.py``).  Read-only by construction:
the catalog is snapshotted with SQLite's backup API into a scratch dir, so the
benchmark never writes to the production corpus and is safe to run while the
HLM service is live.

The dataset, the hand-authored curated set, and any baseline live under
~/.config/harbor-ledger-memory/evals/ (outside the git repo) -- they contain
real note paths from Hax's private vault and must never be committed.

The curated set (``curated.jsonl``) holds hand-written cases that carry a
``category`` dimension -- temporal validity, contradiction handling, and
multi-hop composition -- which the generated dataset does not cover.  It is
merged into the dataset when present, and cases whose gold notes have gone
missing from the catalog are dropped with a warning (they would otherwise
score zero through no fault of retrieval).  Scores are reported overall and
per category, and the baseline records both.

Usage:
    # Score the current retrieval and save a baseline:
    .venv/bin/python scripts/run_retrieval_benchmark.py --save-baseline

    # Re-run after a retrieval change and check for regressions:
    .venv/bin/python scripts/run_retrieval_benchmark.py --compare-baseline
"""

from __future__ import annotations

import argparse
import hashlib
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
from harbor_ledger_memory.evals.dataset import load_dataset, load_records
from harbor_ledger_memory.evals.runner import DatasetReport, EvalCase, score_dataset
from harbor_ledger_memory.services.retrieval import HybridRetrievalService
from harbor_ledger_memory.vault.boundary import VaultBoundary

_EVALS_DIR = Path.home() / ".config" / "harbor-ledger-memory" / "evals"
DEFAULT_DATASET = str(_EVALS_DIR / "dataset.jsonl")
DEFAULT_CURATED = str(_EVALS_DIR / "curated.jsonl")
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


def corpus_fingerprint(snapshot: Path) -> str:
    """Stable identity of the benchmark corpus.

    Note count plus a digest over sorted ``(path, content_hash)`` pairs.
    Stored with the baseline so ``--compare-baseline`` can warn when the
    corpus drifted between baseline save and comparison — the delta then
    reflects corpus changes instead of being misread as a retrieval
    regression.
    """
    connection = sqlite3.connect(f"file:{snapshot}?mode=ro", uri=True)
    try:
        rows = connection.execute(
            "SELECT path, content_hash FROM notes ORDER BY path"
        ).fetchall()
    finally:
        connection.close()
    digest = hashlib.sha256(
        "\n".join(f"{path}\t{content_hash}" for path, content_hash in rows).encode(
            "utf-8"
        )
    ).hexdigest()[:16]
    return f"{len(rows)}:{digest}"


def catalog_paths(snapshot: Path) -> set[str]:
    """Set of note paths present in a catalog snapshot."""
    connection = sqlite3.connect(f"file:{snapshot}?mode=ro", uri=True)
    try:
        return {row[0] for row in connection.execute("SELECT path FROM notes")}
    finally:
        connection.close()


def load_curated(path: Path, known_paths: set[str]) -> list[EvalCase]:
    """Load hand-authored category cases whose gold paths still exist.

    Curated cases pin real vault paths; if a gold note has been renamed or
    deleted since the file was authored, the case would score zero through no
    fault of retrieval.  Drop such cases with a warning instead.
    """
    cases: list[EvalCase] = []
    for record in load_records(path):
        missing = [gold for gold in record.gold_paths if gold not in known_paths]
        if missing:
            print(
                f"  curated: dropping {record.query!r} — gold missing from"
                f" catalog: {missing}",
                file=sys.stderr,
            )
            continue
        cases.append(
            EvalCase(
                query=record.query,
                gold=record.gold_paths,
                category=record.category,
            )
        )
    return cases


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
    per_category = getattr(report, "per_category", {})
    if per_category:
        lines.append("")
        lines.append("  by category:")
        for name, cat in sorted(per_category.items()):
            recall_1 = cat.recall_at_k.get(1, 0.0)
            lines.append(
                f"    {name:<14} n={cat.num_cases:<5}"
                f" recall@1={recall_1:.3f}  MRR={cat.mrr:.3f}"
            )
    return "\n".join(lines)


def worst_cases(report: DatasetReport, cutoff: int, limit: int = 12) -> list[str]:
    misses = [
        c for c in report.cases if c.rank_of_gold is None or c.rank_of_gold > cutoff
    ]
    out: list[str] = []
    for case in misses[:limit]:
        rank = case.rank_of_gold if case.rank_of_gold is not None else "—"
        tag = f"[{case.category}] " if getattr(case, "category", None) else ""
        out.append(f"    rank {rank:>3} :: {tag}{case.query}")
    if len(misses) > limit:
        out.append(f"    … and {len(misses) - limit} more")
    return out


def save_baseline(report: DatasetReport, path: Path, fingerprint: str) -> None:
    payload: dict[str, Any] = {
        "timestamp": datetime.now(UTC).isoformat(),
        "corpus_fingerprint": fingerprint,
        "num_cases": report.num_cases,
        "recall_at_k": {str(k): round(v, 4) for k, v in report.recall_at_k.items()},
        "mrr": round(report.mrr, 4),
    }
    per_category = getattr(report, "per_category", {})
    if per_category:
        payload["categories"] = {
            name: {
                "num_cases": cat.num_cases,
                "recall_at_k": {
                    str(k): round(v, 4) for k, v in cat.recall_at_k.items()
                },
                "mrr": round(cat.mrr, 4),
            }
            for name, cat in sorted(per_category.items())
        }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def compare_baseline(report: DatasetReport, path: Path, fingerprint: str) -> int:
    """Print deltas vs a saved baseline; return an exit code (1 = regression).

    When the baseline records a corpus fingerprint that differs from the
    current one, the corpus drifted between save and comparison: deltas
    are reported as drift-suspect (exit code 0) instead of being called
    regressions.  Baselines saved before fingerprinting cannot be
    assessed and compare normally.
    """
    if not path.exists():
        print(f"  no baseline at {path}; nothing to compare.", file=sys.stderr)
        return 0
    baseline: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    base_recall = {int(k): v for k, v in baseline.get("recall_at_k", {}).items()}
    base_mrr = baseline.get("mrr")
    base_fingerprint = baseline.get("corpus_fingerprint")
    drift = base_fingerprint is not None and base_fingerprint != fingerprint
    print(f"  vs baseline ({baseline.get('timestamp', '?')}):")
    if base_fingerprint is None:
        print(
            "  note: baseline predates corpus fingerprinting; drift cannot be assessed."
        )
    elif drift:
        print(
            f"  corpus drift: baseline fingerprint {base_fingerprint}"
            f" != current {fingerprint}"
        )
        print(
            "  deltas below are inconclusive — the corpus changed between"
            " save and comparison."
        )
    regressed = False
    for k in sorted(report.recall_at_k):
        if k not in base_recall:
            continue
        delta = report.recall_at_k[k] - base_recall[k]
        if delta >= -0.005:
            mark = "✓"
        elif drift:
            mark = "⚠ DRIFT-SUSPECT"
        else:
            mark = "✗ REGRESSION"
        if delta < -0.005 and not drift:
            regressed = True
        cur = report.recall_at_k[k]
        print(
            f"    recall@{k:<2}  {base_recall[k]:.3f} -> {cur:.3f}  "
            f"({delta:+.3f}) {mark}"
        )
    if base_mrr is not None:
        delta = report.mrr - base_mrr
        if delta >= -0.005:
            mark = "✓"
        elif drift:
            mark = "⚠ DRIFT-SUSPECT"
        else:
            mark = "✗ REGRESSION"
        if delta < -0.005 and not drift:
            regressed = True
        print(
            f"    MRR       {base_mrr:.3f} -> {report.mrr:.3f}  ({delta:+.3f}) {mark}"
        )
    regressed |= _compare_categories(report, baseline, drift)
    if drift:
        print("\n  review the deltas, then re-anchor with --save-baseline.")
    return 1 if regressed else 0


def _compare_categories(
    report: DatasetReport, baseline: dict[str, Any], drift: bool
) -> bool:
    """Print per-category deltas vs the baseline; return True on regression.

    Categories absent from either side are reported informationally: a new
    category has no baseline yet, and a dropped one simply did not run.
    """
    base_categories: dict[str, Any] = baseline.get("categories") or {}
    cur_categories = getattr(report, "per_category", {})
    regressed = False
    for name in sorted(set(base_categories) | set(cur_categories)):
        if name not in cur_categories:
            print(f"    {name:<14} present in baseline, absent from this run")
            continue
        if name not in base_categories:
            print(f"    {name:<14} new category, no baseline to compare")
            continue
        base: dict[str, Any] = base_categories[name]
        cur = cur_categories[name]
        base_recall_block: dict[str, Any] = dict(base.get("recall_at_k") or {})
        base_recall_1: float | None = base_recall_block.get("1")
        base_mrr: float | None = base.get("mrr")
        if base_recall_1 is None or base_mrr is None:
            continue
        cur_recall_1 = cur.recall_at_k.get(1, 0.0)
        recall_delta = cur_recall_1 - base_recall_1
        mrr_delta = cur.mrr - base_mrr
        marks: list[str] = []
        for delta in (recall_delta, mrr_delta):
            if delta >= -0.005:
                marks.append("✓")
            elif drift:
                marks.append("⚠ DRIFT-SUSPECT")
            else:
                marks.append("✗ REGRESSION")
            if delta < -0.005 and not drift:
                regressed = True
        print(
            f"    {name:<14} recall@1 {base_recall_1:.3f} -> {cur_recall_1:.3f}"
            f" ({recall_delta:+.3f}) {marks[0]} ·"
            f" MRR {base_mrr:.3f} -> {cur.mrr:.3f} ({mrr_delta:+.3f}) {marks[1]}"
        )
    return regressed


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", default=DEFAULT_DATASET)
    parser.add_argument(
        "--curated",
        default=DEFAULT_CURATED,
        help="hand-authored category cases merged into the dataset (optional)",
    )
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
    print("HLM Retrieval Benchmark")
    print(f"  dataset:   {dataset_path} ({len(cases)} cases)")
    model = getattr(settings.memory, "embedding_model", None)
    print(f"  embedding: {model or '(default)'}")

    curated_path = Path(args.curated).expanduser()
    with tempfile.TemporaryDirectory(prefix="hlm-bench-") as scratch_dir:
        snapshot = snapshot_database(settings.database_url, Path(scratch_dir))
        fingerprint = corpus_fingerprint(snapshot)
        if curated_path.exists():
            curated = load_curated(curated_path, catalog_paths(snapshot))
            cases += curated
            print(f"  curated:   {curated_path} (+{len(curated)} cases)")
        else:
            print(f"  curated:   none ({curated_path} not found)")
        if args.limit:
            cases = cases[: args.limit]
        retrieve, note_count = build_retrieve(snapshot, settings)
        url = settings.database_url
        print(f"  corpus:    snapshot of {url} ({note_count} notes, fp {fingerprint})")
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
        save_baseline(report, Path(args.save_baseline).expanduser(), fingerprint)
        print(f"\n  baseline saved -> {args.save_baseline}")
    if args.compare_baseline:
        exit_code = compare_baseline(
            report, Path(args.compare_baseline).expanduser(), fingerprint
        )
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
