"""Phase 3: the "what changed" digest — corpus changes + claim supersessions.

Covers :func:`change_digest` (note-level created/superseded entries
merged with claim supersessions), the ``superseded_at`` transaction
stamp on both supersession paths, the ``changes`` trigger of
proactive surfacing, and the MCP ``change_digest`` tool.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from harbor_ledger_memory.api.auth import hlm_mcp_token
from harbor_ledger_memory.api.mcp_server import build_mcp_server
from harbor_ledger_memory.catalog.database import CatalogSession, create_database
from harbor_ledger_memory.catalog.models import Claim
from harbor_ledger_memory.config import FolderAccess, FolderRule, Settings
from harbor_ledger_memory.domain.models import Frontmatter, FrozenDict
from harbor_ledger_memory.services.activity import ActivityService
from harbor_ledger_memory.services.claims import (
    reconcile_claims,
    supersede_claims_for_note,
)
from harbor_ledger_memory.services.digest import (
    KIND_CLAIM_SUPERSEDED,
    KIND_CREATED,
    KIND_SUPERSEDED,
    change_digest,
)
from harbor_ledger_memory.services.live_traversal import LiveTraversalPublisher
from harbor_ledger_memory.services.memory_marks import (
    MemoryMarkScope,
    MemoryMarkService,
)
from harbor_ledger_memory.services.proactive import ProactiveSurfacingService
from harbor_ledger_memory.services.retrieval import HybridRetrievalService
from harbor_ledger_memory.services.scan import ScanService
from harbor_ledger_memory.services.tokens import TokenService
from harbor_ledger_memory.vault.boundary import VaultBoundary

SCOPE = MemoryMarkScope(scope_kind="test", scope_id="agent-1")

NOTE_V1 = """---
type: note
created: 2026-01-01
updated: 2026-01-01
summary: Old printer setup
decision: PLA at 210
---
# Printer setup

The old printer setup used PLA at 210 degrees.
"""

NOTE_V2 = """---
type: note
created: 2026-03-01
updated: 2026-03-01
summary: New printer setup
decision: PETG at 230
---
# Printer setup

The new printer setup uses PETG at 230 degrees.
"""


def _dated(created: str, title: str, body: str) -> str:
    return (
        f"---\ntype: note\ncreated: {created}\nupdated: {created}\n"
        f"summary: {title}\n---\n# {title}\n\n{body}"
    )


def _make_session(tmp_path: Path) -> tuple[Session, Engine]:
    engine = create_database(f"sqlite:///{tmp_path / 'catalog.db'}")
    return CatalogSession(bind=engine), engine


def _scan(tmp_path: Path, session: Session, *, notes: dict[str, str] | None = None):
    vault = tmp_path / "vault"
    for relative, content in (notes or {"AI/printer.md": NOTE_V1}).items():
        target = vault / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    settings = Settings(
        vault_path=vault, index_root=PurePosixPath("AI"),
    )
    service = ScanService(VaultBoundary(settings), session)
    service.full_scan()
    return vault, settings


# ---------------------------------------------------------------------------
# superseded_at: the transaction-time stamp on both supersession paths
# ---------------------------------------------------------------------------


def test_supersession_by_successor_stamps_superseded_at(tmp_path: Path) -> None:
    session, engine = _make_session(tmp_path)
    try:
        fm1 = Frontmatter(
            created="2026-01-01",
            updated="2026-01-01",
            extra=FrozenDict({"decision": "PLA at 210"}),
        )
        reconcile_claims(
            session, "AI/printer.md", fm1, asserted_at="2026-01-01T00:00:00+00:00"
        )
        fm2 = Frontmatter(
            created="2026-03-01",
            updated="2026-03-01",
            extra=FrozenDict({"decision": "PETG at 230"}),
        )
        reconcile_claims(
            session, "AI/printer.md", fm2, asserted_at="2026-03-01T00:00:00+00:00"
        )
        claims = list(
            session.scalars(
                select(Claim)
                .where(Claim.note_path == "AI/printer.md")
                .order_by(Claim.id)
            ).all()
        )
        assert len(claims) == 2
        old, new = claims
        assert old.status == "superseded"
        assert old.superseded_at == "2026-03-01T00:00:00+00:00"
        assert new.status == "active"
        assert new.superseded_at is None
    finally:
        session.close()
        engine.dispose()


def test_dropped_predicate_supersession_stamps_superseded_at(tmp_path: Path) -> None:
    session, engine = _make_session(tmp_path)
    try:
        fm = Frontmatter(
            created="2026-01-01",
            updated="2026-01-01",
            extra=FrozenDict({"decision": "PLA at 210", "decided": "2026-01-01"}),
        )
        reconcile_claims(
            session, "AI/printer.md", fm, asserted_at="2026-01-01T00:00:00+00:00"
        )
        fm2 = Frontmatter(
            created="2026-03-01",
            updated="2026-03-01",
            extra=FrozenDict({"decision": "PLA at 210"}),
        )
        reconcile_claims(
            session, "AI/printer.md", fm2, asserted_at="2026-03-01T00:00:00+00:00"
        )
        dropped = session.scalars(
            select(Claim).where(Claim.predicate == "decided")
        ).one()
        assert dropped.status == "superseded"
        assert dropped.superseded_at == "2026-03-01T00:00:00+00:00"
        assert dropped.superseded_by is None
    finally:
        session.close()
        engine.dispose()


def test_deletion_supersession_stamps_superseded_at(tmp_path: Path) -> None:
    session, engine = _make_session(tmp_path)
    try:
        fm = Frontmatter(
            created="2026-01-01",
            updated="2026-01-01",
            extra=FrozenDict({"decision": "PLA at 210"}),
        )
        reconcile_claims(
            session, "AI/printer.md", fm, asserted_at="2026-01-01T00:00:00+00:00"
        )
        count = supersede_claims_for_note(
            session, "AI/printer.md", at="2026-06-01T00:00:00+00:00"
        )
        assert count == 1
        claim = session.scalars(select(Claim)).one()
        assert claim.status == "superseded"
        assert claim.superseded_at == "2026-06-01T00:00:00+00:00"
    finally:
        session.close()
        engine.dispose()


# ---------------------------------------------------------------------------
# change_digest: merged corpus + claim picture
# ---------------------------------------------------------------------------


def test_change_digest_merges_corpus_and_claim_changes(tmp_path: Path) -> None:
    session, engine = _make_session(tmp_path)
    try:
        vault, _ = _scan(tmp_path, session)
        (vault / "AI" / "printer.md").write_text(NOTE_V2, encoding="utf-8")
        # A brand-new note exercises the created side (no archived version).
        (vault / "AI" / "new.md").write_text(
            _dated("2026-06-01", "Fresh", "Brand new note content.\n"),
            encoding="utf-8",
        )
        service = ScanService(
            VaultBoundary(
                Settings(vault_path=vault, index_root=PurePosixPath("AI"))
            ),
            session,
        )
        service.full_scan()
        digest = change_digest(session, "2020-01-01")
        kinds = {(entry.path, entry.kind) for entry in digest.entries}
        assert ("AI/new.md", KIND_CREATED) in kinds
        assert ("AI/printer.md", KIND_SUPERSEDED) in kinds
        assert ("AI/printer.md", KIND_CLAIM_SUPERSEDED) in kinds
        claim_entry = next(
            entry
            for entry in digest.entries
            if entry.kind == KIND_CLAIM_SUPERSEDED
        )
        assert "decision" in claim_entry.detail
        assert "PLA at 210" in claim_entry.detail
        assert digest.truncated is False
    finally:
        session.close()
        engine.dispose()


def test_change_digest_window_excludes_old_changes(tmp_path: Path) -> None:
    session, engine = _make_session(tmp_path)
    try:
        vault, _ = _scan(tmp_path, session)
        (vault / "AI" / "printer.md").write_text(NOTE_V2, encoding="utf-8")
        ScanService(
            VaultBoundary(Settings(vault_path=vault, index_root=PurePosixPath("AI"))),
            session,
        ).full_scan()
        digest = change_digest(session, "2999-01-01")
        assert digest.entries == ()
        assert digest.truncated is False
    finally:
        session.close()
        engine.dispose()


def test_change_digest_unparseable_cutoff_raises(tmp_path: Path) -> None:
    session, engine = _make_session(tmp_path)
    try:
        try:
            change_digest(session, "last tuesday")
        except ValueError as exc:
            assert "last tuesday" in str(exc)
        else:
            raise AssertionError("expected ValueError")
    finally:
        session.close()
        engine.dispose()


def test_change_digest_truncated_flag(tmp_path: Path) -> None:
    session, engine = _make_session(tmp_path)
    try:
        vault, _ = _scan(tmp_path, session)
        (vault / "AI" / "printer.md").write_text(NOTE_V2, encoding="utf-8")
        ScanService(
            VaultBoundary(Settings(vault_path=vault, index_root=PurePosixPath("AI"))),
            session,
        ).full_scan()
        digest = change_digest(session, "2020-01-01", limit=1)
        assert len(digest.entries) == 1
        assert digest.truncated is True
    finally:
        session.close()
        engine.dispose()


# ---------------------------------------------------------------------------
# proactive surfacing: the changes trigger
# ---------------------------------------------------------------------------


class _Harness:
    """A scanned vault with the proactive service wired to one session."""

    def __init__(self, tmp_path: Path) -> None:
        (tmp_path / "AI").mkdir(parents=True, exist_ok=True)
        self.settings = Settings(
            vault_path=tmp_path,
            index_root=PurePosixPath("AI"),
            database_url=f"sqlite:///{tmp_path / 'catalog.db'}",
            folder_rules=(
                FolderRule(path=PurePosixPath("AI"), access=FolderAccess.READ),
            ),
        )
        self.engine = create_database(self.settings.database_url)
        self.session: Session = CatalogSession(bind=self.engine)
        self.activity = ActivityService(self.session)
        self.marks = MemoryMarkService(self.session)
        self.retrieval = HybridRetrievalService(self.session)
        ScanService(VaultBoundary(self.settings), self.session).full_scan()
        self.base = datetime.now(UTC) + timedelta(minutes=1)
        self.service = ProactiveSurfacingService(
            self.session,
            can_read=lambda path: True,
            activity=self.activity,
            marks=self.marks,
            retrieval=self.retrieval,
            now=lambda: self.base,
        )


def test_changes_trigger_surfaces_digest_items(tmp_path: Path) -> None:
    harness = _Harness(tmp_path)
    try:
        # Watermark one hour before "now": anything after it is in window.
        harness.activity.record(
            "query",
            {"test": True},
            occurred_at=harness.base - timedelta(hours=1),
            metadata={"agent_id": "agent-1"},
        )
        note = tmp_path / "AI" / "printer.md"
        note.parent.mkdir(parents=True, exist_ok=True)
        note.write_text(NOTE_V1, encoding="utf-8")
        scan = ScanService(VaultBoundary(harness.settings), harness.session)
        scan.full_scan()
        note.write_text(NOTE_V2, encoding="utf-8")
        scan.full_scan()
        items = harness.service.surface(SCOPE, trigger="changes")
        assert items, "expected digest items after an in-window change"
        assert all(item.trigger_kind == "changes" for item in items)
        assert all(item.evidence for item in items)
        assert len(items) <= 5
    finally:
        harness.session.close()
        harness.engine.dispose()


def test_changes_trigger_without_watermark_is_quiet(tmp_path: Path) -> None:
    harness = _Harness(tmp_path)
    try:
        fresh = MemoryMarkScope(scope_kind="test", scope_id="agent-never-active")
        assert harness.service.surface(fresh, trigger="changes") == []
    finally:
        harness.session.close()
        harness.engine.dispose()


# ---------------------------------------------------------------------------
# MCP: the change_digest tool
# ---------------------------------------------------------------------------


def _mcp_fixture(
    tmp_path: Path,
) -> tuple[Any, Any, ActivityService, TokenService]:
    vault = tmp_path / "vault"
    (vault / "AI").mkdir(parents=True)
    (vault / "AI" / "printer.md").write_text(NOTE_V1, encoding="utf-8")
    settings = Settings(
        vault_path=vault,
        database_url=f"sqlite:///{tmp_path / 'catalog.db'}",
    )
    engine = create_database(settings.database_url)
    session = CatalogSession(bind=engine)
    try:
        scan = ScanService(VaultBoundary(settings), session)
        scan.full_scan()
        (vault / "AI" / "printer.md").write_text(NOTE_V2, encoding="utf-8")
        (vault / "AI" / "new.md").write_text(
            _dated("2026-06-01", "Fresh", "Brand new note content.\n"),
            encoding="utf-8",
        )
        scan.full_scan()
        scan.close()
    finally:
        session.close()
        engine.dispose()
    activity = ActivityService(settings.database_url)
    token_service = TokenService(settings.database_url)
    caller, _ = token_service.create(
        "digest",
        rules=[FolderRule(path=PurePosixPath("AI"), access=FolderAccess.READ)],
    )
    transport, _ = build_mcp_server(
        settings, activity, token_service, live_traversal=LiveTraversalPublisher()
    )
    return transport.state.mcp_server, caller, activity, token_service


def test_mcp_change_digest_tool(tmp_path: Path) -> None:
    server, caller, activity, token_service = _mcp_fixture(tmp_path)
    token = hlm_mcp_token.set(caller)
    try:
        result = asyncio.run(
            server.call_tool("change_digest", {"since": "2020-01-01"})
        )
        payload = json.loads(result.content[0].text)
        assert payload["since"] == "2020-01-01"
        kinds = {entry["kind"] for entry in payload["entries"]}
        assert KIND_CREATED in kinds
        assert KIND_SUPERSEDED in kinds
        assert KIND_CLAIM_SUPERSEDED in kinds
        assert payload["count"] == len(payload["entries"])
        assert payload["truncated"] is False
    finally:
        hlm_mcp_token.reset(token)
        activity.close()
        token_service.close()


def test_mcp_change_digest_unparseable_raises(tmp_path: Path) -> None:
    server, caller, activity, token_service = _mcp_fixture(tmp_path)
    token = hlm_mcp_token.set(caller)
    try:
        try:
            asyncio.run(server.call_tool("change_digest", {"since": "yesterday"}))
        except ToolError:
            pass
        else:
            raise AssertionError("expected ToolError")
    finally:
        hlm_mcp_token.reset(token)
        activity.close()
        token_service.close()