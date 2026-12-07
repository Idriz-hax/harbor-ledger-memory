"""Phase 4: proactive recall — trigger-based surfacing over existing signals.

Proactive surfacing is pull-based and deterministic: the agent calls the
``surface_proactive`` MCP tool (or the service directly) and gets a small,
capped, evidenced list of things worth remembering — vault changes since
this scope was last active (``session_start``) or notes adjacent to the
scope's own pins (``mark_retrigger``).  Misfire noise is the risk, so the
design is quiet by construction: no pins → nothing, no changes since the
watermark → nothing, hard cap plus a per-scope cooldown, and every item
carries its trigger kind and evidence so the agent can judge.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath

import pytest
from harbor_ledger_memory.services.proactive import ProactiveSurfacingService
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import select
from sqlalchemy.orm import Session

from harbor_ledger_memory.api.auth import hlm_mcp_token
from harbor_ledger_memory.api.mcp_server import build_mcp_server
from harbor_ledger_memory.catalog.database import CatalogSession, create_database
from harbor_ledger_memory.catalog.models import ActivityEvent, QueryTrace
from harbor_ledger_memory.config import FolderAccess, FolderRule, Settings
from harbor_ledger_memory.services.activity import ActivityService
from harbor_ledger_memory.services.live_traversal import LiveTraversalPublisher
from harbor_ledger_memory.services.memory_marks import (
    MemoryMarkScope,
    MemoryMarkService,
)
from harbor_ledger_memory.services.retrieval import HybridRetrievalService
from harbor_ledger_memory.services.scan import ScanService
from harbor_ledger_memory.services.tokens import TokenService
from harbor_ledger_memory.vault.boundary import VaultBoundary

SCOPE = MemoryMarkScope(scope_kind="test", scope_id="agent-1")


def _vault(tmp_path: Path) -> None:
    (tmp_path / "AI").mkdir()
    (tmp_path / "AI" / "pinned.md").write_text(
        "# Pinned\n\nPinned baseline note mentioning needle alpha content.\n",
        encoding="utf-8",
    )
    (tmp_path / "AI" / "related.md").write_text(
        "# Related\n\nRelated note mentioning needle beta content.\n",
        encoding="utf-8",
    )
    (tmp_path / "B").mkdir()
    (tmp_path / "B" / "isolated.md").write_text(
        "# Isolated\n\nIsolated note mentioning needle gamma content.\n",
        encoding="utf-8",
    )


class _Harness:
    """A scanned vault with the proactive service wired to one session."""

    def __init__(self, tmp_path: Path) -> None:
        self.settings = Settings(
            vault_path=tmp_path,
            index_root=PurePosixPath("AI"),
            database_url=f"sqlite:///{tmp_path / 'catalog.db'}",
            folder_rules=(
                FolderRule(path=PurePosixPath("AI"), access=FolderAccess.READ),
                FolderRule(path=PurePosixPath("B"), access=FolderAccess.READ),
            ),
        )
        self.engine = create_database(self.settings.database_url)
        self.session: Session = CatalogSession(bind=self.engine)
        self.boundary = VaultBoundary(self.settings)
        self.activity = ActivityService(self.session)
        self.marks = MemoryMarkService(self.session)
        self.retrieval = HybridRetrievalService(self.session)
        ScanService(self.boundary, self.session).full_scan()
        self.base = datetime.now(UTC) + timedelta(minutes=1)
        self.service = ProactiveSurfacingService(
            self.session,
            can_read=lambda path: True,
            activity=self.activity,
            marks=self.marks,
            retrieval=self.retrieval,
            now=lambda: self.base,
        )

    def record(
        self,
        event_type: str,
        occurred_at: datetime,
        *,
        agent_id: str | None = None,
        graph_refs: list[str] | None = None,
    ) -> ActivityEvent:
        metadata: dict[str, object] = {}
        if agent_id is not None:
            metadata["agent_id"] = agent_id
        if graph_refs is not None:
            metadata["graph_refs"] = graph_refs
        self.activity.record(
            event_type,
            {"test": True},
            occurred_at=occurred_at,
            metadata=metadata or None,
        )
        return self.session.scalar(
            select(ActivityEvent)
            .where(ActivityEvent.event_type == event_type)
            .order_by(ActivityEvent.id.desc())
        )  # type: ignore[return-value]

    def events(self, event_type: str) -> list[ActivityEvent]:
        return list(
            self.session.scalars(
                select(ActivityEvent)
                .where(ActivityEvent.event_type == event_type)
                .order_by(ActivityEvent.id)
            ).all()
        )

    def pin(self, path: str, *, trace_query: str = "needle") -> None:
        trace = QueryTrace(query=trace_query)
        trace.scope_kind = SCOPE.scope_kind
        trace.scope_id = SCOPE.scope_id
        self.session.add(trace)
        self.session.commit()
        self.marks.create_mark(
            SCOPE,
            trace.trace_uuid,
            path,
            "pin",
            lambda value: True,
        )
        self.session.commit()


def test_session_start_reports_only_paths_changed_after_watermark(
    tmp_path: Path,
) -> None:
    _vault(tmp_path)
    harness = _Harness(tmp_path)

    # The scope "last talked" at base; a later scan changed one path.
    harness.record("query", harness.base, agent_id=SCOPE.scope_id)
    harness.record(
        "scan",
        harness.base + timedelta(minutes=1),
        graph_refs=["AI/changed.md"],
    )

    items = harness.service.surface(SCOPE, trigger="session_start")

    assert [item.path for item in items] == ["AI/changed.md"]
    assert items[0].trigger_kind == "session_start"
    assert items[0].evidence


def test_session_start_empty_when_nothing_changed(tmp_path: Path) -> None:
    _vault(tmp_path)
    harness = _Harness(tmp_path)

    harness.record("query", harness.base, agent_id=SCOPE.scope_id)
    # The scan that indexed the vault happened before the watermark.
    items = harness.service.surface(SCOPE, trigger="session_start")

    assert items == []


def test_session_start_respects_retention_window(tmp_path: Path) -> None:
    _vault(tmp_path)
    harness = _Harness(tmp_path)

    # A scan from 40 days ago is pruned by the 30-day retention as soon as
    # the newer event is recorded, leaving nothing after the watermark.
    harness.record(
        "scan",
        harness.base - timedelta(days=40),
        graph_refs=["AI/changed.md"],
    )
    harness.record("query", harness.base, agent_id=SCOPE.scope_id)

    items = harness.service.surface(SCOPE, trigger="session_start")

    assert items == []


def test_results_capped_and_carry_trigger_kind_evidence(tmp_path: Path) -> None:
    _vault(tmp_path)
    harness = _Harness(tmp_path)

    harness.record("query", harness.base, agent_id=SCOPE.scope_id)
    harness.record(
        "scan",
        harness.base + timedelta(minutes=1),
        graph_refs=[f"AI/note-{index}.md" for index in range(8)],
    )

    items = harness.service.surface(SCOPE, trigger="session_start")

    assert len(items) == 5
    assert all(item.trigger_kind == "session_start" for item in items)
    assert all(item.evidence for item in items)
    assert len({item.path for item in items}) == 5


def test_mark_retrigger_surfaces_notes_adjacent_to_pins(tmp_path: Path) -> None:
    _vault(tmp_path)
    harness = _Harness(tmp_path)
    harness.pin("AI/pinned.md")

    items = harness.service.surface(SCOPE, trigger="mark_retrigger", query="needle")

    paths = [item.path for item in items]
    # The note in the pinned folder surfaces; the pinned note itself is
    # already known; the note in the unrelated folder stays quiet.
    assert "AI/related.md" in paths
    assert "AI/pinned.md" not in paths
    assert "B/isolated.md" not in paths
    assert all(item.trigger_kind == "mark_retrigger" for item in items)
    assert all("pin" in item.evidence for item in items)


def test_mark_retrigger_without_pins_surfaces_nothing(tmp_path: Path) -> None:
    _vault(tmp_path)
    harness = _Harness(tmp_path)

    items = harness.service.surface(
        SCOPE, trigger="mark_retrigger", query="needle"
    )

    assert items == []


def test_cooldown_suppresses_repeat_surfacing(tmp_path: Path) -> None:
    _vault(tmp_path)
    harness = _Harness(tmp_path)

    harness.record("query", harness.base, agent_id=SCOPE.scope_id)
    harness.record(
        "scan",
        harness.base + timedelta(minutes=1),
        graph_refs=["AI/changed.md"],
    )

    first = harness.service.surface(SCOPE, trigger="session_start")
    assert len(first) == 1

    # Immediately afterwards: suppressed by the cooldown.
    second = harness.service.surface(SCOPE, trigger="session_start")
    assert second == []
    assert len(harness.events("proactive_surfaced")) == 1


def test_cooldown_expires_allows_resurfacing(tmp_path: Path) -> None:
    _vault(tmp_path)
    harness = _Harness(tmp_path)

    harness.record("query", harness.base, agent_id=SCOPE.scope_id)
    harness.record(
        "scan",
        harness.base + timedelta(minutes=1),
        graph_refs=["AI/changed.md"],
    )

    first = harness.service.surface(SCOPE, trigger="session_start")
    assert len(first) == 1

    # A new change after the cooldown window, with the clock advanced past
    # the cooldown, surfaces again.
    harness.base = harness.base + timedelta(hours=25)
    harness.record(
        "scan",
        harness.base,
        graph_refs=["AI/another.md"],
    )

    second = harness.service.surface(SCOPE, trigger="session_start")
    assert [item.path for item in second] == ["AI/another.md"]


def test_surface_records_proactive_activity_event(tmp_path: Path) -> None:
    _vault(tmp_path)
    harness = _Harness(tmp_path)

    harness.record("query", harness.base, agent_id=SCOPE.scope_id)
    harness.record(
        "scan",
        harness.base + timedelta(minutes=1),
        graph_refs=["AI/changed.md"],
    )

    harness.service.surface(SCOPE, trigger="session_start")

    events = harness.events("proactive_surfaced")
    assert len(events) == 1
    payload = json.loads(events[0].payload_json)
    assert payload["trigger"] == "session_start"
    assert "AI/changed.md" in payload["paths"]


def test_mcp_surface_proactive_tool(tmp_path: Path) -> None:
    _vault(tmp_path)
    settings = Settings(
        vault_path=tmp_path,
        index_root=PurePosixPath("AI"),
        database_url=f"sqlite:///{tmp_path / 'catalog.db'}",
        folder_rules=(FolderRule(path=PurePosixPath("AI"), access=FolderAccess.READ),),
    )
    scan = ScanService.from_settings(settings)
    scan.full_scan()
    scan.close()

    activity = ActivityService(settings.database_url)
    token_service = TokenService(settings.database_url)
    caller, _ = token_service.create(
        "surface",
        rules=[FolderRule(path=PurePosixPath("AI"), access=FolderAccess.READ)],
    )
    transport, _ = build_mcp_server(
        settings, activity, token_service, live_traversal=LiveTraversalPublisher()
    )
    server = transport.state.mcp_server
    token = hlm_mcp_token.set(caller)
    try:
        with pytest.raises(ToolError, match="trigger"):
            asyncio.run(server.call_tool("surface_proactive", {"trigger": "bogus"}))
        result = asyncio.run(
            server.call_tool("surface_proactive", {"trigger": "session_start"})
        )
        payload = json.loads(result.content[0].text)
        assert payload["trigger"] == "session_start"
        assert isinstance(payload["items"], list)
    finally:
        hlm_mcp_token.reset(token)
        activity.close()
        token_service.close()
