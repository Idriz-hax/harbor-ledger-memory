"""Tests for the eval harness dataset I/O (JSONL of labelled cases)."""

from __future__ import annotations

from pathlib import Path

from harbor_ledger_memory.evals.dataset import (
    DatasetRecord,
    load_dataset,
    load_records,
    save_dataset,
)
from harbor_ledger_memory.evals.runner import EvalCase


def test_round_trip_preserves_query_and_gold(tmp_path: Path) -> None:
    path = tmp_path / "set.jsonl"
    records = [
        DatasetRecord(query="what is HLM?", gold_paths=("AI/hlm.md",)),
        DatasetRecord(query="printer cam setup?", gold_paths=("Personal/printer.md",)),
    ]
    save_dataset(records, path)
    loaded = load_records(path)
    assert len(loaded) == 2
    assert loaded[0].query == "what is HLM?"
    assert loaded[0].gold_paths == ("AI/hlm.md",)
    assert loaded[1].query == "printer cam setup?"


def test_metadata_is_preserved(tmp_path: Path) -> None:
    path = tmp_path / "set.jsonl"
    rec = DatasetRecord(
        query="q",
        gold_paths=("a.md",),
        source_note="a.md",
        title="A",
        folder="AI",
    )
    save_dataset([rec], path)
    loaded = load_records(path)[0]
    assert loaded.source_note == "a.md"
    assert loaded.title == "A"
    assert loaded.folder == "AI"


def test_blank_lines_are_skipped(tmp_path: Path) -> None:
    path = tmp_path / "set.jsonl"
    path.write_text(
        '{"query": "q1", "gold_paths": ["a.md"]}\n\n'
        '{"query": "q2", "gold_paths": ["b.md"]}\n',
        encoding="utf-8",
    )
    loaded = load_records(path)
    assert [r.query for r in loaded] == ["q1", "q2"]


def test_load_dataset_returns_eval_cases(tmp_path: Path) -> None:
    path = tmp_path / "set.jsonl"
    save_dataset([DatasetRecord(query="q", gold_paths=("a.md", "b.md"))], path)
    cases = load_dataset(path)
    assert cases == [EvalCase(query="q", gold=("a.md", "b.md"))]


def test_unicode_queries_survive(tmp_path: Path) -> None:
    path = tmp_path / "set.jsonl"
    record = DatasetRecord(query="Hax's printer — 打印机?", gold_paths=("p.md",))
    save_dataset([record], path)
    assert load_records(path)[0].query == "Hax's printer — 打印机?"


def test_category_round_trips(tmp_path: Path) -> None:
    path = tmp_path / "set.jsonl"
    rec = DatasetRecord(query="q", gold_paths=("a.md",), category="temporal")
    save_dataset([rec], path)
    assert "temporal" in path.read_text(encoding="utf-8")
    assert load_records(path)[0].category == "temporal"


def test_uncategorised_record_omits_category_key(tmp_path: Path) -> None:
    """Generated datasets stay byte-compatible: no category key when None."""
    path = tmp_path / "set.jsonl"
    save_dataset([DatasetRecord(query="q", gold_paths=("a.md",))], path)
    assert "category" not in path.read_text(encoding="utf-8")


def test_legacy_file_without_category_loads_as_none(tmp_path: Path) -> None:
    path = tmp_path / "set.jsonl"
    path.write_text('{"query": "q", "gold_paths": ["a.md"]}\n', encoding="utf-8")
    assert load_records(path)[0].category is None


def test_load_dataset_carries_category(tmp_path: Path) -> None:
    path = tmp_path / "set.jsonl"
    save_dataset(
        [DatasetRecord(query="q", gold_paths=("a.md",), category="multi_hop")], path
    )
    assert load_dataset(path)[0].category == "multi_hop"
