"""End-to-end regression gate: the eval harness scores real retrieval.

Builds a small synthetic corpus, runs :meth:`HybridRetrievalService.seeds`
over it, and asserts the harness's recall@k / MRR stay above threshold.  This
catches retrieval changes that quietly hurt quality.

Fast, deterministic, no network, no private data -- this is the *committed*
gate.  The full-corpus benchmark (Hax's real vault) lives in
``scripts/run_retrieval_benchmark.py`` and is never committed.
"""

from __future__ import annotations

from pathlib import Path

from sqlalchemy.orm import Session

from harbor_ledger_memory.catalog.database import CatalogSession, create_database
from harbor_ledger_memory.catalog.models import Note
from harbor_ledger_memory.domain.retrieval import QuerySettings
from harbor_ledger_memory.evals.dataset import DatasetRecord, load_dataset, save_dataset
from harbor_ledger_memory.evals.runner import score_dataset
from harbor_ledger_memory.services.retrieval import HybridRetrievalService

# Synthetic corpus: (path, title, content, summary, query).  Each note is about
# a distinct topic with rare, distinctive vocabulary so retrieval is
# unambiguous -- the gate catches regressions, it is not a quality measure.
_CORPUS: list[tuple[str, str, str, str, str]] = [
    (
        "Home/printer-setup.md",
        "Printer setup",
        "Configured the Bambu P1S 3D printer with the AMS multi-filament unit, "
        "calibrated the build plate, and mounted the camera for remote monitoring.",
        "3D printer AMS camera",
        "how do I set up the 3D printer with the filament unit",
    ),
    (
        "Home/sourdough-starter.md",
        "Sourdough starter",
        "Sourdough starter feeding schedule: equal hydration by weight, feed every "
        "twelve hours, watch for the doubling rise before baking.",
        "sourdough hydration feeding",
        "how often should I feed my sourdough starter",
    ),
    (
        "Work/budget-forecast.md",
        "Budget forecast",
        "Quarterly budget forecast spreadsheet projecting revenue, headcount costs, "
        "and infrastructure spend across the next two quarters.",
        "budget forecast revenue",
        "where is the quarterly budget forecast spreadsheet",
    ),
    (
        "Health/workout-routine.md",
        "Workout routine",
        "Push pull legs workout routine: six training days, progressive overload, "
        "compound lifts first, accessory work after.",
        "push pull legs workout",
        "what does my push pull legs training split look like",
    ),
    (
        "Travel/holiday-plans.md",
        "Holiday plans",
        "Holiday plans for Kyoto in autumn: temples, the Philosopher's Path, maple "
        "season, and a ryokan stay reservation.",
        "Kyoto holiday temples",
        "what are we doing for the autumn holiday in Japan",
    ),
    (
        "Work/tax-filing.md",
        "Tax filing",
        "Self-assessment tax filing checklist: submitted return, payment on account, "
        "record keeping for deductible expenses.",
        "tax filing self assessment",
        "what is on the tax filing checklist",
    ),
    (
        "Home/garden-irrigation.md",
        "Garden irrigation",
        "Drip irrigation timer for the garden: weekly schedule, solenoid valves, "
        "rain sensor override to save water.",
        "drip irrigation timer",
        "how is the garden drip irrigation scheduled",
    ),
    (
        "Work/car-maintenance.md",
        "Car maintenance",
        "Car maintenance log: oil change interval, tyre rotation, brake pad "
        "inspection and the next service due date.",
        "car maintenance service",
        "when is the next car service due",
    ),
    (
        "Media/book-review.md",
        "Book review",
        "Review of a biography: pacing, footnotes, the chapter on the jazz years, "
        "and whether it is worth reading.",
        "biography book review",
        "what did I think of the biography I read",
    ),
    (
        "Home/wifi-network.md",
        "Wifi network",
        "Home wifi network notes: mesh access points, guest VLAN, the router admin "
        "password location, and channel selection.",
        "wifi mesh network",
        "where are the mesh access points for the home wifi",
    ),
    (
        "Work/standup-notes.md",
        "Standup notes",
        "Daily standup notes: blockers, the deployment pipeline issue, and who owns "
        "the follow-up ticket.",
        "standup blockers deployment",
        "what blockers came up in standup",
    ),
    (
        "Health/meditation-log.md",
        "Meditation log",
        "Meditation log: breath awareness sessions, streak count, and notes on "
        "focus drifting during long sits.",
        "meditation breath log",
        "how many meditation sessions did I complete",
    ),
]

# Notes that exist only as retrieval targets for the category cases below:
# (path, title, content, summary).  A superseded/current pair exercises the
# temporal dimension; a two-gold pair exercises multi-hop composition.
_EXTRA_NOTES: list[tuple[str, str, str, str]] = [
    (
        "Home/thermostat-schedule.md",
        "Thermostat schedule (superseded)",
        "Thermostat schedule, superseded: heat from 6am to 10pm at 20 degrees, "
        "eco setback overnight, manual override dial on the hall unit.",
        "thermostat schedule superseded",
    ),
    (
        "Home/thermostat-schedule-2026.md",
        "Thermostat schedule (current)",
        "Current thermostat heating schedule, updated December 2026: heat from "
        "6:30am to 9pm at 19 degrees, weekend setback, occupancy-based preheat.",
        "thermostat heating schedule current",
    ),
    (
        "Work/printer-static-ip.md",
        "Office printer network (old)",
        "Office printer network setup: the HP LaserJet sits at static IP "
        "192.168.1.50 with a legacy parallel-driver workaround for scanning.",
        "office printer static IP",
    ),
    (
        "Work/printer-static-ip-2026.md",
        "Office printer network (2026)",
        "Printer network update 2026: the office printer moved to a DHCP "
        "reservation and the old static IP 192.168.1.50 is retired; scanning "
        "now goes through the vendor app.",
        "printer DHCP reservation static IP retired",
    ),
]

# Hand-authored category cases: (query, gold paths, category).  Kept separate
# from _CORPUS because they are multi-gold and carry the category dimension.
_CATEGORY_CASES: list[tuple[str, tuple[str, ...], str]] = [
    (
        "what is the current thermostat heating schedule",
        ("Home/thermostat-schedule-2026.md",),
        "temporal",
    ),
    (
        "what happened to the office printer static IP address",
        (
            "Work/printer-static-ip.md",
            "Work/printer-static-ip-2026.md",
        ),
        "multi_hop",
    ),
]


def _build_service(tmp_path: Path) -> HybridRetrievalService:
    db_path = tmp_path / "harness.db"
    engine = create_database(f"sqlite:///{db_path}")
    session: Session = CatalogSession(bind=engine)
    for path, title, content, summary, _query in _CORPUS:
        session.add(
            Note(
                path=path,
                title=title,
                content=content,
                summary=summary,
                content_hash="h",
            )
        )
    for path, title, content, summary in _EXTRA_NOTES:
        session.add(
            Note(
                path=path,
                title=title,
                content=content,
                summary=summary,
                content_hash="h",
            )
        )
    session.commit()
    # No memory_settings -> default settings skip the semantic block, so this
    # gate is pure lexical/graph retrieval: fast, deterministic, no model load.
    return HybridRetrievalService(session, QuerySettings(max_seed_nodes=50))


def test_harness_scores_synthetic_corpus(tmp_path: Path) -> None:
    """The full chain (dataset -> runner -> metrics -> live retrieval) works."""
    service = _build_service(tmp_path)

    # Round-trip the queries through the dataset format first.
    records = [
        DatasetRecord(
            query=query,
            gold_paths=(path,),
            source_note=path,
            title=title,
            folder=path.split("/")[0],
        )
        for path, title, _content, _summary, query in _CORPUS
    ]
    records += [
        DatasetRecord(query=query, gold_paths=golds, category=category)
        for query, golds, category in _CATEGORY_CASES
    ]
    dataset_path = tmp_path / "fixture.jsonl"
    save_dataset(records, dataset_path)
    cases = load_dataset(dataset_path)
    assert len(cases) == len(_CORPUS) + len(_CATEGORY_CASES)

    def retrieve(query: str) -> list[str]:
        return [candidate.path for candidate in service.seeds(query)]

    report = score_dataset(cases, retrieve, ks=(1, 3, 5))
    assert report.num_cases == len(_CORPUS) + len(_CATEGORY_CASES)
    # Measured current performance is 1.000 across the board; thresholds sit
    # just under perfect so a real regression fails while a single tie-break
    # miss does not.
    assert report.recall_at_k[1] >= 0.8, report.recall_at_k
    assert report.recall_at_k[3] >= 0.9, report.recall_at_k
    assert report.recall_at_k[5] >= 0.95, report.recall_at_k
    assert report.mrr >= 0.9, report.mrr
    # The category dimension flows end to end through dataset -> runner.
    assert set(report.per_category) == {"recall", "temporal", "multi_hop"}
    assert report.per_category["temporal"].num_cases == 1
    assert report.per_category["multi_hop"].num_cases == 1
    # The temporal case must prefer the current note over the superseded one.
    assert report.per_category["temporal"].recall_at_k[1] >= 0.9, report.per_category[
        "temporal"
    ].recall_at_k
    # Both golds of the multi-hop case must surface in the top 3.
    assert report.per_category["multi_hop"].recall_at_k[3] >= 0.9, report.per_category[
        "multi_hop"
    ].recall_at_k


def test_every_gold_is_retrieved_at_all(tmp_path: Path) -> None:
    """Sanity: each query's gold note is at least a candidate (not dropped)."""
    service = _build_service(tmp_path)
    for path, _title, _content, _summary, query in _CORPUS:
        paths = [c.path for c in service.seeds(query)]
        assert path in paths, f"gold {path} missing for query {query!r}"
    for query, golds, _category in _CATEGORY_CASES:
        paths = [c.path for c in service.seeds(query)]
        for gold in golds:
            assert gold in paths, f"gold {gold} missing for query {query!r}"
