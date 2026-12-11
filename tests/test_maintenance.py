"""Tests for the optional LLM-backed maintenance pass.

Covers the maintenance LLM client, the tidy/distill service passes
(proposals, dry runs, bounds, denial), the ``hlm maintain`` / ``hlm
distill`` CLI commands, and the REST endpoints.  No real network is
touched: ``urllib.request.urlopen`` is replaced with a fake chat
completions endpoint in the style of ``tests/test_remote_embeddings.py``.
"""

from __future__ import annotations

import json
from pathlib import Path, PurePosixPath
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session
from typer.testing import CliRunner

from harbor_ledger_memory.catalog.database import CatalogSession, create_database
from harbor_ledger_memory.catalog.models import Claim, MemoryWriteProposal, Note
from harbor_ledger_memory.cli import app
from harbor_ledger_memory.config import (
    FolderAccess,
    FolderRule,
    MaintenanceSettings,
    Settings,
)
from harbor_ledger_memory.services.access import AccessPolicy
from harbor_ledger_memory.services.activity import ActivityService
from harbor_ledger_memory.services.maintenance import (
    MaintenanceLLM,
    MaintenanceLLMError,
    MaintenanceNotConfiguredError,
    MaintenanceService,
    build_maintenance_llm,
)
from harbor_ledger_memory.services.scan import ScanService
from harbor_ledger_memory.services.vault_mutations import VaultMutationService
from harbor_ledger_memory.vault.boundary import VaultBoundary

FIXED_NOW = "2026-06-01T00:00:00+00:00"

BASE_BODY = (
    "The printer temperature baseline for PETG prints is two hundred thirty "
    "degrees on the hot end and eighty degrees on the heated bed. Bed "
    "levelling is verified before every print job is started."
)
DUPLICATE_BODY = BASE_BODY.replace("two hundred thirty", "two hundred twenty five")
OTHER_BODY = (
    "Resin curing times depend on the ambient temperature and the ultraviolet "
    "exposure dose. The wash cycle uses isopropyl alcohol for ten minutes."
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
        "# Index\n\nMaintenance target area.\n", encoding="utf-8"
    )
    (tmp_path / "AI" / "print-baseline.md").write_text(
        _note_file(["type: note", "status: active", "tags: [printers]"], BASE_BODY),
        encoding="utf-8",
    )
    (tmp_path / "AI" / "print-baseline-copy.md").write_text(
        _note_file(
            ["type: note", "status: active", "tags: [printers]"], DUPLICATE_BODY
        ),
        encoding="utf-8",
    )
    (tmp_path / "AI" / "resin-curing.md").write_text(
        _note_file(["type: note", "status: active", "tags: [resin]"], OTHER_BODY),
        encoding="utf-8",
    )


def _settings(
    tmp_path: Path,
    *,
    access: FolderAccess = FolderAccess.PROPOSE_WRITE,
    folder_rules: tuple[FolderRule, ...] | None = None,
    agent_private_enabled: bool = False,
    maintenance: MaintenanceSettings | None = None,
) -> Settings:
    rules = (
        (FolderRule(path=PurePosixPath("AI"), access=access),)
        if folder_rules is None
        else folder_rules
    )
    return Settings(
        vault_path=tmp_path,
        index_root=PurePosixPath("AI"),
        database_url=f"sqlite:///{tmp_path / 'catalog.db'}",
        folder_rules=rules,
        agent_private_enabled=agent_private_enabled,
        maintenance=maintenance or MaintenanceSettings(),
    )


class _ScriptedLLM:
    """A :class:`MaintenanceLLMClient` returning canned completions."""

    def __init__(self, *completions: str) -> None:
        self._completions = list(completions)
        self.requests: list[list[dict[str, str]]] = []
        self.model_name = "stub-model"

    def complete(
        self, messages: list[dict[str, str]], *, temperature: float = 0.0
    ) -> str:
        self.requests.append(messages)
        if not self._completions:
            raise AssertionError("scripted LLM exhausted")
        return self._completions.pop(0)


class _Harness:
    """A scanned vault with the maintenance service wired to one session."""

    def __init__(
        self,
        tmp_path: Path,
        llm: Any,
        *,
        access: FolderAccess = FolderAccess.PROPOSE_WRITE,
        folder_rules: tuple[FolderRule, ...] | None = None,
        agent_private_enabled: bool = False,
    ) -> None:
        self.settings = _settings(
            tmp_path,
            access=access,
            folder_rules=folder_rules,
            agent_private_enabled=agent_private_enabled,
        )
        self.engine = create_database(self.settings.database_url)
        self.session: Session = CatalogSession(bind=self.engine)
        self.boundary = VaultBoundary(self.settings)
        self.activity = ActivityService(self.session)
        self.mutations = VaultMutationService(
            self.session, self.boundary, self.activity
        )
        ScanService(self.boundary, self.session).full_scan()
        self.service = MaintenanceService(
            self.session,
            self.mutations,
            llm,
            now=lambda: FIXED_NOW,
            settings=self.settings,
        )

    def close(self) -> None:
        self.session.close()
        self.engine.dispose()

    def proposals(self, path: str | None = None) -> list[MemoryWriteProposal]:
        stmt = select(MemoryWriteProposal).order_by(MemoryWriteProposal.id)
        if path is not None:
            stmt = stmt.where(MemoryWriteProposal.path == path)
        return list(self.session.scalars(stmt).all())


# ----------------------------------------------------------------------
# Config
# ----------------------------------------------------------------------


def test_maintenance_disabled_without_configuration(tmp_path: Path) -> None:
    settings = _settings(tmp_path)

    assert settings.maintenance.enabled is False
    with pytest.raises(MaintenanceNotConfiguredError):
        build_maintenance_llm(settings)


def test_maintenance_enabled_with_base_url_and_model(tmp_path: Path) -> None:
    settings = _settings(
        tmp_path,
        maintenance=MaintenanceSettings(
            llm_base_url="http://localhost:9999/v1/", llm_model="qwen-27b"
        ),
    )

    assert settings.maintenance.enabled is True
    client = build_maintenance_llm(settings)
    assert client.model_name == "qwen-27b"
    # Trailing slash is normalised away so the client can append /chat/completions.
    assert client._base_url == "http://localhost:9999/v1"  # pyright: ignore[reportPrivateUsage]


def test_maintenance_env_aliases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HLM_VAULT_PATH", str(tmp_path))
    monkeypatch.setenv("HLM_INDEX_ROOT", "AI")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'catalog.db'}")
    monkeypatch.setenv("HLM_MAINT_LLM_BASE_URL", "http://localhost:8000/v1")
    monkeypatch.setenv("HLM_MAINT_LLM_MODEL", "local-model")
    monkeypatch.setenv("HLM_MAINT_LLM_API_KEY", "secret")
    monkeypatch.setenv("HLM_MAINT_MAX_NOTES_PER_RUN", "7")

    settings = Settings.load()

    assert settings.maintenance.enabled is True
    assert settings.maintenance.llm_base_url == "http://localhost:8000/v1"
    assert settings.maintenance.llm_model == "local-model"
    assert settings.maintenance.llm_api_key == "secret"
    assert settings.maintenance.max_notes_per_run == 7


# ----------------------------------------------------------------------
# MaintenanceLLM client (fake urlopen endpoint)
# ----------------------------------------------------------------------


class _FakeResponse:
    def __init__(self, body: Any) -> None:
        self._payload = (
            body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
        )

    def read(self) -> bytes:
        return self._payload

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *args: object) -> bool:
        return False


def _chat_body(content: str) -> dict[str, Any]:
    return {"choices": [{"message": {"role": "assistant", "content": content}}]}


def test_llm_client_posts_chat_completion_and_returns_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from harbor_ledger_memory.services import maintenance as module

    recorded: list[dict[str, Any]] = []

    def fake_urlopen(request: Any, timeout: float = 0) -> _FakeResponse:
        recorded.append(
            {
                "url": request.full_url,
                "body": json.loads(request.data.decode("utf-8")),
                "headers": {
                    str(k).lower(): v for k, v in dict(request.headers).items()
                },
            }
        )
        return _FakeResponse(_chat_body('{"memories": []}'))

    monkeypatch.setattr(module.urllib.request, "urlopen", fake_urlopen)
    client = MaintenanceLLM(
        "stub-model", "http://localhost:8000/v1/", "secret", timeout=5
    )

    result = client.complete([{"role": "user", "content": "hello"}])

    assert result == '{"memories": []}'
    assert len(recorded) == 1
    entry = recorded[0]
    assert entry["url"] == "http://localhost:8000/v1/chat/completions"
    assert entry["body"]["model"] == "stub-model"
    assert entry["body"]["messages"] == [{"role": "user", "content": "hello"}]
    assert entry["headers"]["authorization"] == "Bearer secret"


def test_llm_client_maps_failures_to_maintenance_llm_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import urllib.error

    from harbor_ledger_memory.services import maintenance as module

    def boom(request: Any, timeout: float = 0) -> _FakeResponse:
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(module.urllib.request, "urlopen", boom)
    client = MaintenanceLLM("stub-model", "http://localhost:8000/v1")

    with pytest.raises(MaintenanceLLMError, match="request failed"):
        client.complete([{"role": "user", "content": "hi"}])


def test_llm_client_rejects_empty_completion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from harbor_ledger_memory.services import maintenance as module

    def blank(request: Any, timeout: float = 0) -> _FakeResponse:
        return _FakeResponse(_chat_body("   "))

    monkeypatch.setattr(module.urllib.request, "urlopen", blank)
    client = MaintenanceLLM("stub-model", "http://localhost:8000/v1")

    with pytest.raises(MaintenanceLLMError, match="empty completion"):
        client.complete([{"role": "user", "content": "hi"}])


# ----------------------------------------------------------------------
# Tidy pass
# ----------------------------------------------------------------------


def test_tidy_merge_and_tombstone_propose_through_pipeline(
    tmp_path: Path,
) -> None:
    _vault(tmp_path)
    llm = _ScriptedLLM(
        json.dumps(
            {
                "actions": [
                    {
                        "kind": "merge",
                        "path": "AI/print-baseline-copy.md",
                        "target": "AI/print-baseline.md",
                        "reason": "duplicate printer baseline",
                    },
                    {
                        "kind": "tombstone",
                        "path": "AI/resin-curing.md",
                        "reason": "superseded by the 2026 resin guide",
                    },
                ]
            }
        )
    )
    harness = _Harness(tmp_path, llm)
    try:
        report = harness.service.tidy()

        assert report.mode == "tidy"
        assert report.reviewed == 4  # 3 content notes + the index note
        assert report.proposed == 2
        assert report.applied == 0
        assert report.denied == 0
        assert report.skipped == 0

        merge = harness.proposals("AI/print-baseline-copy.md")
        assert len(merge) == 1
        assert merge[0].status == "pending"
        data = merge[0].proposal_data or {}
        assert data["kind"] == "maintenance-merge"
        assert data["duplicate_of"] == "AI/print-baseline.md"
        assert "Merged into [[AI/print-baseline.md]]" in merge[0].content

        tomb = harness.proposals("AI/resin-curing.md")
        assert len(tomb) == 1
        assert (tomb[0].proposal_data or {})["kind"] == "maintenance-tombstone"
        assert "status: stale" in tomb[0].content
        assert "superseded by the 2026 resin guide" in tomb[0].content

        # The prompt carried the system prompt plus the note listing.
        assert len(llm.requests) == 1
        assert llm.requests[0][0]["role"] == "system"
        assert "AI/print-baseline.md" in llm.requests[0][1]["content"]
    finally:
        harness.close()


def test_tidy_dry_run_writes_nothing(tmp_path: Path) -> None:
    _vault(tmp_path)
    llm = _ScriptedLLM(
        json.dumps(
            {
                "actions": [
                    {
                        "kind": "tombstone",
                        "path": "AI/resin-curing.md",
                        "reason": "stale",
                    }
                ]
            }
        )
    )
    harness = _Harness(tmp_path, llm)
    try:
        report = harness.service.tidy(dry_run=True)

        assert report.dry_run is True
        assert report.proposed == 0
        assert report.applied == 0
        assert [c.status for c in report.changes] == ["planned"]
        assert harness.proposals() == []
    finally:
        harness.close()


def test_tidy_skips_unknown_paths_and_kinds(tmp_path: Path) -> None:
    _vault(tmp_path)
    llm = _ScriptedLLM(
        json.dumps(
            {
                "actions": [
                    {"kind": "tombstone", "path": "AI/invented.md", "reason": "x"},
                    {"kind": "explode", "path": "AI/INDEX.md", "reason": "y"},
                    {"kind": "tombstone", "path": "AI/INDEX.md", "reason": "z"},
                ]
            }
        )
    )
    harness = _Harness(tmp_path, llm)
    try:
        report = harness.service.tidy()

        assert report.skipped == 2
        assert report.proposed == 1
        assert harness.proposals("AI/INDEX.md") != []
        assert harness.proposals("AI/invented.md") == []
    finally:
        harness.close()


def test_tidy_respects_max_notes_bound(tmp_path: Path) -> None:
    _vault(tmp_path)
    llm = _ScriptedLLM(json.dumps({"actions": []}))
    harness = _Harness(tmp_path, llm)
    try:
        report = harness.service.tidy(max_notes=2)

        assert report.reviewed == 2
        # The prompt only listed the capped candidate set.
        prompt = llm.requests[0][1]["content"]
        assert "Review these 2 notes" in prompt
    finally:
        harness.close()


def test_tidy_auto_write_applies_immediately(tmp_path: Path) -> None:
    _vault(tmp_path)
    llm = _ScriptedLLM(
        json.dumps(
            {
                "actions": [
                    {
                        "kind": "tombstone",
                        "path": "AI/resin-curing.md",
                        "reason": "stale",
                    }
                ]
            }
        )
    )
    harness = _Harness(tmp_path, llm, access=FolderAccess.AUTO_WRITE)
    try:
        report = harness.service.tidy()

        assert report.applied == 1
        assert report.proposed == 0
        note = harness.session.scalar(
            select(Note).where(Note.path == "AI/resin-curing.md")
        )
        assert note is not None
        assert "Tombstoned during maintenance" in note.content
    finally:
        harness.close()


def test_tidy_first_party_applies_with_empty_folder_rules(tmp_path: Path) -> None:
    """The live failure: empty folder_rules must not deny every write.

    Maintenance is first-party: with no configured rules the internal
    catch-all policy applies the tidy immediately instead of denying it.
    """
    _vault(tmp_path)
    llm = _ScriptedLLM(
        json.dumps(
            {
                "actions": [
                    {
                        "kind": "tombstone",
                        "path": "AI/resin-curing.md",
                        "reason": "stale",
                    }
                ]
            }
        )
    )
    harness = _Harness(tmp_path, llm, folder_rules=())
    try:
        report = harness.service.tidy()

        assert report.applied == 1
        assert report.proposed == 0
        assert report.denied == 0
        note = harness.session.scalar(
            select(Note).where(Note.path == "AI/resin-curing.md")
        )
        assert note is not None
        assert "Tombstoned during maintenance" in note.content
        assert "Tombstoned during maintenance" in (
            tmp_path / "AI" / "resin-curing.md"
        ).read_text(encoding="utf-8")
    finally:
        harness.close()


def test_tidy_first_party_deeper_read_only_rule_still_wins(tmp_path: Path) -> None:
    """An explicit deeper folder rule beats the first-party catch-all."""
    _vault(tmp_path)
    (tmp_path / "AI" / "locked").mkdir()
    locked_body = OTHER_BODY
    (tmp_path / "AI" / "locked" / "secret.md").write_text(
        _note_file(["type: note", "status: active", "tags: [sealed]"], locked_body),
        encoding="utf-8",
    )
    llm = _ScriptedLLM(
        json.dumps(
            {
                "actions": [
                    {
                        "kind": "tombstone",
                        "path": "AI/resin-curing.md",
                        "reason": "stale",
                    },
                    {
                        "kind": "tombstone",
                        "path": "AI/locked/secret.md",
                        "reason": "also stale",
                    },
                ]
            }
        )
    )
    harness = _Harness(
        tmp_path,
        llm,
        folder_rules=(
            FolderRule(path=PurePosixPath("AI"), access=FolderAccess.AUTO_WRITE),
            FolderRule(path=PurePosixPath("AI/locked"), access=FolderAccess.READ),
        ),
    )
    try:
        report = harness.service.tidy()

        assert report.applied == 1
        assert report.denied == 1
        denied = [c for c in report.changes if c.status == "denied"]
        assert len(denied) == 1
        assert denied[0].path == "AI/locked/secret.md"
        assert "read-only" in denied[0].detail
        # The pinned folder is untouched; the auto-write rule applied.
        assert (tmp_path / "AI" / "locked" / "secret.md").read_text(
            encoding="utf-8"
        ).endswith(locked_body + "\n")
        assert "Tombstoned during maintenance" in (
            tmp_path / "AI" / "resin-curing.md"
        ).read_text(encoding="utf-8")
    finally:
        harness.close()


def test_tidy_leaves_agent_private_alone_without_principal(tmp_path: Path) -> None:
    """An unscoped tidy never reorganises agents' private memory."""
    _vault(tmp_path)
    (tmp_path / "AI" / "AgentPrivate" / "merlin").mkdir(parents=True)
    private_body = OTHER_BODY
    (tmp_path / "AI" / "AgentPrivate" / "merlin" / "secret.md").write_text(
        _note_file(["type: note", "status: active", "tags: [private]"], private_body),
        encoding="utf-8",
    )
    llm = _ScriptedLLM(
        json.dumps(
            {
                "actions": [
                    {
                        "kind": "tombstone",
                        "path": "AI/resin-curing.md",
                        "reason": "stale",
                    }
                ]
            }
        )
    )
    harness = _Harness(tmp_path, llm, folder_rules=(), agent_private_enabled=True)
    try:
        report = harness.service.tidy()

        # The private note is principal-gated: not even a candidate.
        assert report.reviewed == 4
        assert all(
            not c.path.startswith("AI/AgentPrivate/") for c in report.changes
        )
        assert report.applied == 1
        assert report.denied == 0
        prompt = llm.requests[0][1]["content"]
        assert "AI/AgentPrivate/merlin/secret.md" not in prompt
        assert (tmp_path / "AI" / "AgentPrivate" / "merlin" / "secret.md").read_text(
            encoding="utf-8"
        ).endswith(private_body + "\n")
    finally:
        harness.close()


def test_explicit_policy_beats_the_first_party_default(tmp_path: Path) -> None:
    """A token-scoped policy keeps exactly its own semantics."""
    _vault(tmp_path)
    llm = _ScriptedLLM(
        json.dumps(
            {
                "actions": [
                    {
                        "kind": "tombstone",
                        "path": "AI/resin-curing.md",
                        "reason": "stale",
                    }
                ]
            }
        )
    )
    harness = _Harness(tmp_path, llm, folder_rules=())
    try:
        restrictive = AccessPolicy(
            (FolderRule(path=PurePosixPath("AI"), access=FolderAccess.READ),)
        )
        report = harness.service.tidy(restrictive)

        # The catch-all would have auto-written; the explicit policy denies.
        assert report.denied == 1
        assert report.applied == 0
        assert report.proposed == 0
    finally:
        harness.close()


def test_tidy_does_not_requeue_pending_proposals(tmp_path: Path) -> None:
    _vault(tmp_path)
    llm = _ScriptedLLM(
        json.dumps(
            {
                "actions": [
                    {"kind": "tombstone", "path": "AI/resin-curing.md", "reason": "x"}
                ]
            }
        ),
        json.dumps({"actions": []}),
    )
    harness = _Harness(tmp_path, llm)
    try:
        first = harness.service.tidy()
        assert first.proposed == 1
        second = harness.service.tidy()
        # The pending note is excluded from the candidate set.
        assert second.reviewed == 3
        assert len(harness.proposals("AI/resin-curing.md")) == 1
    finally:
        harness.close()


# ----------------------------------------------------------------------
# Distill pass
# ----------------------------------------------------------------------


def test_distill_files_memories_under_maintenance_folder(tmp_path: Path) -> None:
    _vault(tmp_path)
    llm = _ScriptedLLM(
        json.dumps(
            {
                "memories": [
                    {
                        "title": "Always verify bed levelling",
                        "content": "Bed levelling must be verified before every print.",
                        "tags": ["printers"],
                    }
                ]
            }
        )
    )
    harness = _Harness(tmp_path, llm)
    try:
        report = harness.service.distill("Hax: remember to check the bed first.")

        assert report.mode == "distill"
        assert report.reviewed == 1
        assert report.proposed == 1
        changes = [c for c in report.changes if c.action == "distill"]
        assert len(changes) == 1
        path = changes[0].path
        assert path.startswith("AI/Maintenance/")
        assert path.endswith(".md")
        proposals = harness.proposals(path)
        assert len(proposals) == 1
        assert proposals[0].status == "pending"
        data = proposals[0].proposal_data or {}
        assert data["kind"] == "maintenance-distill"
        assert data["title"] == "Always verify bed levelling"
        assert "type: ai-memory" in proposals[0].content
        assert "ai-memory" in proposals[0].content
    finally:
        harness.close()


def test_distill_agent_scoping_lands_under_agent_private(tmp_path: Path) -> None:
    _vault(tmp_path)
    llm = _ScriptedLLM(
        json.dumps(
            {
                "memories": [
                    {
                        "title": "Merlin prefers cited sources",
                        "content": "Research answers must carry citations.",
                    }
                ]
            }
        )
    )
    # AgentPrivate is principal-gated: the harness must enable it for the
    # scoped distill to carry a principal that the gate accepts.
    harness = _Harness(tmp_path, llm, agent_private_enabled=True)
    try:
        report = harness.service.distill(
            "Merlin: always cite your sources in research reports.", agent="Merlin"
        )

        assert report.proposed == 1
        change = next(c for c in report.changes if c.action == "distill")
        assert change.path.startswith("AI/AgentPrivate/merlin/")
        proposal = harness.proposals(change.path)[0]
        data = proposal.proposal_data or {}
        assert data["agent"] == "Merlin"
        assert data["model"] == "stub-model"
        assert "merlin" in proposal.content
    finally:
        harness.close()


def test_distill_first_party_agent_scope_applies_under_agent_private(
    tmp_path: Path,
) -> None:
    """First-party distill for agent X writes into AgentPrivate/X/ directly."""
    _vault(tmp_path)
    llm = _ScriptedLLM(
        json.dumps(
            {
                "memories": [
                    {
                        "title": "Vesper owns the Friday review",
                        "content": "The Friday review is owned by Vesper.",
                    }
                ]
            }
        )
    )
    harness = _Harness(tmp_path, llm, folder_rules=(), agent_private_enabled=True)
    try:
        report = harness.service.distill(
            "Vesper: you own the Friday review from now on.", agent="Vesper"
        )

        assert report.applied == 1
        assert report.proposed == 0
        assert report.denied == 0
        change = next(c for c in report.changes if c.action == "distill")
        assert change.path.startswith("AI/AgentPrivate/vesper/")
        written = tmp_path / change.path
        assert written.is_file()
        assert "Vesper" in written.read_text(encoding="utf-8")
        proposal = harness.proposals(change.path)[0]
        assert proposal.status == "applied"
    finally:
        harness.close()


def test_distill_agent_scope_denied_when_agent_private_disabled(
    tmp_path: Path,
) -> None:
    """AgentPrivate stays off unless the configuration enables it."""
    _vault(tmp_path)
    llm = _ScriptedLLM(
        json.dumps(
            {
                "memories": [
                    {
                        "title": "Merlin prefers cited sources",
                        "content": "Research answers must carry citations.",
                    }
                ]
            }
        )
    )
    harness = _Harness(tmp_path, llm, folder_rules=())
    try:
        report = harness.service.distill("cite your sources", agent="Merlin")

        assert report.denied == 1
        assert report.applied == 0
        assert report.proposed == 0
    finally:
        harness.close()


def test_distill_dry_run_and_empty_input(tmp_path: Path) -> None:
    _vault(tmp_path)
    llm = _ScriptedLLM(
        json.dumps(
            {"memories": [{"title": "T", "content": "C"}, {"title": "", "content": ""}]}
        )
    )
    harness = _Harness(tmp_path, llm)
    try:
        report = harness.service.distill("some transcript", dry_run=True)

        assert report.dry_run is True
        assert report.skipped == 1
        planned = [c for c in report.changes if c.status == "planned"]
        assert len(planned) == 1
        assert harness.proposals() == []

        with pytest.raises(ValueError, match="non-empty text"):
            harness.service.distill("   ")
    finally:
        harness.close()


def test_distill_maps_bad_llm_output_to_error(tmp_path: Path) -> None:
    _vault(tmp_path)
    llm = _ScriptedLLM("I could not find any JSON here at all")
    harness = _Harness(tmp_path, llm)
    try:
        with pytest.raises(MaintenanceLLMError, match="no JSON object"):
            harness.service.distill("transcript")
        assert harness.proposals() == []
    finally:
        harness.close()


# ----------------------------------------------------------------------
# CLI
# ----------------------------------------------------------------------


@pytest.fixture(autouse=True)
def isolate_home(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: Any) -> None:
    monkeypatch.setenv("HOME", str(tmp_path_factory.mktemp("maint-home")))


def _cli_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HLM_VAULT_PATH", str(tmp_path))
    monkeypatch.setenv("HLM_INDEX_ROOT", "AI")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'catalog.db'}")
    monkeypatch.setenv("HLM_FOLDER_RULES", '[{"path":"AI","access":"propose-write"}]')
    # AgentPrivate is principal-gated; the agent-scoped distill below needs
    # it enabled for the scoped run to carry an accepted principal.
    monkeypatch.setenv("HLM_AGENT_PRIVATE_ENABLED", "true")
    monkeypatch.setenv("HLM_MAINT_LLM_BASE_URL", "http://localhost:8000/v1")
    monkeypatch.setenv("HLM_MAINT_LLM_MODEL", "stub-model")


def test_cli_maintain_and_distill_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harbor_ledger_memory.services import maintenance as module

    _vault(tmp_path)
    _cli_env(tmp_path, monkeypatch)
    responses = [
        _chat_body(
            json.dumps(
                {
                    "actions": [
                        {
                            "kind": "merge",
                            "path": "AI/print-baseline-copy.md",
                            "target": "AI/print-baseline.md",
                            "reason": "duplicate",
                        }
                    ]
                }
            )
        ),
        _chat_body(
            json.dumps(
                {
                    "actions": [
                        {
                            "kind": "merge",
                            "path": "AI/print-baseline-copy.md",
                            "target": "AI/print-baseline.md",
                            "reason": "duplicate",
                        }
                    ]
                }
            )
        ),
        _chat_body(
            json.dumps(
                {
                    "memories": [
                        {
                            "title": "Verify bed levelling",
                            "content": "Check the bed before every print.",
                        }
                    ]
                }
            )
        ),
    ]
    calls = {"n": 0}

    def fake_urlopen(request: Any, timeout: float = 0) -> _FakeResponse:
        body = responses[min(calls["n"], len(responses) - 1)]
        calls["n"] += 1
        return _FakeResponse(body)

    monkeypatch.setattr(module.urllib.request, "urlopen", fake_urlopen)
    runner = CliRunner()

    scan = runner.invoke(app, ["scan", "--json"])
    assert scan.exit_code == 0, scan.stdout

    dry = runner.invoke(app, ["maintain", "--dry-run", "--json"])
    assert dry.exit_code == 0, dry.stdout
    dry_payload = json.loads(dry.stdout)
    assert dry_payload["dry_run"] is True
    assert dry_payload["mode"] == "tidy"

    real = runner.invoke(app, ["maintain", "--json"])
    assert real.exit_code == 0, real.stdout
    real_payload = json.loads(real.stdout)
    assert real_payload["proposed"] == 1
    assert real_payload["changes"][0]["status"] == "proposed"

    distill = runner.invoke(
        app, ["distill", "check the bed before printing", "--agent", "merlin", "--json"]
    )
    assert distill.exit_code == 0, distill.stdout
    distill_payload = json.loads(distill.stdout)
    assert distill_payload["proposed"] == 1
    assert distill_payload["changes"][0]["path"].startswith("AI/AgentPrivate/merlin/")


def test_cli_maintain_without_configuration_fails_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _vault(tmp_path)
    monkeypatch.setenv("HLM_VAULT_PATH", str(tmp_path))
    monkeypatch.setenv("HLM_INDEX_ROOT", "AI")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'catalog.db'}")
    runner = CliRunner()

    scan = runner.invoke(app, ["scan", "--json"])
    assert scan.exit_code == 0, scan.stdout
    result = runner.invoke(app, ["maintain"])

    assert result.exit_code == 1
    assert "not configured" in result.stdout + getattr(result, "stderr", "")


def test_cli_distill_requires_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _vault(tmp_path)
    _cli_env(tmp_path, monkeypatch)
    runner = CliRunner()

    result = runner.invoke(app, ["distill", ""])

    assert result.exit_code == 2


# ----------------------------------------------------------------------
# REST endpoints
# ----------------------------------------------------------------------


def test_api_maintenance_endpoints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi.testclient import TestClient

    from harbor_ledger_memory.api.app import create_app
    from harbor_ledger_memory.config import ApiSettings
    from harbor_ledger_memory.services import maintenance as module

    _vault(tmp_path)
    # The AgentPrivate namespace root is reserved by design; agent folders
    # must already exist (as they do in the live vault).
    (tmp_path / "AI" / "AgentPrivate" / "merlin").mkdir(parents=True)
    settings = Settings(
        vault_path=tmp_path,
        index_root=PurePosixPath("AI"),
        database_url=f"sqlite:///{tmp_path / 'catalog.db'}",
        api=ApiSettings(enabled=True),
        folder_rules=(
            FolderRule(path=PurePosixPath("AI"), access=FolderAccess.AUTO_WRITE),
        ),
        agent_private_enabled=True,
        maintenance=MaintenanceSettings(
            llm_base_url="http://localhost:8000/v1", llm_model="stub-model"
        ),
    )
    # Seed the catalog so the tidy pass has candidates.
    engine = create_database(settings.database_url)
    session: Session = CatalogSession(bind=engine)
    try:
        ScanService(VaultBoundary(settings), session).full_scan()
    finally:
        session.close()
        engine.dispose()

    responses = [
        _chat_body(
            json.dumps(
                {
                    "actions": [
                        {
                            "kind": "tombstone",
                            "path": "AI/resin-curing.md",
                            "reason": "stale",
                        }
                    ]
                }
            )
        ),
        _chat_body(
            json.dumps(
                {"memories": [{"title": "Check the bed", "content": "Bed first."}]}
            )
        ),
    ]
    calls = {"n": 0}

    def fake_urlopen(request: Any, timeout: float = 0) -> _FakeResponse:
        body = responses[min(calls["n"], len(responses) - 1)]
        calls["n"] += 1
        return _FakeResponse(body)

    monkeypatch.setattr(module.urllib.request, "urlopen", fake_urlopen)

    app = create_app(settings)
    import uuid

    token = app.state.token_service.create(
        f"maint-{uuid.uuid4().hex}",
        rules=[FolderRule(path=PurePosixPath("."), access=FolderAccess.AUTO_WRITE)],
        admin=True,
        agent_principal="merlin",
    ).plaintext
    with TestClient(app, headers={"Authorization": f"Bearer {token}"}) as client:
        settings_view = client.get("/api/v1/settings")
        assert settings_view.status_code == 200
        assert settings_view.json()["maintenance"] == {
            "enabled": True,
            "llm_model": "stub-model",
            "llm_base_url": "http://localhost:8000/v1",
            "max_notes_per_run": 25,
        }

        tidy = client.post("/api/v1/maintenance/tidy", json={"dry_run": True})
        assert tidy.status_code == 200, tidy.text
        payload = tidy.json()
        assert payload["dry_run"] is True
        assert payload["mode"] == "tidy"
        assert payload["changes"][0]["status"] == "planned"

        distill = client.post(
            "/api/v1/maintenance/distill",
            json={"text": "remember to check the bed", "agent": "merlin"},
        )
        assert distill.status_code == 200, distill.text
        report = distill.json()
        assert report["applied"] == 1
        change = report["changes"][0]
        assert change["path"].startswith("AI/AgentPrivate/merlin/")
        assert (tmp_path / change["path"]).exists()

        # A different agent's private folder is off limits for this token.
        foreign = client.post(
            "/api/v1/maintenance/distill",
            json={"text": "secret merlin habit", "agent": "stoker"},
        )
        assert foreign.status_code == 200, foreign.text
        assert foreign.json()["denied"] == 1

        empty = client.post("/api/v1/maintenance/distill", json={"text": "  "})
        assert empty.status_code == 422


def test_api_maintenance_unconfigured_conflict(tmp_path: Path) -> None:
    from conftest import authed_client

    _vault(tmp_path)
    settings = Settings(
        vault_path=tmp_path,
        index_root=PurePosixPath("AI"),
        database_url=f"sqlite:///{tmp_path / 'catalog.db'}",
    )
    with authed_client(settings) as client:
        tidy = client.post("/api/v1/maintenance/tidy", json={})
        assert tidy.status_code == 409
        assert "not configured" in tidy.json()["detail"]
        claims = client.post("/api/v1/maintenance/claims", json={})
        assert claims.status_code == 409
        assert "not configured" in claims.json()["detail"]


# ----------------------------------------------------------------------
# Phase 2b: the claims mode (LLM claim extraction)
# ----------------------------------------------------------------------


_CLAIMS_RESPONSE = json.dumps(
    {
        "claims": [
            {
                "path": "AI/print-baseline.md",
                "subject": "printer hot end",
                "predicate": "Hot End Temperature",
                "value": "230 degrees",
                "claim_text": "The hot end runs at 230 degrees.",
                "confidence": 0.9,
            }
        ]
    }
)


def test_claims_mode_proposes_claims_block(tmp_path: Path) -> None:
    _vault(tmp_path)
    llm = _ScriptedLLM(_CLAIMS_RESPONSE)
    harness = _Harness(tmp_path, llm)
    try:
        report = harness.service.claims()

        assert report.mode == "claims"
        assert report.reviewed == 4  # 3 content notes + the index note
        assert report.proposed == 1
        assert report.applied == 0
        assert report.denied == 0
        assert report.skipped == 0

        proposal = harness.proposals("AI/print-baseline.md")
        assert len(proposal) == 1
        assert proposal[0].status == "pending"
        data = proposal[0].proposal_data or {}
        assert data["kind"] == "maintenance-claims"
        assert data["claims"][0]["predicate"] == "hot_end_temperature"
        assert data["claims"][0]["confidence"] == 0.9
        # The proposed content carries the frontmatter claims block and
        # keeps the original body.
        assert "claims:" in proposal[0].content
        assert "hot_end_temperature" in proposal[0].content
        assert "two hundred thirty" in proposal[0].content

        # The prompt carried the system prompt plus the note listing.
        assert len(llm.requests) == 1
        assert llm.requests[0][0]["role"] == "system"
        assert "AI/print-baseline.md" in llm.requests[0][1]["content"]
    finally:
        harness.close()


def test_claims_dry_run_writes_nothing(tmp_path: Path) -> None:
    _vault(tmp_path)
    llm = _ScriptedLLM(_CLAIMS_RESPONSE)
    harness = _Harness(tmp_path, llm)
    try:
        report = harness.service.claims(dry_run=True)

        assert report.dry_run is True
        assert report.proposed == 0
        assert report.applied == 0
        assert [c.status for c in report.changes] == ["planned"]
        assert harness.proposals() == []
    finally:
        harness.close()


def test_claims_annotates_contradictions_without_blocking(tmp_path: Path) -> None:
    # The scan already reconciled ``status: active`` for this note; an
    # LLM claim on the same subject and predicate with a different value
    # must be annotated, not blocked (design note decision 2).
    _vault(tmp_path)
    llm = _ScriptedLLM(
        json.dumps(
            {
                "claims": [
                    {
                        "path": "AI/print-baseline.md",
                        "subject": "AI/print-baseline.md",
                        "predicate": "status",
                        "value": "archived",
                    }
                ]
            }
        )
    )
    harness = _Harness(tmp_path, llm)
    try:
        report = harness.service.claims()

        assert report.proposed == 1
        proposal = harness.proposals("AI/print-baseline.md")
        assert len(proposal) == 1
        data = proposal[0].proposal_data or {}
        contradictions = data["contradictions"]
        assert len(contradictions) == 1
        annotation = contradictions[0]
        assert annotation["predicate"] == "status"
        assert annotation["current_value"] == "active"
        assert annotation["proposed_value"] == "archived"
        assert annotation["cross_note"] is False
    finally:
        harness.close()


def test_claims_skips_invalid_entries(tmp_path: Path) -> None:
    _vault(tmp_path)
    llm = _ScriptedLLM(
        json.dumps(
            {
                "claims": [
                    # Unknown path.
                    {
                        "path": "AI/invented.md",
                        "subject": "x",
                        "predicate": "y",
                        "value": "z",
                    },
                    # Missing value.
                    {"path": "AI/INDEX.md", "subject": "x", "predicate": "y"},
                    # Valid entry, then a duplicate subject/predicate.
                    {
                        "path": "AI/resin-curing.md",
                        "subject": "wash cycle",
                        "predicate": "duration",
                        "value": "10 minutes",
                    },
                    {
                        "path": "AI/resin-curing.md",
                        "subject": "wash cycle",
                        "predicate": "duration",
                        "value": "5 minutes",
                    },
                ]
            }
        )
    )
    harness = _Harness(tmp_path, llm)
    try:
        report = harness.service.claims()

        assert report.skipped == 3
        assert report.proposed == 1
        assert harness.proposals("AI/invented.md") == []
        assert harness.proposals("AI/INDEX.md") == []
        assert len(harness.proposals("AI/resin-curing.md")) == 1
    finally:
        harness.close()


def test_claims_auto_write_applies_and_reconciles(tmp_path: Path) -> None:
    # End-to-end: the applied write's frontmatter claims block is
    # reconciled into the claims ledger by the deferred scan.
    _vault(tmp_path)
    llm = _ScriptedLLM(_CLAIMS_RESPONSE)
    harness = _Harness(tmp_path, llm, access=FolderAccess.AUTO_WRITE)
    try:
        report = harness.service.claims()

        assert report.applied == 1
        assert report.proposed == 0
        rows = list(
            harness.session.scalars(
                select(Claim).where(
                    Claim.note_path == "AI/print-baseline.md",
                    Claim.source == "maintenance-llm",
                )
            ).all()
        )
        assert len(rows) == 1
        assert rows[0].predicate == "hot_end_temperature"
        assert rows[0].value == "230 degrees"
        assert rows[0].confidence == 0.9
        assert rows[0].status == "active"
        # The vault file itself carries the block.
        assert "hot_end_temperature" in (
            tmp_path / "AI" / "print-baseline.md"
        ).read_text(encoding="utf-8")
    finally:
        harness.close()


def test_api_claims_endpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi.testclient import TestClient

    from harbor_ledger_memory.api.app import create_app
    from harbor_ledger_memory.config import ApiSettings
    from harbor_ledger_memory.services import maintenance as module

    _vault(tmp_path)
    settings = Settings(
        vault_path=tmp_path,
        index_root=PurePosixPath("AI"),
        database_url=f"sqlite:///{tmp_path / 'catalog.db'}",
        api=ApiSettings(enabled=True),
        folder_rules=(
            FolderRule(path=PurePosixPath("AI"), access=FolderAccess.AUTO_WRITE),
        ),
        maintenance=MaintenanceSettings(
            llm_base_url="http://localhost:8000/v1", llm_model="stub-model"
        ),
    )
    engine = create_database(settings.database_url)
    session: Session = CatalogSession(bind=engine)
    try:
        ScanService(VaultBoundary(settings), session).full_scan()
    finally:
        session.close()
        engine.dispose()

    monkeypatch.setattr(
        module.urllib.request,
        "urlopen",
        lambda request, timeout=0: _FakeResponse(_chat_body(_CLAIMS_RESPONSE)),
    )

    app = create_app(settings)
    import uuid

    token = app.state.token_service.create(
        f"claims-{uuid.uuid4().hex}",
        rules=[FolderRule(path=PurePosixPath("AI"), access=FolderAccess.AUTO_WRITE)],
        admin=True,
        agent_principal="merlin",
    ).plaintext
    with TestClient(app, headers={"Authorization": f"Bearer {token}"}) as client:
        response = client.post(
            "/api/v1/maintenance/claims", json={"dry_run": True, "max_notes": 5}
        )
        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["mode"] == "claims"
        assert payload["dry_run"] is True
        assert payload["reviewed"] >= 1
        assert any(
            change["action"] == "claims" for change in payload["changes"]
        )
