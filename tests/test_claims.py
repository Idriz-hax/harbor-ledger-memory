"""Bi-temporal phase 2a: deterministic frontmatter claims.

Covers the claim extractor, the supersede-not-delete reconciliation
(one active claim per note/predicate), deletion supersession, the
approve-queue contradiction annotation, and end-to-end behaviour
through a real scan.
"""

from __future__ import annotations

from pathlib import Path, PurePosixPath

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from harbor_ledger_memory.catalog.database import CatalogSession, create_database
from harbor_ledger_memory.catalog.models import Claim
from harbor_ledger_memory.config import Settings
from harbor_ledger_memory.domain.models import Frontmatter, FrozenDict
from harbor_ledger_memory.services.claims import (
    claim_contradictions,
    extract_claim_specs,
    reconcile_claims,
    supersede_claims_for_note,
)
from harbor_ledger_memory.services.scan import ScanService
from harbor_ledger_memory.vault.boundary import VaultBoundary

T1 = "2026-01-01T00:00:00+00:00"
T2 = "2026-03-01T00:00:00+00:00"


def make_session(tmp_path: Path) -> tuple[Session, Engine]:
    engine = create_database(f"sqlite:///{tmp_path / 'catalog.db'}")
    return CatalogSession(bind=engine), engine


def claims_for(session: Session, path: str) -> list[Claim]:
    return list(
        session.scalars(
            select(Claim)
            .where(Claim.note_path == path)
            .order_by(Claim.id)
        ).all()
    )


# ---------------------------------------------------------------------------
# Deterministic extraction
# ---------------------------------------------------------------------------


def test_extract_covers_typed_and_extra_claim_fields() -> None:
    fm = Frontmatter(
        status="draft",
        parent="AI/index.md",
        created="2026-01-01",
        updated="2026-01-01",
        extra=FrozenDict({"decision": "PETG at 230", "decided_on": "2026-02-01"}),
    )
    specs = extract_claim_specs("AI/printer.md", fm)
    by_predicate = {spec.predicate: spec for spec in specs}
    assert set(by_predicate) == {"status", "parent", "decision", "decided_on"}
    assert by_predicate["status"].value == "draft"
    assert by_predicate["parent"].value == "AI/index.md"
    assert by_predicate["decision"].claim_text == "decision: PETG at 230"
    assert all(spec.subject == "AI/printer.md" for spec in specs)


def test_extract_skips_absent_and_empty_fields() -> None:
    fm = Frontmatter(
        status="", summary="not a claim", extra=FrozenDict({"decision": "  "})
    )
    assert extract_claim_specs("AI/x.md", fm) == ()


def test_extract_joins_list_values_deterministically() -> None:
    fm = Frontmatter(extra=FrozenDict({"decision": ["PETG", "230"]}))
    specs = extract_claim_specs("AI/x.md", fm)
    assert len(specs) == 1
    assert specs[0].value == "PETG, 230"


# ---------------------------------------------------------------------------
# Reconciliation: supersede-not-delete, one active claim per predicate
# ---------------------------------------------------------------------------


def test_reconcile_creates_active_claims(tmp_path: Path) -> None:
    session, engine = make_session(tmp_path)
    try:
        fm = Frontmatter(
            status="draft", created="2026-01-01", updated="2026-01-01"
        )
        results = reconcile_claims(session, "AI/printer.md", fm, asserted_at=T1)
        assert len(results) == 1
        claim = results[0]
        assert claim.status == "active"
        assert claim.predicate == "status"
        assert claim.value == "draft"
        assert claim.source == "frontmatter"
        assert claim.confidence == 1.0
        assert claim.valid_from == "2026-01-01T00:00:00+00:00"
        assert claim.asserted_at == T1
    finally:
        engine.dispose()


def test_identical_rescan_keeps_the_original_assertion(tmp_path: Path) -> None:
    session, engine = make_session(tmp_path)
    try:
        fm = Frontmatter(
            status="draft", created="2026-01-01", updated="2026-01-01"
        )
        reconcile_claims(session, "AI/printer.md", fm, asserted_at=T1)
        reconcile_claims(session, "AI/printer.md", fm, asserted_at=T2)
        rows = claims_for(session, "AI/printer.md")
        assert len(rows) == 1
        assert rows[0].asserted_at == T1  # the assertion did not change
        assert rows[0].status == "active"
    finally:
        engine.dispose()


def test_value_change_supersedes_and_keeps_history(tmp_path: Path) -> None:
    session, engine = make_session(tmp_path)
    try:
        fm_v1 = Frontmatter(
            status="draft", created="2026-01-01", updated="2026-01-01"
        )
        reconcile_claims(session, "AI/printer.md", fm_v1, asserted_at=T1)
        fm_v2 = Frontmatter(
            status="active", created="2026-01-01", updated="2026-03-01"
        )
        reconcile_claims(session, "AI/printer.md", fm_v2, asserted_at=T2)

        rows = claims_for(session, "AI/printer.md")
        assert len(rows) == 2
        old, new = rows
        assert old.status == "superseded"
        assert old.value == "draft"
        assert old.valid_until == T2
        assert old.superseded_by == new.id
        assert new.status == "active"
        assert new.value == "active"
        assert new.asserted_at == T2
        # Both time axes are queryable: exactly one active claim remains.
        actives = [row for row in rows if row.status == "active"]
        assert len(actives) == 1
    finally:
        engine.dispose()


def test_removed_field_supersedes_without_successor(tmp_path: Path) -> None:
    session, engine = make_session(tmp_path)
    try:
        fm = Frontmatter(
            status="draft", parent="AI/index.md", created="2026-01-01"
        )
        reconcile_claims(session, "AI/printer.md", fm, asserted_at=T1)
        # The status field left the frontmatter; parent stays.
        fm2 = Frontmatter(parent="AI/index.md", created="2026-01-01")
        reconcile_claims(session, "AI/printer.md", fm2, asserted_at=T2)

        rows = claims_for(session, "AI/printer.md")
        by_predicate = {row.predicate: row for row in rows}
        assert by_predicate["status"].status == "superseded"
        assert by_predicate["status"].valid_until == T2
        assert by_predicate["status"].superseded_by is None
        assert by_predicate["parent"].status == "active"
        assert len(rows) == 2  # history kept
    finally:
        engine.dispose()


def test_supersede_claims_for_note_supersedes_all_active(tmp_path: Path) -> None:
    session, engine = make_session(tmp_path)
    try:
        fm = Frontmatter(
            status="draft", parent="AI/index.md", created="2026-01-01"
        )
        reconcile_claims(session, "AI/printer.md", fm, asserted_at=T1)
        count = supersede_claims_for_note(session, "AI/printer.md", at=T2)
        assert count == 2
        rows = claims_for(session, "AI/printer.md")
        assert all(row.status == "superseded" for row in rows)
        assert all(row.valid_until == T2 for row in rows)
        assert all(row.superseded_by is None for row in rows)
        # Idempotent: nothing active left to supersede.
        assert supersede_claims_for_note(session, "AI/printer.md", at=T2) == 0
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# Approve-queue contradiction annotation
# ---------------------------------------------------------------------------

CONTRADICTING_NOTE = """---
type: note
created: 2026-01-01
updated: 2026-03-01
status: active
summary: Promoted from draft
---
# Printer

Now active.
"""

MATCHING_NOTE = """---
type: note
created: 2026-01-01
updated: 2026-03-01
status: draft
summary: Still draft
---
# Printer

Unchanged status.
"""


def test_contradictions_annotate_conflicting_proposals(tmp_path: Path) -> None:
    session, engine = make_session(tmp_path)
    try:
        fm = Frontmatter(
            status="draft", created="2026-01-01", updated="2026-01-01"
        )
        reconcile_claims(session, "AI/printer.md", fm, asserted_at=T1)
        annotations = claim_contradictions(
            session, "AI/printer.md", CONTRADICTING_NOTE
        )
        assert len(annotations) == 1
        note = annotations[0]
        assert note["predicate"] == "status"
        assert note["current_value"] == "draft"
        assert note["proposed_value"] == "active"
        assert note["asserted_at"] == T1
        assert note["source"] == "frontmatter"
    finally:
        engine.dispose()


def test_contradictions_are_silent_when_values_agree(tmp_path: Path) -> None:
    session, engine = make_session(tmp_path)
    try:
        fm = Frontmatter(
            status="draft", created="2026-01-01", updated="2026-01-01"
        )
        reconcile_claims(session, "AI/printer.md", fm, asserted_at=T1)
        assert claim_contradictions(session, "AI/printer.md", MATCHING_NOTE) == []
        assert claim_contradictions(session, "AI/printer.md", "") == []
        # A note with no claims yet contradicts nothing.
        assert claim_contradictions(session, "AI/other.md", CONTRADICTING_NOTE) == []
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# End-to-end through a real scan
# ---------------------------------------------------------------------------

NOTE_V1 = """---
type: note
created: 2026-01-01
updated: 2026-01-01
status: draft
summary: Printer setup
---
# Printer

The old printer setup used PLA at 210 degrees.
"""

NOTE_V2 = """---
type: note
created: 2026-01-01
updated: 2026-03-01
status: active
summary: Printer setup promoted
---
# Printer

The new printer setup uses PETG at 230 degrees.
"""


def make_vault(tmp_path: Path, notes: dict[str, str]) -> Path:
    vault = tmp_path / "vault"
    for relative, content in notes.items():
        target = vault / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    return vault


def make_scan(vault: Path) -> tuple[ScanService, Session]:
    engine = create_database(f"sqlite:///{vault / 'catalog.db'}")
    session = CatalogSession(bind=engine)
    settings = Settings(vault_path=vault, index_root=PurePosixPath("AI"))
    return ScanService(VaultBoundary(settings), session), session


def test_full_scan_extracts_claims(tmp_path: Path) -> None:
    vault = make_vault(tmp_path, {"AI/printer.md": NOTE_V1})
    service, session = make_scan(vault)
    try:
        service.full_scan()
        rows = claims_for(session, "AI/printer.md")
        assert len(rows) == 1
        assert rows[0].predicate == "status"
        assert rows[0].value == "draft"
        assert rows[0].status == "active"
        assert rows[0].source == "frontmatter"
    finally:
        session.close()


def test_full_scan_change_supersedes_claim_across_clear(tmp_path: Path) -> None:
    vault = make_vault(tmp_path, {"AI/printer.md": NOTE_V1})
    service, session = make_scan(vault)
    try:
        service.full_scan()
        (vault / "AI" / "printer.md").write_text(NOTE_V2, encoding="utf-8")
        service.full_scan()  # also runs clear_catalog; claims must survive
        rows = claims_for(session, "AI/printer.md")
        assert len(rows) == 2
        old, new = rows
        assert old.status == "superseded" and old.value == "draft"
        assert new.status == "active" and new.value == "active"
        assert old.superseded_by == new.id
    finally:
        session.close()


# ---------------------------------------------------------------------------
# Phase 2b: the maintenance-LLM tier (frontmatter ``claims:`` blocks)
# ---------------------------------------------------------------------------


LLM_CLAIMS_BLOCK = FrozenDict(
    {
        "claims": [
            {
                "subject": "printer hot end",
                "predicate": "Hot End Temperature",
                "value": "230 degrees",
                "claim_text": "The hot end runs at 230 degrees.",
                "valid_from": "2026-02-01",
                "confidence": 0.9,
            },
            {
                "subject": "heated bed",
                "predicate": "bed_temperature",
                "value": "80 degrees",
            },
        ]
    }
)


def test_llm_tier_extracts_claims_block() -> None:
    fm = Frontmatter(status="active", extra=LLM_CLAIMS_BLOCK)
    specs = extract_claim_specs("AI/printer.md", fm)
    llm_specs = [spec for spec in specs if spec.source == "maintenance-llm"]
    assert len(llm_specs) == 2
    hot = llm_specs[0]
    assert hot.subject == "printer hot end"
    # Predicates are lower-cased here; the maintenance side writes
    # already-underscored predicates, so no further normalisation.
    assert hot.predicate == "hot end temperature"
    assert hot.value == "230 degrees"
    assert hot.claim_text == "The hot end runs at 230 degrees."
    assert hot.valid_from == "2026-02-01"
    assert hot.confidence == 0.9
    # The deterministic tier is untouched by the block.
    deterministic = [spec for spec in specs if spec.source == "frontmatter"]
    assert all(spec.confidence is None for spec in deterministic)


def test_llm_tier_drops_malformed_entries() -> None:
    fm = Frontmatter(
        extra=FrozenDict(
            {
                "claims": [
                    "not-a-dict",
                    {"predicate": "orphan"},  # no value
                    {"value": "orphan"},  # no predicate
                    {"predicate": "  Bed Temp  ", "value": " 80 "},
                ]
            }
        )
    )
    specs = extract_claim_specs("AI/printer.md", fm)
    assert len(specs) == 1
    spec = specs[0]
    assert spec.predicate == "bed temp"
    assert spec.value == "80"
    # Missing subject falls back to the note path; missing claim_text is
    # derived deterministically.
    assert spec.subject == "AI/printer.md"
    assert spec.claim_text == "bed temp: 80"
    assert spec.source == "maintenance-llm"


def test_llm_tier_default_confidence_and_derived_valid_from(tmp_path: Path) -> None:
    session, engine = make_session(tmp_path)
    try:
        # No confidence reported: the moderate default lands, not 1.0.
        fm = Frontmatter(
            status="draft",
            created="2026-01-01",
            updated="2026-01-01",
            extra=FrozenDict(
                {
                    "claims": [
                        {
                            "subject": "curing time",
                            "predicate": "curing_time",
                            "value": "10 minutes",
                        }
                    ]
                }
            ),
        )
        reconcile_claims(session, "AI/printer.md", fm, asserted_at=T1)
        rows = claims_for(session, "AI/printer.md")
        by_predicate = {row.predicate: row for row in rows}
        llm_claim = by_predicate["curing_time"]
        assert llm_claim.source == "maintenance-llm"
        assert llm_claim.confidence == 0.7
        # No explicit valid_from: the derived world time is used.
        assert llm_claim.valid_from == "2026-01-01T00:00:00+00:00"
        # The deterministic tier still lands at full confidence.
        assert by_predicate["status"].confidence == 1.0
        assert by_predicate["status"].source == "frontmatter"
    finally:
        engine.dispose()


def test_llm_tier_supersedes_deterministic_claim(tmp_path: Path) -> None:
    session, engine = make_session(tmp_path)
    try:
        fm = Frontmatter(
            status="draft",
            created="2026-01-01",
            updated="2026-01-01",
            extra=FrozenDict(
                {
                    "claims": [
                        {
                            "subject": "AI/printer.md",
                            "predicate": "status",
                            "value": "archived",
                        }
                    ]
                }
            ),
        )
        reconcile_claims(session, "AI/printer.md", fm, asserted_at=T1)
        rows = claims_for(session, "AI/printer.md")
        by_status = [row for row in rows if row.predicate == "status"]
        assert len(by_status) == 2
        # The LLM tier lands last, so it supersedes the deterministic one.
        old, new = by_status
        assert old.source == "frontmatter" and old.status == "superseded"
        assert new.source == "maintenance-llm" and new.status == "active"
        assert new.value == "archived"
        assert old.superseded_by == new.id
    finally:
        engine.dispose()


def test_full_scan_extracts_llm_claims(tmp_path: Path) -> None:
    note = """---
type: note
created: 2026-01-01
updated: 2026-01-01
status: active
claims:
- subject: printer hot end
  predicate: hot_end_temperature
  value: 230 degrees
  confidence: 0.9
---
# Printer

The hot end runs at 230 degrees.
"""
    vault = make_vault(tmp_path, {"AI/printer.md": note})
    service, session = make_scan(vault)
    try:
        service.full_scan()
        rows = claims_for(session, "AI/printer.md")
        llm_rows = [row for row in rows if row.source == "maintenance-llm"]
        assert len(llm_rows) == 1
        assert llm_rows[0].predicate == "hot_end_temperature"
        assert llm_rows[0].value == "230 degrees"
        assert llm_rows[0].confidence == 0.9
        assert llm_rows[0].status == "active"
    finally:
        session.close()


def test_full_scan_deletion_supersedes_claims(tmp_path: Path) -> None:
    vault = make_vault(tmp_path, {"AI/printer.md": NOTE_V1})
    service, session = make_scan(vault)
    try:
        service.full_scan()
        (vault / "AI" / "printer.md").unlink()
        service.full_scan()
        rows = claims_for(session, "AI/printer.md")
        assert len(rows) == 1
        assert rows[0].status == "superseded"
        assert rows[0].superseded_by is None
        assert rows[0].valid_until is not None
    finally:
        session.close()