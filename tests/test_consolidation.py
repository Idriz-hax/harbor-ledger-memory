"""Phase 3: gated consolidation — the deterministic "dreaming" pass.

The consolidation pass reads the catalog ledger and *proposes* duplicate
merges, supersessions of stale claims, and cluster summaries into the
existing approve queue.  Every detector is a pure function of the ledger
and the vault (no LLM at write time) and every behaviour is pinned by a
test written before its implementation.  The trust gate is the approve
queue: nothing reaches the vault unless a human approves it (or the
folder policy is ``auto-write``).
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path, PurePosixPath
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session
from typer.testing import CliRunner

from harbor_ledger_memory.api.auth import hlm_mcp_token
from harbor_ledger_memory.api.mcp_server import build_mcp_server
from harbor_ledger_memory.catalog.database import CatalogSession, create_database
from harbor_ledger_memory.catalog.models import MemoryWriteProposal, Note, NoteVersion
from harbor_ledger_memory.cli import app
from harbor_ledger_memory.config import FolderAccess, FolderRule, Settings
from harbor_ledger_memory.services.activity import ActivityService
from harbor_ledger_memory.services.consolidation import ConsolidationService
from harbor_ledger_memory.services.live_traversal import LiveTraversalPublisher
from harbor_ledger_memory.services.scan import ScanService
from harbor_ledger_memory.services.tokens import TokenService
from harbor_ledger_memory.services.vault_mutations import VaultMutationService
from harbor_ledger_memory.vault.boundary import VaultBoundary

FIXED_NOW = "2026-06-01T00:00:00+00:00"

BASE_BODY = (
    "The printer temperature baseline for PETG prints is two hundred thirty "
    "degrees on the hot end and eighty degrees on the heated bed. The cooling "
    "fan runs at full power above the fifty degree layer threshold. Bed "
    "levelling is verified before every print job is started."
)
EDITED_BODY = BASE_BODY.replace("two hundred thirty", "two hundred twenty five")
OTHER_BODY = (
    "Resin curing times depend on the ambient temperature and the ultraviolet "
    "exposure dose. The wash cycle uses isopropyl alcohol for ten minutes "
    "before the part is cured under direct sunlight."
)


def _note_file(frontmatter_lines: list[str], body: str) -> str:
    lines = ["---"]
    lines.extend(frontmatter_lines)
    lines.append("---")
    lines.append("")
    lines.append(body)
    return "\n".join(lines) + "\n"


def _vault(tmp_path: Path) -> None:
    (tmp_path / "AI").mkdir()
    (tmp_path / "AI" / "INDEX.md").write_text(
        "# Index\n\nConsolidation target area.\n", encoding="utf-8"
    )
    (tmp_path / "AI" / "print-baseline.md").write_text(
        _note_file(["type: note", "status: active", "tags: [printers]"], BASE_BODY),
        encoding="utf-8",
    )
    (tmp_path / "AI" / "print-baseline-copy.md").write_text(
        _note_file(["type: note", "status: active", "tags: [printers]"], EDITED_BODY),
        encoding="utf-8",
    )
    (tmp_path / "AI" / "resin-curing.md").write_text(
        _note_file(["type: note", "status: active", "tags: [resin]"], OTHER_BODY),
        encoding="utf-8",
    )


def _supersede_vault(tmp_path: Path) -> None:
    (tmp_path / "AI").mkdir()
    (tmp_path / "AI" / "new-guide.md").write_text(
        _note_file(
            ["type: note", "status: active", "supersedes: AI/old-guide.md"],
            "The replacement guide covers the new calibration workflow and the "
            "updated filament storage recommendations for the whole team.",
        ),
        encoding="utf-8",
    )
    (tmp_path / "AI" / "old-guide.md").write_text(
        _note_file(
            ["type: note", "status: active"],
            "The original guide covers the legacy calibration workflow and the "
            "outdated filament storage recommendations kept here for history.",
        ),
        encoding="utf-8",
    )


def _cluster_vault(tmp_path: Path, *, with_cluster: bool = False) -> None:
    (tmp_path / "AI").mkdir()
    bodies = {
        "print-a": "The first printer note describes nozzle maintenance intervals.",
        "print-b": "The second printer note describes belt tension checks.",
        "print-c": "The third printer note describes bed adhesion prompts.",
        "resin-x": "A resin note about tank cleaning and glove disposal.",
    }
    for name, body in bodies.items():
        tags = "[resin]" if name == "resin-x" else "[printers]"
        (tmp_path / "AI" / f"{name}.md").write_text(
            _note_file(["type: note", "status: active", f"tags: {tags}"], body),
            encoding="utf-8",
        )
    if with_cluster:
        (tmp_path / "AI" / "printers-cluster.md").write_text(
            _note_file(["type: note", "status: active"], "Existing cluster index."),
            encoding="utf-8",
        )


def _settings(
    tmp_path: Path, access: FolderAccess = FolderAccess.PROPOSE_WRITE
) -> Settings:
    return Settings(
        vault_path=tmp_path,
        index_root=PurePosixPath("AI"),
        database_url=f"sqlite:///{tmp_path / 'catalog.db'}",
        folder_rules=(FolderRule(path=PurePosixPath("AI"), access=access),),
    )


class _Harness:
    """A scanned vault with consolidation wired to one shared session."""

    def __init__(
        self, tmp_path: Path, access: FolderAccess = FolderAccess.PROPOSE_WRITE
    ) -> None:
        self.settings = _settings(tmp_path, access)
        self.engine = create_database(self.settings.database_url)
        self.session: Session = CatalogSession(bind=self.engine)
        self.boundary = VaultBoundary(self.settings)
        self.activity = ActivityService(self.session)
        self.mutations = VaultMutationService(
            self.session, self.boundary, self.activity
        )
        ScanService(self.boundary, self.session).full_scan()
        self.service = ConsolidationService(
            self.boundary, self.session, self.mutations, now=lambda: FIXED_NOW
        )

    def proposals(self, path: str | None = None) -> list[MemoryWriteProposal]:
        stmt = select(MemoryWriteProposal).order_by(MemoryWriteProposal.id)
        if path is not None:
            stmt = stmt.where(MemoryWriteProposal.path == path)
        return list(self.session.scalars(stmt).all())

    def note(self, path: str) -> Note:
        note = self.session.scalar(select(Note).where(Note.path == path))
        assert note is not None
        return note


def test_duplicate_merge_proposes_stub_for_the_older_copy(tmp_path: Path) -> None:
    _vault(tmp_path)
    harness = _Harness(tmp_path)

    report = harness.service.run()

    assert report.duplicates == 1
    proposals = harness.proposals("AI/print-baseline-copy.md")
    assert len(proposals) == 1
    proposal = proposals[0]
    assert proposal.status == "pending"
    assert proposal.operation == "update"
    data = proposal.proposal_data or {}
    assert data["kind"] == "duplicate-merge"
    assert data["duplicate_of"] == "AI/print-baseline.md"
    # The stub keeps the original frontmatter and adds the marker plus a
    # deterministic pointer body; the full body survives in the archive.
    assert "duplicate_of: AI/print-baseline.md" in proposal.content
    assert "status: active" in proposal.content
    assert "Merged into [[AI/print-baseline.md]]" in proposal.content
    # The keeper and the unrelated note get no proposals.
    assert harness.proposals("AI/print-baseline.md") == []
    assert harness.proposals("AI/resin-curing.md") == []


def test_supersede_declaration_proposes_stub_for_the_target(tmp_path: Path) -> None:
    _supersede_vault(tmp_path)
    harness = _Harness(tmp_path)

    report = harness.service.run()

    assert report.supersessions == 1
    proposals = harness.proposals("AI/old-guide.md")
    assert len(proposals) == 1
    proposal = proposals[0]
    assert proposal.status == "pending"
    data = proposal.proposal_data or {}
    assert data["kind"] == "supersede"
    assert data["superseded_by"] == "AI/new-guide.md"
    assert "superseded_by: AI/new-guide.md" in proposal.content
    assert "Superseded by [[AI/new-guide.md]]" in proposal.content
    # The declaring note itself is not stubbed.
    assert harness.proposals("AI/new-guide.md") == []


def test_cluster_summary_proposed_for_shared_tag(tmp_path: Path) -> None:
    _cluster_vault(tmp_path)
    harness = _Harness(tmp_path)

    report = harness.service.run()

    assert report.clusters == 1
    assert report.duplicates == 0
    proposals = harness.proposals("AI/printers-cluster.md")
    assert len(proposals) == 1
    proposal = proposals[0]
    assert proposal.status == "pending"
    data = proposal.proposal_data or {}
    assert data["kind"] == "cluster-summary"
    assert data["tag"] == "printers"
    content = proposal.content
    assert "# printers" in content
    for path in ("AI/print-a.md", "AI/print-b.md", "AI/print-c.md"):
        assert path in content
    assert "AI/resin-x.md" not in content


def test_existing_cluster_index_is_not_reproposed(tmp_path: Path) -> None:
    _cluster_vault(tmp_path, with_cluster=True)
    harness = _Harness(tmp_path)

    report = harness.service.run()

    assert report.clusters == 0
    assert harness.proposals("AI/printers-cluster.md") == []


def test_case_variant_tags_collapse_into_one_cluster(tmp_path: Path) -> None:
    """Regression (2026-12-23): the case-twin cluster files.

    Vault tags carry inconsistent casing (``Backend`` vs ``backend``).
    Grouping on the raw tag seeded ``Backend-cluster.md`` *and*
    ``backend-cluster.md`` — the same file on the Mac's case-insensitive
    APFS, so Syncthing re-conflicted every 32s.  Case-variants of one
    tag must collapse into a single cluster with one canonical filename
    (most frequent original casing wins), while genuinely different tags
    still get separate clusters.
    """
    (tmp_path / "AI").mkdir()
    bodies = {
        "api-notes": "The API notes cover endpoint contracts and versioning.",
        "auth-notes": "The auth notes cover token lifetimes and refresh flows.",
        "db-notes": "The database notes cover schema migrations and backups.",
        "security-a": "A security note about firewall rules and port policy.",
    }
    tags = {
        "api-notes": "[Backend]",
        "auth-notes": "[backend]",
        "db-notes": "[Backend]",
        "security-a": "[Security]",
    }
    for name, body in bodies.items():
        (tmp_path / "AI" / f"{name}.md").write_text(
            _note_file(["type: note", "status: active", f"tags: {tags[name]}"], body),
            encoding="utf-8",
        )
    harness = _Harness(tmp_path)

    report = harness.service.run()

    # One Backend cluster (three case-variant members) + one Security
    # cluster would need three Security members; only Backend reaches
    # the threshold here, so exactly one proposal.
    assert report.clusters == 1
    proposals = harness.proposals()
    assert len(proposals) == 1
    assert proposals[0].path == "AI/Backend-cluster.md"
    data = proposals[0].proposal_data or {}
    assert data["tag"] == "Backend"
    assert "tags:\n- Backend" in proposals[0].content
    assert "AI/security-a.md" not in proposals[0].content


def test_existing_cluster_twin_is_not_reproposed(tmp_path: Path) -> None:
    """The existing-path guard matches case-insensitively.

    If ``Backend-cluster.md`` already exists in the catalog, a proposed
    ``backend-cluster.md`` is the same file on a case-insensitive
    filesystem and must not be seeded again.
    """
    _cluster_vault(tmp_path, with_cluster=True)
    # Rename the existing cluster to the opposite casing of the tag.
    (tmp_path / "AI" / "Printers-cluster.md").write_text(
        (tmp_path / "AI" / "printers-cluster.md").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    (tmp_path / "AI" / "printers-cluster.md").unlink()
    harness = _Harness(tmp_path)

    report = harness.service.run()

    assert report.clusters == 0
    assert harness.proposals() == []


def test_second_run_skips_paths_with_pending_proposals(tmp_path: Path) -> None:
    _vault(tmp_path)
    harness = _Harness(tmp_path)

    first = harness.service.run()
    assert first.duplicates == 1

    second = harness.service.run()
    assert second.duplicates == 0
    assert second.proposals == 0
    assert second.skipped >= 1
    assert len(harness.proposals("AI/print-baseline-copy.md")) == 1


def test_rejected_unchanged_source_is_not_reproposed(tmp_path: Path) -> None:
    _vault(tmp_path)
    harness = _Harness(tmp_path)

    harness.service.run()
    proposal = harness.proposals("AI/print-baseline-copy.md")[0]
    harness.mutations.reject(proposal.id)
    assert proposal.status == "rejected"

    second = harness.service.run()
    assert second.duplicates == 0
    proposals = harness.proposals("AI/print-baseline-copy.md")
    assert len(proposals) == 1
    assert proposals[0].status == "rejected"


def test_rejected_duplicate_pair_stays_blocked_after_source_drift(
    tmp_path: Path,
) -> None:
    """Regression (2026-12-13): the consolidation oscillation.

    Phone sync resurrects stubs nightly: the source note of a rejected
    merge comes back with different bytes, so ``expected_source_hash``
    no longer matches and the unchanged-source guard re-opens the same
    proposal every night.  A rejected ``(path, duplicate_of)`` pair
    must stay blocked regardless of hash drift — in either direction,
    because the resurrected note's newer ``updated`` stamp can flip
    which note the keeper rule picks.
    """
    _vault(tmp_path)
    harness = _Harness(tmp_path)

    harness.service.run()
    proposal = harness.proposals("AI/print-baseline-copy.md")[0]
    harness.mutations.reject(proposal.id)
    assert proposal.status == "rejected"

    # Simulate the resurrection: the source note returns with different
    # bytes and a newer ``updated`` stamp (quoted so the scanner keeps
    # it a string, which is what the keeper rule compares).
    (tmp_path / "AI" / "print-baseline-copy.md").write_text(
        _note_file(
            [
                "type: note",
                "status: active",
                "tags: [printers]",
                "updated: '2026-12-13T00:00:00+00:00'",
            ],
            EDITED_BODY + " The restored copy carries a newer updated stamp.",
        ),
        encoding="utf-8",
    )
    ScanService(harness.boundary, harness.session).full_scan()

    second = harness.service.run()

    # The pair is still detected and still skipped — no new proposal,
    # in either direction; the rejection stands.
    assert second.duplicates == 0
    assert second.proposals == 0
    assert second.skipped >= 1
    all_proposals = harness.proposals()
    assert len(all_proposals) == 1
    assert all_proposals[0].status == "rejected"


def test_rejected_pair_block_does_not_swallow_unrelated_pairs(
    tmp_path: Path,
) -> None:
    """The block is per-pair, not per-folder or per-path.

    After a rejection, a *different* duplicate pair in the same folder
    still proposes; only the rejected ``(path, duplicate_of)`` pair is
    held.
    """
    _vault(tmp_path)
    harness = _Harness(tmp_path)

    harness.service.run()
    harness.mutations.reject(harness.proposals("AI/print-baseline-copy.md")[0].id)

    (tmp_path / "AI" / "resin-curing-copy.md").write_text(
        _note_file(["type: note", "status: active", "tags: [resin]"], OTHER_BODY),
        encoding="utf-8",
    )
    ScanService(harness.boundary, harness.session).full_scan()

    report = harness.service.run()

    assert report.duplicates == 1
    dupes = [
        p
        for p in harness.proposals()
        if (p.proposal_data or {}).get("kind") == "duplicate-merge"
    ]
    assert len(dupes) == 2
    new = [p for p in dupes if p.path == "AI/resin-curing-copy.md"]
    assert len(new) == 1
    assert (new[0].proposal_data or {})["duplicate_of"] == "AI/resin-curing.md"
    assert new[0].status == "pending"
    rejected = [p for p in dupes if p.status == "rejected"]
    assert len(rejected) == 1


def test_note_paired_once_is_not_paired_again_in_the_same_pass(
    tmp_path: Path,
) -> None:
    """Regression (2026-12-13): the 12-12 batch double-paired one note.

    The 2026-12-12 consolidation run paired ``ai-memory-cluster.md`` twice
    in one pass (proposal ids 1030 and 1031): the inner loop kept pairing
    the same ``first`` note with further partners after it had already
    been consumed, so the loser was stubbed twice.  Three mutually
    similar notes in one folder must yield exactly one duplicate-merge
    proposal per pass; the unpaired note waits for the next pass.

    The three notes share a heading (and therefore title tokens): the
    title-containment gate only pairs notes whose titles name compatible
    things, as the 2026-12-13 spot-check requires.
    """
    (tmp_path / "AI").mkdir()
    bodies = {
        "alpha": f"# Printer baseline\n\n{BASE_BODY}",
        "beta": (
            "# Printer baseline\n\n"
            + BASE_BODY.replace("two hundred thirty", "two hundred twenty five")
        ),
        "gamma": (
            "# Printer baseline\n\n"
            + BASE_BODY.replace("two hundred thirty", "three hundred")
        ),
    }
    for name, body in bodies.items():
        (tmp_path / "AI" / f"{name}.md").write_text(
            _note_file(["type: note", "status: active", "tags: [printers]"], body),
            encoding="utf-8",
        )
    harness = _Harness(tmp_path)

    report = harness.service.run()

    assert report.duplicates == 1
    dupes = [
        p
        for p in harness.proposals()
        if (p.proposal_data or {}).get("kind") == "duplicate-merge"
    ]
    assert len(dupes) == 1
    # Exactly one of the three notes is stubbed; the other two survive.
    assert dupes[0].path in {"AI/alpha.md", "AI/beta.md", "AI/gamma.md"}


def _calendar_event_file(title: str, event_id: str) -> str:
    """A Google-Calendar holiday note: shared boilerplate, distinct title.

    Mirrors the live Calendar false-merges: near-identical structure and
    boilerplate ("**When:**", "**Organiser:**", "**Source:**", link) with
    a different event in the title and heading.
    """
    body = (
        f"# {title}\n\n"
        "**When:** 2026-12-26 → 2026-12-27\n"
        "**Organiser:** Holidays in Australia\n"
        "**Source:** Holidays in Australia (idriz.hax)\n"
        f"**Link:** https://www.google.com/calendar/event?eid={event_id}\n"
    )
    return _note_file(
        [
            "type: calendar-event",
            "status: confirmed",
            f"summary: {title}",
            f"title: {title}",
        ],
        body,
    )


def test_distinct_calendar_events_on_shared_boilerplate_are_not_merged(
    tmp_path: Path,
) -> None:
    """Regression (2026-12-13): the 12-12 batch merged different events.

    All ten Calendar false-merges matched on shared Google-Holidays
    boilerplate while naming different events (Remembrance Day into
    Boxing Day, Labour Day Victoria into Eight Hours Day Tasmania).
    Body-token Jaccard alone cannot tell them apart; the detector must
    also require title-token containment, so notes whose titles name
    different things are never paired.
    """
    calendar = tmp_path / "AI" / "Calendar"
    calendar.mkdir(parents=True)
    (calendar / "2026-11-11_Remembrance_Day_a3aca77d.md").write_text(
        _calendar_event_file("Remembrance Day", "remembrance-2026"),
        encoding="utf-8",
    )
    (calendar / "2026-12-26_Boxing_Day_0cfe82da.md").write_text(
        _calendar_event_file("Boxing Day", "boxing-2026"),
        encoding="utf-8",
    )
    harness = _Harness(tmp_path)

    report = harness.service.run()

    assert report.duplicates == 0
    assert harness.proposals() == []


def test_recurring_series_with_contained_title_still_merges(
    tmp_path: Path,
) -> None:
    """The containment rule must preserve genuine duplicates.

    A recurring-series note whose title tokens are a subset of the
    keeper's ("Weekly Meeting" inside "Top 10 priorities Weekly
    Meeting") stays mergeable: containment holds in the loser-to-keeper
    direction, which is the rule the spot-check record recommends.
    """
    (tmp_path / "AI").mkdir()
    body_template = (
        "Weekly sync covering the top ten priorities, blockers, and "
        "owners for the coming week. The agenda follows the shared "
        "template and the minutes are filed under the project folder "
        "after every meeting is closed."
    )
    (tmp_path / "AI" / "top-10-priorities-weekly-meeting.md").write_text(
        _note_file(
            ["type: note", "status: active", "title: Top 10 priorities Weekly Meeting"],
            f"# Top 10 priorities Weekly Meeting\n\n{body_template}\n",
        ),
        encoding="utf-8",
    )
    (tmp_path / "AI" / "weekly-meeting.md").write_text(
        _note_file(
            ["type: note", "status: active", "title: Weekly Meeting"],
            f"# Weekly Meeting\n\n{body_template}\n",
        ),
        encoding="utf-8",
    )
    harness = _Harness(tmp_path)

    report = harness.service.run()

    assert report.duplicates == 1
    dupes = [
        p
        for p in harness.proposals()
        if (p.proposal_data or {}).get("kind") == "duplicate-merge"
    ]
    assert len(dupes) == 1
    # The smaller-stem note is the keeper; the contained title is the loser.
    assert dupes[0].path == "AI/weekly-meeting.md"
    assert (dupes[0].proposal_data or {})["duplicate_of"] == (
        "AI/top-10-priorities-weekly-meeting.md"
    )


def test_read_only_folder_counts_denials(tmp_path: Path) -> None:
    _vault(tmp_path)
    harness = _Harness(tmp_path, access=FolderAccess.READ)

    report = harness.service.run()

    assert report.proposals == 0
    assert report.denied >= 1
    assert harness.proposals() == []


def test_approve_applies_stub_and_archives_the_original(tmp_path: Path) -> None:
    _vault(tmp_path)
    harness = _Harness(tmp_path)

    harness.service.run()
    proposal = harness.proposals("AI/print-baseline-copy.md")[0]
    harness.mutations.approve(proposal.id)

    assert proposal.status == "applied"
    stub = (tmp_path / "AI" / "print-baseline-copy.md").read_text(encoding="utf-8")
    assert "duplicate_of: AI/print-baseline.md" in stub
    assert "Merged into [[AI/print-baseline.md]]" in stub
    # The keeper is untouched on disk.
    keeper = (tmp_path / "AI" / "print-baseline.md").read_text(encoding="utf-8")
    assert BASE_BODY in keeper
    # The catalog reflects the stub and the full body survives in the archive.
    note = harness.note("AI/print-baseline-copy.md")
    assert "duplicate_of" in note.frontmatter
    versions = list(
        harness.session.scalars(
            select(NoteVersion).where(NoteVersion.path == "AI/print-baseline-copy.md")
        ).all()
    )
    assert versions
    assert any(EDITED_BODY in version.content for version in versions)


def test_cli_consolidate_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _vault(tmp_path)
    monkeypatch.setenv("HLM_VAULT_PATH", str(tmp_path))
    monkeypatch.setenv("HLM_INDEX_ROOT", "AI")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'catalog.db'}")
    monkeypatch.setenv(
        "HLM_FOLDER_RULES",
        json.dumps([{"path": "AI", "access": "propose-write"}]),
    )
    runner = CliRunner()

    scan = runner.invoke(app, ["scan", "--json"])
    assert scan.exit_code == 0, scan.stdout
    assert json.loads(scan.stdout)["files_indexed"] == 4

    result = runner.invoke(app, ["consolidate", "--json"])
    assert result.exit_code == 0, result.stdout
    payload = json.loads(result.stdout)
    assert payload["proposals"] >= 1


def test_mcp_consolidate_tool_reports_counts(tmp_path: Path) -> None:
    _vault(tmp_path)
    settings = Settings(
        vault_path=tmp_path,
        index_root=PurePosixPath("AI"),
        database_url=f"sqlite:///{tmp_path / 'catalog.db'}",
        folder_rules=(
            FolderRule(path=PurePosixPath("AI"), access=FolderAccess.PROPOSE_WRITE),
        ),
    )
    scan = ScanService.from_settings(settings)
    scan.full_scan()
    scan.close()

    activity = ActivityService(settings.database_url)
    token_service = TokenService(settings.database_url)
    caller, _ = token_service.create(
        "consolidate",
        rules=[
            FolderRule(path=PurePosixPath("AI"), access=FolderAccess.PROPOSE_WRITE),
        ],
    )
    transport, _ = build_mcp_server(
        settings, activity, token_service, live_traversal=LiveTraversalPublisher()
    )
    server = transport.state.mcp_server
    token = hlm_mcp_token.set(caller)
    try:
        result = asyncio.run(server.call_tool("consolidate", {}))
        payload = json.loads(result.content[0].text)
        assert payload["proposals"] >= 1
        assert payload["duplicates"] >= 1
    finally:
        hlm_mcp_token.reset(token)
        activity.close()
        token_service.close()


# ----------------------------------------------------------------------
# Batch scan deferral (item 6): consolidation applies many writes in one
# pass; each auto-write used to trigger a full vault rescan (~1 min on a
# large corpus, dominated by graph rebuilds).  deferred_scans() batches
# them into a single index pass on context exit.
# ----------------------------------------------------------------------


def _count_full_scans(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    """Count ScanService.full_scan calls made after this point."""
    from harbor_ledger_memory.services import vault_mutations as vm

    counter = {"n": 0}
    original = vm.ScanService.full_scan

    def counting(
        self: vm.ScanService, *args: Any, **kwargs: Any
    ) -> Any:
        counter["n"] += 1
        return original(self, *args, **kwargs)

    monkeypatch.setattr(vm.ScanService, "full_scan", counting)
    return counter


def test_auto_write_consolidation_defers_to_a_single_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _vault(tmp_path)
    harness = _Harness(tmp_path, access=FolderAccess.AUTO_WRITE)
    counter = _count_full_scans(monkeypatch)

    report = harness.service.run()

    assert report.duplicates == 1
    proposal = harness.proposals("AI/print-baseline-copy.md")[0]
    assert proposal.status == "applied"
    # The stub landed in the vault and the single drain scan indexed it.
    stub = (tmp_path / "AI" / "print-baseline-copy.md").read_text()
    assert "Merged into [[AI/print-baseline.md]]" in stub
    note = harness.note("AI/print-baseline-copy.md")
    assert "Merged into [[AI/print-baseline.md]]" in note.content
    # One scan for the whole batch — not one per write.
    assert counter["n"] == 1


def test_auto_write_without_batch_scans_per_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _vault(tmp_path)
    harness = _Harness(tmp_path, access=FolderAccess.AUTO_WRITE)
    counter = _count_full_scans(monkeypatch)

    harness.mutations.request("AI/print-baseline-copy.md", EDITED_BODY)
    harness.mutations.request("AI/resin-curing.md", OTHER_BODY)

    # Control: outside a batch context each write scans on its own.
    assert counter["n"] == 2


def test_deferred_scans_nest_into_one_drain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _vault(tmp_path)
    harness = _Harness(tmp_path, access=FolderAccess.AUTO_WRITE)
    counter = _count_full_scans(monkeypatch)

    with harness.mutations.deferred_scans():
        with harness.mutations.deferred_scans():
            harness.mutations.request("AI/resin-curing.md", OTHER_BODY)
        # Inner exit does not drain while an outer context is open.
        assert counter["n"] == 0
    # The outermost exit drains exactly one scan.
    assert counter["n"] == 1


def test_deferred_scans_drain_even_when_the_batch_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _vault(tmp_path)
    harness = _Harness(tmp_path, access=FolderAccess.AUTO_WRITE)
    counter = _count_full_scans(monkeypatch)

    with pytest.raises(RuntimeError), harness.mutations.deferred_scans():
        harness.mutations.request("AI/resin-curing.md", OTHER_BODY)
        raise RuntimeError("batch aborted mid-flight")

    # The write landed and the drain scan indexed it despite the abort.
    assert counter["n"] == 1
    note = harness.note("AI/resin-curing.md")
    assert "isopropyl alcohol" in note.content
