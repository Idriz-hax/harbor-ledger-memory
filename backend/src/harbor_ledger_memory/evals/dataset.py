# Author: Idriz Haxhimolla — https://github.com/Idriz-hax
"""JSONL dataset I/O for the eval harness.

A dataset is a list of labelled retrieval cases: natural-language questions
paired with the vault-relative paths of the notes that should answer them.
The JSONL format (one JSON object per line) keeps the file diff-friendly and
streamable for the thousands of cases a full corpus scan can produce.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from harbor_ledger_memory.evals.runner import EvalCase

__all__ = ["DatasetRecord", "load_dataset", "load_records", "save_dataset"]


@dataclass(frozen=True)
class DatasetRecord:
    """One labelled case plus optional provenance metadata."""

    query: str
    gold_paths: tuple[str, ...]
    source_note: str | None = None  #: note path the question was generated from
    title: str | None = None
    folder: str | None = None
    category: str | None = None  #: capability dimension, e.g. "temporal"


def save_dataset(records: Iterable[DatasetRecord], path: Path) -> None:
    """Write ``records`` as JSONL, creating parent directories as needed.

    The ``category`` key is omitted for uncategorised records so
    auto-generated datasets stay byte-identical to their previous format.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for record in records:
            payload: dict[str, object] = {
                "query": record.query,
                "gold_paths": list(record.gold_paths),
                "source_note": record.source_note,
                "title": record.title,
                "folder": record.folder,
            }
            if record.category is not None:
                payload["category"] = record.category
            handle.write(json.dumps(payload, ensure_ascii=False) + "\n")


def load_records(path: Path) -> list[DatasetRecord]:
    """Read a JSONL dataset, skipping blank lines."""
    records: list[DatasetRecord] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        obj = json.loads(line)
        records.append(
            DatasetRecord(
                query=str(obj["query"]),
                gold_paths=tuple(str(p) for p in obj["gold_paths"]),
                source_note=obj.get("source_note"),
                title=obj.get("title"),
                folder=obj.get("folder"),
                category=obj.get("category"),
            )
        )
    return records


def load_dataset(path: Path) -> list[EvalCase]:
    """Load a dataset as runner :class:`EvalCase` values (query + gold + category)."""
    return [
        EvalCase(query=r.query, gold=r.gold_paths, category=r.category)
        for r in load_records(path)
    ]
