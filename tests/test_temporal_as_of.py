"""Phase 3: as-of retrieval — query(as_of=...) temporal recall.

Pins the batch presence semantics of ``believed_notes``, the
``QueryRequest.as_of`` plumbing through QueryService, and the
as-of surfaces of the CLI, REST API and MCP query tools.  Every
behaviour is written before its implementation is trusted.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path, PurePosixPath
from typing import Any

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy.orm import Session
from typer.testing import CliRunner

from conftest import authed_client
from harbor_ledger_memory.api.auth import hlm_mcp_token
from harbor_ledger_memory.api.mcp_server import build_mcp_server
from harbor_ledger_memory.catalog.database import CatalogSession, create_database
from harbor_ledger_memory.cli import app as cli_app
from harbor_ledger_memory.config import (
    FolderAccess,
    FolderRule,
    Settings,
)
from harbor_ledger_memory.domain.retrieval import QueryRequest
from harbor_ledger_memory.services.activity import ActivityService
from harbor_ledger_memory.services.live_traversal import LiveTraversalPublisher
from harbor_ledger_memory.services.query import QueryService
from harbor_ledger_memory.services.scan import ScanService
from harbor_ledger_memory.services.temporal import (
    NoteHistoryService,
    believed_notes,
)
from harbor_ledger_memory.services.tokens import TokenService
from harbor_ledger_memory.vault.boundary import VaultBoundary

NOTE_V1 = """---
type: note
created: 2026-01-01
updated: 2026-01-01
summary: Old printer setup
---
# Printer setup

The old printer setup used PLA at 210 degrees.
"""

NOTE_V2 = """---
type: note
created: 2026-03-01
updated: 2026-03-01
summary: New printer setup
---
# Printer setup

The new printer setup uses PETG at 230 degrees.
"""


def _make_vault(tmp_path: Path, notes: dict[str, str]) -> Path:
    vault = tmp_path / "vault"
    for relative, content in notes.items():
        target = vault / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    return vault


def _make_scan(vault: Path) -> tuple[ScanService, Session]:
    engine = create_database(f"sqlite:///{vault / 'catalog.db'}")
    session = CatalogSession(bind=engine)
    settings = Settings(vault_path=vault, index_root=PurePosixPath("AI"))
    return ScanService(VaultBoundary(settings), session), session


def _history_fixture(tmp_path: Path) -> tuple[ScanService, Session]:
    """Scan v1, supersede with v2; return the live service and session."""
    vault = _make_vault(tmp_path, {"AI/printer.md": NOTE_V1})
    service, session = _make_scan(vault)
    service.full_scan()
    (vault / "AI" / "printer.md").write_text(NOTE_V2, encoding="utf-8")
    service.full_scan()
    return service, session


def _deleted_note_fixture(tmp_path: Path) -> tuple[ScanService, Session]:
    """Index two notes, delete one, rescan so it survives only as archive."""
    vault = _make_vault(
        tmp_path,
        {
            "AI/keep.md": _dated(
                "2026-01-01", "Keep", "The quantum flux capacitor is calibrated.\n"
            ),
            "AI/gone.md": _dated(
                "2026-01-01", "Gone", "The antimatter hoverboard needs helium-3.\n"
            ),
        },
    )
    service, session = _make_scan(vault)
    service.full_scan()
    (vault / "AI" / "gone.md").unlink()
    service.full_scan()
    return service, session


def _dated(created: str, title: str, body: str) -> str:
    return (
        f"---\ntype: note\ncreated: {created}\nupdated: {created}\n"
        f"summary: {title}\n---\n# {title}\n\n{body}"
    )


# ---------------------------------------------------------------------------
# believed_notes: batch presence semantics
# ---------------------------------------------------------------------------


def test_believed_notes_matches_single_path_semantics(tmp_path: Path) -> None:
    service, session = _history_fixture(tmp_path)
    try:
        history = NoteHistoryService(session)
        for instant in ("2025-01-01", "2026-02-01", "2026-04-01", "2027-01-01"):
            batched = believed_notes(session, ["AI/printer.md"], instant)
            single = history.believed_as_of("AI/printer.md", instant)
            if single is None:
                assert "AI/printer.md" not in batched, instant
                continue
            assert "AI/printer.md" in batched, instant
            item = batched["AI/printer.md"]
            assert item.note.content == single.content
            assert item.archived == (single.superseded_reason is not None)
    finally:
        service.close()


def test_believed_notes_drops_paths_with_no_covering_version(
    tmp_path: Path,
) -> None:
    service, session = _deleted_note_fixture(tmp_path)
    try:
        # Before either note existed: nothing is believed.
        assert believed_notes(session, ["AI/keep.md", "AI/gone.md"], "2020-01-01") == {}
        # After the deletion closes the archived window: gone.md is gone.
        believed = believed_notes(session, ["AI/gone.md"], "2999-01-01")
        assert believed == {}
        # The surviving note is believed as live.
        keep = believed_notes(session, ["AI/keep.md"], "2999-01-01")
        assert keep["AI/keep.md"].archived is False
        assert "flux capacitor" in keep["AI/keep.md"].note.content
    finally:
        service.close()


def test_believed_notes_batch_resolves_mixed_paths(tmp_path: Path) -> None:
    vault = _make_vault(
        tmp_path,
        {
            "AI/a.md": NOTE_V1,
            "AI/b.md": _dated("2026-01-01", "B", "Static b content.\n"),
        },
    )
    service, session = _make_scan(vault)
    try:
        service.full_scan()
        (vault / "AI" / "a.md").write_text(NOTE_V2, encoding="utf-8")
        service.full_scan()
        # One call, two paths: a resolves to its archived v1 state,
        # b to its live state — each with single-path semantics.
        result = believed_notes(session, ["AI/a.md", "AI/b.md"], "2026-02-01")
        assert set(result) == {"AI/a.md", "AI/b.md"}
        assert "PLA at 210" in result["AI/a.md"].note.content
        assert result["AI/a.md"].archived is True
        assert result["AI/b.md"].archived is False
        later = believed_notes(session, ["AI/a.md", "AI/b.md"], "2026-06-01")
        assert set(later) == {"AI/a.md", "AI/b.md"}
        assert "PETG at 230" in later["AI/a.md"].note.content
        assert later["AI/a.md"].archived is False
    finally:
        service.close()


def test_believed_notes_rejects_unparseable_instant(tmp_path: Path) -> None:
    vault = _make_vault(tmp_path, {"AI/printer.md": NOTE_V1})
    service, session = _make_scan(vault)
    try:
        service.full_scan()
        with pytest.raises(ValueError):
            believed_notes(session, ["AI/printer.md"], "not-an-instant")
        assert believed_notes(session, [], "2026-02-01") == {}
    finally:
        service.close()


# ---------------------------------------------------------------------------
# QueryService: as-of retrieval
# ---------------------------------------------------------------------------


def test_query_as_of_returns_archived_content_flagged_superseded(
    tmp_path: Path,
) -> None:
    service, session = _history_fixture(tmp_path)
    try:
        query_service = QueryService(session)
        # Retrieval seeds from the live index (v2); the as-of resolution
        # swaps the selected content back to the believed v1 state.
        result = query_service.query(
            QueryRequest(query="PETG 230 degrees", as_of="2026-02-01")
        )
        assert [memory.path for memory in result.selected_memories] == [
            "AI/printer.md"
        ]
        memory = result.selected_memories[0]
        assert memory.superseded is True
        assert "PLA at 210" in memory.excerpt
        assert "PETG" not in memory.excerpt
    finally:
        service.close()


def test_query_as_of_after_supersession_returns_live_content(
    tmp_path: Path,
) -> None:
    service, session = _history_fixture(tmp_path)
    try:
        query_service = QueryService(session)
        result = query_service.query(
            QueryRequest(query="PETG 230 degrees", as_of="2026-04-01")
        )
        memory = result.selected_memories[0]
        assert memory.superseded is False
        assert "PETG at 230" in memory.excerpt
    finally:
        service.close()


def test_query_as_of_before_creation_drops_the_path(tmp_path: Path) -> None:
    service, session = _history_fixture(tmp_path)
    try:
        query_service = QueryService(session)
        # The note did not exist yet at this instant, so it cannot be
        # selected even though the live index still carries it.
        result = query_service.query(
            QueryRequest(query="PETG 230 degrees", as_of="2025-01-01")
        )
        assert all(
            memory.path != "AI/printer.md" for memory in result.selected_memories
        )
    finally:
        service.close()


def test_query_as_of_deleted_note_archived_content(tmp_path: Path) -> None:
    service, session = _deleted_note_fixture(tmp_path)
    try:
        query_service = QueryService(session)
        result = query_service.query(
            QueryRequest(
                query="antimatter hoverboard",
                include_superseded=True,
                as_of="2026-06-01",
            )
        )
        assert [memory.path for memory in result.selected_memories] == ["AI/gone.md"]
        memory = result.selected_memories[0]
        assert memory.superseded is True
        assert "helium-3" in memory.excerpt
    finally:
        service.close()


def test_query_as_of_unparseable_raises_value_error(tmp_path: Path) -> None:
    service, session = _history_fixture(tmp_path)
    try:
        query_service = QueryService(session)
        with pytest.raises(ValueError, match="as_of"):
            query_service.query(QueryRequest(query="PETG", as_of="yesterday"))
    finally:
        service.close()


def test_query_request_as_of_defaults_to_none() -> None:
    assert QueryRequest(query="x").as_of is None


# ---------------------------------------------------------------------------
# REST API: POST /api/v1/queries accepts as_of
# ---------------------------------------------------------------------------


def _as_of_api_fixture(tmp_path: Path) -> Settings:
    """Scan-based vault with a superseded printer note, plus settings."""
    vault = tmp_path / "vault"
    (vault / "AI").mkdir(parents=True)
    (vault / "AI" / "printer.md").write_text(NOTE_V1, encoding="utf-8")
    database_url = f"sqlite:///{tmp_path / 'catalog.db'}"
    engine = create_database(database_url)
    session = CatalogSession(bind=engine)
    try:
        settings = Settings(
            vault_path=vault,
            index_root=PurePosixPath("AI"),
            database_url=database_url,
        )
        scan = ScanService(VaultBoundary(settings), session)
        scan.full_scan()
        (vault / "AI" / "printer.md").write_text(NOTE_V2, encoding="utf-8")
        scan.full_scan()
        scan.close()
    finally:
        session.close()
        engine.dispose()
    return settings


def test_query_endpoint_as_of_returns_archived_content(tmp_path: Path) -> None:
    settings = _as_of_api_fixture(tmp_path)
    client = authed_client(settings)
    response = client.post(
        "/api/v1/queries",
        json={"query": "PETG 230 degrees", "as_of": "2026-02-01"},
    )
    assert response.status_code == 200, response.text
    memories = response.json()["selected_memories"]
    assert [memory["path"] for memory in memories] == ["AI/printer.md"]
    assert memories[0]["superseded"] is True
    assert "PLA at 210" in memories[0]["excerpt"]


def test_query_endpoint_rejects_unparseable_as_of(tmp_path: Path) -> None:
    settings = _as_of_api_fixture(tmp_path)
    client = authed_client(settings)
    response = client.post(
        "/api/v1/queries",
        json={"query": "PETG 230 degrees", "as_of": "yesterday"},
    )
    assert response.status_code == 400
    assert "as_of" in response.text


# ---------------------------------------------------------------------------
# MCP: the query tool accepts as_of
# ---------------------------------------------------------------------------


def _mcp_fixture(
    tmp_path: Path,
) -> tuple[Any, Any, ActivityService, TokenService]:
    settings = Settings(
        vault_path=tmp_path / "vault",
        database_url=f"sqlite:///{tmp_path / 'temporal.db'}",
    )
    vault = settings.vault_path
    (vault / "AI").mkdir(parents=True)
    (vault / "AI" / "printer.md").write_text(NOTE_V1, encoding="utf-8")
    engine = create_database(settings.database_url)
    session = CatalogSession(bind=engine)
    try:
        scan = ScanService(VaultBoundary(settings), session)
        scan.full_scan()
        (vault / "AI" / "printer.md").write_text(NOTE_V2, encoding="utf-8")
        scan.full_scan()
        scan.close()
    finally:
        session.close()
        engine.dispose()
    activity = ActivityService(settings.database_url)
    token_service = TokenService(settings.database_url)
    caller, _ = token_service.create(
        "as-of",
        rules=[FolderRule(path=PurePosixPath("AI"), access=FolderAccess.READ)],
    )
    transport, _ = build_mcp_server(
        settings, activity, token_service, live_traversal=LiveTraversalPublisher()
    )
    return transport.state.mcp_server, caller, activity, token_service


def test_mcp_query_as_of_returns_archived_content(tmp_path: Path) -> None:
    server, caller, activity, token_service = _mcp_fixture(tmp_path)
    token = hlm_mcp_token.set(caller)
    try:
        result = asyncio.run(
            server.call_tool(
                "query",
                {"text": "PETG 230 degrees", "as_of": "2026-02-01"},
            )
        )
        payload = json.loads(result.content[0].text)
        memories = payload["selected_memories"]
        assert [memory["path"] for memory in memories] == ["AI/printer.md"]
        assert memories[0]["superseded"] is True
        assert "PLA at 210" in memories[0]["excerpt"]
    finally:
        hlm_mcp_token.reset(token)
        activity.close()
        token_service.close()


def test_mcp_query_rejects_unparseable_as_of(tmp_path: Path) -> None:
    server, caller, activity, token_service = _mcp_fixture(tmp_path)
    token = hlm_mcp_token.set(caller)
    try:
        with pytest.raises(ToolError):
            asyncio.run(
                server.call_tool("query", {"text": "PETG", "as_of": "yesterday"})
            )
    finally:
        hlm_mcp_token.reset(token)
        activity.close()
        token_service.close()


# ---------------------------------------------------------------------------
# CLI: hlm query --as-of
# ---------------------------------------------------------------------------


def _cli_fixture(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    (vault / "AI").mkdir(parents=True)
    (vault / "AI" / "printer.md").write_text(NOTE_V1, encoding="utf-8")
    database_url = f"sqlite:///{tmp_path / 'catalog.db'}"
    engine = create_database(database_url)
    session = CatalogSession(bind=engine)
    try:
        settings = Settings(
            vault_path=vault,
            index_root=PurePosixPath("AI"),
            database_url=database_url,
        )
        scan = ScanService(VaultBoundary(settings), session)
        scan.full_scan()
        (vault / "AI" / "printer.md").write_text(NOTE_V2, encoding="utf-8")
        scan.full_scan()
        scan.close()
    finally:
        session.close()
        engine.dispose()


def test_query_cli_as_of_returns_archived_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _cli_fixture(tmp_path)
    monkeypatch.setenv("HLM_VAULT_PATH", str(tmp_path / "vault"))
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'catalog.db'}")
    result = CliRunner().invoke(
        cli_app,
        ["query", "PETG 230 degrees", "--as-of", "2026-02-01", "--format", "json"],
    )
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    memories = data["selected_memories"]
    assert [memory["path"] for memory in memories] == ["AI/printer.md"]
    assert memories[0]["superseded"] is True
    assert "PLA at 210" in memories[0]["excerpt"]


def test_query_cli_as_of_unparseable_exits_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _cli_fixture(tmp_path)
    monkeypatch.setenv("HLM_VAULT_PATH", str(tmp_path / "vault"))
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'catalog.db'}")
    result = CliRunner().invoke(
        cli_app,
        ["query", "PETG", "--as-of", "yesterday", "--format", "json"],
    )
    assert result.exit_code == 2
    assert "as_of" in result.output or "as_of" in (result.stderr or "")