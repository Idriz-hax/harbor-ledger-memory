# Author: Idriz Haxhimolla — https://github.com/Idriz-hax
"""MCP server exposing the memory index as tools over streamable HTTP.

The server is built per :func:`create_app` call so its tools close over the
active :class:`~harbor_ledger_memory.config.Settings` and the shared
:class:`~harbor_ledger_memory.services.activity.ActivityService`.  The
returned ASGI app is mounted at ``/mcp`` and its session manager is driven by
the application lifespan so the streamable-HTTP session task group is alive
for the process lifetime.
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict
from pathlib import PurePosixPath
from typing import Literal

from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from harbor_ledger_memory.api.auth import hlm_internal_request, hlm_mcp_token
from harbor_ledger_memory.catalog.database import CatalogSession, get_database
from harbor_ledger_memory.catalog.models import MemoryWriteProposal
from harbor_ledger_memory.config import (
    FolderAccess,
    FolderRule,
    Settings,
    config_payload,
)
from harbor_ledger_memory.domain.retrieval import QueryRequest
from harbor_ledger_memory.graph.builder import GraphBuilder
from harbor_ledger_memory.services.access import AccessPolicy
from harbor_ledger_memory.services.activity import ActivityService
from harbor_ledger_memory.services.consolidation import ConsolidationService
from harbor_ledger_memory.services.digest import change_digest as compute_change_digest
from harbor_ledger_memory.services.live_traversal import LiveTraversalPublisher
from harbor_ledger_memory.services.maintenance import (
    MaintenanceLLMError,
    MaintenanceNotConfiguredError,
    MaintenanceService,
)
from harbor_ledger_memory.services.memory_marks import MemoryMarkService, token_scope
from harbor_ledger_memory.services.proactive import ProactiveSurfacingService
from harbor_ledger_memory.services.query import QueryService
from harbor_ledger_memory.services.retrieval import HybridRetrievalService
from harbor_ledger_memory.services.scan import ScanService, visible_scan_paths
from harbor_ledger_memory.services.secure_storage import (
    SecretKeyMissingError,
    SecretStoreError,
    SecretStoreService,
)
from harbor_ledger_memory.services.status import (
    CatalogStatusService,
    GraphService,
    effective_read_scope_for_policy,
    token_status_payload,
)
from harbor_ledger_memory.services.temporal import (
    NoteHistoryService,
    NoteVersionView,
)
from harbor_ledger_memory.services.tokens import TokenService
from harbor_ledger_memory.services.vault_mutations import (
    VaultMutationService,
    VaultWriteDenied,
)
from harbor_ledger_memory.vault.boundary import VaultBoundary, VaultPathError

__all__ = ["build_mcp_server"]


# Full access for the internal in-process drive (no HTTP middleware ran, so
# no token record exists). Mirrors ``_FULL_ACCESS`` in ``api.auth``. The
# ``.`` rule grants every path the highest access level (a bare admin flag
# no longer implies folder access).
_FULL_ACCESS = AccessPolicy(
    rules=(FolderRule(path=PurePosixPath("."), access=FolderAccess.AUTO_WRITE),),
    admin=True,
)


def build_mcp_server(
    settings: Settings,
    activity_service: ActivityService,
    token_service: TokenService | None = None,
    *,
    live_traversal: LiveTraversalPublisher,
):
    """Build the MCP server and its streamable-HTTP transport.

    Returns a ``(asgi_app, session_manager)`` tuple.  The caller must mount
    ``asgi_app`` on the application and run ``session_manager.run()`` inside
    the application lifespan — the streamable-HTTP session manager owns a task
    group that must stay alive for the whole process, and a mounted sub-app's
    own lifespan is not started by the parent.
    """
    from mcp.server import MCPServer
    from mcp.server.mcpserver.exceptions import ToolError

    def _policy() -> AccessPolicy:
        """Resolve the AccessPolicy for the current tool call.

        Internal in-process drives (no HTTP middleware ran) get full access;
        otherwise the middleware-stamped token record defines the policy. A
        call with neither is a tool error — over HTTP the middleware has
        already answered 401, so this guards direct ``call_tool`` drives.
        """
        if hlm_internal_request.get():
            return _FULL_ACCESS
        record = hlm_mcp_token.get()
        if record is None:
            raise ToolError("authentication required: provide a valid API token")
        return AccessPolicy(
            record.rules,
            record.admin,
            agent_principal=record.agent_principal,
            agent_private_enabled=settings.agent_private_enabled,
            agent_private_root=settings.index_root / "AgentPrivate",
        )

    def _token_record():
        """Return the authenticated MCP token, when one is present."""
        record = hlm_mcp_token.get()
        if record is None and not hlm_internal_request.get():
            raise ToolError("authentication required: provide a valid API token")
        return record

    def _scope():
        caller = _token_record()
        return token_scope(
            caller.id if caller else None,
            agent_principal=caller.agent_principal if caller else None,
        )

    mcp = MCPServer(
        "harbor-ledger-memory",
        instructions=(
            "Harbor Ledger Memory is a neural memory service for AI agents. "
            "Use query to retrieve relevant "
            "context for a task, status to inspect catalog health, "
            "settings_snapshot to see the active configuration, "
            "neighbours to explore the link graph, and scan to rebuild the "
            "index after vault changes. After query, read selected paths with "
            "read_note or read_notes (up to 10 explicit paths; independent "
            "results, no automatic expansion). For raw-text work beside "
            "semantic search, use vault_grep to regex-search live note "
            "content and vault_list to enumerate readable note paths. "
            "Use consolidate to propose duplicate merges, supersessions, "
            "and cluster summaries into the approve queue. "
            "When the optional maintenance LLM is configured, use maintain "
            "to tidy the corpus and distill to extract durable lessons "
            "from chat transcripts into memory notes (optionally scoped "
            "to one agent). "
            "Retain query's trace_id using feedback to submit selected "
            "admitted paths as relevant or irrelevant. "
            "For bi-temporal questions use note_history for a note's full "
            "version chain, believed_as_of for what was believed at a "
            "point in time, and corpus_changes for everything that "
            "changed in the corpus since an instant. "
            "Call surface_proactive with trigger session_start when a "
            "session begins to see vault changes since your last activity, "
            "or with trigger mark_retrigger and a query to find notes "
            "adjacent to your pinned marks."
        ),
    )

    def _open_session():
        """Open a catalog session for a single tool call (mirrors the REST routes).

        The engine is shared via ``get_database``; callers close the session
        but must not dispose the engine.
        """
        engine = get_database(settings.database_url)
        return engine, CatalogSession(bind=engine)

    def _vault_prefix(prefix: str) -> PurePosixPath | None:
        """Validate an optional vault-relative prefix filter.

        Returns ``None`` for an empty or root prefix (match everything);
        raises :class:`ToolError` when the prefix escapes the index root.
        """
        cleaned = prefix.strip()
        if not cleaned or cleaned == ".":
            return None
        boundary = VaultBoundary(settings)
        try:
            return boundary.validate_identity(PurePosixPath(cleaned))
        except (ValueError, VaultPathError) as exc:
            raise ToolError(f"invalid prefix '{cleaned}'") from exc

    def _history_entry(
        view: NoteVersionView, include_content: bool
    ) -> dict[str, object]:
        """Serialize one version view; content only when explicitly asked."""
        entry: dict[str, object] = {
            "version": view.version,
            "title": view.title,
            "valid_from": view.valid_from,
            "valid_until": view.valid_until,
            "transaction_from": view.transaction_from,
            "transaction_until": view.transaction_until,
            "superseded_reason": view.superseded_reason,
            "content_hash": view.content_hash,
        }
        if include_content:
            entry["content"] = view.content
        return entry

    def _temporal_service(
        policy: AccessPolicy,
    ) -> tuple[Engine, Session, NoteHistoryService]:
        """Build a policy-filtered history service plus its engine/session.

        Returns ``(engine, session, history)``; the caller closes the session
        and leaves the shared engine alone.
        """
        engine, session = _open_session()
        boundary = VaultBoundary(settings)
        history = NoteHistoryService(
            session,
            path_filter=lambda candidate: (
                boundary.is_admitted(candidate) and policy.can_read(candidate)
            ),
        )
        return engine, session, history

    def _validate_note_path(path: str, policy: AccessPolicy) -> str:
        """Validate a requested note path against boundary and policy."""
        boundary = VaultBoundary(settings)
        try:
            identity = boundary.validate_identity(PurePosixPath(path))
        except (ValueError, VaultPathError) as exc:
            raise ToolError("note unavailable") from exc
        if identity.suffix.lower() != ".md":
            raise ToolError("note unavailable")
        posix = identity.as_posix()
        if not policy.can_read(posix):
            raise ToolError("note unavailable")
        return posix

    @mcp.tool()
    def query(  # pyright: ignore[reportUnusedFunction]
        text: str,
        active_project: str | None = None,
        include_superseded: bool = False,
        as_of: str | None = None,
    ) -> str:
        """Retrieve relevant vault context for a natural-language query.

        Args:
            text: The question or topic to retrieve context for.
            active_project: Optional project path used to bias retrieval.
            include_superseded: When true, also seed from the latest
                archived version of notes that no longer exist (deleted
                notes); selected memories then carry ``superseded: true``.
            as_of: Optional ISO-8601 instant. When set, retrieval returns
                the note state believed at that instant: archived versions
                compete with live notes by validity window and selected
                memories carry ``superseded: true`` when their content came
                from the archive. Paths with no covering version at the
                instant are dropped.

        Returns:
            JSON with the selected memories (path, title, excerpt, retrieval and
            activation scores, reasons, superseded flag), excluded nodes, and
            the total estimated token count for the selection. Selected
            memories are limited to paths this token can read.
        """
        policy = _policy()
        scope = _scope()
        boundary = VaultBoundary(settings)

        def readable_admitted(path: str) -> bool:
            return boundary.is_admitted(path) and policy.can_read(path)

        _, session = _open_session()
        try:
            service = QueryService(
                session,
                retrieval_settings=settings.retrieval,
                memory_settings=settings.memory,
                vault_path=settings.vault_path,
                path_filter=readable_admitted,
                graph_cache_key=policy.graph_cache_key(),
                activity_service=activity_service,
                live_traversal=live_traversal,
            )
            try:
                result = service.query(
                    QueryRequest(
                        query=text,
                        active_project=active_project,
                        include_superseded=include_superseded,
                        scope_kind=scope.scope_kind,
                        scope_id=scope.scope_id,
                        as_of=as_of,
                    )
                )
            except ValueError as exc:
                raise ToolError(str(exc)) from exc
            kept = tuple(
                memory
                for memory in result.selected_memories
                if policy.can_read(memory.path)
            )
            if len(kept) != len(result.selected_memories):
                result = result.model_copy(update={"selected_memories": kept})
            return result.model_dump_json(indent=2)
        finally:
            session.close()

    @mcp.tool()
    def feedback(  # pyright: ignore[reportUnusedFunction]
        trace_id: str,
        relevant_paths: list[str] | None = None,
        irrelevant_paths: list[str] | None = None,
    ) -> str:
        """Apply feedback to paths selected by a previous query trace."""
        policy = _policy()
        if not policy.has_any_write():
            raise ToolError("token has no write access")
        _, session = _open_session()
        try:
            boundary = VaultBoundary(settings)
            scope = _scope()
            marks = MemoryMarkService(session)
            try:
                if not relevant_paths and not irrelevant_paths:
                    raise ValueError("feedback must include at least one path")
                marks.validate_trace(scope, trace_id)
                recorded = 0
                for path in relevant_paths or ():
                    marks.create_mark(
                        scope,
                        trace_id,
                        path,
                        "relevant",
                        lambda value: (
                            boundary.is_admitted(value) and policy.can_read(value)
                        ),
                    )
                    recorded += 1
                for path in irrelevant_paths or ():
                    marks.create_mark(
                        scope,
                        trace_id,
                        path,
                        "irrelevant",
                        lambda value: (
                            boundary.is_admitted(value) and policy.can_read(value)
                        ),
                    )
                    recorded += 1
            except ValueError as exc:
                raise ToolError(str(exc)) from exc
            session.commit()
            return json.dumps(
                {"applied": True, "adjustments_count": 0, "recorded_count": recorded},
                indent=2,
            )
        finally:
            session.close()

    @mcp.tool()
    def marks_list() -> str:  # pyright: ignore[reportUnusedFunction]
        """List explicit marks owned by the authenticated token scope."""
        scope = _scope()
        policy = _policy()
        boundary = VaultBoundary(settings)
        _, session = _open_session()
        try:
            marks = MemoryMarkService(session).list_marks(
                scope,
                lambda path: boundary.is_admitted(path) and policy.can_read(path),
            )
            return json.dumps(
                [
                    {"trace_id": mark.trace_uuid, "path": mark.path, "kind": mark.kind}
                    for mark in marks
                ],
                indent=2,
            )
        finally:
            session.close()

    @mcp.tool()
    def mark_pin(trace_id: str, path: str) -> str:  # pyright: ignore[reportUnusedFunction]
        """Pin one readable indexed path for an owned trace."""
        policy = _policy()
        if not policy.has_any_write():
            raise ToolError("token has no write access")
        scope = _scope()
        boundary = VaultBoundary(settings)
        _, session = _open_session()
        try:
            mark = MemoryMarkService(session).create_mark(
                scope,
                trace_id,
                path,
                "pin",
                lambda value: boundary.is_admitted(value) and policy.can_read(value),
            )
            session.commit()
            return json.dumps({"recorded": True, "path": mark.path, "kind": mark.kind})
        except ValueError as exc:
            raise ToolError(str(exc)) from exc
        finally:
            session.close()

    @mcp.tool()
    def marks_reset() -> str:  # pyright: ignore[reportUnusedFunction]
        """Reset explicit marks owned by the authenticated token scope."""
        policy = _policy()
        if not policy.has_any_write():
            raise ToolError("token has no write access")
        scope = _scope()
        boundary = VaultBoundary(settings)
        _, session = _open_session()
        try:
            count = MemoryMarkService(session).reset(
                scope,
                lambda value: boundary.is_admitted(value) and policy.can_read(value),
            )
            session.commit()
            return json.dumps({"reset_count": count})
        finally:
            session.close()

    @mcp.tool()
    def status() -> str:  # pyright: ignore[reportUnusedFunction]
        """Inspect catalog health and the effective vault scope.

        Returns:
            JSON with whether the vault is read-only, the index root, indexed
            note count, scan runs, diagnostics, broken and ambiguous link
            counts, and the last scan status and timestamp. The write policy
            only lists folder rules this token can read.
        """
        policy = _policy()
        _, session = _open_session()
        try:
            catalog = CatalogStatusService(
                session,
                path_filter=lambda path: (
                    VaultBoundary(settings).is_admitted(path) and policy.can_read(path)
                ),
            ).read()
            return json.dumps(
                token_status_payload(policy, settings, catalog),
                indent=2,
                default=str,
            )
        finally:
            session.close()

    @mcp.tool()
    def settings_snapshot() -> str:  # pyright: ignore[reportUnusedFunction]
        """Return the active configuration as JSON.

        Returns:
            JSON with the index root, folder rules, database URL, retrieval and
            memory settings, and the effective read scope. Folder rules are
            limited to paths this token can read.
        """
        policy = _policy()
        payload = config_payload(settings)
        payload["folder_rules"] = [
            rule for rule in payload["folder_rules"] if policy.can_read(rule["path"])
        ]
        payload["effective_read_scope"] = effective_read_scope_for_policy(
            policy, settings.index_root.as_posix()
        )
        return json.dumps(payload, indent=2, default=str)

    @mcp.tool()
    def neighbours(path: str) -> str:  # pyright: ignore[reportUnusedFunction]
        """Explore the link graph around a single vault note.

        Args:
            path: Vault-relative note path.

        Returns:
            JSON list of adjacent notes with edge type, direction, node type,
            and confidence. Empty list when the path is not indexed or not
            readable by this token.
        """
        policy = _policy()
        boundary = VaultBoundary(settings)
        candidate = PurePosixPath(path)
        try:
            boundary.resolve_vault_path(candidate)
        except (ValueError, VaultPathError) as exc:
            raise ValueError(
                "node path must be an admitted vault-relative path"
            ) from exc
        if not policy.can_read(candidate.as_posix()):
            return "[]"
        _, session = _open_session()
        try:
            graph = GraphBuilder(
                session,
                path_filter=lambda candidate_path: (
                    boundary.is_admitted(candidate_path)
                    and policy.can_read(candidate_path)
                ),
            ).build()
            result = GraphService(graph).neighbours(candidate.as_posix())
            kept = [asdict(item) for item in result if policy.can_read(item.path)]
            return json.dumps(kept, indent=2, default=str)
        finally:
            session.close()

    def _read_note(path: str, policy: AccessPolicy, tool: str) -> dict[str, object]:
        boundary = VaultBoundary(settings)
        try:
            identity = boundary.validate_identity(PurePosixPath(path))
            if identity.suffix.lower() != ".md":
                raise VaultPathError("not a markdown note")
            if not boundary.is_admitted(identity) or not policy.can_read(
                identity.as_posix()
            ):
                raise VaultPathError("not readable")
            snapshot = boundary.read_file(identity)
            content = snapshot.content.decode("utf-8")
            scope = _scope()
            activity_service.record(
                "memory_access",
                {
                    "action": "explicit_read",
                    "path": identity.as_posix(),
                    "tool": tool,
                    "scope_kind": scope.scope_kind,
                    "scope_id": scope.scope_id,
                },
            )
            return {
                "path": identity.as_posix(),
                "content": content,
                "revision": (
                    snapshot.version.sha256 if snapshot.version else snapshot.sha256
                ),
            }
        except (ValueError, OSError, UnicodeError):
            return {"path": path, "error": "note unavailable"}

    @mcp.tool()
    def read_note(path: str) -> str:  # pyright: ignore[reportUnusedFunction]
        """Read the complete content and revision of one readable Markdown note."""
        result = _read_note(path, _policy(), "read_note")
        if "error" in result:
            raise ToolError("note unavailable")
        return json.dumps(result, ensure_ascii=False)

    @mcp.tool()
    def read_notes(paths: list[str]):  # pyright: ignore[reportUnusedFunction]
        """Read up to 10 explicitly selected Markdown paths after query.

        Results are independent; paths are never expanded.
        """
        from mcp.types import TextContent

        if len(paths) > 10:
            raise ToolError("at most 10 paths may be requested")
        policy = _policy()
        return [
            TextContent(
                type="text",
                text=json.dumps(
                    _read_note(path, policy, "read_notes"), ensure_ascii=False
                ),
            )
            for path in paths
        ]

    # ------------------------------------------------------------------
    # Secure storage (encrypted secrets under the secure folder)
    # ------------------------------------------------------------------

    def _secret_store() -> SecretStoreService:
        return SecretStoreService(settings)

    def _secret_activity(action: str, path: str, tool: str) -> None:
        """Record a secret operation without ever recording the value."""
        scope = _scope()
        activity_service.record(
            "memory_access",
            {
                "action": action,
                "path": path,
                "tool": tool,
                "scope_kind": scope.scope_kind,
                "scope_id": scope.scope_id,
            },
        )

    @mcp.tool()
    def secret_list() -> str:  # pyright: ignore[reportUnusedFunction]
        """List secure-storage entries readable by this token.

        Returns names, summaries, and validity — never plaintext values.
        """
        policy = _policy()
        store = _secret_store()
        entries = [
            {
                "name": entry.name,
                "path": entry.path.as_posix(),
                "summary": entry.summary,
                "valid": entry.valid,
            }
            for entry in store.list_entries()
            if policy.can_read(entry.path)
        ]
        _secret_activity("secret_list", store.secure_root.as_posix(), "secret_list")
        return json.dumps({"entries": entries}, ensure_ascii=False)

    @mcp.tool()
    def secret_get(name: str) -> str:  # pyright: ignore[reportUnusedFunction]
        """Decrypt and return one secret value by name.

        Requires read access to the secret's path; missing and
        unauthorized secrets both answer "secret unavailable".
        """
        policy = _policy()
        store = _secret_store()
        try:
            entry_path = store.entry_path(name)
            if not policy.can_read(entry_path):
                raise ToolError("secret unavailable")
            value = store.get(name)
        except SecretKeyMissingError as exc:
            raise ToolError(str(exc)) from exc
        except SecretStoreError as exc:
            raise ToolError("secret unavailable") from exc
        _secret_activity("secret_get", entry_path.as_posix(), "secret_get")
        return json.dumps({"name": name, "value": value}, ensure_ascii=False)

    @mcp.tool()
    def secret_set(  # pyright: ignore[reportUnusedFunction]
        name: str, value: str, summary: str | None = None
    ) -> str:
        """Encrypt and store a secret under ``name``, creating or replacing it.

        Secrets are written directly (never proposed), so this requires
        auto-write access to the secret's path.  The value is encrypted
        before it is stored; only ciphertext reaches the vault and index.

        Args:
            name: Secret name (letters, digits, dots, underscores, hyphens).
            value: Plaintext secret value.
            summary: Optional non-secret description stored in frontmatter.
        """
        policy = _policy()
        store = _secret_store()
        try:
            entry_path = store.entry_path(name)
            if not policy.can_auto_write(entry_path):
                raise ToolError(
                    "token has no direct-write access to the secure storage "
                    "section; secrets are written directly, never proposed"
                )
            entry = store.set(name, value, summary=summary)
        except SecretStoreError as exc:
            raise ToolError(str(exc)) from exc
        _secret_activity("secret_set", entry.path.as_posix(), "secret_set")
        return json.dumps(
            {"name": entry.name, "path": entry.path.as_posix()}, ensure_ascii=False
        )

    @mcp.tool()
    def secret_delete(name: str) -> str:  # pyright: ignore[reportUnusedFunction]
        """Remove one secret from the secure section.

        Requires auto-write access to the secret's path.
        """
        policy = _policy()
        store = _secret_store()
        try:
            entry_path = store.entry_path(name)
            if not policy.can_auto_write(entry_path):
                raise ToolError(
                    "token has no direct-write access to the secure storage "
                    "section; secrets are written directly, never proposed"
                )
            removed = store.delete(name)
        except SecretStoreError as exc:
            raise ToolError(str(exc)) from exc
        _secret_activity("secret_delete", entry_path.as_posix(), "secret_delete")
        return json.dumps({"name": name, "deleted": removed}, ensure_ascii=False)

    @mcp.tool()
    def vault_list(prefix: str = "", limit: int = 200) -> str:  # pyright: ignore[reportUnusedFunction]
        """List readable Markdown note paths in the vault (raw surface).

        Args:
            prefix: Optional vault-relative folder prefix to filter by.
            limit: Maximum number of paths to return (default 200).

        Returns:
            JSON with the matching note paths (sorted), their count, and
            whether the result was truncated by the limit. Only paths this
            token can read are listed.
        """
        policy = _policy()
        scope = _scope()
        boundary = VaultBoundary(settings)
        prefix_filter = _vault_prefix(prefix)
        paths: list[str] = []
        truncated = False
        for snapshot in boundary.iter_admitted_snapshots(include_content=False):
            if not policy.can_read(snapshot.path.as_posix()):
                continue
            if prefix_filter is not None and not snapshot.path.is_relative_to(
                prefix_filter
            ):
                continue
            if len(paths) >= limit:
                truncated = True
                break
            paths.append(snapshot.path.as_posix())
        activity_service.record(
            "memory_access",
            {
                "action": "vault_list",
                "prefix": prefix,
                "tool": "vault_list",
                "scope_kind": scope.scope_kind,
                "scope_id": scope.scope_id,
            },
        )
        return json.dumps(
            {"paths": paths, "count": len(paths), "truncated": truncated},
            indent=2,
        )

    @mcp.tool()
    def vault_grep(  # pyright: ignore[reportUnusedFunction]
        pattern: str, prefix: str = "", limit: int = 50
    ) -> str:
        """Regex-search the raw content of readable Markdown notes.

        Args:
            pattern: Regular expression to search for in note text.
            prefix: Optional vault-relative folder prefix to search within.
            limit: Maximum number of matching lines to return (default 50).

        Returns:
            JSON with the matching lines (path, 1-based line number, and the
            matched line text), their count, and whether the result was
            truncated. Searches live vault files, not the catalog index.
        """
        policy = _policy()
        scope = _scope()
        boundary = VaultBoundary(settings)
        prefix_filter = _vault_prefix(prefix)
        try:
            compiled = re.compile(pattern)
        except re.error as exc:
            raise ToolError(f"invalid pattern: {exc}") from exc
        matches: list[dict[str, object]] = []
        truncated = False
        for snapshot in boundary.iter_admitted_snapshots(include_content=True):
            if snapshot.content is None:
                continue
            if not policy.can_read(snapshot.path.as_posix()):
                continue
            if prefix_filter is not None and not snapshot.path.is_relative_to(
                prefix_filter
            ):
                continue
            try:
                text = snapshot.content.decode("utf-8")
            except UnicodeDecodeError:
                continue
            for line_number, line in enumerate(text.splitlines(), start=1):
                if compiled.search(line):
                    if len(matches) >= limit:
                        truncated = True
                        break
                    matches.append(
                        {
                            "path": snapshot.path.as_posix(),
                            "line": line_number,
                            "text": line,
                        }
                    )
            if truncated:
                break
        activity_service.record(
            "memory_access",
            {
                "action": "vault_grep",
                "pattern": pattern,
                "prefix": prefix,
                "tool": "vault_grep",
                "scope_kind": scope.scope_kind,
                "scope_id": scope.scope_id,
            },
        )
        return json.dumps(
            {"matches": matches, "count": len(matches), "truncated": truncated},
            indent=2,
            ensure_ascii=False,
        )

    @mcp.tool()
    def note_history(path: str) -> str:  # pyright: ignore[reportUnusedFunction]
        """Return the full bi-temporal version chain for one note.

        Args:
            path: Vault-relative Markdown path (e.g. ``AI/Notes/x.md``).

        Returns:
            JSON with every version of the note, oldest first: the
            archived versions and the current live note as the final
            entry.  Each entry carries both time axes — ``valid_from`` /
            ``valid_until`` (when the content was true in the world) and
            ``transaction_from`` / ``transaction_until`` (when the index
            held it) — plus the supersession reason and full content.  Paths
            outside the boundary or unreadable under the token policy raise
            a tool error; a valid but unknown path returns an empty chain.
        """
        policy = _policy()
        scope = _scope()
        posix = _validate_note_path(path, policy)
        _, session, history = _temporal_service(policy)
        try:
            views = history.history(posix)
        finally:
            session.close()
        activity_service.record(
            "memory_access",
            {
                "action": "note_history",
                "path": posix,
                "tool": "note_history",
                "scope_kind": scope.scope_kind,
                "scope_id": scope.scope_id,
            },
        )
        return json.dumps(
            {
                "path": posix,
                "versions": [_history_entry(view, True) for view in views],
                "count": len(views),
            },
            indent=2,
            ensure_ascii=False,
        )

    @mcp.tool()
    def believed_as_of(path: str, instant: str) -> str:  # pyright: ignore[reportUnusedFunction]
        """Return the version of a note that was believed at an instant.

        Args:
            path: Vault-relative Markdown path (e.g. ``AI/Notes/x.md``).
            instant: Point in time, ISO-8601 (e.g. ``2026-11-01``).

        Returns:
            JSON with the version whose validity window contained
            *instant* (full content), or ``"believed": null`` when no
            version covers that instant.  Answers "what did I believe
            about X at time T" — the world-time axis, not the index
            history.  Unparseable instants raise a tool error.
        """
        policy = _policy()
        scope = _scope()
        posix = _validate_note_path(path, policy)
        _, session, history = _temporal_service(policy)
        try:
            try:
                view = history.believed_as_of(posix, instant)
            except ValueError as exc:
                raise ToolError(str(exc)) from exc
        finally:
            session.close()
        activity_service.record(
            "memory_access",
            {
                "action": "believed_as_of",
                "path": posix,
                "instant": instant,
                "tool": "believed_as_of",
                "scope_kind": scope.scope_kind,
                "scope_id": scope.scope_id,
            },
        )
        return json.dumps(
            {
                "path": posix,
                "instant": instant,
                "believed": (
                    _history_entry(view, True) if view is not None else None
                ),
            },
            indent=2,
            ensure_ascii=False,
        )

    @mcp.tool()
    def corpus_changes(since: str, limit: int = 200) -> str:  # pyright: ignore[reportUnusedFunction]
        """Return every corpus change at or after an instant — both sides.

        Args:
            since: Point in time, ISO-8601 (e.g. ``2026-12-01`` or
                ``2026-12-01T09:00:00``).
            limit: Maximum number of change entries to return
                (default 200).

        Returns:
            JSON with the changes, each labelled ``change_kind``:
            ``superseded`` (content left the corpus — the note changed
            or was deleted within the window) or ``created`` (a new note
            authored within the window).  Entries carry path, version,
            times and supersession reason but not content — follow up
            with ``note_history`` or ``read_note`` for text.  Answers
            "what changed since last week" for a digest or a
            session-start review.  Unparseable instants raise a tool
            error.
        """
        policy = _policy()
        scope = _scope()
        _, session, history = _temporal_service(policy)
        try:
            try:
                views = history.corpus_changes(since, limit=limit)
            except ValueError as exc:
                raise ToolError(str(exc)) from exc
        finally:
            session.close()
        activity_service.record(
            "memory_access",
            {
                "action": "corpus_changes",
                "since": since,
                "tool": "corpus_changes",
                "scope_kind": scope.scope_kind,
                "scope_id": scope.scope_id,
            },
        )
        return json.dumps(
            {
                "since": since,
                "changes": [
                    {
                        **_history_entry(view, False),
                        "path": view.path,
                        "change_kind": view.change_kind,
                    }
                    for view in views
                ],
                "count": len(views),
            },
            indent=2,
            ensure_ascii=False,
        )

    @mcp.tool()
    def change_digest(since: str, limit: int = 50) -> str:  # pyright: ignore[reportUnusedFunction]
        """Return a "what changed" digest: corpus changes plus claim supersessions.

        Args:
            since: Point in time, ISO-8601 (e.g. ``2026-12-01`` or
                ``2026-12-01T09:00:00``).
            limit: Maximum number of digest entries to return
                (default 50).

        Returns:
            JSON with the entries, each labelled with a ``kind``:
            ``created`` / ``superseded`` (note-level corpus changes,
            same semantics as ``corpus_changes``) or
            ``claim_superseded`` (a fact the corpus stopped asserting
            within the window, with predicate, value and source).
            ``truncated`` flags qualifying changes beyond the limit.
            Entries carry path and a human-readable detail, not
            content — follow up with ``note_history`` or ``read_note``
            for text.  The digest is the feed for continuity briefs
            and session-start reviews.  Unparseable instants raise a
            tool error.
        """
        scope = _scope()
        _, session = _open_session()
        try:
            try:
                digest = compute_change_digest(session, since, limit=limit)
            except ValueError as exc:
                raise ToolError(str(exc)) from exc
        finally:
            session.close()
        activity_service.record(
            "memory_access",
            {
                "action": "change_digest",
                "since": since,
                "tool": "change_digest",
                "scope_kind": scope.scope_kind,
                "scope_id": scope.scope_id,
            },
        )
        return json.dumps(
            {
                "since": since,
                "entries": [
                    {"path": entry.path, "kind": entry.kind, "detail": entry.detail}
                    for entry in digest.entries
                ],
                "count": len(digest.entries),
                "truncated": digest.truncated,
            },
            indent=2,
            ensure_ascii=False,
        )

    @mcp.tool()
    def scan() -> str:  # pyright: ignore[reportUnusedFunction]
        """Rebuild the catalog with a full vault scan.

        Returns:
            JSON with the number of files indexed and broken/ambiguous link
            counts.
        """
        policy = _policy()
        if not policy.has_any_write():
            raise ToolError("token has no write access")
        scanner = ScanService.from_settings(settings, live_traversal=live_traversal)
        set_activity = getattr(scanner, "set_activity_service", None)
        if callable(set_activity):
            set_activity(activity_service)
        result = scanner.full_scan()
        return json.dumps(
            {
                "files_indexed": result.files_indexed,
                "broken_links": result.broken_links,
                "rebuild": {
                    "mode": "full_scan",
                    "derived_index_is_disposable": True,
                    "indexed_paths": list(
                        visible_scan_paths(result.indexed_paths, policy.can_read)
                    ),
                },
                "ambiguous_links": result.ambiguous_links,
            },
            indent=2,
            default=str,
        )

    @mcp.tool()
    def consolidate() -> str:  # pyright: ignore[reportUnusedFunction]
        """Run the deterministic consolidation pass into the approve queue.

        Proposes duplicate merges, supersessions of stale claims, and
        cluster summaries as reviewable write proposals; nothing reaches
        the vault unless approved (or the folder policy is auto-write).

        Returns:
            JSON with counts of proposed duplicates, supersessions, and
            cluster summaries, plus denials, skips, and the total
            proposals.
        """
        policy = _policy()
        _, session = _open_session()
        try:
            boundary = VaultBoundary(settings)
            mutations = VaultMutationService.from_settings(
                session,
                settings,
                activity_service=activity_service,
                live_traversal=live_traversal,
            )
            service = ConsolidationService(boundary, session, mutations)
            report = service.run(policy=policy)
            return json.dumps(report.to_dict())
        finally:
            session.close()

    @mcp.tool()
    def maintain(  # pyright: ignore[reportUnusedFunction]
        dry_run: bool = False, max_notes: int | None = None, mode: str = "tidy"
    ) -> str:
        """Run the LLM-backed maintenance pass over the note corpus.

        Requires the optional maintenance LLM (HLM_MAINT_LLM_* config);
        returns a tool error when it is not configured. Reviews a bounded
        set of catalog notes and proposes writes through the normal
        proposal queue; nothing reaches the vault unless approved (or
        the folder policy is auto-write).

        Args:
            dry_run: Plan actions without writing any proposals.
            max_notes: Cap on notes reviewed in this run.
            mode: "tidy" proposes merges of near-duplicates, tombstones
                of stale facts, and structural rewrites. "claims" extracts
                sentence-level factual claims (bi-temporal claim layer
                phase 2b) and writes them back as frontmatter ``claims:``
                blocks, annotating contradictions against active claims.

        Returns:
            JSON with the report: mode, dry_run, reviewed/proposed/applied/
            denied/skipped counts, and per-change detail.
        """
        if mode not in ("tidy", "claims"):
            raise ToolError(f"unknown maintenance mode {mode!r} (tidy or claims)")
        policy = _policy()
        _, session = _open_session()
        try:
            service = MaintenanceService.from_settings(
                session,
                settings,
                max_notes_per_run=max_notes,
                activity_service=activity_service,
                live_traversal=live_traversal,
            )
            report = (
                service.claims(policy, dry_run=dry_run)
                if mode == "claims"
                else service.tidy(policy, dry_run=dry_run)
            )
            return json.dumps(report.to_dict())
        except (MaintenanceNotConfiguredError, MaintenanceLLMError) as exc:
            raise ToolError(str(exc)) from exc
        finally:
            session.close()

    @mcp.tool()
    def distill(  # pyright: ignore[reportUnusedFunction]
        text: str, agent: str | None = None, dry_run: bool = False
    ) -> str:
        """Distill durable lessons from a chat transcript into memory notes.

        Requires the optional maintenance LLM (HLM_MAINT_LLM_* config);
        returns a tool error when it is not configured. Extracts facts,
        lessons, decisions, and constraints worth remembering, then files
        them as note proposals. With ``agent`` set, memories are scoped to
        that agent under ``AgentPrivate/<agent>/``; otherwise they land in
        the ``Maintenance/`` folder.

        Args:
            text: The chat transcript or text to review.
            agent: Agent name to scope the memories under (optional).
            dry_run: Plan memories without writing any proposals.

        Returns:
            JSON with the report: mode, dry_run, reviewed/proposed/applied/
            denied/skipped counts, and per-change detail.
        """
        policy = _policy()
        _, session = _open_session()
        try:
            service = MaintenanceService.from_settings(
                session,
                settings,
                activity_service=activity_service,
                live_traversal=live_traversal,
            )
            report = service.distill(text, agent, policy, dry_run=dry_run)
            return json.dumps(report.to_dict())
        except (MaintenanceNotConfiguredError, MaintenanceLLMError) as exc:
            raise ToolError(str(exc)) from exc
        finally:
            session.close()

    @mcp.tool()
    def surface_proactive(  # pyright: ignore[reportUnusedFunction]
        trigger: str, query: str | None = None
    ) -> str:
        """Surface memory worth remembering, deterministically and capped.

        Args:
            trigger: "session_start" for vault changes since this scope was
                last active, "changes" for the corpus digest (created,
                superseded and claim-superseded entries since the scope
                watermark), or "mark_retrigger" for notes adjacent to the
                scope's pinned marks (requires ``query``).
            query: Retrieval query for the mark_retrigger trigger.

        Returns:
            JSON with the trigger and up to 5 items, each carrying path,
            trigger_kind, and evidence. Quiet by construction: an empty
            item list means nothing changed, there are no pins, or the
            per-scope cooldown suppresses repeat surfacing.
        """
        if trigger not in {"session_start", "mark_retrigger", "changes"}:
            raise ToolError(
                f"unknown trigger '{trigger}': expected 'session_start', "
                "'mark_retrigger' or 'changes'"
            )
        policy = _policy()
        scope = _scope()
        boundary = VaultBoundary(settings)

        def can_read(path: str) -> bool:
            return boundary.is_admitted(path) and policy.can_read(path)

        _, session = _open_session()
        try:
            service = ProactiveSurfacingService(
                session,
                can_read=can_read,
                activity=activity_service,
                marks=MemoryMarkService(session),
                retrieval=HybridRetrievalService(
                    session,
                    settings=settings.retrieval,
                    memory_settings=settings.memory,
                    path_filter=can_read,
                ),
            )
            items = service.surface(scope, trigger=trigger, query=query)
            return json.dumps(
                {
                    "trigger": trigger,
                    "items": [
                        {
                            "path": item.path,
                            "trigger_kind": item.trigger_kind,
                            "evidence": item.evidence,
                        }
                        for item in items
                    ],
                },
                indent=2,
            )
        finally:
            session.close()

    def _mutation_call(
        operation: str,
        path: str | None = None,
        content: str | None = None,
        proposal_id: int | None = None,
        write_operation: Literal["write", "mkdir"] = "write",
    ) -> str:
        policy = _policy()
        caller = _token_record()
        if operation == "request":
            assert path is not None
            _, preflight_session = _open_session()
            try:
                preflight_service = VaultMutationService.from_settings(
                    preflight_session,
                    settings,
                    activity_service=activity_service,
                    live_traversal=live_traversal,
                )
                for affected in _mutation_affected_paths(preflight_service, path):
                    if not policy.can_propose(affected.as_posix()):
                        raise ToolError(
                            f"path '{affected.as_posix()}' not writable by this token"
                        )
            finally:
                preflight_session.close()
        elif proposal_id is not None:
            _, session = _open_session()
            try:
                existing = session.get(MemoryWriteProposal, proposal_id)
                if existing is None:
                    raise ToolError("proposal unavailable")
                paths = (existing.path, *existing.affected_paths)
                if any(not policy.can_read(path) for path in paths):
                    raise ToolError("proposal unavailable")
                service = VaultMutationService.from_settings(
                    session,
                    settings,
                    activity_service=activity_service,
                    live_traversal=live_traversal,
                )
                for affected in _mutation_affected_paths(
                    service, existing.path, existing.affected_paths
                ):
                    if not policy.can_propose(affected.as_posix()):
                        raise ToolError(
                            f"path '{affected.as_posix()}' not writable by this token"
                        )
                if operation == "approve":
                    if caller is None:
                        raise ToolError("token lacks approve-own-proposals permission")
                    if not caller.approve_own_proposals:
                        raise ToolError("token lacks approve-own-proposals permission")
                    if existing.creator_token_id != caller.id:
                        raise ToolError("proposal was created by a different token")
            finally:
                session.close()
        _, session = _open_session()
        try:
            service = VaultMutationService.from_settings(
                session,
                settings,
                activity_service=activity_service,
                live_traversal=live_traversal,
            )
            if operation == "request":
                assert path is not None and content is not None
                proposal = service.request(
                    path,
                    content,
                    operation=write_operation,
                    policy=policy,
                    creator_token_id=caller.id if caller is not None else None,
                )
            elif operation == "approve":
                assert proposal_id is not None
                proposal = service.approve(proposal_id, policy=policy)
            else:
                assert proposal_id is not None
                proposal = service.reject(proposal_id)
            return json.dumps(_write_payload(proposal), indent=2, default=str)
        except VaultWriteDenied as exc:
            raise ToolError(str(exc)) from exc
        finally:
            session.close()

    @mcp.tool()
    def propose_write(path: str, content: str) -> str:  # pyright: ignore[reportUnusedFunction]
        """Propose a policy-checked vault write."""
        return _mutation_call(
            "request", path=path, content=content, write_operation="write"
        )

    @mcp.tool()
    def propose_folder(path: str) -> str:  # pyright: ignore[reportUnusedFunction]
        """Propose a policy-checked vault folder creation."""
        return _mutation_call("request", path=path, content="", write_operation="mkdir")

    @mcp.tool()
    def propose_move(source: str, destination: str) -> str:  # pyright: ignore[reportUnusedFunction]
        """Propose a policy-checked move and review its link/index rewrites."""
        policy = _policy()
        caller = _token_record()
        _, session = _open_session()
        try:
            service = VaultMutationService.from_settings(
                session,
                settings,
                activity_service=activity_service,
                live_traversal=live_traversal,
            )
            proposal = service.request_move(
                source,
                destination,
                policy=policy,
                creator_token_id=caller.id if caller else None,
            )
            return json.dumps(_write_payload(proposal), indent=2)
        except VaultWriteDenied as exc:
            raise ToolError(str(exc)) from exc
        finally:
            session.close()

    @mcp.tool()
    def propose_delete(path: str) -> str:  # pyright: ignore[reportUnusedFunction]
        """Create an explicit version-checked delete proposal; never auto-applies."""
        policy = _policy()
        caller = _token_record()
        _, session = _open_session()
        try:
            service = VaultMutationService.from_settings(
                session,
                settings,
                activity_service=activity_service,
                live_traversal=live_traversal,
            )
            proposal = service.request_delete(
                path, policy=policy, creator_token_id=caller.id if caller else None
            )
            return json.dumps(_write_payload(proposal), indent=2)
        except VaultWriteDenied as exc:
            raise ToolError(str(exc)) from exc
        finally:
            session.close()

    @mcp.tool()
    def approve_proposal(proposal_id: int) -> str:  # pyright: ignore[reportUnusedFunction]
        """Approve and apply a pending policy-checked write proposal."""
        return _mutation_call("approve", proposal_id=proposal_id)

    @mcp.tool()
    def reject_proposal(proposal_id: int) -> str:  # pyright: ignore[reportUnusedFunction]
        """Reject a pending write proposal without touching the vault."""
        return _mutation_call("reject", proposal_id=proposal_id)

    asgi_app = mcp.streamable_http_app(streamable_http_path="/")
    # Keep the server available on the mounted app for embedding hosts that
    # need to drive tools directly (the HTTP transport remains the public API).
    asgi_app.state.mcp_server = mcp
    # The public manager owns the task group driven by the application lifespan.
    return asgi_app, mcp.session_manager


def _write_payload(proposal: MemoryWriteProposal) -> dict[str, object]:
    return {
        "id": proposal.id,
        "path": proposal.path,
        "content": proposal.content,
        "operation": proposal.operation,
        "status": proposal.status,
        "rule_access": proposal.rule_access,
        "requested_at": proposal.requested_at,
        "resolved_at": proposal.resolved_at,
        "failure_reason": proposal.failure_reason,
        "affected_paths": proposal.affected_paths,
        "created_paths": proposal.created_paths,
        "creator_token_id": proposal.creator_token_id,
        "base_hash": proposal.expected_source_hash,
        "diff": proposal.base_diff,
        "proposal_data": proposal.proposal_data,
    }


def _mutation_affected_paths(
    service: VaultMutationService,
    path: str,
    stored_paths: list[str] | None = None,
) -> tuple[PurePosixPath, ...]:
    """Return current and persisted identities covered by a mutation."""
    identity = service.validate_path(path)
    paths = list(service.affected_paths(identity))
    for stored in stored_paths or []:
        candidate = PurePosixPath(stored)
        if candidate not in paths:
            paths.append(candidate)
    return tuple(paths)
