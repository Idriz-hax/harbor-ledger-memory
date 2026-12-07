"""Phase 2: raw-text vault surface — vault_list and vault_grep MCP tools."""

import asyncio
import json
from pathlib import Path, PurePosixPath
from typing import Any

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from harbor_ledger_memory.api.auth import hlm_mcp_token
from harbor_ledger_memory.api.mcp_server import build_mcp_server
from harbor_ledger_memory.config import FolderAccess, FolderRule, Settings
from harbor_ledger_memory.services.activity import ActivityService
from harbor_ledger_memory.services.live_traversal import LiveTraversalPublisher
from harbor_ledger_memory.services.tokens import TokenService


def _vault(tmp_path: Path) -> None:
    (tmp_path / "Public").mkdir()
    (tmp_path / "Public" / "alpha.md").write_text(
        "# Alpha\n\nneedle in alpha\n", encoding="utf-8"
    )
    (tmp_path / "Public" / "beta.md").write_text("# Beta\n", encoding="utf-8")
    (tmp_path / "Shared").mkdir()
    (tmp_path / "Shared" / "gamma.md").write_text(
        "# Gamma\n\nneedle in gamma\n", encoding="utf-8"
    )
    (tmp_path / "Private").mkdir()
    (tmp_path / "Private" / "secret.md").write_text(
        "# Secret\n\nneedle in secret\n", encoding="utf-8"
    )


def _server(tmp_path: Path) -> tuple[Any, Any, ActivityService, TokenService]:
    settings = Settings(
        vault_path=tmp_path,
        database_url=f"sqlite:///{tmp_path / 'surface.db'}",
    )
    activity = ActivityService(settings.database_url)
    token_service = TokenService(settings.database_url)
    caller, _ = token_service.create(
        "surface",
        rules=[
            FolderRule(path=PurePosixPath("Public"), access=FolderAccess.READ),
            FolderRule(path=PurePosixPath("Shared"), access=FolderAccess.READ),
            FolderRule(path=PurePosixPath("Private"), access=FolderAccess.NONE),
        ],
    )
    transport, _ = build_mcp_server(
        settings, activity, token_service, live_traversal=LiveTraversalPublisher()
    )
    return transport.state.mcp_server, caller, activity, token_service


def test_vault_list_returns_readable_markdown_paths(tmp_path: Path) -> None:
    _vault(tmp_path)
    server, caller, activity, token_service = _server(tmp_path)
    token = hlm_mcp_token.set(caller)
    try:
        result = asyncio.run(server.call_tool("vault_list", {}))
        payload = json.loads(result.content[0].text)
        assert payload["paths"] == [
            "Public/alpha.md",
            "Public/beta.md",
            "Shared/gamma.md",
        ]
        assert payload["count"] == 3
        assert payload["truncated"] is False
    finally:
        hlm_mcp_token.reset(token)
        activity.close()
        token_service.close()


def test_vault_list_respects_prefix_and_limit(tmp_path: Path) -> None:
    _vault(tmp_path)
    (tmp_path / "Public" / "gamma.md").write_text("# Gamma\n", encoding="utf-8")
    server, caller, activity, token_service = _server(tmp_path)
    token = hlm_mcp_token.set(caller)
    try:
        result = asyncio.run(
            server.call_tool("vault_list", {"prefix": "Public", "limit": 2})
        )
        payload = json.loads(result.content[0].text)
        assert payload["paths"] == ["Public/alpha.md", "Public/beta.md"]
        assert payload["count"] == 2
        assert payload["truncated"] is True
    finally:
        hlm_mcp_token.reset(token)
        activity.close()
        token_service.close()


def test_vault_list_rejects_escaping_prefix(tmp_path: Path) -> None:
    _vault(tmp_path)
    server, caller, activity, token_service = _server(tmp_path)
    token = hlm_mcp_token.set(caller)
    try:
        with pytest.raises(ToolError, match="prefix"):
            asyncio.run(server.call_tool("vault_list", {"prefix": "../escape"}))
    finally:
        hlm_mcp_token.reset(token)
        activity.close()
        token_service.close()


def test_vault_grep_finds_matches_in_live_vault_content(tmp_path: Path) -> None:
    _vault(tmp_path)
    server, caller, activity, token_service = _server(tmp_path)
    token = hlm_mcp_token.set(caller)
    try:
        result = asyncio.run(server.call_tool("vault_grep", {"pattern": "needle"}))
        payload = json.loads(result.content[0].text)
        assert payload["count"] == 2
        assert [match["path"] for match in payload["matches"]] == [
            "Public/alpha.md",
            "Shared/gamma.md",
        ]
        assert payload["matches"][0]["line"] == 3
        assert "needle in alpha" in payload["matches"][0]["text"]
        assert payload["truncated"] is False
    finally:
        hlm_mcp_token.reset(token)
        activity.close()
        token_service.close()


def test_vault_grep_respects_token_policy(tmp_path: Path) -> None:
    _vault(tmp_path)
    server, caller, activity, token_service = _server(tmp_path)
    token = hlm_mcp_token.set(caller)
    try:
        result = asyncio.run(server.call_tool("vault_grep", {"pattern": "needle"}))
        payload = json.loads(result.content[0].text)
        paths = [match["path"] for match in payload["matches"]]
        assert "Private/secret.md" not in paths
        assert payload["count"] == 2
    finally:
        hlm_mcp_token.reset(token)
        activity.close()
        token_service.close()


def test_vault_grep_prefix_filters_search_scope(tmp_path: Path) -> None:
    _vault(tmp_path)
    server, caller, activity, token_service = _server(tmp_path)
    token = hlm_mcp_token.set(caller)
    try:
        result = asyncio.run(
            server.call_tool("vault_grep", {"pattern": "needle", "prefix": "Public"})
        )
        payload = json.loads(result.content[0].text)
        assert payload["count"] == 1
        assert payload["matches"][0]["path"] == "Public/alpha.md"
    finally:
        hlm_mcp_token.reset(token)
        activity.close()
        token_service.close()


def test_vault_grep_invalid_pattern_raises_tool_error(tmp_path: Path) -> None:
    _vault(tmp_path)
    server, caller, activity, token_service = _server(tmp_path)
    token = hlm_mcp_token.set(caller)
    try:
        with pytest.raises(ToolError, match="pattern"):
            asyncio.run(server.call_tool("vault_grep", {"pattern": "["}))
    finally:
        hlm_mcp_token.reset(token)
        activity.close()
        token_service.close()


def test_vault_grep_limit_caps_matches(tmp_path: Path) -> None:
    _vault(tmp_path)
    (tmp_path / "Public" / "many.md").write_text(
        "\n".join(f"needle line {index}" for index in range(10)),
        encoding="utf-8",
    )
    server, caller, activity, token_service = _server(tmp_path)
    token = hlm_mcp_token.set(caller)
    try:
        result = asyncio.run(
            server.call_tool("vault_grep", {"pattern": "needle", "limit": 3})
        )
        payload = json.loads(result.content[0].text)
        assert payload["count"] == 3
        assert payload["truncated"] is True
    finally:
        hlm_mcp_token.reset(token)
        activity.close()
        token_service.close()


def test_vault_list_and_grep_record_memory_access_activity(tmp_path: Path) -> None:
    _vault(tmp_path)
    server, caller, activity, token_service = _server(tmp_path)
    token = hlm_mcp_token.set(caller)
    try:
        asyncio.run(server.call_tool("vault_list", {}))
        asyncio.run(server.call_tool("vault_grep", {"pattern": "needle"}))
        events = activity.history(limit=10)
        actions = {event.payload.get("action") for event in events}
        assert {"vault_list", "vault_grep"} <= actions
    finally:
        hlm_mcp_token.reset(token)
        activity.close()
        token_service.close()