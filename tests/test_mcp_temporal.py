"""Phase 1: bi-temporal MCP tools — note_history, believed_as_of, corpus_changes."""

import asyncio
import json
from pathlib import Path, PurePosixPath
from typing import Any

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from harbor_ledger_memory.api.auth import hlm_mcp_token
from harbor_ledger_memory.api.mcp_server import build_mcp_server
from harbor_ledger_memory.catalog.database import CatalogSession, create_database
from harbor_ledger_memory.config import FolderAccess, FolderRule, Settings
from harbor_ledger_memory.services.activity import ActivityService
from harbor_ledger_memory.services.live_traversal import LiveTraversalPublisher
from harbor_ledger_memory.services.scan import ScanService
from harbor_ledger_memory.services.tokens import TokenService
from harbor_ledger_memory.vault.boundary import VaultBoundary

PRINTER_V1 = """---
type: note
created: 2026-01-01
updated: 2026-01-01
summary: Old printer setup
---
# Printer setup

The old printer setup used PLA at 210 degrees.
"""

PRINTER_V2 = """---
type: note
created: 2026-03-01
updated: 2026-03-01
summary: New printer setup
---
# Printer setup

The new printer setup uses PETG at 230 degrees.
"""

FRESH_NOTE = """---
type: note
created: 2026-06-01
updated: 2026-06-01
summary: Fresh note
---
# Fresh note

Brand new knowledge created inside the window.
"""

SECRET_NOTE = """---
type: note
created: 2026-06-01
updated: 2026-06-01
summary: Private secret
---
# Secret

Private knowledge that only admins can read.
"""


def _indexed_vault(tmp_path: Path) -> None:
    """Write the vault, index it, supersede printer, re-index."""
    (tmp_path / "Public").mkdir()
    (tmp_path / "Public" / "printer.md").write_text(PRINTER_V1, encoding="utf-8")
    (tmp_path / "Public" / "fresh.md").write_text(FRESH_NOTE, encoding="utf-8")
    (tmp_path / "Private").mkdir()
    (tmp_path / "Private" / "secret.md").write_text(SECRET_NOTE, encoding="utf-8")


def _server(tmp_path: Path) -> tuple[Any, Any, ActivityService, TokenService]:
    settings = Settings(
        vault_path=tmp_path,
        database_url=f"sqlite:///{tmp_path / 'temporal.db'}",
    )
    # Index the vault into the same catalog the MCP tools read.
    engine = create_database(settings.database_url)
    session = CatalogSession(bind=engine)
    try:
        scan = ScanService(VaultBoundary(settings), session)
        scan.full_scan()
        (tmp_path / "Public" / "printer.md").write_text(
            PRINTER_V2, encoding="utf-8"
        )
        scan.full_scan()
        scan.close()
    finally:
        session.close()
        engine.dispose()

    activity = ActivityService(settings.database_url)
    token_service = TokenService(settings.database_url)
    caller, _ = token_service.create(
        "temporal",
        rules=[
            FolderRule(path=PurePosixPath("Public"), access=FolderAccess.READ),
            FolderRule(path=PurePosixPath("Private"), access=FolderAccess.NONE),
        ],
    )
    transport, _ = build_mcp_server(
        settings, activity, token_service, live_traversal=LiveTraversalPublisher()
    )
    return transport.state.mcp_server, caller, activity, token_service


def test_note_history_returns_full_chain(tmp_path: Path) -> None:
    _indexed_vault(tmp_path)
    server, caller, activity, token_service = _server(tmp_path)
    token = hlm_mcp_token.set(caller)
    try:
        result = asyncio.run(
            server.call_tool("note_history", {"path": "Public/printer.md"})
        )
        payload = json.loads(result.content[0].text)
        assert payload["path"] == "Public/printer.md"
        assert payload["count"] == 2
        archived, current = payload["versions"]
        assert archived["version"] == 1
        assert archived["superseded_reason"] == "replaced"
        assert "PLA at 210" in archived["content"]
        assert current["version"] == 2
        assert current["superseded_reason"] is None
        assert "PETG at 230" in current["content"]
    finally:
        hlm_mcp_token.reset(token)
        activity.close()
        token_service.close()


def test_believed_as_of_returns_the_valid_version(tmp_path: Path) -> None:
    _indexed_vault(tmp_path)
    server, caller, activity, token_service = _server(tmp_path)
    token = hlm_mcp_token.set(caller)
    try:
        before = json.loads(
            asyncio.run(
                server.call_tool(
                    "believed_as_of",
                    {"path": "Public/printer.md", "instant": "2026-02-01"},
                )
            ).content[0].text
        )
        assert before["believed"] is not None
        assert "PLA at 210" in before["believed"]["content"]

        after = json.loads(
            asyncio.run(
                server.call_tool(
                    "believed_as_of",
                    {"path": "Public/printer.md", "instant": "2026-04-01"},
                )
            ).content[0].text
        )
        assert after["believed"] is not None
        assert "PETG at 230" in after["believed"]["content"]

        missing = json.loads(
            asyncio.run(
                server.call_tool(
                    "believed_as_of",
                    {"path": "Public/missing.md", "instant": "2026-04-01"},
                )
            ).content[0].text
        )
        assert missing["believed"] is None
    finally:
        hlm_mcp_token.reset(token)
        activity.close()
        token_service.close()


def test_corpus_changes_reports_both_sides(tmp_path: Path) -> None:
    _indexed_vault(tmp_path)
    server, caller, activity, token_service = _server(tmp_path)
    token = hlm_mcp_token.set(caller)
    try:
        result = asyncio.run(
            server.call_tool("corpus_changes", {"since": "2020-01-01"})
        )
        payload = json.loads(result.content[0].text)
        kinds = {(entry["path"], entry["change_kind"]) for entry in payload["changes"]}
        assert ("Public/printer.md", "superseded") in kinds
        assert ("Public/fresh.md", "created") in kinds
        # Entries are index entries, not full documents.
        assert all("content" not in entry for entry in payload["changes"])
    finally:
        hlm_mcp_token.reset(token)
        activity.close()
        token_service.close()


def test_temporal_tools_enforce_policy(tmp_path: Path) -> None:
    _indexed_vault(tmp_path)
    server, caller, activity, token_service = _server(tmp_path)
    token = hlm_mcp_token.set(caller)
    try:
        with pytest.raises(ToolError, match="note unavailable"):
            asyncio.run(
                server.call_tool("note_history", {"path": "Private/secret.md"})
            )
        with pytest.raises(ToolError, match="note unavailable"):
            asyncio.run(
                server.call_tool(
                    "believed_as_of",
                    {"path": "Private/secret.md", "instant": "2026-06-02"},
                )
            )
        # The created side filters unreadable paths too.
        payload = json.loads(
            asyncio.run(
                server.call_tool("corpus_changes", {"since": "2020-01-01"})
            ).content[0].text
        )
        paths = {entry["path"] for entry in payload["changes"]}
        assert "Private/secret.md" not in paths
    finally:
        hlm_mcp_token.reset(token)
        activity.close()
        token_service.close()


def test_temporal_tools_reject_bad_instants(tmp_path: Path) -> None:
    _indexed_vault(tmp_path)
    server, caller, activity, token_service = _server(tmp_path)
    token = hlm_mcp_token.set(caller)
    try:
        with pytest.raises(ToolError):
            asyncio.run(
                server.call_tool(
                    "believed_as_of",
                    {"path": "Public/printer.md", "instant": "not-an-instant"},
                )
            )
        with pytest.raises(ToolError):
            asyncio.run(
                server.call_tool("corpus_changes", {"since": "yesterday"})
            )
    finally:
        hlm_mcp_token.reset(token)
        activity.close()
        token_service.close()


def test_temporal_tools_record_memory_access_activity(tmp_path: Path) -> None:
    _indexed_vault(tmp_path)
    server, caller, activity, token_service = _server(tmp_path)
    token = hlm_mcp_token.set(caller)
    try:
        asyncio.run(
            server.call_tool("note_history", {"path": "Public/printer.md"})
        )
        asyncio.run(
            server.call_tool(
                "believed_as_of",
                {"path": "Public/printer.md", "instant": "2026-02-01"},
            )
        )
        asyncio.run(
            server.call_tool("corpus_changes", {"since": "2020-01-01"})
        )
        events = activity.history(limit=10)
        actions = {event.payload.get("action") for event in events}
        assert {"note_history", "believed_as_of", "corpus_changes"} <= actions
    finally:
        hlm_mcp_token.reset(token)
        activity.close()
        token_service.close()