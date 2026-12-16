# Author: Idriz Haxhimolla — https://github.com/Idriz-hax
"""FastAPI application for local status, vault write proposals, and activity."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import re
import secrets
import subprocess
import sys
import threading
import time
import traceback
from collections.abc import AsyncGenerator, Iterator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import datetime, timedelta
from importlib import metadata as importlib_metadata
from importlib import resources
from pathlib import Path, PurePosixPath
from queue import Empty
from typing import Any, Literal, cast

import httpx
import jinja2
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from fastapi import Depends, FastAPI, Form, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exception_handlers import http_exception_handler
from fastapi.exceptions import HTTPException
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import joinedload
from starlette.middleware.trustedhost import TrustedHostMiddleware

from harbor_ledger_memory.api.auth import (
    AuthContext,
    McpTokenMiddleware,
    TokenAuthError,
    authenticated,
    extract_bearer_header,
    hlm_internal_request,
    require_admin,
    require_any_write,
    require_writable,
    token_auth_error_handler,
)
from harbor_ledger_memory.api.mcp_server import build_mcp_server
from harbor_ledger_memory.api.routes.feedback import FeedbackRequest, FeedbackResponse
from harbor_ledger_memory.catalog.database import (
    CatalogSession,
    create_database,
    get_database,
)
from harbor_ledger_memory.catalog.models import (
    MemoryWriteProposal,
    QueryTrace,
)
from harbor_ledger_memory.config import (
    FolderAccess,
    FolderRule,
    Settings,
    ThemeSettings,
    config_payload,
    update_persistent_config,
)
from harbor_ledger_memory.domain.retrieval import QueryRequest, QueryResult
from harbor_ledger_memory.services.access import AccessPolicy
from harbor_ledger_memory.services.activity import (
    ActivityMessage,
    ActivityService,
)
from harbor_ledger_memory.services.consolidation import ConsolidationService
from harbor_ledger_memory.services.graph_projection import (
    GraphHandleError,
    GraphProjectionService,
)
from harbor_ledger_memory.services.live_traversal import (
    LiveTraversalPublisher,
    TraversalEvent,
)
from harbor_ledger_memory.services.maintenance import (
    MaintenanceLLMError,
    MaintenanceNotConfiguredError,
    MaintenanceService,
)
from harbor_ledger_memory.services.memory import MemoryService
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
    token_status_payload,
    tokens_write_somewhere,
    vault_is_read_only,
)
from harbor_ledger_memory.services.temporal import NoteHistoryService
from harbor_ledger_memory.services.tokens import (
    DuplicateTokenNameError,
    InvalidTokenRequestError,
    TokenService,
)
from harbor_ledger_memory.services.ui_session import (
    UI_CSRF_COOKIE,
    UI_SESSION_COOKIE,
    UiSessionCapacityError,
    UiSessionService,
)
from harbor_ledger_memory.services.vault_mutations import (
    STATUS_PENDING,
    VaultMutationService,
    VaultWriteDenied,
)
from harbor_ledger_memory.vault.boundary import (
    VaultBoundary,
    VaultFileTooLarge,
    VaultPathError,
)
from harbor_ledger_memory.watcher import VaultWatchService


class MemoryMarkRequest(BaseModel):
    trace_id: str
    path: str
    expires_at: str | None = None


logger = logging.getLogger(__name__)


def _seconds_until_consistency_scan(
    now: datetime, scan_time: str, interval_hours: int
) -> float:
    hour, minute = map(int, scan_time.split(":"))
    next_run = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if next_run <= now:
        next_run += timedelta(days=1)
    return min(interval_hours * 3600, (next_run - now).total_seconds())


_INITIAL_SCAN_RETRY_SECONDS = 30

RECENT_RESOLVED_WRITE_LIMIT = 100


class NoteContentResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str
    content: str
    revision: str


class NoteContentBatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    paths: list[str] = Field(min_length=1, max_length=10)


class SecretEntryResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    path: str
    summary: str = ""
    valid: bool = True
    detail: str = ""


class SecretListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    entries: list[SecretEntryResponse]


class SecretValueResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    value: str


class SecretWriteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    value: str = Field(min_length=1)
    summary: str | None = None


class SecretWriteResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    path: str


class SecretDeleteResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    deleted: bool


class NoteHistoryEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: int
    title: str
    superseded_reason: str | None
    valid_from: str | None
    valid_until: str | None
    transaction_from: str | None
    transaction_until: str | None
    content: str
    content_hash: str


class NoteHistoryResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str
    entries: list[NoteHistoryEntry]


class _HSTSMiddleware:
    """Add HSTS only to the HTTPS LAN deployment."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        async def send_with_hsts(message: Any) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                headers.append((b"strict-transport-security", b"max-age=31536000"))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_with_hsts)


class _LanSourceMiddleware:
    """Reject UI/API requests from outside the configured LAN allowlist."""

    def __init__(self, app: Any, cidrs: tuple[str, ...]) -> None:
        self.app = app
        self.networks = tuple(ipaddress.ip_network(c, strict=False) for c in cidrs)

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        path = scope.get("path", "")
        protected = (
            path == "/"
            or path
            in {"/health", "/login", "/logout", "/status", "/query", "/settings"}
            or path.startswith("/api/v1/")
        )
        if scope.get("type") == "http" and protected and self.networks:
            client = scope.get("client")
            address = client[0] if client else ""
            try:
                allowed = any(
                    ipaddress.ip_address(address) in network
                    for network in self.networks
                )
            except ValueError:
                allowed = False
            if not allowed:
                response = JSONResponse(
                    status_code=403, content={"detail": "access denied"}
                )
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


def _source_ip_allowed(request: Request, cidrs: tuple[str, ...]) -> bool:
    if not cidrs:
        return True
    address = request.client.host if request.client else ""
    try:
        ip = ipaddress.ip_address(address)
        return any(ip in ipaddress.ip_network(cidr, strict=False) for cidr in cidrs)
    except ValueError:
        return False


def _rate_key(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _login_allowed(application: FastAPI, request: Request) -> bool:
    entry = application.state.login_throttle.get(_rate_key(request))
    return entry is None or time.monotonic() >= entry[1]


def _login_failed(application: FastAPI, request: Request) -> None:
    key = _rate_key(request)
    count, _ = application.state.login_throttle.get(key, (0, 0.0))
    count += 1
    # Five failures are tolerated, then the delay grows exponentially.
    delay = 0.0 if count < 5 else min(900.0, 2.0 ** (count - 5))
    application.state.login_throttle[key] = (count, time.monotonic() + delay)


def _login_succeeded(application: FastAPI, request: Request) -> None:
    application.state.login_throttle.pop(_rate_key(request), None)


def _set_ui_cookies(
    response: Response,
    session: str,
    service: UiSessionService,
    secure: bool,
) -> None:
    response.set_cookie(
        UI_SESSION_COOKIE,
        session,
        httponly=True,
        samesite="strict",
        path="/",
        secure=secure,
    )
    response.set_cookie(
        UI_CSRF_COOKIE,
        service.csrf(session) or "",
        httponly=False,
        samesite="strict",
        path="/",
        secure=secure,
    )


class McpHealthResponse(BaseModel):
    """MCP reachability state: a locked /mcp must never be silent."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool
    active_tokens: int


class HealthResponse(BaseModel):
    """Stable response for process and routing health checks.

    ``config_read_only`` reflects the configured folder rules — what the
    vault policy says before any token is considered.
    ``effective_read_only`` reflects what active tokens can actually do:
    a read-only configuration with one writable token is config-True /
    effective-False, and an empty token set is effective-True.
    """

    model_config = ConfigDict(extra="forbid")

    status: Literal["ok"]
    config_read_only: bool
    effective_read_only: bool
    mcp: McpHealthResponse


class StatusResponse(BaseModel):
    """Stable response for the disposable catalog status projection."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["ok"]
    read_only: bool
    write_policy: dict[str, object]
    vault_scope: str
    effective_read_scope: str
    indexed_notes: int
    scan_runs: int
    diagnostics: int
    broken_links: int
    ambiguous_links: int
    last_scan_status: str | None
    last_scan_completed_at: str | None
    latest_scan_attempt: dict[str, object]
    latest_successful_scan: dict[str, object] | None
    admitted_index_root: str
    embedding_mode: str
    embedding_model: str | None
    derived_index_is_disposable: bool


class CacheStatusResponse(BaseModel):
    """Response for the short-term cache status endpoint."""

    model_config = ConfigDict(extra="forbid")

    entry_count: int
    capacity: int
    ttl_days: int
    max_boost: float


class UpdateStatusResponse(BaseModel):
    """Response for the update status endpoint."""

    model_config = ConfigDict(extra="forbid")

    current_version: str
    latest_version: str
    update_available: bool


class TraceVisitResponse(BaseModel):
    """One activation node in a trace replay."""

    model_config = ConfigDict(extra="forbid")

    path: str
    activation_score: float
    hop: int
    via_path: str | None
    edge_type: str | None


class TraceSelectionResponse(BaseModel):
    """One context selection in a trace replay."""

    model_config = ConfigDict(extra="forbid")

    path: str
    rank: int
    retrieval_score: float
    activation_score: float


class TraceReplayResponse(BaseModel):
    """Response for the trace replay endpoint."""

    model_config = ConfigDict(extra="forbid")

    trace_id: str
    query: str
    selected_paths: list[TraceSelectionResponse]
    activation_graph: list[TraceVisitResponse]
    created_at: str


class UpdateResponse(BaseModel):
    """Response for the update trigger endpoint."""

    model_config = ConfigDict(extra="forbid")

    success: bool
    message: str


class MaintenanceSettingsResponse(BaseModel):
    """Maintenance LLM configuration shown by the settings API."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool
    llm_model: str | None
    llm_base_url: str | None
    max_notes_per_run: int


class SettingsResponse(BaseModel):
    """Effective local configuration shown by the settings page/API."""

    model_config = ConfigDict(extra="forbid")

    vault_path: str
    index_root: str
    secure_folder: str
    folder_rules: list[FolderRule]
    embedding_model: str | None
    daily_consistency_scan_hours: int
    daily_consistency_scan_time: str
    effective_read_scope: str
    activity_retention_days: int
    config_path: str
    folders: list[str]
    theme: ThemeSettings
    maintenance: MaintenanceSettingsResponse


class SettingsUpdateRequest(BaseModel):
    """Partial persistent settings update."""

    model_config = ConfigDict(extra="forbid")

    vault_path: str | None = None
    index_root: str | None = None
    folder_rules: list[FolderRule] | None = None
    embedding_model: str | None = None
    daily_consistency_scan_hours: int | None = None
    daily_consistency_scan_time: str | None = None
    activity_retention_days: int | None = None
    theme: ThemeSettings | None = None


class SettingsUpdateResponse(BaseModel):
    """Persistent settings update result."""

    model_config = ConfigDict(extra="forbid")

    saved: bool
    restart_required: bool
    message: str
    settings: SettingsResponse


class ActivityEventResponse(BaseModel):
    """One persisted operational activity event."""

    model_config = ConfigDict(extra="forbid")

    id: int
    event_type: str
    created_at: str
    payload: dict[str, object]


class ActivityHistoryResponse(BaseModel):
    """Recent activity events in chronological order."""

    model_config = ConfigDict(extra="forbid")

    events: list[ActivityEventResponse]


class MaintenanceTidyRequest(BaseModel):
    """Request body for the LLM-backed maintenance tidy pass."""

    model_config = ConfigDict(extra="forbid")

    dry_run: bool = False
    max_notes: int | None = Field(default=None, ge=1)


class MaintenanceDistillRequest(BaseModel):
    """Request body for the LLM-backed lesson/memory distillation pass."""

    model_config = ConfigDict(extra="forbid")

    text: str | None = None
    agent: str | None = None
    dry_run: bool = False
    max_notes: int | None = Field(default=None, ge=1)


class MaintenanceChangeResponse(BaseModel):
    """One planned, proposed, applied, denied, or skipped maintenance write."""

    model_config = ConfigDict(extra="forbid")

    path: str
    action: str
    status: str
    detail: str


class MaintenanceReportResponse(BaseModel):
    """Counts and per-change detail for one maintenance run."""

    model_config = ConfigDict(extra="forbid")

    mode: str
    dry_run: bool
    reviewed: int
    proposed: int
    applied: int
    denied: int
    skipped: int
    changes: list[MaintenanceChangeResponse]


class ConsolidationReportResponse(BaseModel):
    """Counts from one consolidation pass (mirrors ``ConsolidationReport``)."""

    model_config = ConfigDict(extra="forbid")

    duplicates: int
    supersessions: int
    clusters: int
    denied: int
    skipped: int
    proposals: int


class SurfaceRequest(BaseModel):
    """Body for the proactive-surfacing endpoint."""

    model_config = ConfigDict(extra="forbid")

    trigger: Literal["session_start", "mark_retrigger", "changes"]
    query: str | None = None


class SurfaceItem(BaseModel):
    """One surfaced note: path, why it surfaced, and its evidence."""

    model_config = ConfigDict(extra="forbid")

    path: str
    trigger_kind: str
    evidence: str


class SurfaceResponse(BaseModel):
    """Items worth the caller's attention for one trigger."""

    model_config = ConfigDict(extra="forbid")

    trigger: str
    items: list[SurfaceItem]


class ScanResponse(BaseModel):
    """Concise result of a triggered full scan."""

    model_config = ConfigDict(extra="forbid")

    files_indexed: int
    broken_links: int
    ambiguous_links: int
    diagnostics_count: int
    rebuild: dict[str, object] = Field(default_factory=dict)


class TokenCreateBody(BaseModel):
    """Request to create an API token with per-folder rules."""

    model_config = ConfigDict(extra="forbid")

    name: str
    rules: tuple[FolderRule, ...] = Field(default_factory=tuple)
    admin: bool = False
    approve_own_proposals: bool = False
    agent_principal: str | None = None


class TokenUpdateBody(BaseModel):
    """Partial in-place update of an active token's permissions.

    Omitted (``None``) fields are left unchanged; the token secret is never
    touched.
    """

    model_config = ConfigDict(extra="forbid")

    rules: tuple[FolderRule, ...] | None = None
    admin: bool | None = None
    approve_own_proposals: bool | None = None
    agent_principal: str | None = None


class WriteRequest(BaseModel):
    """Request to create a memory write proposal."""

    model_config = ConfigDict(extra="forbid")

    path: str
    content: str = ""
    operation: Literal["write", "mkdir"] = "write"


class MoveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source: str
    destination: str


class DeleteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str


class AgentWriteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str
    content: str
    operation: Literal["write", "mkdir"]


class AgentWriteSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: int
    path: str
    operation: str
    status: str
    requested_at: str


class AgentPendingResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    proposals: list[AgentWriteSummary]
    next_before_id: int | None


AGENT_WRITE_ERRORS: dict[int | str, dict[str, Any]] = {
    code: {"description": description}
    for code, description in {
        401: "Authentication required",
        403: "Access denied",
        404: "Proposal unavailable",
        413: "Request too large",
        422: "Invalid request",
    }.items()
}


class WriteProposalResponse(BaseModel):
    """Complete proposal record returned by the write endpoints."""

    model_config = ConfigDict(extra="forbid")

    id: int
    path: str
    content: str
    operation: str
    status: str
    rule_access: str
    requested_at: str
    resolved_at: str | None
    failure_reason: str | None
    affected_paths: list[str]
    created_paths: list[str]
    creator_token_id: int | None
    base_hash: str | None = Field(default=None, exclude_if=lambda value: value is None)
    diff: str | None = Field(default=None, exclude_if=lambda value: value is None)
    proposal_data: dict[str, Any] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class WritesListResponse(BaseModel):
    """Pending proposals and recent terminal records, newest first."""

    model_config = ConfigDict(extra="forbid")

    proposals: list[WriteProposalResponse]


class GraphNodeResponse(BaseModel):
    """One node in the structural graph snapshot."""

    model_config = ConfigDict(extra="forbid")

    path: str
    title: str
    isolated: bool
    kind: str = "file"


class GraphEdgeResponse(BaseModel):
    """One structural edge in the graph snapshot."""

    model_config = ConfigDict(extra="forbid")

    id: str
    source: str
    target: str
    edge_type: str
    explicit: bool


class GraphSnapshotResponse(BaseModel):
    """Complete deterministic snapshot of the vault graph."""

    model_config = ConfigDict(extra="forbid")

    nodes: list[GraphNodeResponse]
    edges: list[GraphEdgeResponse]
    generation: str


class GraphClusterResponse(BaseModel):
    """One bounded cluster. ``scope`` is the stable drill-down scope."""

    model_config = ConfigDict(extra="forbid")
    id: str
    label: str
    kind: str
    type_counts: dict[str, int]
    member_count: int
    scope: str


class GraphClusterEdgeResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    source: str
    target: str
    weight: float
    edge_type: str


class GraphViewResponse(BaseModel):
    """Bounded graph view: level 0 broad, level 1 folder/type, level 2 leaves.

    Level 2 requires an authorized ``scope``; responses never include member
    paths, and ``generation`` hashes only the returned authorized view.
    """

    model_config = ConfigDict(extra="forbid")
    level: int
    scope: str | None
    clusters: list[GraphClusterResponse]
    edges: list[GraphClusterEdgeResponse]
    generation: str
    next_cursor: str | None = None


def _package_version() -> str:
    try:
        return importlib_metadata.version("harbor-ledger-memory")
    except importlib_metadata.PackageNotFoundError:
        return "unknown"


def _api_error_log_path(settings: Settings) -> Path | None:
    """Return the append-only API error log path, or ``None`` if not file-backed.

    The log sits beside the SQLite catalog so that the full traceback of every
    unhandled exception is preserved on disk even when logging configuration is
    itself part of what failed. In-memory catalogs have no file to sit beside.
    """
    try:
        from sqlalchemy.engine import make_url

        from harbor_ledger_memory.catalog.database import resolve_database_url

        parsed = make_url(resolve_database_url(settings.database_url))
        database = parsed.database
        if database in (None, ":memory:"):
            return None
        return Path(database).expanduser().parent / "api_errors.log"
    except Exception:  # pragma: no cover - defensive; never mask the real error
        return None


def create_app(
    settings: Settings,
    *,
    ui_session_service: UiSessionService | None = None,
    ui_origin: str | None = None,
) -> FastAPI:
    """Create the API without loading settings or starting a server.

    The only application data touched by the status endpoint is the catalog
    configured in ``settings.database_url``. Vault files are not opened.
    """

    # Application lifecycle logs (scan, consolidation, maintenance) must
    # reach stdout so journald captures them. uvicorn configures only its
    # own loggers; without a handler here, package INFO records fall
    # through to the WARNING-only lastResort handler and vanish.
    app_logger = logging.getLogger("harbor_ledger_memory")
    if not any(
        isinstance(handler, logging.StreamHandler) for handler in app_logger.handlers
    ):
        stream_handler = logging.StreamHandler(sys.stdout)
        stream_handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
        )
        app_logger.addHandler(stream_handler)
    # Alembic's fileConfig (run by the startup migration) installs a root
    # console handler; without cutting propagation every record would be
    # emitted twice — once here, once by alembic's handler.
    app_logger.propagate = False
    app_logger.setLevel(logging.INFO)

    activity_service = ActivityService(
        settings.database_url, retention_days=settings.activity_retention_days
    )
    live_traversal = LiveTraversalPublisher()
    token_service = TokenService(settings.database_url)
    ui_session_service = ui_session_service or UiSessionService()
    if settings.mcp.enabled:
        mcp_app, mcp_session_manager = build_mcp_server(
            settings,
            activity_service,
            token_service,
            live_traversal=live_traversal,
        )
    else:
        mcp_app = None
        mcp_session_manager = None
    display_settings = settings
    graph_cursor_secret = secrets.token_bytes(32)
    folder_rules_settings_lock = threading.Lock()

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncGenerator[None, None]:
        # The streamable-HTTP MCP session manager owns an anyio task group that
        # must live for the whole process; a mounted sub-app's own lifespan is
        # not started by the parent, so we drive it here. Enter it manually
        # (rather than ``async with``) so a startup error
        # propagates as the original exception instead of being wrapped in an
        # anyio ExceptionGroup by the task-group context.
        manager = mcp_session_manager.run() if mcp_session_manager else None
        if manager:
            await manager.__aenter__()
        try:
            try:
                # Upgrade the catalog database to the latest schema before any writes.
                # Safe to call repeatedly — Alembic skips already-applied migrations.
                from harbor_ledger_memory.catalog.migrate import upgrade_to_head

                upgrade_to_head(settings.database_url)
                recovery_engine = create_database(settings.database_url)
                recovery_session = CatalogSession(bind=recovery_engine)
                try:
                    VaultMutationService.from_settings(
                        recovery_session,
                        settings,
                        activity_service=activity_service,
                    ).recover_interrupted_applies()
                finally:
                    recovery_session.close()
                    recovery_engine.dispose()
                # Legacy scope-based tokens keep working: derive their per-folder
                # rules from the global config so read-sweeps apply to them too.
                token_service.backfill_legacy_tokens(settings.folder_rules)
                if settings.mcp.enabled and token_service.count_active() == 0:
                    logger.warning(
                        "MCP is enabled but has no active API tokens; /mcp "
                        "will return 401 until you create a token "
                        "(hlm token create)."
                    )

                scanner = ScanService.from_settings(settings)
                set_activity_service = getattr(scanner, "set_activity_service", None)
                is_real_scanner = callable(set_activity_service)
                if is_real_scanner:
                    set_activity_service(activity_service)
                set_live_traversal = getattr(scanner, "set_live_traversal", None)
                if callable(set_live_traversal):
                    set_live_traversal(live_traversal)
                stop_scan = threading.Event()
                scan_ready = threading.Event()
                embedding_wakeup = (
                    getattr(application.state, "embedding_reconciliation_wakeup", None)
                    or threading.Event()
                )
                application.state.embedding_reconciliation_wakeup = embedding_wakeup
                embedding_thread: threading.Thread | None = None

                def initial_scan() -> None:
                    nonlocal embedding_thread
                    retry_delay = 1.0
                    while not stop_scan.is_set():
                        try:
                            scan_result = scanner.full_scan(
                                defer_embeddings=is_real_scanner
                            )
                            if not is_real_scanner:
                                activity_service.record(
                                    "scan", _scan_activity_payload(scan_result)
                                )
                            if stop_scan.is_set():
                                return
                            watcher = VaultWatchService(
                                scanner.boundary,
                                scanner,
                                min_scan_interval_seconds=settings.min_scan_interval_seconds,
                                reconciliation_wakeup=embedding_wakeup,
                            )
                            watcher.start()
                            application.state.vault_watcher = watcher
                            scan_ready.set()
                            if not is_real_scanner:
                                return
                            if is_real_scanner and settings.memory.embedding_model:

                                def reconcile() -> None:
                                    delay = 1.0
                                    while not stop_scan.is_set():
                                        worker = ScanService.from_settings(settings)
                                        try:
                                            worker.reconcile_embeddings()
                                            delay = 1.0
                                        except Exception:
                                            logger.exception(
                                                "Background embedding "
                                                "reconciliation failed"
                                            )
                                            if stop_scan.wait(delay):
                                                break
                                            delay = min(300.0, delay * 2)
                                            continue
                                        finally:
                                            worker.close()
                                        if stop_scan.is_set():
                                            break
                                        embedding_wakeup.wait()
                                        embedding_wakeup.clear()
                                        delay = 1.0

                                embedding_thread = threading.Thread(
                                    target=reconcile, name="embedding-reconciliation"
                                )
                                embedding_thread.start()
                            return
                        except Exception:
                            logger.exception(
                                "Initial scan or watcher startup failed; retrying"
                            )
                            if stop_scan.wait(retry_delay):
                                return
                            retry_delay = min(300.0, retry_delay * 2)

                scan_thread = threading.Thread(
                    target=initial_scan, name="initial-vault-scan"
                )
                scan_thread.start()

                async def consistency_scans() -> None:
                    while not stop_scan.is_set():
                        now = datetime.now().astimezone()
                        delay = _seconds_until_consistency_scan(
                            now,
                            settings.memory.daily_consistency_scan_time,
                            settings.memory.daily_consistency_scan_hours,
                        )
                        try:
                            await asyncio.wait_for(
                                asyncio.sleep(delay), timeout=delay + 1
                            )
                        except TimeoutError:
                            pass
                        if stop_scan.is_set():
                            break
                        worker = ScanService.from_settings(settings)
                        scan_ok = False
                        try:
                            worker.full_scan(force_full_hash=True)
                            scan_ok = True
                        except Exception:
                            logger.exception("Scheduled consistency scan failed")
                        finally:
                            worker.close()
                        if scan_ok and settings.consolidation_enabled:
                            # Defensive: consolidation must never crash the
                            # scheduled task or the lifespan.
                            try:
                                engine = create_database(settings.database_url)
                                session = CatalogSession(bind=engine)
                                try:
                                    boundary = VaultBoundary(settings)
                                    mutations = VaultMutationService.from_settings(
                                        session,
                                        settings,
                                        activity_service=activity_service,
                                        live_traversal=live_traversal,
                                    )
                                    # The scheduled pass has no caller
                                    # token: without an explicit policy
                                    # every write falls back to the
                                    # boundary's folder rules, which
                                    # default to read-only when no rule
                                    # matches, so consolidation would
                                    # silently deny everything. A system
                                    # policy with vault-wide auto-write
                                    # matches the propose-and-apply
                                    # behaviour agents get from their
                                    # own folder rules.
                                    system_policy = AccessPolicy(
                                        [
                                            FolderRule(
                                                path=PurePosixPath("."),
                                                access=FolderAccess.AUTO_WRITE,
                                            )
                                        ]
                                    )
                                    report = ConsolidationService(
                                        boundary, session, mutations
                                    ).run(policy=system_policy)
                                    logger.info(
                                        "Scheduled consolidation complete: "
                                        "duplicates=%d supersessions=%d "
                                        "clusters=%d denied=%d skipped=%d "
                                        "proposals=%d",
                                        report.duplicates,
                                        report.supersessions,
                                        report.clusters,
                                        report.denied,
                                        report.skipped,
                                        report.proposals,
                                    )
                                finally:
                                    session.close()
                                    engine.dispose()
                            except Exception:
                                logger.exception("Scheduled consolidation failed")

                consistency_task = asyncio.create_task(consistency_scans())
                await asyncio.to_thread(scan_ready.wait)
                application.state.activity_service = activity_service
            except Exception:
                logger.exception("Startup failed; shutting down server")
                raise
            try:
                yield
            finally:
                stop_scan.set()
                consistency_task.cancel()
                await asyncio.gather(consistency_task, return_exceptions=True)
                embedding_wakeup.set()
                await asyncio.to_thread(scan_thread.join)
                if embedding_thread is not None:
                    await asyncio.to_thread(embedding_thread.join)
                watcher = getattr(application.state, "vault_watcher", None)
                if watcher is not None:
                    watcher.stop()
                token_service.close()
                activity_service.close()
        finally:
            # Pass no exception to the task-group shutdown so the original error,
            # if any, is the one the caller observes.
            if manager:
                await manager.__aexit__(None, None, None)

    application = FastAPI(
        title="Harbor Ledger Memory",
        description="Neural memory service for AI agents with local vault controls",
        version=_package_version(),
        lifespan=lifespan,
    )
    application.state.activity_service = activity_service
    application.state.live_traversal = live_traversal
    application.state.token_service = token_service
    application.state.agent_private_enabled = settings.agent_private_enabled
    application.state.agent_private_root = settings.index_root / "AgentPrivate"
    application.state.ui_session_service = ui_session_service
    application.state.ui_origin = ui_origin or _loopback_origin(
        settings.server_host, settings.server_port
    )
    application.add_exception_handler(TokenAuthError, token_auth_error_handler)
    from fastapi.exceptions import RequestValidationError
    from starlette.exceptions import HTTPException as StarletteHTTPException

    @application.exception_handler(StarletteHTTPException)
    async def agent_http_error(  # pyright: ignore[reportUnusedFunction]
        request: Request, exc: StarletteHTTPException
    ) -> Response:
        if request.url.path.startswith("/api/v1/agent/writes"):
            headers = dict(exc.headers or {})
            headers["Cache-Control"] = "no-store"
            return JSONResponse(
                status_code=exc.status_code,
                content={"detail": jsonable_encoder(exc.detail)},
                headers=headers,
            )
        return await http_exception_handler(request, exc)

    @application.exception_handler(RequestValidationError)
    async def agent_validation_error(  # pyright: ignore[reportUnusedFunction]
        request: Request, exc: RequestValidationError
    ) -> Response:
        if request.url.path.startswith("/api/v1/agent/writes"):
            return JSONResponse(
                status_code=422,
                content=jsonable_encoder({"detail": exc.errors()}),
                headers={"Cache-Control": "no-store"},
            )
        from fastapi.exception_handlers import (
            request_validation_exception_handler,
        )

        return await request_validation_exception_handler(request, exc)

    @application.exception_handler(Exception)
    async def unhandled_exception(  # pyright: ignore[reportUnusedFunction]
        request: Request, exc: Exception
    ) -> Response:
        # Catch-all so no failure is ever silent. Record the full traceback in
        # two independent sinks -- journald via logging, and a file beside the
        # catalog that survives even if logging configuration is broken -- then
        # re-raise so the standard error path (and test clients) still see it.
        tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
        summary = (
            f"unhandled {type(exc).__name__} on {request.method} "
            f"{request.url.path}: {exc}"
        )
        try:
            logger.error("%s\n%s", summary, tb)
        except Exception:  # pragma: no cover - logging must never mask the error
            pass
        try:
            log_path = _api_error_log_path(settings)
            if log_path is not None:
                log_path.parent.mkdir(parents=True, exist_ok=True)
                stamp = datetime.now().astimezone().isoformat(timespec="seconds")
                with log_path.open("a", encoding="utf-8") as handle:
                    handle.write(f"[{stamp}] {summary}\n{tb}\n")
        except Exception:  # pragma: no cover - file write must never mask the error
            pass
        raise exc

    application.state.frontend_enabled = settings.frontend.enabled
    application.state.api_enabled = settings.api.enabled
    application.state.frontend_mode = settings.frontend.mode
    # UI authentication only exists in LAN mode with a usable verifier (an
    # empty string is treated as absent, matching the verifier itself);
    # everywhere else / and the UI pages render without a session gate.
    ui_auth_required = settings.frontend.mode == "lan" and bool(
        settings.frontend.password_verifier
    )
    application.state.ui_auth_required = ui_auth_required
    application.state.public_graph_only = bool(
        settings.frontend.enabled
        and settings.frontend.mode == "lan"
        and not settings.frontend.password_verifier
    )
    application.state.secure_cookies = bool(
        ui_origin and ui_origin.startswith("https://")
    )
    application.state.login_throttle = {}  # type: ignore[attr-defined]

    if settings.frontend.mode == "lan":
        parsed_origin = __import__("urllib.parse", fromlist=["urlparse"]).urlparse(
            application.state.ui_origin
        )
        application.add_middleware(
            TrustedHostMiddleware,
            allowed_hosts=[parsed_origin.hostname or ""],
        )
        application.add_middleware(
            _LanSourceMiddleware, cidrs=settings.network.allowed_cidrs
        )
        if application.state.secure_cookies:
            application.add_middleware(_HSTSMiddleware)

    def settings_response(policy: AccessPolicy | None = None) -> SettingsResponse:
        boundary = VaultBoundary(display_settings)
        payload = config_payload(display_settings)
        directories = [
            directory.as_posix()
            for directory in boundary.iter_directories()
            if not any(
                part.startswith(".") or part == "node_modules"
                for part in directory.parts
            )
        ]
        if policy is not None:
            payload["folder_rules"] = [
                rule.model_dump(mode="json")
                for rule in display_settings.folder_rules
                if policy.can_read(rule.path)
            ]
            directories = [d for d in directories if policy.can_read(d)]
        payload["folders"] = sorted(directories)
        return SettingsResponse.model_validate(payload)

    def _require_ui_page(request: Request) -> None:
        if application.state.public_graph_only:
            raise HTTPException(status_code=401, detail="authentication required")
        if ui_auth_required and not ui_session_service.authenticate(
            request.cookies.get(UI_SESSION_COOKIE)
        ):
            raise HTTPException(status_code=303, headers={"location": "/login"})

    # The React app is an optional install. Keep the Python package usable with
    # only ``uv sync``; a Vite build is mounted when it is present in checkout.
    static_dir = Path(__file__).parent.parent / "static"
    application.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    # Streamable-HTTP MCP endpoint: tools over HTTP for MCP clients (opencode,
    # Claude, ...). Mounted at /mcp; the session manager runs in the lifespan.
    if mcp_app is not None:
        application.mount("/mcp", mcp_app, name="mcp")
        application.add_middleware(McpTokenMiddleware, token_service=token_service)

    # Resolve web/dist: prefer the packaged ``web_dist`` resource (installed
    # wheel), fall back to ``web/dist`` in the source checkout (development).
    _pkg_web_dist = Path(
        str(resources.files("harbor_ledger_memory").joinpath("web_dist"))
    )
    if _pkg_web_dist.is_dir():
        web_dist = _pkg_web_dist
    else:
        web_dist = Path(__file__).resolve().parents[4] / "web" / "dist"
    web_index = web_dist / "index.html"
    if web_dist.is_dir() and (web_dist / "assets").is_dir():
        application.mount(
            "/assets",
            StaticFiles(directory=str(web_dist / "assets")),
            name="web-assets",
        )

    # Templates
    template_dir = Path(__file__).parent.parent / "templates"
    jinja_env = jinja2.Environment(
        loader=jinja2.FileSystemLoader(str(template_dir)),
        autoescape=jinja2.select_autoescape(["html"]),
    )

    @application.get("/")
    def index(request: Request) -> Response:  # pyright: ignore[reportUnusedFunction]
        session = request.cookies.get(UI_SESSION_COOKIE)
        new_session = None
        if ui_auth_required and not ui_session_service.authenticate(session):
            return RedirectResponse("/login", status_code=303)
        if (
            settings.frontend.enabled
            and not application.state.public_graph_only
            and not ui_session_service.authenticate(session)
        ):
            try:
                new_session = ui_session_service.new_session()
            except UiSessionCapacityError:
                raise HTTPException(
                    status_code=503, detail="UI session capacity reached"
                ) from None
        if web_index.is_file():
            result = FileResponse(web_index, media_type="text/html")
        else:
            result = HTMLResponse(jinja_env.get_template("base.html").render())
        if new_session is not None:
            result.set_cookie(
                UI_SESSION_COOKIE,
                new_session,
                httponly=True,
                samesite="strict",
                path="/",
                secure=application.state.secure_cookies,
            )
            result.set_cookie(
                UI_CSRF_COOKIE,
                ui_session_service.csrf(new_session) or "",
                httponly=False,
                samesite="strict",
                path="/",
                secure=application.state.secure_cookies,
            )
        return result

    def _login_document(
        error: str | None = None, status_code: int = 200
    ) -> HTMLResponse:
        return HTMLResponse(
            jinja_env.get_template("login.html").render(error=error),
            status_code=status_code,
        )

    @application.get("/login")
    def login_page() -> Response:  # pyright: ignore[reportUnusedFunction]
        if not ui_auth_required:
            return RedirectResponse("/", status_code=303)
        return _login_document()

    @application.post("/login")
    def login(request: Request, password: str = Form(...)) -> Response:  # pyright: ignore[reportUnusedFunction]
        if not ui_auth_required:
            return RedirectResponse("/", status_code=303)
        if request.headers.get("origin") != application.state.ui_origin:
            raise HTTPException(status_code=403, detail="login unavailable")
        allowed = _source_ip_allowed(request, settings.network.allowed_cidrs)
        if not allowed:
            raise HTTPException(status_code=403, detail="login unavailable")
        if not _login_allowed(application, request):
            return _login_document("Too many failed attempts. Try again shortly.", 429)
        verifier = settings.frontend.password_verifier
        valid = False
        if verifier:
            try:
                valid = PasswordHasher().verify(verifier, password)
            except (InvalidHashError, VerificationError, VerifyMismatchError):
                valid = False
        if not valid:
            _login_failed(application, request)
            return _login_document("Invalid credentials.", 401)
        _login_succeeded(application, request)
        old = request.cookies.get(UI_SESSION_COOKIE)
        ui_session_service.revoke(old)
        try:
            session = ui_session_service.new_session()
        except UiSessionCapacityError:
            raise HTTPException(
                status_code=503, detail="UI session capacity reached"
            ) from None
        result = RedirectResponse("/", status_code=303)
        _set_ui_cookies(
            result, session, ui_session_service, application.state.secure_cookies
        )
        return result

    @application.post("/logout")
    def logout(request: Request) -> Response:  # pyright: ignore[reportUnusedFunction]
        session = request.cookies.get(UI_SESSION_COOKIE)
        if (
            not ui_session_service.authenticate(session)
            or request.headers.get("origin") != application.state.ui_origin
            or request.headers.get("X-HLM-CSRF") != ui_session_service.csrf(session)
        ):
            raise HTTPException(status_code=403, detail="logout unavailable")
        ui_session_service.revoke(session)
        result = RedirectResponse("/login", status_code=303)
        result.delete_cookie(UI_SESSION_COOKIE, path="/")
        result.delete_cookie(UI_CSRF_COOKIE, path="/")
        return result

    @application.get("/health", response_model=HealthResponse)
    def health() -> HealthResponse:  # pyright: ignore[reportUnusedFunction]
        if application.state.public_graph_only:
            raise HTTPException(status_code=401, detail="authentication required")
        return HealthResponse(
            status="ok",
            config_read_only=vault_is_read_only(settings),
            effective_read_only=not tokens_write_somewhere(token_service.list()),
            mcp=McpHealthResponse(
                enabled=settings.mcp.enabled,
                active_tokens=token_service.count_active(),
            ),
        )

    @application.get("/api/v1/ui-mode")
    async def ui_mode(request: Request, response: Response) -> dict[str, bool]:  # pyright: ignore[reportUnusedFunction]
        if not application.state.public_graph_only:
            await authenticated(request, response)
        return {"public_graph_only": application.state.public_graph_only}

    @application.get("/api/v1/status", response_model=StatusResponse)
    def status(  # pyright: ignore[reportUnusedFunction]
        auth: AuthContext = Depends(authenticated),
    ) -> StatusResponse:
        boundary = VaultBoundary(settings)
        engine = get_database(settings.database_url)
        session = CatalogSession(bind=engine)
        try:
            catalog_status = CatalogStatusService(
                session,
                path_filter=lambda path: (
                    boundary.is_admitted(path) and auth.policy.can_read(path)
                ),
            ).read()
        finally:
            session.close()
        payload = token_status_payload(auth.policy, settings, catalog_status)
        return StatusResponse.model_validate(payload)

    @application.get("/api/v1/notes/content", response_model=NoteContentResponse)
    def note_content(  # pyright: ignore[reportUnusedFunction]
        response: Response,
        path: str = Query(...),
        auth: AuthContext = Depends(authenticated),
    ) -> NoteContentResponse:
        response.headers["Cache-Control"] = "no-store"
        boundary = VaultBoundary(settings)
        if re.search(r"%[0-9a-fA-F]{2}", path):
            raise HTTPException(
                status_code=422,
                detail="invalid note path",
                headers={"Cache-Control": "no-store"},
            )
        try:
            identity = boundary.validate_identity(path)
        except (VaultPathError, ValueError):
            raise HTTPException(
                status_code=422,
                detail="invalid note path",
                headers={"Cache-Control": "no-store"},
            ) from None
        if identity.suffix.lower() != ".md":
            raise HTTPException(
                status_code=422,
                detail="invalid note path",
                headers={"Cache-Control": "no-store"},
            )
        if not boundary.is_admitted(identity) or not auth.policy.can_read(
            identity.as_posix()
        ):
            raise HTTPException(
                status_code=404,
                detail="note unavailable",
                headers={"Cache-Control": "no-store"},
            )
        try:
            snapshot = boundary.read_file(identity)
            content = snapshot.content.decode("utf-8")
        except VaultFileTooLarge:
            raise HTTPException(
                status_code=413,
                detail="note too large",
                headers={"Cache-Control": "no-store"},
            ) from None
        except UnicodeDecodeError:
            raise HTTPException(
                status_code=422,
                detail="invalid note content",
                headers={"Cache-Control": "no-store"},
            ) from None
        except VaultPathError:
            raise HTTPException(
                status_code=404,
                detail="note unavailable",
                headers={"Cache-Control": "no-store"},
            ) from None
        return NoteContentResponse(
            path=identity.as_posix(), content=content, revision=snapshot.sha256
        )

    @application.get("/api/v1/notes/history", response_model=NoteHistoryResponse)
    def note_history(  # pyright: ignore[reportUnusedFunction]
        response: Response,
        path: str = Query(...),
        as_of: str | None = Query(None),
        since: str | None = Query(None),
        auth: AuthContext = Depends(authenticated),
    ) -> NoteHistoryResponse:
        """Return the bi-temporal version chain for one note path.

        ``as_of`` narrows the chain to the single version believed at that
        instant; ``since`` narrows it to versions superseded at/after that
        instant.  The file itself need not exist: a deleted note survives
        in the version archive.
        """
        response.headers["Cache-Control"] = "no-store"
        boundary = VaultBoundary(settings)
        if re.search(r"%[0-9a-fA-F]{2}", path):
            raise HTTPException(
                status_code=422,
                detail="invalid note path",
                headers={"Cache-Control": "no-store"},
            )
        try:
            identity = boundary.validate_identity(path)
        except (VaultPathError, ValueError):
            raise HTTPException(
                status_code=422,
                detail="invalid note path",
                headers={"Cache-Control": "no-store"},
            ) from None
        if identity.suffix.lower() != ".md":
            raise HTTPException(
                status_code=422,
                detail="invalid note path",
                headers={"Cache-Control": "no-store"},
            )
        if not boundary.is_admitted(identity) or not auth.policy.can_read(
            identity.as_posix()
        ):
            raise HTTPException(
                status_code=404,
                detail="note unavailable",
                headers={"Cache-Control": "no-store"},
            )
        engine = get_database(settings.database_url)
        session = CatalogSession(bind=engine)
        try:
            history = NoteHistoryService(
                session,
                path_filter=lambda candidate: (
                    boundary.is_admitted(candidate) and auth.policy.can_read(candidate)
                ),
            )
            if as_of is not None:
                try:
                    view = history.believed_as_of(identity.as_posix(), as_of)
                except ValueError:
                    raise HTTPException(
                        status_code=422,
                        detail="invalid instant",
                        headers={"Cache-Control": "no-store"},
                    ) from None
                views = (view,) if view is not None else ()
            elif since is not None:
                try:
                    views = history.changed_since(since)
                except ValueError:
                    raise HTTPException(
                        status_code=422,
                        detail="invalid instant",
                        headers={"Cache-Control": "no-store"},
                    ) from None
                views = tuple(
                    view for view in views if view.path == identity.as_posix()
                )
            else:
                views = history.history(identity.as_posix())
        finally:
            session.close()
        if not views:
            raise HTTPException(
                status_code=404,
                detail="note unavailable",
                headers={"Cache-Control": "no-store"},
            )
        return NoteHistoryResponse(
            path=identity.as_posix(),
            entries=[
                NoteHistoryEntry(
                    version=view.version,
                    title=view.title,
                    superseded_reason=view.superseded_reason,
                    valid_from=view.valid_from,
                    valid_until=view.valid_until,
                    transaction_from=view.transaction_from,
                    transaction_until=view.transaction_until,
                    content=view.content,
                    content_hash=view.content_hash,
                )
                for view in views
            ],
        )

    @application.post("/api/v1/notes/content/batch")
    async def note_content_batch(  # pyright: ignore[reportUnusedFunction]
        request: Request,
        auth: AuthContext = Depends(authenticated),
    ) -> StreamingResponse:
        body_bytes = bytearray()
        async for chunk in request.stream():
            if len(body_bytes) + len(chunk) > 256 * 1024:
                raise HTTPException(
                    status_code=413,
                    detail="request body too large",
                    headers={"Cache-Control": "no-store"},
                )
            body_bytes.extend(chunk)
        try:
            body = NoteContentBatchRequest.model_validate(json.loads(body_bytes))
        except (ValueError, TypeError):
            raise HTTPException(
                status_code=422,
                detail="invalid batch request",
                headers={"Cache-Control": "no-store"},
            ) from None
        boundary = VaultBoundary(settings)

        def records() -> Iterator[str]:
            for path in body.paths:
                record: dict[str, Any] = {
                    "path": path,
                    "ok": False,
                    "error": "unavailable",
                }
                try:
                    if len(path.encode("utf-8", errors="surrogatepass")) > 4096:
                        raise ValueError("invalid path")
                    if re.search(r"%[0-9a-fA-F]{2}", path):
                        raise ValueError("invalid path")
                    identity = boundary.validate_identity(path)
                    if identity.suffix.lower() != ".md":
                        raise ValueError("invalid path")
                    if not boundary.is_admitted(identity) or not auth.policy.can_read(
                        identity.as_posix()
                    ):
                        raise VaultPathError("unavailable")
                    snapshot = boundary.read_file(identity)
                    content = snapshot.content.decode("utf-8")
                    record = {
                        "path": identity.as_posix(),
                        "ok": True,
                        "content": content,
                        "revision": snapshot.sha256,
                    }
                except (VaultPathError, ValueError):
                    pass
                except (UnicodeDecodeError, OSError):
                    record["error"] = "unreadable"
                yield json.dumps(record, ensure_ascii=True) + "\n"

        return StreamingResponse(
            records(),
            media_type="application/x-ndjson",
            headers={"Cache-Control": "no-store"},
        )

    # ------------------------------------------------------------------
    # Secure storage (encrypted secrets under the secure folder)
    # ------------------------------------------------------------------

    def _record_secret_activity(
        action: str, path: str, tool: str, auth: AuthContext
    ) -> None:
        """Record a secret operation without ever recording the value."""
        caller = auth.record
        scope = token_scope(
            caller.id if caller else None,
            agent_principal=caller.agent_principal if caller else None,
        )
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

    def _secret_store_or_422(name: str) -> tuple[SecretStoreService, PurePosixPath]:
        store = SecretStoreService(settings)
        try:
            return store, store.entry_path(name)
        except SecretStoreError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None

    @application.get("/api/v1/secrets", response_model=SecretListResponse)
    def list_secrets(  # pyright: ignore[reportUnusedFunction]
        auth: AuthContext = Depends(authenticated),
    ) -> SecretListResponse:
        """List readable secure-storage entries — metadata only, never values."""
        store = SecretStoreService(settings)
        entries = [
            SecretEntryResponse(
                name=entry.name,
                path=entry.path.as_posix(),
                summary=entry.summary,
                valid=entry.valid,
                detail=entry.detail,
            )
            for entry in store.list_entries()
            if auth.policy.can_read(entry.path)
        ]
        _record_secret_activity(
            "secret_list", store.secure_root.as_posix(), "list_secrets", auth
        )
        return SecretListResponse(entries=entries)

    @application.get("/api/v1/secrets/{name}", response_model=SecretValueResponse)
    def get_secret(  # pyright: ignore[reportUnusedFunction]
        name: str,
        response: Response,
        auth: AuthContext = Depends(authenticated),
    ) -> SecretValueResponse:
        """Decrypt one secret; missing and unreadable both answer 404.

        The response never caches: the plaintext value must not linger
        in intermediary caches (mirrors ``/api/v1/notes/content``).
        """
        response.headers["Cache-Control"] = "no-store"
        store, entry_path = _secret_store_or_422(name)
        if not auth.policy.can_read(entry_path):
            raise HTTPException(
                status_code=404,
                detail="secret unavailable",
                headers={"Cache-Control": "no-store"},
            )
        try:
            value = store.get(name)
        except SecretKeyMissingError as exc:
            raise HTTPException(
                status_code=503,
                detail=str(exc),
                headers={"Cache-Control": "no-store"},
            ) from exc
        except SecretStoreError as exc:
            raise HTTPException(
                status_code=404,
                detail="secret unavailable",
                headers={"Cache-Control": "no-store"},
            ) from exc
        _record_secret_activity(
            "secret_get", entry_path.as_posix(), "get_secret", auth
        )
        return SecretValueResponse(name=name, value=value)

    @application.put("/api/v1/secrets/{name}", response_model=SecretWriteResponse)
    def put_secret(  # pyright: ignore[reportUnusedFunction]
        name: str,
        body: SecretWriteRequest,
        auth: AuthContext = Depends(authenticated),
    ) -> SecretWriteResponse:
        """Encrypt and store one secret (requires auto-write access).

        Secrets are written directly — never proposed — so the catalog
        never carries their plaintext.
        """
        store, entry_path = _secret_store_or_422(name)
        if not auth.policy.can_auto_write(entry_path):
            raise HTTPException(
                status_code=403,
                detail=(
                    "token has no direct-write access to the secure "
                    "storage section"
                ),
            )
        try:
            entry = store.set(name, body.value, summary=body.summary)
        except SecretStoreError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        _record_secret_activity(
            "secret_set", entry.path.as_posix(), "put_secret", auth
        )
        return SecretWriteResponse(name=entry.name, path=entry.path.as_posix())

    @application.delete(
        "/api/v1/secrets/{name}", response_model=SecretDeleteResponse
    )
    def delete_secret(  # pyright: ignore[reportUnusedFunction]
        name: str,
        auth: AuthContext = Depends(authenticated),
    ) -> SecretDeleteResponse:
        """Remove one secret (requires auto-write access)."""
        store, entry_path = _secret_store_or_422(name)
        if not auth.policy.can_auto_write(entry_path):
            raise HTTPException(
                status_code=403,
                detail=(
                    "token has no direct-write access to the secure "
                    "storage section"
                ),
            )
        try:
            removed = store.delete(name)
        except SecretStoreError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        _record_secret_activity(
            "secret_delete", entry_path.as_posix(), "delete_secret", auth
        )
        return SecretDeleteResponse(name=name, deleted=removed)

    @application.post(
        "/api/v1/scan",
        response_model=ScanResponse,
        dependencies=[Depends(require_any_write)],
    )
    def trigger_scan(  # pyright: ignore[reportUnusedFunction]
        auth: AuthContext = Depends(authenticated),
    ) -> ScanResponse:
        """Re-run a full vault scan, rebuilding the catalog projection."""
        scanner = ScanService.from_settings(settings)
        set_activity_service = getattr(scanner, "set_activity_service", None)
        if callable(set_activity_service):
            set_activity_service(activity_service)
        set_live_traversal = getattr(scanner, "set_live_traversal", None)
        if callable(set_live_traversal):
            set_live_traversal(live_traversal)
        scan_result = scanner.full_scan()
        return ScanResponse(
            files_indexed=scan_result.files_indexed,
            broken_links=scan_result.broken_links,
            ambiguous_links=scan_result.ambiguous_links,
            diagnostics_count=len(scan_result.diagnostics),
            rebuild={
                "mode": "full_scan",
                "derived_index_is_disposable": True,
                "indexed_paths": list(
                    visible_scan_paths(scan_result.indexed_paths, auth.policy.can_read)
                ),
            },
        )

    @application.post("/api/v1/writes", response_model=WriteProposalResponse)
    def create_write(  # pyright: ignore[reportUnusedFunction]
        request: WriteRequest,
        auth: AuthContext = Depends(authenticated),
    ) -> WriteProposalResponse:
        """Create a write proposal or auto-apply an allowed conflict-free write.

        The caller's per-token access policy decides deny/propose/auto —
        the global ``settings.folder_rules`` are a draft template for the
        UI and never enforce.
        """
        engine = get_database(settings.database_url)
        session = CatalogSession(bind=engine)
        try:
            service = VaultMutationService.from_settings(
                session,
                settings,
                activity_service=activity_service,
                live_traversal=live_traversal,
            )
            _require_mutation_paths_writable(
                auth, _mutation_affected_paths(service, request.path)
            )
            proposal = service.request(
                request.path,
                request.content,
                operation=request.operation,
                policy=auth.policy,
            )
            return _write_response(proposal)
        except VaultWriteDenied as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        finally:
            session.close()

    @application.post("/api/v1/moves", response_model=WriteProposalResponse)
    def create_move(  # pyright: ignore[reportUnusedFunction]
        request: MoveRequest, auth: AuthContext = Depends(authenticated)
    ) -> WriteProposalResponse:
        engine = get_database(settings.database_url)
        session = CatalogSession(bind=engine)
        try:
            service = VaultMutationService.from_settings(
                session,
                settings,
                activity_service=activity_service,
                live_traversal=live_traversal,
            )
            _require_mutation_paths_writable(
                auth,
                _mutation_affected_paths(service, request.source)
                + (service.validate_path(request.destination),),
            )
            proposal = service.request_move(
                request.source, request.destination, policy=auth.policy
            )
            return _write_response(proposal)
        except VaultWriteDenied as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        finally:
            session.close()

    @application.post("/api/v1/deletes", response_model=WriteProposalResponse)
    def create_delete(  # pyright: ignore[reportUnusedFunction]
        request: DeleteRequest, auth: AuthContext = Depends(authenticated)
    ) -> WriteProposalResponse:
        engine = get_database(settings.database_url)
        session = CatalogSession(bind=engine)
        try:
            service = VaultMutationService.from_settings(
                session,
                settings,
                activity_service=activity_service,
                live_traversal=live_traversal,
            )
            _require_mutation_paths_writable(
                auth, _mutation_affected_paths(service, request.path)
            )
            return _write_response(
                service.request_delete(request.path, policy=auth.policy)
            )
        except VaultWriteDenied as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        finally:
            session.close()

    @application.post(
        "/api/v1/maintenance/tidy",
        response_model=MaintenanceReportResponse,
        dependencies=[Depends(require_any_write)],
    )
    def run_maintenance_tidy(  # pyright: ignore[reportUnusedFunction]
        request: MaintenanceTidyRequest,
        auth: AuthContext = Depends(authenticated),
    ) -> MaintenanceReportResponse:
        """Run the LLM-backed tidy pass; writes enter the proposal queue."""
        engine = get_database(settings.database_url)
        session = CatalogSession(bind=engine)
        try:
            service = MaintenanceService.from_settings(
                session,
                settings,
                max_notes_per_run=request.max_notes,
                activity_service=activity_service,
                live_traversal=live_traversal,
            )
            report = service.tidy(auth.policy, dry_run=request.dry_run)
            return MaintenanceReportResponse.model_validate(report.to_dict())
        except MaintenanceNotConfiguredError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except MaintenanceLLMError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        finally:
            session.close()

    @application.post(
        "/api/v1/maintenance/claims",
        response_model=MaintenanceReportResponse,
        dependencies=[Depends(require_any_write)],
    )
    def run_maintenance_claims(  # pyright: ignore[reportUnusedFunction]
        request: MaintenanceTidyRequest,
        auth: AuthContext = Depends(authenticated),
    ) -> MaintenanceReportResponse:
        """Run the LLM claim-extraction pass; claims enter the proposal queue.

        Extracted claims are written back as frontmatter ``claims:``
        blocks; contradictions against active claims are annotated on
        each proposal, never blocking.
        """
        engine = get_database(settings.database_url)
        session = CatalogSession(bind=engine)
        try:
            service = MaintenanceService.from_settings(
                session,
                settings,
                max_notes_per_run=request.max_notes,
                activity_service=activity_service,
                live_traversal=live_traversal,
            )
            report = service.claims(auth.policy, dry_run=request.dry_run)
            return MaintenanceReportResponse.model_validate(report.to_dict())
        except MaintenanceNotConfiguredError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except MaintenanceLLMError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        finally:
            session.close()

    @application.post(
        "/api/v1/maintenance/distill",
        response_model=MaintenanceReportResponse,
        dependencies=[Depends(require_any_write)],
    )
    def run_maintenance_distill(  # pyright: ignore[reportUnusedFunction]
        request: MaintenanceDistillRequest,
        auth: AuthContext = Depends(authenticated),
    ) -> MaintenanceReportResponse:
        """Distil durable lessons from text into memory note proposals."""
        text = (request.text or "").strip()
        if not text:
            raise HTTPException(status_code=422, detail="text is required")
        engine = get_database(settings.database_url)
        session = CatalogSession(bind=engine)
        try:
            service = MaintenanceService.from_settings(
                session,
                settings,
                max_notes_per_run=request.max_notes,
                activity_service=activity_service,
                live_traversal=live_traversal,
            )
            report = service.distill(
                text, request.agent, auth.policy, dry_run=request.dry_run
            )
            return MaintenanceReportResponse.model_validate(report.to_dict())
        except MaintenanceNotConfiguredError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except MaintenanceLLMError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        finally:
            session.close()

    @application.post(
        "/api/v1/consolidate",
        response_model=ConsolidationReportResponse,
        dependencies=[Depends(require_any_write)],
    )
    def run_consolidation(  # pyright: ignore[reportUnusedFunction]
        auth: AuthContext = Depends(authenticated),
    ) -> ConsolidationReportResponse:
        """Run the deterministic consolidation pass on demand.

        The nightly pass (daily consistency scan followed by consolidation)
        runs in-process inside the lifespan; this exposes the same pass to
        operators and tests. Propose-only: nothing reaches the vault unless
        the proposals are approved (or the folder policy is auto-write).
        """
        engine = get_database(settings.database_url)
        session = CatalogSession(bind=engine)
        try:
            boundary = VaultBoundary(settings)
            mutations = VaultMutationService.from_settings(
                session,
                settings,
                activity_service=activity_service,
                live_traversal=live_traversal,
            )
            service = ConsolidationService(boundary, session, mutations)
            report = service.run(policy=auth.policy)
        finally:
            session.close()
        logger.info(
            "Consolidation complete: duplicates=%d supersessions=%d "
            "clusters=%d denied=%d skipped=%d proposals=%d",
            report.duplicates,
            report.supersessions,
            report.clusters,
            report.denied,
            report.skipped,
            report.proposals,
        )
        return ConsolidationReportResponse.model_validate(report.to_dict())

    @application.post(
        "/api/v1/surface",
        response_model=SurfaceResponse,
        dependencies=[Depends(require_any_write)],
    )
    def surface_memories(  # pyright: ignore[reportUnusedFunction]
        request: SurfaceRequest,
        auth: AuthContext = Depends(authenticated),
    ) -> SurfaceResponse:
        """Proactive surfacing over HTTP.

        Mirrors the ``surface_proactive`` MCP tool: notes worth the
        caller's attention for *trigger* under the caller's scope,
        honouring per-scope cooldowns and watermarks. The nightly team
        loop calls it with ``trigger="changes"``; agents call it at
        session start.
        """
        boundary = VaultBoundary(settings)

        def can_read(path: str) -> bool:
            return boundary.is_admitted(path) and auth.policy.can_read(path)

        scope = token_scope(
            auth.record.id if auth.record else None,
            agent_principal=auth.record.agent_principal if auth.record else None,
        )

        engine = get_database(settings.database_url)
        session = CatalogSession(bind=engine)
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
            try:
                items = service.surface(
                    scope, trigger=request.trigger, query=request.query
                )
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            return SurfaceResponse(
                trigger=request.trigger,
                items=[
                    SurfaceItem(
                        path=item.path,
                        trigger_kind=item.trigger_kind,
                        evidence=item.evidence,
                    )
                    for item in items
                ],
            )
        finally:
            session.close()

    @application.post(
        "/api/v1/agent/writes",
        response_model=AgentWriteSummary,
        responses=AGENT_WRITE_ERRORS,
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": AgentWriteRequest.model_json_schema()
                    }
                },
            }
        },
    )
    async def create_agent_write(  # pyright: ignore[reportUnusedFunction]
        request: Request, auth: AuthContext = Depends(authenticated)
    ) -> Response:
        response_headers = {"Cache-Control": "no-store"}
        if (
            request.headers.get("content-length", "").isdigit()
            and int(request.headers["content-length"]) > 512 * 1024
        ):
            raise HTTPException(413, "request too large", headers=response_headers)
        raw = bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw) > 512 * 1024:
                raise HTTPException(413, "request too large", headers=response_headers)
        try:
            body = AgentWriteRequest.model_validate(json.loads(raw))
        except (ValueError, TypeError):
            raise HTTPException(
                422, "invalid write request", headers=response_headers
            ) from None
        try:
            path_bytes = len(body.path.encode("utf-8"))
            content_bytes = len(body.content.encode("utf-8"))
        except UnicodeEncodeError:
            raise HTTPException(
                422, "invalid UTF-8 input", headers=response_headers
            ) from None
        if path_bytes > 4096:
            raise HTTPException(413, "path too large", headers=response_headers)
        if content_bytes > 65536:
            raise HTTPException(413, "content too large", headers=response_headers)
        engine = get_database(settings.database_url)
        session = CatalogSession(bind=engine)
        try:
            service = VaultMutationService.from_settings(
                session,
                settings,
                activity_service=activity_service,
                live_traversal=live_traversal,
            )
            boundary = VaultBoundary(settings)
            try:
                identity = boundary.validate_identity(body.path)
            except (VaultPathError, ValueError):
                raise HTTPException(
                    422, "invalid write path", headers=response_headers
                ) from None
            canonical_path = identity.as_posix()
            paths = _mutation_affected_paths(service, canonical_path)
            from harbor_ledger_memory.config import FolderAccess

            policy = AccessPolicy(
                tuple(
                    FolderRule(
                        path=r.path,
                        access=(
                            FolderAccess.PROPOSE_WRITE
                            if r.access == FolderAccess.AUTO_WRITE
                            else r.access
                        ),
                    )
                    for r in auth.policy.rules
                ),
                auth.policy.admin,
                agent_principal=auth.policy.agent_principal,
                agent_private_enabled=auth.policy.agent_private_enabled,
                agent_private_root=auth.policy.agent_private_root,
            )
            _require_mutation_paths_writable(
                AuthContext(auth.record, policy, auth.ui_session), paths
            )
            proposal = service.request(
                canonical_path,
                body.content,
                operation=body.operation,
                policy=policy,
                creator_token_id=auth.record.id if auth.record else None,
            )
            return JSONResponse(
                {
                    "id": proposal.id,
                    "path": proposal.path,
                    "operation": proposal.operation,
                    "status": proposal.status,
                    "requested_at": proposal.requested_at,
                },
                headers=response_headers,
            )
        except VaultWriteDenied as exc:
            raise HTTPException(403, str(exc), headers=response_headers) from exc
        finally:
            session.close()

    @application.get(
        "/api/v1/agent/writes/pending",
        response_model=AgentPendingResponse,
        responses=AGENT_WRITE_ERRORS,
    )
    def agent_pending(  # pyright: ignore[reportUnusedFunction]
        response: Response,
        limit: int = Query(20, ge=1, le=100),
        before_id: int | None = Query(None, ge=1),
        auth: AuthContext = Depends(authenticated),
    ) -> dict[str, object]:
        response.headers["Cache-Control"] = "no-store"
        engine = get_database(settings.database_url)
        session = CatalogSession(bind=engine)
        try:
            query = session.query(
                MemoryWriteProposal.id,
                MemoryWriteProposal.path,
                MemoryWriteProposal.operation,
                MemoryWriteProposal.status,
                MemoryWriteProposal.requested_at,
            ).filter(
                MemoryWriteProposal.status == STATUS_PENDING,
                auth.policy.readable_clause(MemoryWriteProposal.path),
            )
            if before_id is not None:
                query = query.filter(MemoryWriteProposal.id < before_id)
            rows = query.order_by(MemoryWriteProposal.id.desc()).limit(limit + 1).all()
            has_more = len(rows) > limit
            visible = rows[:limit]
            return {
                "proposals": [
                    {
                        "id": row.id,
                        "path": row.path,
                        "operation": row.operation,
                        "status": row.status,
                        "requested_at": row.requested_at,
                    }
                    for row in visible
                ],
                "next_before_id": visible[-1].id if has_more and visible else None,
            }
        finally:
            session.close()

    def resolve_agent_proposal(id: int, auth: AuthContext, approve: bool) -> Response:
        headers = {"Cache-Control": "no-store"}
        if auth.record is None or not auth.record.approve_own_proposals:
            raise HTTPException(403, "proposal approval unavailable", headers=headers)
        engine = get_database(settings.database_url)
        session = CatalogSession(bind=engine)
        try:
            existing = session.get(MemoryWriteProposal, id)
            if (
                existing is None
                or existing.creator_token_id != auth.record.id
                or existing.status != STATUS_PENDING
            ):
                raise HTTPException(404, "proposal unavailable", headers=headers)
            policy = auth.policy
            paths = _mutation_affected_paths(
                VaultMutationService.from_settings(
                    session,
                    settings,
                    activity_service=activity_service,
                    live_traversal=live_traversal,
                ),
                existing.path,
                existing.affected_paths,
            )
            if any(
                not policy.can_read(path) or not policy.can_propose(path)
                for path in paths
            ):
                raise HTTPException(403, "proposal unavailable", headers=headers)
            service = VaultMutationService.from_settings(
                session,
                settings,
                activity_service=activity_service,
                live_traversal=live_traversal,
            )
            proposal = (
                service.approve(id, policy=policy) if approve else service.reject(id)
            )
            return JSONResponse(
                {
                    "id": proposal.id,
                    "path": proposal.path,
                    "operation": proposal.operation,
                    "status": proposal.status,
                    "requested_at": proposal.requested_at,
                },
                headers=headers,
            )
        except (VaultWriteDenied, ValueError):
            raise HTTPException(409, "proposal unavailable", headers=headers) from None
        finally:
            session.close()

    @application.post(
        "/api/v1/agent/writes/{id}/approve",
        response_model=AgentWriteSummary,
        responses=AGENT_WRITE_ERRORS,
    )
    def approve_agent_write(  # pyright: ignore[reportUnusedFunction]
        id: int, auth: AuthContext = Depends(authenticated)
    ) -> Response:
        return resolve_agent_proposal(id, auth, True)

    @application.post(
        "/api/v1/agent/writes/{id}/reject",
        response_model=AgentWriteSummary,
        responses=AGENT_WRITE_ERRORS,
    )
    def reject_agent_write(  # pyright: ignore[reportUnusedFunction]
        id: int, auth: AuthContext = Depends(authenticated)
    ) -> Response:
        return resolve_agent_proposal(id, auth, False)

    @application.get("/api/v1/writes", response_model=WritesListResponse)
    def list_writes(  # pyright: ignore[reportUnusedFunction]
        auth: AuthContext = Depends(authenticated),
    ) -> WritesListResponse:
        """Return pending proposals plus recent terminal records, newest first.

        Terminal records are those with a ``resolved_at``; the transient
        ``applying`` state is never listed.  Ordering is deterministic:
        newest ``requested_at`` first, tie-broken by newest id.  Proposals
        whose path the token cannot read are swept out.
        """
        engine = get_database(settings.database_url)
        session = CatalogSession(bind=engine)
        try:
            pending = (
                session.query(MemoryWriteProposal)
                .filter(MemoryWriteProposal.status == STATUS_PENDING)
                .all()
            )
            recent = (
                session.query(MemoryWriteProposal)
                .filter(MemoryWriteProposal.resolved_at.is_not(None))
                .order_by(MemoryWriteProposal.requested_at.desc())
                .limit(RECENT_RESOLVED_WRITE_LIMIT)
                .all()
            )
            proposals = sorted(
                [*pending, *recent],
                key=lambda proposal: (proposal.requested_at, proposal.id),
                reverse=True,
            )
            return WritesListResponse(
                proposals=[
                    _write_response(proposal)
                    for proposal in proposals
                    if all(
                        auth.policy.can_read(path)
                        for path in (proposal.path, *proposal.affected_paths)
                    )
                ]
            )
        finally:
            session.close()

    @application.post(
        "/api/v1/writes/{id}/approve",
        response_model=WriteProposalResponse,
    )
    def approve_write(  # pyright: ignore[reportUnusedFunction]
        id: int,
        auth: AuthContext = Depends(authenticated),
    ) -> WriteProposalResponse:
        """Approve a pending proposal and apply the vault write."""
        engine = get_database(settings.database_url)
        session = CatalogSession(bind=engine)
        try:
            existing = session.get(MemoryWriteProposal, id)
            if existing is None:
                raise HTTPException(status_code=404, detail="proposal unavailable")
            paths = (existing.path, *existing.affected_paths)
            if any(not auth.policy.can_read(path) for path in paths):
                raise HTTPException(status_code=404, detail="proposal unavailable")
            service = VaultMutationService.from_settings(
                session,
                settings,
                activity_service=activity_service,
                live_traversal=live_traversal,
            )
            _require_mutation_paths_writable(
                auth,
                _mutation_affected_paths(
                    service, existing.path, existing.affected_paths
                ),
            )
            proposal = service.approve(id, policy=auth.policy)
            return _write_response(proposal)
        except VaultWriteDenied as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            session.close()

    @application.post(
        "/api/v1/writes/{id}/reject",
        response_model=WriteProposalResponse,
    )
    def reject_write(  # pyright: ignore[reportUnusedFunction]
        id: int,
        auth: AuthContext = Depends(authenticated),
    ) -> WriteProposalResponse:
        """Reject a pending proposal without touching the vault."""
        engine = get_database(settings.database_url)
        session = CatalogSession(bind=engine)
        try:
            existing = session.get(MemoryWriteProposal, id)
            if existing is None:
                raise HTTPException(status_code=404, detail="proposal unavailable")
            paths = (existing.path, *existing.affected_paths)
            if any(not auth.policy.can_read(path) for path in paths):
                raise HTTPException(status_code=404, detail="proposal unavailable")
            service = VaultMutationService.from_settings(
                session,
                settings,
                activity_service=activity_service,
                live_traversal=live_traversal,
            )
            _require_mutation_paths_writable(
                auth,
                _mutation_affected_paths(
                    service, existing.path, existing.affected_paths
                ),
            )
            proposal = service.reject(id)
            return _write_response(proposal)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            session.close()

    def _token_actor(auth: AuthContext) -> dict[str, str | None] | None:
        if auth.record is not None:
            return {
                "source": "token",
                "name": auth.record.name,
                "agent_principal": auth.record.agent_principal,
            }
        if auth.ui_session is not None:
            return {"source": "Web UI"}
        return None

    @application.get("/api/v1/tokens", dependencies=[Depends(require_admin)])
    def list_tokens() -> list[dict[str, object]]:  # pyright: ignore[reportUnusedFunction]
        return [
            {
                "name": record.name,
                "rules": [rule.model_dump(mode="json") for rule in record.rules],
                "admin": record.admin,
                "approve_own_proposals": record.approve_own_proposals,
                "agent_principal": record.agent_principal,
                "created_at": record.created_at.isoformat(),
            }
            for record in token_service.list()
            if record.active
        ]

    @application.post(
        "/api/v1/tokens",
        status_code=201,
        response_model=None,
        dependencies=[Depends(require_admin)],
    )
    def create_token(  # pyright: ignore[reportUnusedFunction]
        body: TokenCreateBody,
        auth: AuthContext = Depends(require_admin),
    ) -> dict[str, object] | JSONResponse:
        try:
            created = token_service.create(
                body.name,
                body.rules,
                admin=body.admin,
                approve_own_proposals=body.approve_own_proposals,
                agent_principal=body.agent_principal,
                activity=activity_service,
                actor=_token_actor(auth),
            )
        except (DuplicateTokenNameError, InvalidTokenRequestError) as exc:
            status = 409 if isinstance(exc, DuplicateTokenNameError) else 400
            return JSONResponse(status_code=status, content={"detail": str(exc)})
        return {
            "token": created.plaintext,
            "name": created.name,
            "rules": [rule.model_dump(mode="json") for rule in created.rules],
            "admin": created.admin,
            "approve_own_proposals": created.approve_own_proposals,
            "agent_principal": created.agent_principal,
            "created_at": created.record.created_at.isoformat(),
        }

    @application.patch(
        "/api/v1/tokens/{name}",
        response_model=None,
        dependencies=[Depends(require_admin)],
    )
    def update_token(  # pyright: ignore[reportUnusedFunction]
        name: str,
        body: TokenUpdateBody,
        auth: AuthContext = Depends(require_admin),
    ) -> dict[str, object] | JSONResponse:
        try:
            record = token_service.update(
                name,
                rules=body.rules,
                admin=body.admin,
                approve_own_proposals=body.approve_own_proposals,
                agent_principal=body.agent_principal,
                set_agent_principal="agent_principal" in body.model_fields_set,
                activity=activity_service,
                actor=_token_actor(auth),
            )
        except InvalidTokenRequestError as exc:
            return JSONResponse(status_code=400, content={"detail": str(exc)})
        if record is None:
            return JSONResponse(
                status_code=404, content={"detail": f"unknown token name: {name}"}
            )
        return {
            "name": record.name,
            "rules": [rule.model_dump(mode="json") for rule in record.rules],
            "admin": record.admin,
            "approve_own_proposals": record.approve_own_proposals,
            "agent_principal": record.agent_principal,
            "created_at": record.created_at.isoformat(),
        }

    @application.delete(
        "/api/v1/tokens/{name}",
        response_model=None,
        dependencies=[Depends(require_admin)],
    )
    def revoke_token(  # pyright: ignore[reportUnusedFunction]
        name: str,
        auth: AuthContext = Depends(require_admin),
    ) -> dict[str, object] | JSONResponse:
        record = token_service.revoke(
            name, activity=activity_service, actor=_token_actor(auth)
        )
        if record is None:
            return JSONResponse(
                status_code=404, content={"detail": f"unknown token name: {name}"}
            )
        return {"name": name, "revoked": True}

    @application.get("/api/v1/graph", response_model=GraphSnapshotResponse)
    def graph_snapshot(  # pyright: ignore[reportUnusedFunction]
        auth: AuthContext = Depends(authenticated),
    ) -> GraphSnapshotResponse:
        """Return the structural graph snapshot, read-swept by the token."""
        engine = get_database(settings.database_url)
        session = CatalogSession(bind=engine)
        try:
            snapshot = GraphProjectionService(session).snapshot(
                path_filter=auth.policy.can_read
            )
        finally:
            session.close()
        return GraphSnapshotResponse(
            nodes=[
                GraphNodeResponse(
                    path=node.path,
                    title=node.title,
                    isolated=node.isolated,
                    kind=node.kind,
                )
                for node in snapshot.nodes
            ],
            edges=[
                GraphEdgeResponse(
                    id=edge.id,
                    source=edge.source,
                    target=edge.target,
                    edge_type=edge.edge_type,
                    explicit=edge.explicit,
                )
                for edge in snapshot.edges
            ],
            generation=snapshot.generation,
        )

    @application.get("/api/v1/graph/traversal/stream")
    def traversal_stream(  # pyright: ignore[reportUnusedFunction] -- FastAPI registers route decorators.
        auth: AuthContext = Depends(authenticated),
    ) -> StreamingResponse:
        """Stream newly published traversal events visible to this caller.

        The subscription is created only after authentication and has no
        replay source.  Its bounded queue deliberately makes slow clients
        lossy rather than allowing a traversal to accumulate in memory.
        """
        subscription = live_traversal.subscribe()

        def iterator() -> Iterator[str]:
            try:
                while True:
                    try:
                        event = subscription.get(timeout=15)
                    except Empty:
                        yield ": keepalive\n\n"
                        continue
                    if _traversal_event_visible(auth.policy, event):
                        yield (
                            "event: traversal\n"
                            f"data: {json.dumps(asdict(event), ensure_ascii=False)}\n\n"
                        )
            finally:
                subscription.close()

        return StreamingResponse(
            iterator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )

    @application.get("/api/v1/graph/view", response_model=GraphViewResponse)
    def graph_view(  # pyright: ignore[reportUnusedFunction] -- FastAPI registers route decorators.
        level: int = Query(0),
        scope: str | None = Query(None),
        page_size: int = Query(100),
        cursor: str | None = Query(None),
        auth: AuthContext = Depends(authenticated),
    ) -> GraphViewResponse:
        engine = get_database(settings.database_url)
        session = CatalogSession(bind=engine)
        try:
            try:
                view = GraphProjectionService(session).view(
                    level,
                    scope=scope,
                    path_filter=auth.policy.can_read,
                    policy=auth.policy,
                    policy_fingerprint=auth.policy.fingerprint(),
                    cursor=cursor,
                    page_size=page_size,
                    cursor_secret=graph_cursor_secret,
                )
            except GraphHandleError:
                raise HTTPException(
                    status_code=400,
                    detail="graph view handle invalid or expired; restart the view",
                ) from None
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            session.close()
        return GraphViewResponse(
            level=view.level,
            scope=view.scope,
            clusters=[
                GraphClusterResponse(
                    id=cluster.id,
                    label=cluster.label,
                    kind=cluster.kind,
                    type_counts=cluster.type_counts,
                    member_count=cluster.member_count,
                    scope=cluster.scope,
                )
                for cluster in view.clusters
            ],
            edges=[
                GraphClusterEdgeResponse(
                    id=edge.id,
                    source=edge.source,
                    target=edge.target,
                    weight=edge.weight,
                    edge_type=edge.edge_type,
                )
                for edge in view.edges
            ],
            generation=view.generation,
            next_cursor=view.next_cursor,
        )

    @application.post("/api/v1/queries", response_model=QueryResult)
    def query(  # pyright: ignore[reportUnusedFunction]
        request: QueryRequest,
        auth: AuthContext = Depends(authenticated),
    ) -> QueryResult:
        """Execute a transparent memory query, read-swept by the token."""
        engine = get_database(settings.database_url)
        session = CatalogSession(bind=engine)
        try:
            boundary = VaultBoundary(settings)
            service = QueryService(
                session,
                retrieval_settings=settings.retrieval,
                memory_settings=settings.memory,
                vault_path=settings.vault_path,
                path_filter=lambda path: (
                    boundary.is_admitted(path) and auth.policy.can_read(path)
                ),
                graph_cache_key=auth.policy.graph_cache_key(),
                activity_service=activity_service,
                live_traversal=live_traversal,
            )
            scope = _auth_scope(auth)
            try:
                result = service.query(
                    request.model_copy(
                        update={
                            "scope_kind": scope.scope_kind,
                            "scope_id": scope.scope_id,
                        }
                    )
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            session.close()
        kept = [
            memory
            for memory in result.selected_memories
            if auth.policy.can_read(memory.path)
        ]
        if len(kept) != len(result.selected_memories):
            result = result.model_copy(update={"selected_memories": tuple(kept)})
        return result

    @application.get(
        "/api/v1/activity",
        response_model=ActivityHistoryResponse,
    )
    def activity_history(  # pyright: ignore[reportUnusedFunction]
        limit: int = Query(100, ge=1, le=500),
        after_id: int | None = Query(None, ge=0),
        auth: AuthContext = Depends(authenticated),
    ) -> ActivityHistoryResponse:
        """Return persisted activity events within the retention window.

        Retention is ``activity_retention_days`` (30 by default). Events
        whose path-bearing payload fields the token cannot read keep
        their identity: the unreadable paths are redacted in place.
        """
        swept_events: list[ActivityEventResponse] = []
        scope = _auth_scope(auth)
        for event in activity_service.history(limit=limit, after_id=after_id):
            if not _activity_scope_visible(
                scope.scope_kind,
                scope.scope_id,
                event.event_type,
                event.payload,
                admin=auth.policy.admin,
            ):
                continue
            payload = _sweep_activity_payload(
                auth.policy, event.event_type, event.payload
            )
            swept_events.append(_activity_response(event, payload))
        return ActivityHistoryResponse(events=swept_events)

    @application.get("/api/v1/activity/stream")
    async def activity_stream(  # pyright: ignore[reportUnusedFunction]
        after_id: int | None = Query(None, ge=0),
        auth: AuthContext = Depends(authenticated),
    ) -> StreamingResponse:
        """Replay recent activity and then stream newly committed events.

        Unreadable events are swept before serialization, and
        ``token_created`` rules are swept to readable paths, so the stream
        leaks no path the token cannot read.
        """

        async def swept_stream() -> AsyncGenerator[str, None]:
            scope = _auth_scope(auth)
            async for frame in activity_service.stream(after_id=after_id):
                if auth.ui_session and not ui_session_service.is_valid(auth.ui_session):
                    return
                swept = _swept_sse_frame(
                    auth.policy, frame, (scope.scope_kind, scope.scope_id)
                )
                if swept is not None:
                    yield swept

        return StreamingResponse(
            swept_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @application.get(
        "/api/v1/traces/{trace_id}",
        response_model=TraceReplayResponse,
    )
    def get_trace(  # pyright: ignore[reportUnusedFunction]
        trace_id: str,
        auth: AuthContext = Depends(authenticated),
    ) -> TraceReplayResponse:
        """Retrieve a stored query trace for replay.

        Selections and activation visits whose path (or the visit's
        ``via_path`` edge endpoint) the token cannot read are swept out, so
        the replay leaks no unreadable path.
        """
        engine = get_database(settings.database_url)
        session = CatalogSession(bind=engine)
        try:
            trace = (
                session.query(QueryTrace)
                .options(
                    joinedload(QueryTrace.visits),
                    joinedload(QueryTrace.selections),
                )
                .filter(QueryTrace.trace_uuid == trace_id)
                .first()
            )
            if trace is None:
                raise HTTPException(
                    status_code=404, detail=f"Trace {trace_id} not found"
                )
            scope = _auth_scope(auth)
            if trace.scope_kind != scope.scope_kind or trace.scope_id != scope.scope_id:
                raise HTTPException(
                    status_code=404, detail=f"Trace {trace_id} not found"
                )

            boundary = VaultBoundary(settings)
            return TraceReplayResponse(
                trace_id=trace.trace_uuid,
                query=trace.query,
                selected_paths=[
                    TraceSelectionResponse(
                        path=sel.path,
                        rank=sel.rank,
                        retrieval_score=sel.retrieval_score,
                        activation_score=sel.activation_score,
                    )
                    for sel in trace.selections
                    if boundary.is_admitted(sel.path) and auth.policy.can_read(sel.path)
                ],
                activation_graph=[
                    TraceVisitResponse(
                        path=visit.path,
                        activation_score=visit.activation_score,
                        hop=visit.hop,
                        via_path=visit.via_path,
                        edge_type=visit.edge_type,
                    )
                    for visit in trace.visits
                    if boundary.is_admitted(visit.path)
                    and auth.policy.can_read(visit.path)
                    and (visit.via_path is None or auth.policy.can_read(visit.via_path))
                ],
                created_at=trace.created_at,
            )
        finally:
            session.close()

    @application.post(
        "/api/v1/feedback",
    )
    def feedback(  # pyright: ignore[reportUnusedFunction]
        request: FeedbackRequest,
        auth: AuthContext = Depends(require_any_write),
    ) -> FeedbackResponse:
        """Record explicit feedback without changing ranking weights."""
        engine = get_database(settings.database_url)
        session = CatalogSession(bind=engine)
        try:
            boundary = VaultBoundary(settings)
            scope = _auth_scope(auth)
            marks = MemoryMarkService(session)
            try:
                if not request.relevant_paths and not request.irrelevant_paths:
                    raise ValueError("feedback must include at least one path")
                marks.validate_trace(scope, request.trace_id)
                recorded = 0
                for path in request.relevant_paths or ():
                    marks.create_mark(
                        scope,
                        request.trace_id,
                        path,
                        "relevant",
                        lambda value: (
                            boundary.is_admitted(value) and auth.policy.can_read(value)
                        ),
                    )
                    recorded += 1
                for path in request.irrelevant_paths or ():
                    marks.create_mark(
                        scope,
                        request.trace_id,
                        path,
                        "irrelevant",
                        lambda value: (
                            boundary.is_admitted(value) and auth.policy.can_read(value)
                        ),
                    )
                    recorded += 1
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            session.commit()
            return FeedbackResponse(
                applied=True, adjustments_count=0, recorded_count=recorded
            )
        finally:
            session.close()

    @application.get("/api/v1/marks")
    def marks_list(auth: AuthContext = Depends(authenticated)) -> list[dict[str, Any]]:
        engine = get_database(settings.database_url)
        session = CatalogSession(bind=engine)
        try:
            scope = _auth_scope(auth)
            boundary = VaultBoundary(settings)
            marks = MemoryMarkService(session).list_marks(
                scope,
                lambda path: boundary.is_admitted(path) and auth.policy.can_read(path),
            )
            return [
                {
                    "scope_kind": mark.scope_kind,
                    "scope_id": mark.scope_id,
                    "trace_id": mark.trace_uuid,
                    "path": mark.path,
                    "kind": mark.kind,
                    "created_at": mark.created_at,
                    "expires_at": mark.expires_at,
                }
                for mark in marks
            ]
        finally:
            session.close()

    @application.post("/api/v1/marks/pin")
    def mark_pin(  # pyright: ignore[reportUnusedFunction]
        request: MemoryMarkRequest,
        auth: AuthContext = Depends(require_any_write),
    ) -> dict[str, Any]:
        engine = get_database(settings.database_url)
        session = CatalogSession(bind=engine)
        try:
            scope = _auth_scope(auth)
            boundary = VaultBoundary(settings)
            expires = (
                datetime.fromisoformat(request.expires_at)
                if request.expires_at
                else None
            )
            mark = MemoryMarkService(session).create_mark(
                scope,
                request.trace_id,
                request.path,
                "pin",
                lambda path: boundary.is_admitted(path) and auth.policy.can_read(path),
                expires_at=expires,
            )
            session.commit()
            return {"recorded": True, "path": mark.path, "kind": mark.kind}
        except ValueError as exc:
            session.rollback()
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            session.close()

    @application.post("/api/v1/marks/reset")
    def marks_reset(  # pyright: ignore[reportUnusedFunction]
        auth: AuthContext = Depends(require_any_write),
    ) -> dict[str, Any]:
        engine = get_database(settings.database_url)
        session = CatalogSession(bind=engine)
        try:
            scope = _auth_scope(auth)
            boundary = VaultBoundary(settings)
            count = MemoryMarkService(session).reset(
                scope,
                lambda path: boundary.is_admitted(path) and auth.policy.can_read(path),
            )
            session.commit()
            return {"reset_count": count}
        finally:
            session.close()

    @application.get("/api/v1/marks/status")
    def marks_status(  # pyright: ignore[reportUnusedFunction]
        auth: AuthContext = Depends(authenticated),
    ) -> dict[str, Any]:
        marks = marks_list(auth)
        return {
            "count": len(marks),
            "scope_kind": marks[0]["scope_kind"] if marks else None,
        }

    @application.get(
        "/api/v1/cache-status",
        response_model=CacheStatusResponse,
        dependencies=[Depends(authenticated)],
    )
    def cache_status() -> CacheStatusResponse:  # pyright: ignore[reportUnusedFunction]
        engine = get_database(settings.database_url)
        session = CatalogSession(bind=engine)
        try:
            memory = MemoryService(session, settings.memory)
            candidates = memory.cache_candidates()
        finally:
            session.close()
        return CacheStatusResponse(
            entry_count=len(candidates),
            capacity=settings.memory.short_term_capacity,
            ttl_days=settings.memory.short_term_ttl_days,
            max_boost=settings.memory.short_term_max_boost,
        )

    @application.get("/status")
    def status_page(request: Request) -> HTMLResponse:  # pyright: ignore[reportUnusedFunction]
        _require_ui_page(request)
        boundary = VaultBoundary(settings)
        engine = get_database(settings.database_url)
        session = CatalogSession(bind=engine)
        try:
            catalog_status = CatalogStatusService(
                session, path_filter=boundary.is_admitted
            ).read()
        finally:
            session.close()

        memory_engine = create_database(settings.database_url)
        memory_session = CatalogSession(bind=memory_engine)
        try:
            memory = MemoryService(memory_session, settings.memory)
            candidates = memory.cache_candidates()
            cache_status = {
                "entry_count": len(candidates),
                "capacity": settings.memory.short_term_capacity,
                "ttl_days": settings.memory.short_term_ttl_days,
                "max_boost": settings.memory.short_term_max_boost,
            }
        except Exception:
            cache_status = {"error": "Unavailable"}
        finally:
            memory_session.close()
            memory_engine.dispose()

        return HTMLResponse(
            jinja_env.get_template("status.html").render(
                status=catalog_status,
                cache_status=cache_status,
                vault_scope=settings.index_root.as_posix(),
                effective_read_scope=settings.effective_read_scope,
            )
        )

    @application.get("/query")
    async def query_page(  # pyright: ignore[reportUnusedFunction]
        request: Request,
        q: str = "",
        project: str = "",
        results: dict[str, object] | None = None,
    ) -> Response:
        _require_ui_page(request)
        return HTMLResponse(
            jinja_env.get_template("query.html").render(
                q=q, project=project, results=results
            )
        )

    @application.get("/settings")
    def settings_page(request: Request) -> HTMLResponse:  # pyright: ignore[reportUnusedFunction]
        _require_ui_page(request)
        return HTMLResponse(
            jinja_env.get_template("settings.html").render(
                settings=config_payload(settings)
            )
        )

    @application.get("/api/v1/settings", response_model=SettingsResponse)
    def read_settings(  # pyright: ignore[reportUnusedFunction]
        auth: AuthContext = Depends(authenticated),
    ) -> SettingsResponse:
        return settings_response(auth.policy)

    def _merge_display_settings(updates: dict[str, Any]) -> Settings:
        """Merge an admin update over the live settings for validation.

        ``model_dump`` always carries the current ``secure_folder``, so an
        ``index_root`` change would leave it outside the new root and fail
        validation.  When the caller is not updating ``secure_folder`` and
        the inherited value no longer sits inside the new index root, drop
        it so the model validator re-derives it from the new root.
        """
        merged = settings.model_dump(mode="json") | updates
        secure = merged.get("secure_folder")
        if secure is not None and "secure_folder" not in updates:
            root = PurePosixPath(str(merged.get("index_root", ".")))
            if not PurePosixPath(str(secure)).is_relative_to(root):
                merged.pop("secure_folder")
        return Settings.model_validate(merged)

    @application.put(
        "/api/v1/settings",
        response_model=SettingsUpdateResponse,
        dependencies=[Depends(require_admin)],
    )
    @application.post(
        "/api/v1/settings",
        response_model=SettingsUpdateResponse,
        dependencies=[Depends(require_admin)],
    )
    def update_settings(  # pyright: ignore[reportUnusedFunction]
        request: SettingsUpdateRequest,
    ) -> SettingsUpdateResponse:  # pyright: ignore[reportUnusedFunction]
        nonlocal display_settings
        updates = request.model_dump(exclude_none=True, mode="json")
        memory_updates = {
            key: updates.pop(key)
            for key in ("daily_consistency_scan_hours", "daily_consistency_scan_time")
            if key in updates
        }
        if memory_updates:
            updates["memory"] = settings.memory.model_dump(mode="json") | memory_updates
        if not updates:
            raise HTTPException(status_code=400, detail="no settings supplied")
        if request.folder_rules is not None:
            with folder_rules_settings_lock:
                snapshot = token_service.snapshot_active_rules()
                token_service.replace_active_rules(request.folder_rules)
                try:
                    update_persistent_config(updates)
                except Exception:
                    try:
                        token_service.restore_active_rules(snapshot)
                    except Exception as compensation_error:
                        raise RuntimeError(
                            "config persistence failed and "
                            "token-rule restoration failed"
                        ) from compensation_error
                    raise
                display_settings = _merge_display_settings(updates)
        else:
            update_persistent_config(updates)
            display_settings = _merge_display_settings(updates)
        # Keep other operational settings immutable until restart; token rules
        # above are updated immediately for both REST and MCP authentication.
        restart_required = any(key != "folder_rules" for key in updates)
        activity_service.record(
            "config",
            {
                "changed_keys": sorted(updates),
                "restart_required": restart_required,
            },
        )
        return SettingsUpdateResponse(
            saved=True,
            restart_required=restart_required,
            message=(
                "Settings saved. Restart the service to apply them."
                if restart_required
                else "Settings saved. Folder rules apply immediately."
            ),
            settings=settings_response(),
        )

    @application.post("/query")
    async def query_submit(  # pyright: ignore[reportUnusedFunction]
        request: Request,
        response: Response,
        q: str = Form(...),
        project: str = Form(""),
        token: str = Form(""),
    ) -> Response:
        """Render the form's results swept to the caller's read policy.

        Browser forms cannot set headers, so the bearer token travels in the
        plain ``token`` form field; the Authorization header is a fallback for
        programmatic callers. A missing or invalid token is a 401 like the
        other REST surfaces — the unauthenticated internal bypass is gone.
        """
        _require_ui_page(request)
        candidate = token.strip() or extract_bearer_header(request) or ""
        if candidate and not application.state.api_enabled:
            raise TokenAuthError(
                403,
                {"detail": "REST API disabled", "api_enabled": False},
            )
        record = token_service.verify(candidate)
        internal_token = None
        if record is None and not candidate:
            auth = await authenticated(request, response)
            policy = auth.policy
            internal_token = hlm_internal_request.set(True)
        else:
            if record is None:
                raise TokenAuthError(
                    401, {"detail": "authentication required", "token_required": True}
                )
            policy = AccessPolicy(
                record.rules,
                record.admin,
                agent_principal=record.agent_principal,
                agent_private_enabled=settings.agent_private_enabled,
                agent_private_root=settings.index_root / "AgentPrivate",
            )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=application), base_url="http://test"
        ) as client:
            resp = await client.post(
                "/api/v1/queries",
                json={"query": q, "active_project": project or None},
                headers={"Authorization": f"Bearer {candidate}"},
            )
        if internal_token is not None:
            hlm_internal_request.reset(internal_token)
        if resp.status_code != 200:
            return Response(
                status_code=resp.status_code,
                content=resp.content,
                media_type=resp.headers.get("content-type"),
            )
        results = resp.json()
        results["selected_memories"] = [
            _sweep_memory_reasons(policy, memory)
            for memory in results["selected_memories"]
            if policy.can_read(memory["path"])
        ]
        return HTMLResponse(
            jinja_env.get_template("query.html").render(
                q=q, project=project, results=results
            )
        )

    def _get_current_version() -> str:
        return _package_version()

    def _check_update_available() -> tuple[bool, str]:
        """Return (update_available, latest_version)."""
        try:
            subprocess.run(
                ["git", "fetch"],
                check=True,
                capture_output=True,
                timeout=15,
            )
            local = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                capture_output=True,
                text=True,
                timeout=5,
            ).stdout.strip()
            remote = subprocess.run(
                ["git", "rev-parse", "origin/main"],
                capture_output=True,
                text=True,
                timeout=5,
            ).stdout.strip()
            # Both empty means no remote tracking
            if not local or not remote:
                return False, _get_current_version()
            return local != remote, remote[:8] if remote else _get_current_version()
        except (
            subprocess.CalledProcessError,
            subprocess.TimeoutExpired,
            FileNotFoundError,
        ):
            return False, _get_current_version()

    @application.get(
        "/api/v1/update-status",
        response_model=UpdateStatusResponse,
        dependencies=[Depends(authenticated)],
    )
    def update_status() -> UpdateStatusResponse:  # pyright: ignore[reportUnusedFunction]
        current = _get_current_version()
        update_available, latest = _check_update_available()
        return UpdateStatusResponse(
            current_version=current,
            latest_version=latest,
            update_available=update_available,
        )

    @application.post(
        "/api/v1/update",
        response_model=UpdateResponse,
        dependencies=[Depends(require_admin)],
    )
    def trigger_update() -> UpdateResponse:  # pyright: ignore[reportUnusedFunction]
        try:
            subprocess.run(["git", "pull"], check=True, capture_output=True, timeout=30)
            subprocess.run(
                [sys.executable, "-m", "pip", "install", "--force-reinstall", "."],
                check=True,
                capture_output=True,
                timeout=60,
            )
            return UpdateResponse(success=True, message="Update applied successfully.")
        except subprocess.CalledProcessError as e:
            return UpdateResponse(
                success=False,
                message=f"Update failed: {e.stderr.decode() if e.stderr else str(e)}",
            )
        except subprocess.TimeoutExpired:
            return UpdateResponse(success=False, message="Update timed out.")
        except FileNotFoundError:
            return UpdateResponse(success=False, message="git not found in PATH.")

    return application


def _loopback_origin(host: str, port: int) -> str:
    display_host = f"[{host}]" if ":" in host and not host.startswith("[") else host
    return f"http://{display_host}:{port}"


__all__ = [
    "CacheStatusResponse",
    "ActivityEventResponse",
    "ActivityHistoryResponse",
    "GraphEdgeResponse",
    "GraphNodeResponse",
    "GraphSnapshotResponse",
    "HealthResponse",
    "McpHealthResponse",
    "QueryResult",
    "StatusResponse",
    "ScanResponse",
    "SettingsResponse",
    "SettingsUpdateRequest",
    "SettingsUpdateResponse",
    "TokenCreateBody",
    "TraceReplayResponse",
    "TraceSelectionResponse",
    "TraceVisitResponse",
    "UpdateResponse",
    "UpdateStatusResponse",
    "WriteProposalResponse",
    "WriteRequest",
    "WritesListResponse",
    "create_app",
]


def _activity_response(
    event: ActivityMessage, payload: Mapping[str, Any]
) -> ActivityEventResponse:
    envelope = event.as_dict()
    if payload is not event.payload:
        envelope["payload"] = dict(payload)
    return ActivityEventResponse.model_validate(envelope)


_REDACTED_PATH = "[[REDACTED]]"


def _redact_unreadable_paths(
    policy: AccessPolicy, payload: Mapping[str, Any]
) -> Mapping[str, Any]:
    """Replace unreadable path fields in place with a redaction marker.

    Returns the same object when every path is readable, so callers keep
    an identity fast path.  Covers the top-level ``path`` field, every
    path-list field emitted by audit events (``affected_paths``,
    ``created_paths``, ``added_paths``, ``changed_paths``,
    ``deleted_paths``, ``topology_paths``, ``graph_refs``,
    ``selected_paths``, ``paths``), and the ``source``/``target``
    endpoints of each ``graph_path`` edge segment.  Non-path string
    lists (``changed_keys``) are deliberately left alone.

    Redaction keeps the event's identity: a scoped token should still
    learn that something happened ("a write was reconciled [path
    hidden]") rather than receive silence.
    """
    redacted: dict[str, Any] | None = None

    def marked() -> dict[str, Any]:
        nonlocal redacted
        if redacted is None:
            redacted = dict(payload)
        return redacted

    path = payload.get("path")
    if isinstance(path, str) and not policy.can_read(path):
        marked()["path"] = _REDACTED_PATH
    for field in (
        "affected_paths",
        "added_paths",
        "changed_paths",
        "created_paths",
        "deleted_paths",
        "topology_paths",
        "graph_refs",
        "selected_paths",
        "paths",
    ):
        refs = payload.get(field)
        if isinstance(refs, Sequence) and not isinstance(refs, str):
            typed_refs = cast(Sequence[object], refs)
            swept: list[Any] | None = None
            for index, ref in enumerate(typed_refs):
                if isinstance(ref, str) and not policy.can_read(ref):
                    if swept is None:
                        swept = list(typed_refs)
                        marked()[field] = swept
                    swept[index] = _REDACTED_PATH
    graph_path = payload.get("graph_path")
    if isinstance(graph_path, Sequence) and not isinstance(graph_path, str):
        typed_segments = cast(Sequence[object], graph_path)
        swept_segments: list[Any] | None = None
        for index, segment in enumerate(typed_segments):
            if not isinstance(segment, Mapping):
                continue
            endpoints = cast(Mapping[str, Any], segment)
            swept_segment: dict[str, Any] | None = None
            for endpoint in ("source", "target"):
                value = endpoints.get(endpoint)
                if isinstance(value, str) and not policy.can_read(value):
                    if swept_segments is None:
                        swept_segments = list(typed_segments)
                        marked()["graph_path"] = swept_segments
                    if swept_segment is None:
                        swept_segment = dict(endpoints)
                        swept_segments[index] = swept_segment
                    swept_segment[endpoint] = _REDACTED_PATH
    return payload if redacted is None else redacted


def _traversal_event_visible(policy: AccessPolicy, event: TraversalEvent) -> bool:
    """Require read access to every vault path carried by a traversal event."""
    return all(
        path is None or policy.can_read(path)
        for path in (event.node_path, event.source_path, event.target_path)
    )


def _sweep_activity_payload(
    policy: AccessPolicy, event_type: str, payload: Mapping[str, Any]
) -> Mapping[str, Any]:
    """Redact token details for non-admins and unreadable paths in place."""
    if not policy.admin and event_type in (
        "token_created",
        "token_updated",
        "token_revoked",
    ):
        return {"redacted": True}
    payload = _redact_unreadable_paths(policy, payload)
    if event_type not in ("token_created", "token_updated"):
        return payload
    raw_rules = payload.get("rules")
    if not isinstance(raw_rules, list):
        return payload
    swept_rules: list[Any] = []
    for rule in cast("list[Any]", raw_rules):
        if isinstance(rule, Mapping):
            path = cast(Mapping[str, Any], rule).get("path")
            if isinstance(path, str) and not policy.can_read(path):
                continue
        swept_rules.append(rule)
    if swept_rules == raw_rules:
        return payload
    return {**payload, "rules": swept_rules}


def _activity_scope_visible(
    scope_kind: str,
    scope_id: str,
    event_type: str,
    payload: Mapping[str, Any],
    *,
    admin: bool = False,
) -> bool:
    """Query activity is visible only to its exact authenticated scope."""
    if event_type == "memory_access":
        return admin or (
            payload.get("scope_kind") == scope_kind
            and payload.get("scope_id") == scope_id
        )
    if event_type != "query":
        return True
    if "trace_id" not in payload:
        return True
    return (
        payload.get("scope_kind") == scope_kind and payload.get("scope_id") == scope_id
    )


def _sweep_memory_reasons(
    policy: AccessPolicy, memory: dict[str, Any]
) -> dict[str, Any]:
    """Drop hop reasons whose activation source the token cannot read.

    The note itself passed the path sweep; only the ``via_path`` endpoint
    embedded in hop-based reasons can still leak an unreadable path.
    """
    raw_reasons = memory.get("reasons")
    if not isinstance(raw_reasons, list):
        return memory
    reasons = cast("list[Any]", raw_reasons)
    swept: list[Any] = [
        reason
        for reason in reasons
        if not isinstance(reason, str) or _hop_reason_readable(policy, reason)
    ]
    return {**memory, "reasons": swept}


def _hop_reason_readable(policy: AccessPolicy, reason: str) -> bool:
    """True when a reason names no unreadable activation source."""
    if reason.startswith("One hop from "):
        return policy.can_read(reason.removeprefix("One hop from "))
    if reason.startswith("Activated from "):
        via = reason.removeprefix("Activated from ").split(" at ", 1)[0]
        return policy.can_read(via)
    return True


def _swept_sse_frame(
    policy: AccessPolicy,
    frame: str,
    scope: tuple[str, str] | None = None,
) -> str | None:
    """Sweep one SSE frame to the token's readable paths."""
    lines = frame.splitlines()
    for index, line in enumerate(lines):
        if not line.startswith("data: "):
            continue
        data = json.loads(line.removeprefix("data: "))
        if not isinstance(data, Mapping):
            return frame
        envelope = cast(Mapping[str, Any], data)
        payload = envelope.get("payload")
        if not isinstance(payload, Mapping):
            return frame
        if scope is not None and not _activity_scope_visible(
            scope[0],
            scope[1],
            str(envelope.get("event_type", "")),
            cast(Mapping[str, Any], payload),
            admin=policy.admin,
        ):
            return None
        swept = _sweep_activity_payload(
            policy,
            str(envelope.get("event_type", "")),
            cast(Mapping[str, Any], payload),
        )
        if swept is payload:
            return frame
        rebuilt = cast("dict[str, Any]", data)
        rebuilt["payload"] = dict(swept)
        lines[index] = "data: " + json.dumps(
            rebuilt, ensure_ascii=False, sort_keys=True
        )
        return "\n".join(lines) + "\n"
    return frame


def _write_response(proposal: MemoryWriteProposal) -> WriteProposalResponse:
    return WriteProposalResponse(
        id=proposal.id,
        path=proposal.path,
        content=proposal.content,
        operation=proposal.operation,
        status=proposal.status,
        rule_access=proposal.rule_access,
        requested_at=proposal.requested_at,
        resolved_at=proposal.resolved_at,
        failure_reason=proposal.failure_reason,
        affected_paths=proposal.affected_paths,
        created_paths=proposal.created_paths,
        creator_token_id=proposal.creator_token_id,
        base_hash=proposal.expected_source_hash,
        diff=proposal.base_diff,
        proposal_data=proposal.proposal_data,
    )


def _auth_scope(auth: AuthContext):
    return token_scope(
        auth.record.id if auth.record else None,
        auth.ui_session,
        agent_principal=auth.record.agent_principal if auth.record else None,
    )


def _mutation_affected_paths(
    service: VaultMutationService,
    path: str,
    stored_paths: Sequence[str] = (),
) -> tuple[PurePosixPath, ...]:
    """Return current and persisted identities covered by a mutation."""
    identity = service.validate_path(path)
    paths = list(service.affected_paths(identity))
    for stored in stored_paths:
        candidate = PurePosixPath(stored)
        if candidate not in paths:
            paths.append(candidate)
    return tuple(paths)


def _require_mutation_paths_writable(
    auth: AuthContext, paths: Sequence[PurePosixPath]
) -> None:
    """Preflight every path a mutation may create or touch."""
    denied = False
    for path in paths:
        if not auth.policy.can_propose(path):
            denied = True
    if denied:
        # Missing parents must still be checked above, while the denial shown
        # to the caller remains the requested target path.
        require_writable(auth, paths[-1].as_posix())


def _scan_activity_payload(result: object) -> dict[str, object]:
    return {
        "files_indexed": int(getattr(result, "files_indexed", 0)),
        "broken_links": int(getattr(result, "broken_links", 0)),
        "ambiguous_links": int(getattr(result, "ambiguous_links", 0)),
        "diagnostics": len(getattr(result, "diagnostics", ())),
    }
