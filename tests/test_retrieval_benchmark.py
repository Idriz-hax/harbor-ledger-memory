"""Corpus-fingerprint behaviour of the retrieval benchmark script.

The eval baseline cannot distinguish corpus drift from a retrieval
regression on its own: notes added or edited between baseline save and
comparison shift the scores.  The script now stamps a corpus fingerprint
into the baseline and reports drift-suspect deltas instead of false
regressions.  These tests pin that logic.
"""

import importlib.util
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "run_retrieval_benchmark.py"


@pytest.fixture(scope="module")
def bench():
    spec = importlib.util.spec_from_file_location("run_retrieval_benchmark", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _make_db(path: Path, rows: list[tuple[str, str]]) -> Path:
    connection = sqlite3.connect(path)
    try:
        connection.execute(
            "CREATE TABLE notes (path TEXT PRIMARY KEY, content_hash TEXT)"
        )
        connection.executemany(
            "INSERT INTO notes (path, content_hash) VALUES (?, ?)", rows
        )
        connection.commit()
    finally:
        connection.close()
    return path


def _report(recall: float, mrr: float) -> SimpleNamespace:
    return SimpleNamespace(
        num_cases=10,
        recall_at_k={1: recall, 5: recall, 10: recall},
        mrr=mrr,
    )


def test_corpus_fingerprint_is_deterministic_and_content_sensitive(
    bench, tmp_path: Path
) -> None:
    rows = [("AI/A.md", "abc"), ("AI/B.md", "def")]
    first = bench.corpus_fingerprint(_make_db(tmp_path / "a.db", rows))
    again = bench.corpus_fingerprint(_make_db(tmp_path / "b.db", list(reversed(rows))))
    edited = bench.corpus_fingerprint(
        _make_db(tmp_path / "c.db", rows[:1] + [("AI/B.md", "xyz")])
    )
    added = bench.corpus_fingerprint(
        _make_db(tmp_path / "d.db", rows + [("AI/C.md", "ghi")])
    )
    assert first == again
    assert first != edited
    assert first != added


def test_compare_baseline_regression_without_drift_exits_one(
    bench, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    baseline = tmp_path / "baseline.json"
    baseline.write_text(
        json.dumps(
            {
                "timestamp": "2026-12-08T00:00:00+00:00",
                "corpus_fingerprint": "10:aaaa",
                "num_cases": 10,
                "recall_at_k": {"1": 0.9, "5": 0.9, "10": 0.9},
                "mrr": 0.9,
            }
        ),
        encoding="utf-8",
    )
    exit_code = bench.compare_baseline(_report(0.5, 0.5), baseline, "10:aaaa")
    assert exit_code == 1
    assert "REGRESSION" in capsys.readouterr().out


def test_compare_baseline_drift_suppresses_false_regression(
    bench, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    baseline = tmp_path / "baseline.json"
    baseline.write_text(
        json.dumps(
            {
                "timestamp": "2026-12-08T00:00:00+00:00",
                "corpus_fingerprint": "10:aaaa",
                "num_cases": 10,
                "recall_at_k": {"1": 0.9, "5": 0.9, "10": 0.9},
                "mrr": 0.9,
            }
        ),
        encoding="utf-8",
    )
    exit_code = bench.compare_baseline(_report(0.5, 0.5), baseline, "12:bbbb")
    assert exit_code == 0
    out = capsys.readouterr().out
    assert "corpus drift" in out
    assert "DRIFT-SUSPECT" in out
    assert "REGRESSION" not in out


def test_compare_baseline_without_fingerprint_compares_normally(
    bench, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Baselines saved before fingerprinting cannot be drift-assessed."""
    baseline = tmp_path / "baseline.json"
    baseline.write_text(
        json.dumps(
            {
                "timestamp": "2026-12-06T00:00:00+00:00",
                "num_cases": 10,
                "recall_at_k": {"1": 0.9, "5": 0.9, "10": 0.9},
                "mrr": 0.9,
            }
        ),
        encoding="utf-8",
    )
    exit_code = bench.compare_baseline(_report(0.5, 0.5), baseline, "10:aaaa")
    assert exit_code == 1
    out = capsys.readouterr().out
    assert "predates corpus fingerprinting" in out
    assert "REGRESSION" in out


def test_save_baseline_records_the_fingerprint(bench, tmp_path: Path) -> None:
    path = tmp_path / "baseline.json"
    bench.save_baseline(_report(0.9, 0.9), path, "10:aaaa")
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["corpus_fingerprint"] == "10:aaaa"
    assert payload["recall_at_k"] == {"1": 0.9, "5": 0.9, "10": 0.9}


def _cat(recall: float, mrr: float, n: int) -> SimpleNamespace:
    return SimpleNamespace(num_cases=n, recall_at_k={1: recall}, mrr=mrr)


def _category_report(recall: float, mrr: float) -> SimpleNamespace:
    report = _report(recall, mrr)
    report.per_category = {
        "temporal": _cat(0.8, 0.7, 4),
        "multi_hop": _cat(0.6, 0.65, 3),
    }
    return report


def _baseline_with_categories(tmp_path: Path) -> Path:
    baseline = tmp_path / "baseline.json"
    baseline.write_text(
        json.dumps(
            {
                "timestamp": "2026-12-08T00:00:00+00:00",
                "corpus_fingerprint": "10:aaaa",
                "num_cases": 10,
                "recall_at_k": {"1": 0.9, "5": 0.9, "10": 0.9},
                "mrr": 0.9,
                "categories": {
                    "temporal": {
                        "num_cases": 4,
                        "recall_at_k": {"1": 0.8},
                        "mrr": 0.7,
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    return baseline


def test_save_baseline_records_categories(bench, tmp_path: Path) -> None:
    path = tmp_path / "baseline.json"
    bench.save_baseline(_category_report(0.9, 0.9), path, "10:aaaa")
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["categories"]["temporal"]["num_cases"] == 4
    assert payload["categories"]["temporal"]["recall_at_k"]["1"] == 0.8
    assert payload["categories"]["multi_hop"]["mrr"] == 0.65


def test_compare_baseline_category_regression_exits_one(
    bench, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    baseline = _baseline_with_categories(tmp_path)
    report = _report(0.9, 0.9)
    report.per_category = {"temporal": _cat(0.4, 0.4, 4)}
    exit_code = bench.compare_baseline(report, baseline, "10:aaaa")
    assert exit_code == 1
    out = capsys.readouterr().out
    assert "temporal" in out
    assert "REGRESSION" in out


def test_compare_baseline_new_category_is_informational(
    bench, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A category with no baseline yet must not fail the gate."""
    baseline = _baseline_with_categories(tmp_path)
    report = _report(0.9, 0.9)
    report.per_category = {
        "temporal": _cat(0.8, 0.7, 4),  # matches baseline
        "contradiction": _cat(0.5, 0.5, 2),  # new: no baseline
    }
    exit_code = bench.compare_baseline(report, baseline, "10:aaaa")
    assert exit_code == 0
    out = capsys.readouterr().out
    assert "contradiction" in out
    assert "new category" in out
    assert "REGRESSION" not in out


def test_load_curated_drops_cases_with_missing_gold(
    bench, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    curated = tmp_path / "curated.jsonl"
    curated.write_text(
        json.dumps({"query": "q1", "gold_paths": ["a.md"], "category": "temporal"})
        + "\n"
        + json.dumps({"query": "q2", "gold_paths": ["gone.md"], "category": "temporal"})
        + "\n",
        encoding="utf-8",
    )
    cases = bench.load_curated(curated, {"a.md", "b.md"})
    assert len(cases) == 1
    assert cases[0].query == "q1"
    assert cases[0].category == "temporal"
    assert "gone.md" in capsys.readouterr().err
