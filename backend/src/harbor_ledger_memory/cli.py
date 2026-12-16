# Author: Idriz Haxhimolla — https://github.com/Idriz-hax
"""Vault-scope CLI commands and local application management."""

from __future__ import annotations

import getpass
import io
import ipaddress
import json
import os
import sys
import tempfile
from collections.abc import Generator, Sequence
from contextlib import contextmanager, redirect_stderr
from importlib.resources import files
from pathlib import Path, PurePosixPath
from typing import Any, Literal, cast
from urllib.parse import urlparse

import typer
from argon2 import PasswordHasher
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from harbor_ledger_memory.api.app import create_app
from harbor_ledger_memory.catalog.database import CatalogSession, create_database
from harbor_ledger_memory.catalog.models import Note
from harbor_ledger_memory.config import (
    ApiSettings,
    FolderAccess,
    FolderRule,
    Settings,
    config_path,
    config_payload,
    read_persistent_config,
    update_persistent_config,
)
from harbor_ledger_memory.domain.retrieval import QueryRequest
from harbor_ledger_memory.graph.builder import GraphBuilder
from harbor_ledger_memory.migrate import upgrade_to_head
from harbor_ledger_memory.services.activity import ActivityService
from harbor_ledger_memory.services.consolidation import ConsolidationService
from harbor_ledger_memory.services.doctor import run_doctor
from harbor_ledger_memory.services.maintenance import (
    MaintenanceLLMError,
    MaintenanceNotConfiguredError,
    MaintenanceReport,
    MaintenanceService,
)
from harbor_ledger_memory.services.memory_marks import (
    MemoryMarkScope,
    MemoryMarkService,
)
from harbor_ledger_memory.services.query import QueryService
from harbor_ledger_memory.services.scan import ScanService
from harbor_ledger_memory.services.search import SearchService
from harbor_ledger_memory.services.secure_storage import (
    SecretStoreError,
    SecretStoreService,
    default_key_path,
    write_key_file,
)
from harbor_ledger_memory.services.status import (
    CatalogStatusService,
    canonical_status_payload,
)
from harbor_ledger_memory.services.temporal import NoteHistoryService
from harbor_ledger_memory.services.tokens import (
    InvalidTokenRequestError,
    TokenService,
)
from harbor_ledger_memory.services.validation import ValidationService
from harbor_ledger_memory.services.vault_mutations import VaultMutationService
from harbor_ledger_memory.setup import SetupError
from harbor_ledger_memory.setup import setup as run_setup
from harbor_ledger_memory.vault.boundary import VaultBoundary, VaultPathError
from harbor_ledger_memory.watcher import VaultWatchService

app = typer.Typer(
    name="hlm",
    help=(
        "Commands for the configured Obsidian vault scope and local "
        "application management."
    ),
    no_args_is_help=True,
)
config_app = typer.Typer(name="config", help="Manage local application settings.")
app.add_typer(config_app, name="config")
token_app = typer.Typer(
    name="token", help="Create, update, list, and revoke API tokens."
)
app.add_typer(token_app, name="token")
marks_app = typer.Typer(name="marks", help="Manage scoped explicit memory marks.")
app.add_typer(marks_app, name="marks")
demo_app = typer.Typer(name="demo", help="Run isolated feature demonstrations.")
app.add_typer(demo_app, name="demo")
secret_app = typer.Typer(
    name="secret",
    help="Encrypted secure storage for passwords, API keys, and tokens.",
)
app.add_typer(secret_app, name="secret")


@demo_app.command("agent-private")
def demo_agent_private() -> None:
    """Demonstrate shared and principal-private note access in an isolated fixture."""
    from fastapi.testclient import TestClient

    try:
        with tempfile.TemporaryDirectory(prefix="hlm-agent-private-demo-") as root:
            base = Path(root)
            vault = base / "vault"
            vault.mkdir()
            (vault / "shared.md").write_text("shared demo note", encoding="utf-8")
            for principal in ("agent-a", "agent-b"):
                private = vault / "AgentPrivate" / principal
                private.mkdir(parents=True)
                (private / "note.md").write_text(
                    f"private note for {principal}", encoding="utf-8"
                )
            settings = Settings(
                vault_path=vault,
                index_root=PurePosixPath("."),
                database_url=f"sqlite:///{base / 'demo.db'}",
                api=ApiSettings(enabled=True),
                agent_private_enabled=True,
            )
            tokens = TokenService(settings.database_url)
            try:
                token_a = tokens.create(
                    "demo-agent-a", [], agent_principal="agent-a"
                ).plaintext
                token_b = tokens.create(
                    "demo-agent-b", [], agent_principal="agent-b"
                ).plaintext
            finally:
                tokens.close()

            def request(application: Any, token: str, path: str) -> int:
                with TestClient(application) as client:
                    return client.get(
                        "/api/v1/notes/content",
                        params={"path": path},
                        headers={"Authorization": f"Bearer {token}"},
                    ).status_code

            enabled = create_app(settings)
            checks = [
                ("agent-a reads shared", request(enabled, token_a, "shared.md"), 200),
                ("agent-b reads shared", request(enabled, token_b, "shared.md"), 200),
                (
                    "agent-a reads own note",
                    request(enabled, token_a, "AgentPrivate/agent-a/note.md"),
                    200,
                ),
                (
                    "agent-a cannot read agent-b note",
                    request(enabled, token_a, "AgentPrivate/agent-b/note.md"),
                    404,
                ),
                (
                    "agent-b reads own note",
                    request(enabled, token_b, "AgentPrivate/agent-b/note.md"),
                    200,
                ),
                (
                    "agent-b cannot read agent-a note",
                    request(enabled, token_b, "AgentPrivate/agent-a/note.md"),
                    404,
                ),
            ]
            disabled_settings = settings.model_copy(
                update={"agent_private_enabled": False}
            )
            disabled = create_app(disabled_settings)
            checks.extend(
                [
                    (
                        "disabled feature blocks agent-a private note",
                        request(disabled, token_a, "AgentPrivate/agent-a/note.md"),
                        404,
                    ),
                    (
                        "disabled feature blocks agent-b private note",
                        request(disabled, token_b, "AgentPrivate/agent-b/note.md"),
                        404,
                    ),
                ]
            )
            for label, actual, expected in checks:
                if actual != expected:
                    raise RuntimeError(
                        f"{label}: expected HTTP {expected}, got {actual}"
                    )
                typer.echo(f"PASS {label}")
    except Exception as exc:
        typer.echo(f"Agent-private demo failed: {exc}", err=True)
        raise typer.Exit(code=1) from exc


@app.command("setup")
def setup_command() -> None:
    """Interactively configure local HLM features."""
    try:
        run_setup()
    except SetupError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1) from exc


def sync_opencode_skill() -> None:
    """Synchronize the bundled OpenCode skill into the user's config."""
    bundled = files("harbor_ledger_memory").joinpath(
        "skills", "harbor-ledger-memory", "SKILL.md"
    )
    content = bundled.read_bytes()
    target = Path.home() / ".config/opencode/skills/harbor-ledger-memory/SKILL.md"
    if target.is_file() and target.read_bytes() == content:
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.tmp")
    temporary.write_bytes(content)
    temporary.replace(target)


@app.callback()
def cli_options(
    ctx: typer.Context,
    vault_path: str | None = typer.Option(
        None, "--vault-path", help="Override the configured vault directory."
    ),
    index_root: str | None = typer.Option(
        None, "--index-root", help="Override the configured vault-relative root."
    ),
    folder_rules: str | None = typer.Option(
        None, "--folder-rules", help="Override folder rules with a JSON array."
    ),
    embedding_model: str | None = typer.Option(
        None, "--embedding-model", help="Override the configured embedding model."
    ),
) -> None:
    """Apply one-shot CLI configuration overrides before a command runs."""
    if ctx.invoked_subcommand != "doctor" and "doctor" not in sys.argv:
        try:
            sync_opencode_skill()
        except OSError as exc:
            typer.echo(
                f"Warning: could not synchronize OpenCode skill: {exc}", err=True
            )
    overrides = {
        "HLM_VAULT_PATH": vault_path,
        "HLM_INDEX_ROOT": index_root,
        "HLM_FOLDER_RULES": folder_rules,
        "HLM_EMBEDDING_MODEL": embedding_model,
    }
    for name, value in overrides.items():
        if value is not None:
            os.environ[name] = value


@contextmanager
def _catalog(settings: Settings) -> Generator[Session, None, None]:
    engine = create_database(settings.database_url)
    with redirect_stderr(io.StringIO()):
        upgrade_to_head(settings.database_url)
    session = CatalogSession(bind=engine)
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def _load_settings() -> Settings:
    try:
        return Settings.load()
    except (ValidationError, ValueError) as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1) from exc


def _emit(value: Any, as_json: bool) -> None:
    if as_json:
        typer.echo(json.dumps(value, ensure_ascii=False, sort_keys=True))
        return
    if isinstance(value, list):
        for item in cast(list[object], value):
            typer.echo(str(item))
        return
    for key, item in cast(dict[str, object], value).items():
        typer.echo(f"{key}: {item}")


def _token_service(settings: Settings) -> TokenService:
    return TokenService(settings.database_url)


RULE_LEVELS: tuple[str, ...] = (
    FolderAccess.NONE.value,
    FolderAccess.READ.value,
    FolderAccess.PROPOSE_WRITE.value,
    FolderAccess.AUTO_WRITE.value,
)


def _parse_rule(raw: str) -> FolderRule:
    """Parse one ``--rule PATH=LEVEL`` value into a validated rule."""
    path_text, separator, level = raw.partition("=")
    if not separator or not path_text.strip():
        raise typer.BadParameter(
            f"rule '{raw}' must be a vault-relative PATH=LEVEL; "
            f"valid levels: {', '.join(RULE_LEVELS)}"
        )
    if level not in RULE_LEVELS:
        raise typer.BadParameter(
            f"rule '{raw}' has invalid level '{level}'; "
            f"valid levels: {', '.join(RULE_LEVELS)}"
        )
    try:
        return FolderRule.model_validate({"path": path_text, "access": level})
    except ValidationError as exc:
        raise typer.BadParameter(
            f"rule '{raw}' has an invalid path; valid levels: {', '.join(RULE_LEVELS)}"
        ) from exc


def _rule_summary(rules: Sequence[FolderRule]) -> str:
    """Compact policy summary: non-read rules, else ``read-only``."""
    entries = [
        f"{rule.path.as_posix()}: {rule.access.value}"
        for rule in rules
        if rule.access is not FolderAccess.READ
    ]
    if not entries:
        return "read-only"
    return ", ".join(entries) + " (default read)"


def _scan_payload(result: Any) -> dict[str, Any]:
    return {
        "files_indexed": result.files_indexed,
        "broken_links": result.broken_links,
        "ambiguous_links": result.ambiguous_links,
        "indexed_paths": list(result.indexed_paths),
        "rebuild": {
            "mode": "full_scan",
            "derived_index_is_disposable": True,
            "content_hashes": result.content_hashes or {},
        },
        "diagnostics": [
            {
                "code": diagnostic.code,
                "message": diagnostic.message,
                "path": diagnostic.path,
                "severity": diagnostic.severity,
                "line": diagnostic.line,
            }
            for diagnostic in result.diagnostics
        ],
    }


@config_app.command("show")
def config_show(
    json_output: bool = typer.Option(False, "--json", help="Emit JSON output."),
) -> None:
    """Show the effective vault-scope configuration."""
    settings = _load_settings()
    payload = config_payload(settings)
    payload.update(
        {
            "server_host": settings.server_host,
            "server_port": settings.server_port,
            "frontend": {
                "enabled": settings.frontend.enabled,
                "mode": settings.frontend.mode,
                "public_origin": settings.frontend.public_origin,
            },
            "api": {"enabled": settings.api.enabled},
            "mcp": {"enabled": settings.mcp.enabled},
            "network": {
                "enabled": settings.network.enabled,
                "external": settings.network.external,
                "host": settings.network.host,
                "port": settings.network.port,
                "allowed_cidrs": list(settings.network.allowed_cidrs),
                "tls_cert": settings.network.tls_cert,
                "tls_key": settings.network.tls_key,
                "insecure_http": settings.network.insecure_http,
            },
        }
    )
    _emit(payload, json_output)


@config_app.command("set")
def config_set(
    vault_path: str | None = typer.Option(
        None, "--vault-path", help="Existing Obsidian vault directory."
    ),
    index_root: str | None = typer.Option(
        None, "--index-root", help="Vault-relative indexed subtree (default: .)."
    ),
    folder_rules: str | None = typer.Option(
        None, "--folder-rules", help="Folder rule JSON array."
    ),
    embedding_model: str | None = typer.Option(
        None, "--embedding-model", help="Optional embedding model name."
    ),
    frontend_enabled: bool | None = typer.Option(
        None, "--frontend-enabled/--frontend-disabled", help="Enable the frontend."
    ),
    frontend_mode: Literal["loopback", "lan"] | None = typer.Option(
        None, "--frontend-mode", help="Frontend bind mode."
    ),
    api_enabled: bool | None = typer.Option(
        None, "--api-enabled/--api-disabled", help="Enable bearer REST."
    ),
    mcp_enabled: bool | None = typer.Option(
        None, "--mcp-enabled/--mcp-disabled", help="Enable bearer MCP."
    ),
    network_enabled: bool | None = typer.Option(
        None, "--network-enabled/--network-disabled", help="Enable LAN networking."
    ),
    network_external: bool | None = typer.Option(
        None,
        "--network-external/--network-internal",
        help="Allow external network exposure.",
    ),
    network_host: str | None = typer.Option(
        None, "--network-host", help="Configured network host."
    ),
    network_port: int | None = typer.Option(
        None, "--network-port", help="Configured network port."
    ),
    public_origin: str | None = typer.Option(
        None, "--public-origin", help="Canonical browser Origin for LAN UI."
    ),
    allowed_cidrs: str | None = typer.Option(
        None, "--allowed-cidrs", help="CIDR allowlist as a JSON array."
    ),
    insecure_http: bool | None = typer.Option(
        None, "--insecure-http/--no-insecure-http", help="Acknowledge LAN HTTP."
    ),
    tls_cert: str | None = typer.Option(
        None, "--tls-cert", help="TLS certificate path for serving."
    ),
    tls_key: str | None = typer.Option(
        None, "--tls-key", help="TLS private key path for serving."
    ),
    server_host: str | None = typer.Option(
        None, "--server-host", help="Default bind host."
    ),
    server_port: int | None = typer.Option(
        None, "--server-port", help="Default bind port."
    ),
) -> None:
    """Persist selected settings in the application TOML file.

    The running service is intentionally not mutated; restart it to apply the
    new vault scope.
    """
    updates: dict[str, Any] = {}
    if vault_path is not None:
        updates["vault_path"] = vault_path
    if index_root is not None:
        updates["index_root"] = index_root
    if folder_rules is not None:
        try:
            updates["folder_rules"] = json.loads(folder_rules)
        except json.JSONDecodeError as exc:
            raise typer.BadParameter("folder-rules must be a JSON array") from exc
    if embedding_model is not None:
        updates["embedding_model"] = embedding_model
    frontend: dict[str, Any] = {}
    if frontend_enabled is not None:
        frontend["enabled"] = frontend_enabled
    if frontend_mode is not None:
        frontend["mode"] = frontend_mode
    if public_origin is not None:
        frontend["public_origin"] = public_origin
    if frontend:
        updates["frontend"] = frontend
    if api_enabled is not None:
        updates["api"] = {"enabled": api_enabled}
    if mcp_enabled is not None:
        updates["mcp"] = {"enabled": mcp_enabled}
    network: dict[str, Any] = {}
    if network_enabled is not None:
        network["enabled"] = network_enabled
    if network_external is not None:
        network["external"] = network_external
    if network_host is not None:
        network["host"] = network_host
    if network_port is not None:
        network["port"] = network_port
    if allowed_cidrs is not None:
        try:
            parsed_cidrs = json.loads(allowed_cidrs)
        except json.JSONDecodeError as exc:
            raise typer.BadParameter("allowed-cidrs must be a JSON array") from exc
        if not isinstance(parsed_cidrs, list):
            raise typer.BadParameter("allowed-cidrs must be a JSON array")
        network["allowed_cidrs"] = parsed_cidrs
    if insecure_http is not None:
        network["insecure_http"] = insecure_http
    if tls_cert is not None:
        network["tls_cert"] = tls_cert
    if tls_key is not None:
        network["tls_key"] = tls_key
    if network:
        updates["network"] = network
    if server_host is not None:
        updates["server_host"] = server_host
    if server_port is not None:
        updates["server_port"] = server_port
    if not updates:
        raise typer.BadParameter("provide at least one setting to update")
    persisted = read_persistent_config()
    database_url = os.environ.get(
        "DATABASE_URL", str(persisted.get("database_url", "sqlite:///data/memory.db"))
    )
    target = update_persistent_config(updates)
    activity = ActivityService(database_url)
    try:
        activity.record(
            "config",
            {"changed_keys": sorted(updates), "restart_required": True},
        )
    finally:
        activity.close()
    typer.echo(f"saved {target}")
    typer.echo("restart required for the running service to apply changes")


@config_app.command("set-password")
def config_set_password() -> None:
    """Interactively set the Argon2id verifier for LAN frontend access."""
    target = config_path()
    if target.exists() and target.stat().st_mode & 0o077:
        raise typer.BadParameter(f"config file {target} must be owner-only (mode 0600)")
    password = getpass.getpass("Password: ")
    confirmation = getpass.getpass("Confirm password: ")
    if password != confirmation:
        raise typer.BadParameter("passwords do not match")
    if not password:
        raise typer.BadParameter("password must not be empty")
    verifier = PasswordHasher().hash(password)
    update_persistent_config({"frontend": {"password_verifier": verifier}}, target)
    typer.echo(f"saved password verifier to {target}")


@token_app.command("create")
def token_create(
    name: str = typer.Option(..., "--name", "-n", help="Human-readable token name."),
    admin: bool = typer.Option(
        False, "--admin", help="Allow managing tokens and settings."
    ),
    agent_principal: str | None = typer.Option(
        None, "--agent-principal", help="Bind token to a stable agent principal ID."
    ),
    rule: list[str] = typer.Option(
        [],
        "--rule",
        help="Folder rule PATH=LEVEL (repeatable). LEVEL: "
        "none|read|propose-write|auto-write.",
    ),
) -> None:
    """Create a token; the plaintext is printed once and never stored.

    Without --rule flags the token is read-only everywhere.
    """
    settings = _load_settings()
    rules = [_parse_rule(raw) for raw in rule]
    service = _token_service(settings)
    activity = ActivityService(settings.database_url)
    try:
        created = service.create(
            name,
            rules,
            admin,
            agent_principal=agent_principal,
            activity=activity,
            actor={"source": "CLI"},
        )
    finally:
        activity.close()
        service.close()
    admin_note = " [admin]" if created.admin else ""
    typer.echo(created.plaintext)
    typer.echo(
        f"created token '{created.name}'{admin_note} — "
        f"{_rule_summary(created.rules)}; store it now, it is shown only once"
    )


@token_app.command("update")
def token_update(
    name: str = typer.Argument(..., help="Name of the active token to update."),
    agent_principal: str | None = typer.Option(
        None, "--agent-principal", help="Set stable agent principal ID."
    ),
    admin: bool | None = typer.Option(
        None,
        "--admin/--no-admin",
        help="Set (or clear) the admin flag; omitted leaves it unchanged.",
    ),
    rule: list[str] = typer.Option(
        [],
        "--rule",
        help="Replace folder rules with PATH=LEVEL (repeatable). LEVEL: "
        "none|read|propose-write|auto-write. Omitted leaves rules unchanged.",
    ),
    approve_own_proposals: bool | None = typer.Option(
        None,
        "--approve-own-proposals/--no-approve-own-proposals",
        help="Set (or clear) approve-own-proposals; omitted leaves it unchanged.",
    ),
    clear_rules: bool = typer.Option(
        False,
        "--clear-rules",
        help="Remove all folder rules; mutually exclusive with --rule.",
    ),
) -> None:
    """Update an active token's permissions in place.

    The token secret is never changed: the existing plaintext stays valid.
    """
    if clear_rules and rule:
        raise typer.BadParameter("--clear-rules and --rule are mutually exclusive")
    settings = _load_settings()
    parsed = [_parse_rule(raw) for raw in rule]
    service = _token_service(settings)
    activity = ActivityService(settings.database_url)
    try:
        record = service.update(
            name,
            # Omitted --rule leaves rules unchanged; --clear-rules replaces
            # them with the empty list, which ``or`` must not collapse.
            rules=[] if clear_rules else parsed or None,
            admin=admin,
            approve_own_proposals=approve_own_proposals,
            agent_principal=agent_principal,
            set_agent_principal=agent_principal is not None,
            activity=activity,
            actor={"source": "CLI"},
        )
    except InvalidTokenRequestError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    finally:
        activity.close()
        service.close()
    if record is None:
        typer.echo(f"Error: no active token named '{name}'", err=True)
        raise typer.Exit(code=1)
    admin_note = " [admin]" if record.admin else ""
    typer.echo(
        f"updated token '{record.name}'{admin_note} — "
        f"{_rule_summary(record.rules)}; the token secret is unchanged"
    )


@token_app.command("list")
def token_list(
    json_output: bool = typer.Option(False, "--json", help="Emit JSON output."),
) -> None:
    """List tokens (name, admin flag, created date, rules — never the secret)."""
    settings = _load_settings()
    service = _token_service(settings)
    try:
        records = service.list()
    finally:
        service.close()
    if json_output:
        _emit([record.as_dict() for record in records], True)
        return
    typer.echo(f"{'NAME':<20} {'ADMIN':<7} {'CREATED':<11} RULES")
    for record in records:
        typer.echo(
            f"{record.name:<20} "
            f"{'[ADMIN]' if record.admin else '':<7} "
            f"{record.created_at.date().isoformat():<11} "
            f"{_rule_summary(record.rules)}"
        )


@token_app.command("revoke")
def token_revoke(name: str = typer.Argument(..., help="Token name to revoke.")) -> None:
    """Revoke a token by name (idempotent)."""
    settings = _load_settings()
    service = _token_service(settings)
    activity = ActivityService(settings.database_url)
    try:
        record = service.revoke(name, activity=activity, actor={"source": "CLI"})
    finally:
        activity.close()
        service.close()
    if record is None:
        typer.echo(f"Error: no token named '{name}'", err=True)
        raise typer.Exit(code=1)
    typer.echo(f"revoked token '{record.name}'")


@app.command()
def scan(
    json_output: bool = typer.Option(False, "--json", help="Emit JSON output."),
) -> None:
    """Rebuild the disposable catalog from admitted vault Markdown files."""
    settings = _load_settings()
    result = ScanService.from_settings(settings).full_scan()
    payload = _scan_payload(result)
    if json_output:
        _emit(payload, True)
        return
    typer.echo(f"indexed {result.files_indexed} files")
    typer.echo(f"broken links: {result.broken_links}")
    typer.echo(f"ambiguous links: {result.ambiguous_links}")
    for path in result.indexed_paths:
        typer.echo(path)


@app.command()
def consolidate(
    json_output: bool = typer.Option(False, "--json", help="Emit JSON output."),
) -> None:
    """Run the deterministic consolidation pass into the proposal queue."""
    settings = _load_settings()
    engine = create_database(settings.database_url)
    session = CatalogSession(bind=engine)
    try:
        boundary = VaultBoundary(settings)
        mutations = VaultMutationService(session, boundary, ActivityService(session))
        report = ConsolidationService(boundary, session, mutations).run()
    finally:
        session.close()
        engine.dispose()
    payload = report.to_dict()
    if json_output:
        _emit(payload, True)
        return
    for key, value in payload.items():
        typer.echo(f"{key}: {value}")


def _emit_maintenance(report: MaintenanceReport, json_output: bool) -> None:
    payload = report.to_dict()
    if json_output:
        _emit(payload, True)
        return
    typer.echo(
        f"{payload['mode']}: reviewed={payload['reviewed']} "
        f"proposed={payload['proposed']} applied={payload['applied']} "
        f"denied={payload['denied']} skipped={payload['skipped']}"
    )
    changes = cast(list[dict[str, str]], payload["changes"])
    for change in changes:
        line = f"  {change['status']:8} {change['action']:9} {change['path']}"
        if change["detail"]:
            line = f"{line} — {change['detail']}"
        typer.echo(line)


@app.command()
def maintain(
    json_output: bool = typer.Option(False, "--json", help="Emit JSON output."),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Plan actions; write nothing."
    ),
    max_notes: int | None = typer.Option(
        None, "--max-notes", help="Cap on notes reviewed per run."
    ),
    mode: str = typer.Option(
        "tidy",
        "--mode",
        help="Maintenance mode: 'tidy' (upkeep) or 'claims' (extraction).",
    ),
) -> None:
    """Run the LLM-backed maintenance pass over the note corpus."""
    if mode not in ("tidy", "claims"):
        typer.echo(f"Error: unknown mode {mode!r} (expected tidy or claims)", err=True)
        raise typer.Exit(code=2)
    settings = _load_settings()
    engine = create_database(settings.database_url)
    session = CatalogSession(bind=engine)
    try:
        try:
            service = MaintenanceService.from_settings(
                session, settings, max_notes_per_run=max_notes
            )
            report = (
                service.claims(dry_run=dry_run)
                if mode == "claims"
                else service.tidy(dry_run=dry_run)
            )
        except (MaintenanceNotConfiguredError, MaintenanceLLMError) as exc:
            typer.echo(f"Error: {exc}", err=True)
            raise typer.Exit(code=1) from exc
    finally:
        session.close()
        engine.dispose()
    _emit_maintenance(report, json_output)


@app.command()
def distill(
    source: str = typer.Argument(
        "", help="Transcript or text to distill; use '-' for stdin."
    ),
    file: Path | None = typer.Option(
        None, "--file", "-f", help="Read the transcript from this file."
    ),
    agent: str | None = typer.Option(
        None,
        "--agent",
        "-a",
        help="Store memories under AgentPrivate/<agent>/ for this agent.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit JSON output."),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Plan memories; write nothing."
    ),
    max_notes: int | None = typer.Option(
        None, "--max-notes", help="Cap on memories extracted per run."
    ),
) -> None:
    """Distill durable lessons from a chat transcript into memory notes."""
    if source.strip() and file is not None:
        typer.echo("Error: provide inline text or --file, not both.", err=True)
        raise typer.Exit(code=2)
    if file is not None:
        if str(file) == "-":
            text = sys.stdin.read()
        else:
            text = file.read_text(encoding="utf-8")
    else:
        text = source
    if not text.strip():
        typer.echo("Error: no transcript text provided.", err=True)
        raise typer.Exit(code=2)
    settings = _load_settings()
    engine = create_database(settings.database_url)
    session = CatalogSession(bind=engine)
    try:
        try:
            service = MaintenanceService.from_settings(
                session, settings, max_notes_per_run=max_notes
            )
            report = service.distill(text, agent, dry_run=dry_run)
        except (MaintenanceNotConfiguredError, MaintenanceLLMError) as exc:
            typer.echo(f"Error: {exc}", err=True)
            raise typer.Exit(code=1) from exc
    finally:
        session.close()
        engine.dispose()
    _emit_maintenance(report, json_output)


@app.command()
def status(
    json_output: bool = typer.Option(False, "--json", help="Emit JSON output."),
) -> None:
    """Show status for the disposable catalog projection."""
    settings = _load_settings()
    with _catalog(settings) as session:
        current = CatalogStatusService(
            session, path_filter=VaultBoundary(settings).is_admitted
        ).read()
    payload = canonical_status_payload(settings, current)
    _emit(payload, json_output)


@app.command()
def doctor(
    json_output: bool = typer.Option(False, "--json", help="Emit JSON output."),
    url: str | None = typer.Option(None, "--url", help="Probe a local server URL."),
) -> None:
    """Run read-only offline diagnostics for the local installation."""
    report = run_doctor(url=url)
    if json_output:
        _emit(report, True)
    else:
        typer.echo("hlm doctor")
        checks = cast(list[dict[str, Any]], report["checks"])
        for check in checks:
            typer.echo(
                f"{check['status'].upper():5} {check['name']}: {check['message']}"
            )
        typer.echo(f"exit code: {report['exit_code']}")
    raise typer.Exit(code=int(cast(int, report["exit_code"])))


@app.command()
def search(
    query: str = typer.Argument(..., help="Literal text to search for."),
    limit: int = typer.Option(20, min=1, max=100, help="Maximum results."),
    json_output: bool = typer.Option(False, "--json", help="Emit JSON output."),
) -> None:
    """Search the catalog's literal-token FTS projection."""
    settings = _load_settings()
    with _catalog(settings) as session:
        hits = SearchService(
            session, path_filter=VaultBoundary(settings).is_admitted
        ).search(query, limit=limit)
    payload = [
        {
            "path": hit.path,
            "title": hit.title,
            "summary": hit.summary,
            "snippet": hit.snippet,
            "score": hit.score,
        }
        for hit in hits
    ]
    _emit(payload, json_output)


@app.command()
def validate(
    output_format: Literal["text", "json"] = typer.Option(
        "text", "--format", help="Output format."
    ),
) -> None:
    """Report validation findings without proposing or applying vault edits."""
    settings = _load_settings()
    with _catalog(settings) as session:
        report = ValidationService(
            session, vault_root=settings.vault_path.expanduser()
        ).run()
    if output_format == "json":
        _emit(
            {
                "findings": [
                    {
                        "code": finding.code,
                        "severity": finding.severity,
                        "path": finding.path,
                        "message": finding.message,
                        "evidence": dict(finding.evidence),
                    }
                    for finding in report.findings
                ],
                "errors": len(report.errors),
                "warnings": len(report.warnings),
            },
            True,
        )
        return
    typer.echo(f"errors: {len(report.errors)}")
    typer.echo(f"warnings: {len(report.warnings)}")
    for finding in report.findings:
        path = f" [{finding.path}]" if finding.path else ""
        typer.echo(f"{finding.severity}: {finding.code}{path}: {finding.message}")


def _identity_for_node(boundary: VaultBoundary, value: str) -> str:
    """Validate a vault-relative identity through the canonical boundary."""
    candidate = PurePosixPath(value)
    try:
        boundary.resolve_vault_path(candidate)
    except (ValueError, VaultPathError) as exc:
        raise typer.BadParameter(
            "node path must be an admitted vault-relative path"
        ) from exc
    return candidate.as_posix()


def _node_payload(settings: Settings, path: str) -> dict[str, Any]:
    boundary = VaultBoundary(settings)
    identity = _identity_for_node(boundary, path)
    with _catalog(settings) as session:
        note = session.scalar(select(Note).where(Note.path == identity))
        if note is None:
            raise typer.BadParameter(f"node does not exist in the catalog: {identity}")
        graph = GraphBuilder(session, path_filter=boundary.is_admitted).build()
        graph_data = dict(graph.nodes.get(identity, {}))
        return {
            "path": identity,
            "title": note.title,
            "type": note.type,
            "status": note.status,
            "summary": note.summary,
            "content": note.content,
            "node_type": graph_data.get("node_type", "File"),
        }


@app.command("show-node")
def show_node(
    path: str = typer.Argument(
        ..., help="Vault-relative path in the configured scope."
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit JSON output."),
) -> None:
    """Show one catalog node after boundary validation."""
    settings = _load_settings()
    _emit(_node_payload(settings, path), json_output)


@app.command()
def read(
    paths: list[str] = typer.Argument(
        ...,
        help=(
            "Read selected vault-relative Markdown paths (1–10); use query/search "
            "first, then pass only chosen results."
        ),
    ),
) -> None:
    """Read selected Markdown notes as one JSON object per line; no expansion."""
    if len(paths) > 10:
        raise typer.BadParameter("at most 10 paths may be requested")
    boundary = VaultBoundary(_load_settings())
    for path in paths:
        try:
            identity = boundary.validate_identity(PurePosixPath(path))
            if identity.suffix.lower() != ".md" or not boundary.is_admitted(identity):
                raise VaultPathError("not readable")
            snapshot = boundary.read_file(identity)
            payload = {
                "path": identity.as_posix(),
                "content": snapshot.content.decode("utf-8"),
                "revision": (
                    snapshot.version.sha256 if snapshot.version else snapshot.sha256
                ),
            }
        except (ValueError, OSError, UnicodeError):
            payload = {"path": path, "error": "note unavailable"}
        typer.echo(json.dumps(payload, ensure_ascii=False))


@app.command("show-neighbours")
def show_neighbours(
    path: str = typer.Argument(..., help="Vault-relative node path."),
    json_output: bool = typer.Option(False, "--json", help="Emit JSON output."),
) -> None:
    """Show deterministic incoming and outgoing graph neighbours."""
    settings = _load_settings()
    boundary = VaultBoundary(settings)
    identity = _identity_for_node(boundary, path)
    with _catalog(settings) as session:
        neighbours = GraphBuilder(session, path_filter=boundary.is_admitted).build()
        if identity not in neighbours:
            raise typer.BadParameter(f"node does not exist in the catalog: {identity}")
        from harbor_ledger_memory.services.status import GraphService

        values = GraphService(neighbours).neighbours(identity)
    payload = [
        {
            "path": item.path,
            "edge_type": item.edge_type,
            "direction": item.direction,
            "node_type": item.node_type,
            "explicit": item.explicit,
            "inferred": item.inferred,
            "confidence": item.confidence,
            "weight": item.weight,
            "source": item.source,
        }
        for item in values
    ]
    _emit(payload, json_output)


@app.command()
def serve(
    host: str | None = typer.Option(
        None, "--host", help="Bind host (default: 127.0.0.1)."
    ),
    port: int | None = typer.Option(None, "--port", help="Bind port (default: 8765)."),
) -> None:
    """Start the local FastAPI server with uvicorn."""
    settings = _load_settings()
    bind_host = host or settings.server_host
    bind_port = port or settings.server_port
    if not settings.frontend.enabled:
        raise typer.BadParameter("frontend.enabled must be true before serving")
    loopback = _is_loopback_host(bind_host)
    if settings.frontend.mode == "loopback":
        if not loopback:
            raise typer.BadParameter(
                "loopback frontend mode requires a loopback serve host",
                param_hint="--host",
            )
        ui_origin = _loopback_origin(bind_host, bind_port)
        tls_cert = tls_key = None
    else:
        ui_origin = _validate_lan_config(settings, bind_host)
        tls_cert = settings.network.tls_cert
        tls_key = settings.network.tls_key
    service = _token_service(settings)
    try:
        service.backfill_legacy_tokens(settings.folder_rules)
    finally:
        service.close()
    application = create_app(settings, ui_origin=ui_origin)
    scheme = "https" if tls_cert else "http"
    typer.echo(f"serving on {scheme}://{bind_host}:{bind_port}")
    import uvicorn

    if tls_cert and tls_key:
        uvicorn.run(
            application,
            host=bind_host,
            port=bind_port,
            log_level="info",
            ssl_certfile=tls_cert,
            ssl_keyfile=tls_key,
        )
    else:
        uvicorn.run(application, host=bind_host, port=bind_port, log_level="info")


def _is_loopback_host(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _validate_lan_config(settings: Settings, bind_host: str) -> str:
    network = settings.network
    if _is_loopback_host(bind_host):
        raise typer.BadParameter("LAN frontend mode requires a non-loopback host")
    if not network.enabled:
        raise typer.BadParameter("network.enabled must be true for LAN serving")
    for cidr in network.allowed_cidrs:
        try:
            ipaddress.ip_network(cidr, strict=False)
        except ValueError as exc:
            raise typer.BadParameter("invalid CIDR allowlist entry") from exc
    origin = settings.frontend.public_origin
    try:
        parsed = urlparse(origin or "")
        port = parsed.port
    except ValueError as exc:
        raise typer.BadParameter("LAN serving requires a valid public_origin") from exc
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.path
        or parsed.params
        or parsed.query
        or parsed.fragment
        or parsed.username
        or parsed.password
    ):
        raise typer.BadParameter("LAN serving requires a valid public_origin")
    if any(
        not _readable_file(path) for path in (network.tls_cert, network.tls_key) if path
    ):
        raise typer.BadParameter("TLS certificate and key must be readable files")
    has_cert = network.tls_cert is not None
    has_key = network.tls_key is not None
    if has_cert != has_key:
        raise typer.BadParameter("TLS certificate and key must be configured together")
    if parsed.scheme == "https" and not has_cert:
        raise typer.BadParameter("HTTPS LAN serving requires TLS certificate and key")
    if parsed.scheme == "http" and (has_cert or not network.insecure_http):
        raise typer.BadParameter(
            "LAN HTTP requires insecure_http acknowledgement and no TLS files"
        )
    display_host = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
    default_port = 443 if parsed.scheme == "https" else 80
    port_suffix = f":{port}" if port is not None and port != default_port else ""
    return f"{parsed.scheme}://{display_host}{port_suffix}"


def _readable_file(path: str | None) -> bool:
    return path is not None and Path(path).is_file() and os.access(path, os.R_OK)


def _loopback_origin(host: str, port: int) -> str:
    display_host = f"[{host}]" if ":" in host and not host.startswith("[") else host
    return f"http://{display_host}:{port}"


@app.command()
def watch(
    debounce: float = typer.Option(
        0.25, min=0.05, max=60.0, help="Debounce interval in seconds."
    ),
) -> None:
    """Watch admitted vault Markdown changes and rebuild the projection safely."""
    settings = _load_settings()
    boundary = VaultBoundary(settings)
    service = VaultWatchService(
        boundary,
        ScanService.from_settings(settings),
        debounce_seconds=debounce,
        min_scan_interval_seconds=settings.min_scan_interval_seconds,
    )
    service.start()
    typer.echo("watching admitted vault Markdown files; press Ctrl-C to stop")
    try:
        while True:
            service.flush()
            import time

            time.sleep(min(debounce, 1.0))
    except KeyboardInterrupt:
        pass
    finally:
        service.stop()


@app.command()
def query(
    query_text: str = typer.Argument(..., help="Query text to search for."),
    project: str | None = typer.Option(
        None, "--project", help="Active project path filter."
    ),
    include_excluded: bool = typer.Option(
        False, "--include-excluded", help="Include excluded activated nodes."
    ),
    include_superseded: bool = typer.Option(
        False,
        "--include-superseded",
        help="Also seed from archived versions of deleted notes.",
    ),
    as_of: str | None = typer.Option(
        None,
        "--as-of",
        help="ISO-8601 instant; return the note state believed at that instant.",
    ),
    output_format: Literal["text", "json"] = typer.Option(
        "json", "--format", help="Output format (json or text)."
    ),
) -> None:
    """Run a transparent memory query over the catalog projection."""
    settings = _load_settings()
    with _catalog(settings) as session:
        service = QueryService(
            session,
            retrieval_settings=settings.retrieval,
            memory_settings=settings.memory,
            vault_path=settings.vault_path,
            path_filter=VaultBoundary(settings).is_admitted,
        )
        request = QueryRequest(
            query=query_text,
            active_project=project,
            include_excluded=include_excluded,
            include_superseded=include_superseded,
            scope_kind="cli",
            scope_id="local",
            as_of=as_of,
        )
        try:
            result = service.query(request)
        except ValueError as exc:
            typer.echo(f"Error: {exc}", err=True)
            raise typer.Exit(code=2) from exc

    if output_format == "json":
        payload = _query_payload(result, include_excluded)
        _emit(payload, True)
        return

    # Human-readable output
    typer.echo(f"trace_id: {result.trace_id}")
    typer.echo(f"query: {result.query}")
    typer.echo(f"selected: {len(result.selected_memories)} memories")
    typer.echo(f"tokens: {result.total_estimated_tokens}")
    if result.selected_memories:
        typer.echo("")
        for idx, mem in enumerate(result.selected_memories, start=1):
            typer.echo(f"  {idx}. {mem.path}")
            typer.echo(
                f"     score: retrieval={mem.retrieval_score}, "
                f"activation={mem.activation_score}"
            )
            if mem.summary:
                typer.echo(f"     summary: {mem.summary}")
            if mem.excerpt:
                excerpt = mem.excerpt[:120]
                suffix = "..." if len(mem.excerpt) > 120 else ""
                typer.echo(f"     excerpt: {excerpt}{suffix}")
            typer.echo("")
    else:
        typer.echo("  (no memories selected)")


def _query_payload(result: Any, include_excluded: bool) -> dict[str, Any]:
    """Serialize a QueryResult to a JSON-friendly dict."""
    payload: dict[str, Any] = {
        "trace_id": str(result.trace_id),
        "query": result.query,
        "selected_memories": [
            {
                "path": mem.path,
                "title": mem.title,
                "summary": mem.summary,
                "excerpt": mem.excerpt,
                "retrieval_score": mem.retrieval_score,
                "activation_score": mem.activation_score,
                "reasons": list(mem.reasons),
                "estimated_tokens": mem.estimated_tokens,
                "citation_source": mem.citation_source,
                "matched_terms": list(mem.matched_terms),
                "superseded": mem.superseded,
            }
            for mem in result.selected_memories
        ],
        "total_estimated_tokens": result.total_estimated_tokens,
        "short_term_evidence": result.short_term_evidence.model_dump(mode="json"),
    }
    if include_excluded and result.excluded_nodes:
        payload["excluded_nodes"] = [
            {
                "path": node.path,
                "activation_score": node.activation_score,
                "hop": node.hop,
                "via_path": node.via_path,
                "edge_type": node.edge_type,
            }
            for node in result.excluded_nodes
        ]
    return payload


@app.command()
def history(
    path: str = typer.Argument(..., help="Vault-relative note path."),
    as_of: str | None = typer.Option(
        None,
        "--as-of",
        help="Return only the version believed at this instant.",
    ),
    since: str | None = typer.Option(
        None,
        "--since",
        help="Return only versions superseded at/after this instant.",
    ),
    output_format: Literal["text", "json"] = typer.Option(
        "json", "--format", help="Output format (json or text)."
    ),
) -> None:
    """Show the bi-temporal version chain for one note path."""
    settings = _load_settings()
    with _catalog(settings) as session:
        service = NoteHistoryService(
            session, path_filter=VaultBoundary(settings).is_admitted
        )
        if as_of is not None:
            view = service.believed_as_of(path, as_of)
            views = (view,) if view is not None else ()
        elif since is not None:
            views = tuple(v for v in service.changed_since(since) if v.path == path)
        else:
            views = service.history(path)

    if output_format == "json":
        _emit(
            {
                "path": path,
                "entries": [
                    {
                        "version": view.version,
                        "title": view.title,
                        "superseded_reason": view.superseded_reason,
                        "valid_from": view.valid_from,
                        "valid_until": view.valid_until,
                        "transaction_from": view.transaction_from,
                        "transaction_until": view.transaction_until,
                        "content": view.content,
                        "content_hash": view.content_hash,
                    }
                    for view in views
                ],
            },
            True,
        )
        return

    if not views:
        typer.echo("  (no version history)")
        return
    typer.echo(f"path: {path}")
    for view in views:
        state = view.superseded_reason or "current"
        typer.echo(f"  v{view.version} [{state}] valid={view.valid_from}")
        excerpt = view.content[:120]
        suffix = "..." if len(view.content) > 120 else ""
        typer.echo(f"     {excerpt}{suffix}")
        typer.echo("")


@app.command()
def update(
    auto: bool = typer.Option(False, "--auto", help="Apply update without prompting."),
) -> None:
    """Check for and apply project updates."""
    import subprocess
    import sys

    typer.echo("Checking for updates...")
    try:
        subprocess.run(["git", "fetch"], check=True, capture_output=True)
        local = subprocess.run(
            ["git", "rev-parse", "HEAD"], capture_output=True, text=True
        ).stdout.strip()
        remote = subprocess.run(
            ["git", "rev-parse", "origin/main"], capture_output=True, text=True
        ).stdout.strip()

        if local == remote:
            typer.echo("Already up to date.")
            return

        if auto:
            typer.echo("Applying update (--auto)...")
        else:
            typer.echo("Update available. Apply? (y/n)")
            if input().strip().lower() != "y":
                typer.echo("Update skipped.")
                return

        subprocess.run(["git", "pull"], check=True)
        typer.echo("Reinstalling...")
        subprocess.run(
            [sys.executable, "-m", "pip", "install", "--force-reinstall", "."],
            check=True,
        )
        typer.echo("Update applied successfully.")
    except subprocess.CalledProcessError as e:
        typer.echo(f"Update failed: {e}", err=True)
        raise typer.Exit(code=1)


@marks_app.command("list")
def marks_list() -> None:
    """List marks owned by the trusted local CLI scope."""
    settings = _load_settings()
    with _catalog(settings) as session:
        marks = MemoryMarkService(session).list_marks(
            MemoryMarkScope("cli", "local"), VaultBoundary(settings).is_admitted
        )
        _emit(
            [
                {"trace_id": mark.trace_uuid, "path": mark.path, "kind": mark.kind}
                for mark in marks
            ],
            True,
        )


@marks_app.command("pin")
def marks_pin(
    trace_id: str = typer.Option(..., "--trace-id"),
    path: str = typer.Option(..., "--path"),
) -> None:
    """Pin an admitted path for a trace in the trusted local scope."""
    settings = _load_settings()
    with _catalog(settings) as session:
        MemoryMarkService(session).create_mark(
            MemoryMarkScope("cli", "local"),
            trace_id,
            path,
            "pin",
            VaultBoundary(settings).is_admitted,
        )
        session.commit()
    typer.echo(f"pinned {path}")


@marks_app.command("reset")
def marks_reset() -> None:
    """Revoke all readable marks in the trusted local scope."""
    settings = _load_settings()
    with _catalog(settings) as session:
        count = MemoryMarkService(session).reset(
            MemoryMarkScope("cli", "local"), VaultBoundary(settings).is_admitted
        )
        session.commit()
    typer.echo(f"reset {count} mark(s)")


@marks_app.command("status")
def marks_status() -> None:
    """Show explicit mark count for the trusted local scope."""
    settings = _load_settings()
    with _catalog(settings) as session:
        marks = MemoryMarkService(session).list_marks(
            MemoryMarkScope("cli", "local"), VaultBoundary(settings).is_admitted
        )
    _emit({"scope_kind": "cli", "scope_id": "local", "count": len(marks)}, True)


@app.command()
def feedback(
    trace_id: str = typer.Argument(..., help="The trace ID to provide feedback for"),
    relevant: list[str] | None = typer.Option(
        None, "--relevant", "-r", help="Paths that were relevant"
    ),
    irrelevant: list[str] | None = typer.Option(
        None, "--irrelevant", "-i", help="Paths that were irrelevant"
    ),
) -> None:
    """Record feedback on a query trace without changing ranking weights."""
    s = _load_settings()
    with _catalog(s) as session:
        boundary = VaultBoundary(s)
        try:
            if not relevant and not irrelevant:
                raise ValueError("feedback must include at least one path")
            scope = MemoryMarkScope("cli", "local")
            marks = MemoryMarkService(session)
            marks.validate_trace(scope, trace_id)
            recorded = 0
            for path in relevant or ():
                marks.create_mark(
                    scope, trace_id, path, "relevant", boundary.is_admitted
                )
                recorded += 1
            for path in irrelevant or ():
                marks.create_mark(
                    scope, trace_id, path, "irrelevant", boundary.is_admitted
                )
                recorded += 1
        except ValueError as exc:
            raise typer.BadParameter(str(exc)) from exc
        session.commit()
        typer.echo(f"Recorded {recorded} feedback mark(s) for trace {trace_id}")


# ----------------------------------------------------------------------
# Secret storage (encrypted at rest under the secure folder)
# ----------------------------------------------------------------------


def _secret_store() -> SecretStoreService:
    return SecretStoreService(_load_settings())


@secret_app.command("list")
def secret_list(
    json_output: bool = typer.Option(False, "--json", help="Emit JSON output."),
) -> None:
    """List secure-storage entries (metadata only, never plaintext)."""
    entries = _secret_store().list_entries()
    _emit(
        [
            {
                "name": entry.name,
                "path": entry.path.as_posix(),
                "summary": entry.summary,
                "valid": entry.valid,
                **({"detail": entry.detail} if entry.detail else {}),
            }
            for entry in entries
        ],
        json_output,
    )


@secret_app.command("get")
def secret_get(name: str = typer.Argument(..., help="Secret name.")) -> None:
    """Decrypt and print one secret value (owner surface)."""
    try:
        typer.echo(_secret_store().get(name))
    except SecretStoreError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1) from exc


@secret_app.command("set")
def secret_set(
    name: str = typer.Argument(..., help="Secret name."),
    value: str | None = typer.Option(
        None, "--value", help="Plaintext value (visible in shell history)."
    ),
    value_stdin: bool = typer.Option(
        False, "--value-stdin", help="Read the value from stdin."
    ),
    summary: str | None = typer.Option(
        None, "--summary", help="Non-secret description stored in frontmatter."
    ),
) -> None:
    """Encrypt a secret and store it under NAME, creating or replacing it.

    The value is encrypted with AES-256-GCM before it touches the vault
    file or the catalog; only ciphertext is stored.  When no master key
    exists yet one is generated owner-only (mode 0600) automatically.
    With no ``--value``/``--value-stdin`` the value is prompted for with
    hidden input.
    """
    if value_stdin:
        value = sys.stdin.read().rstrip("\n")
    elif value is None:
        value = getpass.getpass("Secret value (input hidden): ")
    if not value:
        raise typer.BadParameter("secret value must not be empty")
    try:
        entry = _secret_store().set(name, value, summary=summary)
    except SecretStoreError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(f"Stored secret {entry.name} at {entry.path.as_posix()}")


@secret_app.command("delete")
def secret_delete(name: str = typer.Argument(..., help="Secret name.")) -> None:
    """Remove one secret from the secure section."""
    try:
        removed = _secret_store().delete(name)
    except SecretStoreError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    if removed:
        typer.echo(f"Deleted secret {name}")
    else:
        typer.echo(f"No secret named {name}")
        raise typer.Exit(code=1)


@secret_app.command("status")
def secret_status(
    json_output: bool = typer.Option(False, "--json", help="Emit JSON output."),
) -> None:
    """Show key source, key fingerprint, and entry counts."""
    try:
        _emit(_secret_store().key_status(), json_output)
    except SecretStoreError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1) from exc


@secret_app.command("init-key")
def secret_init_key(
    force: bool = typer.Option(
        False, "--force", help="Overwrite an existing key file."
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit JSON output."),
) -> None:
    """Create the master key file (mode 0600) if it is missing."""
    path = default_key_path()
    if os.environ.get("HLM_SECRET_KEY", "").strip():
        _emit(
            {"path": str(path), "created": False, "source": "HLM_SECRET_KEY"},
            json_output,
        )
        return
    if path.is_file() and not force:
        typer.echo(
            f"Key file already exists: {path} (use --force to overwrite)",
            err=True,
        )
        raise typer.Exit(code=1)
    write_key_file(os.urandom(32), path)
    _emit({"path": str(path), "created": True, "owner_only": True}, json_output)


@secret_app.command("rotate-key")
def secret_rotate_key(
    json_output: bool = typer.Option(False, "--json", help="Emit JSON output."),
) -> None:
    """Re-encrypt every entry under a fresh master key.

    The previous key is kept at ``secret.key.prev`` for recovery.
    """
    try:
        count = _secret_store().rotate_key()
    except SecretStoreError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    _emit({"rotated": count, "previous_key": "secret.key.prev"}, json_output)


def main() -> None:
    """Console-script entry point."""
    app()


__all__ = ["app", "main"]
