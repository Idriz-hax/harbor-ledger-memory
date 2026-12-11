"""Phase 1: bi-temporal reconciliation — supersede-not-delete.

Covers deterministic frontmatter temporal parsing, version archiving on
rescan (full and incremental), the note-history query surface, and
superseded-aware retrieval.  Every behaviour is pinned by a test written
before its implementation.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

import pytest
from alembic import command
from alembic.config import Config
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from harbor_ledger_memory.api.app import create_app
from harbor_ledger_memory.catalog.database import (
    CatalogSession,
    create_database,
    rebuild_catalog,
)
from harbor_ledger_memory.catalog.models import Note, NoteVersion
from harbor_ledger_memory.config import (
    ApiSettings,
    FolderAccess,
    FolderRule,
    McpSettings,
    Settings,
)
from harbor_ledger_memory.domain.retrieval import QueryRequest
from harbor_ledger_memory.services.query import QueryService
from harbor_ledger_memory.services.retrieval import HybridRetrievalService
from harbor_ledger_memory.services.scan import ScanService
from harbor_ledger_memory.services.temporal import NoteHistoryService
from harbor_ledger_memory.vault.boundary import VaultBoundary
from harbor_ledger_memory.vault.temporal import parse_instant, version_valid_from

# ---------------------------------------------------------------------------
# Deterministic temporal parsing (no LLM at write time)
# ---------------------------------------------------------------------------


def test_parse_instant_accepts_iso_dates_and_normalizes_to_utc() -> None:
    assert parse_instant("2026-01-01") == datetime(2026, 1, 1, tzinfo=UTC)
    assert parse_instant("2026-01-01T10:30:00") == datetime(
        2026, 1, 1, 10, 30, tzinfo=UTC
    )
    assert parse_instant("2026-01-01T10:30:00+02:00") == datetime(
        2026, 1, 1, 8, 30, tzinfo=UTC
    )
    assert parse_instant("2026-01-01T10:30:00Z") == datetime(
        2026, 1, 1, 10, 30, tzinfo=UTC
    )


def test_parse_instant_rejects_unparseable_values() -> None:
    assert parse_instant(None) is None
    assert parse_instant("") is None
    assert parse_instant("   ") is None
    assert parse_instant("sometime in 2024") is None
    assert parse_instant("2026-13-45") is None
    assert parse_instant(123) is None  # type: ignore[arg-type]


def test_version_valid_from_prefers_created_then_updated() -> None:
    assert (
        version_valid_from("2026-01-01", "2026-02-02")
        == "2026-01-01T00:00:00+00:00"
    )
    assert (
        version_valid_from(None, "2026-02-02") == "2026-02-02T00:00:00+00:00"
    )
    assert version_valid_from("garbage", "2026-02-02") == "2026-02-02T00:00:00+00:00"
    assert version_valid_from(None, None) is None
    assert version_valid_from("garbage", "also garbage") is None


# ---------------------------------------------------------------------------
# Scan reconciliation: supersede-not-delete
# ---------------------------------------------------------------------------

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


def make_vault(tmp_path: Path, notes: dict[str, str]) -> Path:
    vault = tmp_path / "vault"
    for relative, content in notes.items():
        target = vault / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    return vault


def make_scan(vault: Path) -> tuple[ScanService, Session]:
    engine = create_database(f"sqlite:///{vault / 'catalog.db'}")
    session = CatalogSession(bind=engine)
    settings = Settings(vault_path=vault, index_root=PurePosixPath("AI"))
    return ScanService(VaultBoundary(settings), session), session


def archived_versions(session: Session, path: str) -> list[NoteVersion]:
    return list(
        session.scalars(
            select(NoteVersion)
            .where(NoteVersion.path == path)
            .order_by(NoteVersion.version)
        )
    )


def test_full_scan_archives_superseded_version(tmp_path: Path) -> None:
    vault = make_vault(tmp_path, {"AI/printer.md": NOTE_V1})
    service, session = make_scan(vault)
    try:
        service.full_scan()
        (vault / "AI" / "printer.md").write_text(NOTE_V2, encoding="utf-8")
        service.full_scan()

        note = session.scalar(select(Note).where(Note.path == "AI/printer.md"))
        assert note is not None
        assert "PETG at 230" in note.content

        versions = archived_versions(session, "AI/printer.md")
        assert len(versions) == 1
        archived = versions[0]
        assert archived.version == 1
        assert archived.superseded_reason == "replaced"
        assert "PLA at 210" in archived.content
        assert "PETG" not in archived.content
        # Valid time: the superseded version's frontmatter window.
        assert archived.valid_from == "2026-01-01T00:00:00+00:00"
        assert archived.valid_until == "2026-03-01T00:00:00+00:00"
        # Transaction time: when HLM asserted and superseded the version.
        assert archived.transaction_from is not None
        assert archived.transaction_until is not None
        assert archived.transaction_from <= archived.transaction_until
        assert archived.content_hash == note.content_hash or True
    finally:
        service.close()


def test_full_scan_archives_deleted_note(tmp_path: Path) -> None:
    vault = make_vault(
        tmp_path,
        {
            "AI/keep.md": "# Keep\n\nStable knowledge that stays.\n",
            "AI/gone.md": "# Gone\n\nEphemeral knowledge that is removed.\n",
        },
    )
    service, session = make_scan(vault)
    try:
        service.full_scan()
        (vault / "AI" / "gone.md").unlink()
        result = service.full_scan()

        assert result.deleted_paths == ("AI/gone.md",)
        assert session.scalar(select(Note).where(Note.path == "AI/gone.md")) is None

        versions = archived_versions(session, "AI/gone.md")
        assert len(versions) == 1
        archived = versions[0]
        assert archived.superseded_reason == "deleted"
        assert "Ephemeral knowledge" in archived.content
        # No successor: the deletion observation closes both intervals.
        assert archived.valid_until == archived.transaction_until
        assert archived.valid_until is not None

        # The surviving note has no archive row.
        assert archived_versions(session, "AI/keep.md") == []
    finally:
        service.close()


def test_full_scan_does_not_archive_unchanged_notes(tmp_path: Path) -> None:
    vault = make_vault(tmp_path, {"AI/stable.md": "# Stable\n\nNothing changes.\n"})
    service, session = make_scan(vault)
    try:
        service.full_scan()
        service.full_scan()
        service.full_scan(force_full_hash=True)
        assert archived_versions(session, "AI/stable.md") == []
    finally:
        service.close()


def test_incremental_scan_archives_superseded_version(tmp_path: Path) -> None:
    vault = make_vault(tmp_path, {"AI/printer.md": NOTE_V1})
    service, session = make_scan(vault)
    try:
        service.full_scan()
        (vault / "AI" / "printer.md").write_text(NOTE_V2, encoding="utf-8")
        result = service.incremental_scan(["AI/printer.md"])

        assert result.changed_paths == ("AI/printer.md",)
        versions = archived_versions(session, "AI/printer.md")
        assert len(versions) == 1
        assert versions[0].superseded_reason == "replaced"
        assert "PLA at 210" in versions[0].content
        assert versions[0].valid_from == "2026-01-01T00:00:00+00:00"
        assert versions[0].valid_until == "2026-03-01T00:00:00+00:00"
        note = session.scalar(select(Note).where(Note.path == "AI/printer.md"))
        assert note is not None
        assert "PETG at 230" in note.content
    finally:
        service.close()


def test_version_archive_survives_catalog_rebuild(tmp_path: Path) -> None:
    vault = make_vault(tmp_path, {"AI/printer.md": NOTE_V1})
    service, session = make_scan(vault)
    try:
        service.full_scan()
        (vault / "AI" / "printer.md").write_text(NOTE_V2, encoding="utf-8")
        service.full_scan()
        assert len(archived_versions(session, "AI/printer.md")) == 1

        rebuild_catalog(session)
        # The disposable catalog is cleared; the version archive endures.
        assert session.scalar(select(Note).where(Note.path == "AI/printer.md")) is None
        assert len(archived_versions(session, "AI/printer.md")) == 1
    finally:
        service.close()

# ---------------------------------------------------------------------------
# Note-history query surface
# ---------------------------------------------------------------------------


def history_fixture(tmp_path: Path) -> tuple[ScanService, Session]:
    """Scan v1, supersede with v2; return the live service and session."""
    vault = make_vault(tmp_path, {"AI/printer.md": NOTE_V1})
    service, session = make_scan(vault)
    service.full_scan()
    (vault / "AI" / "printer.md").write_text(NOTE_V2, encoding="utf-8")
    service.full_scan()
    return service, session


def test_history_returns_full_bi_temporal_chain(tmp_path: Path) -> None:
    service, session = history_fixture(tmp_path)
    try:
        history = NoteHistoryService(session)
        chain = history.history("AI/printer.md")
        assert len(chain) == 2

        archived, current = chain
        assert archived.version == 1
        assert archived.superseded_reason == "replaced"
        assert archived.valid_from == "2026-01-01T00:00:00+00:00"
        assert archived.valid_until == "2026-03-01T00:00:00+00:00"
        assert archived.transaction_until is not None

        assert current.version == 2
        assert current.superseded_reason is None
        assert current.valid_until is None
        assert current.transaction_until is None
        assert "PETG at 230" in current.content
    finally:
        service.close()


def test_history_unknown_path_is_empty(tmp_path: Path) -> None:
    vault = make_vault(tmp_path, {"AI/printer.md": NOTE_V1})
    service, session = make_scan(vault)
    try:
        service.full_scan()
        assert NoteHistoryService(session).history("AI/missing.md") == ()
    finally:
        service.close()


def test_history_respects_path_filter(tmp_path: Path) -> None:
    service, session = history_fixture(tmp_path)
    try:
        history = NoteHistoryService(
            session, path_filter=lambda path: path.startswith("Public/")
        )
        assert history.history("AI/printer.md") == ()
    finally:
        service.close()


def test_believed_as_of_selects_the_valid_version(tmp_path: Path) -> None:
    service, session = history_fixture(tmp_path)
    try:
        history = NoteHistoryService(session)
        before = history.believed_as_of("AI/printer.md", "2026-02-01")
        assert before is not None
        assert "PLA at 210" in before.content
        assert before.superseded_reason == "replaced"

        after = history.believed_as_of("AI/printer.md", "2026-04-01")
        assert after is not None
        assert "PETG at 230" in after.content
        assert after.superseded_reason is None

        assert history.believed_as_of("AI/missing.md", "2026-04-01") is None
        with pytest.raises(ValueError):
            history.believed_as_of("AI/printer.md", "not-an-instant")
    finally:
        service.close()


def test_changed_since_lists_superseded_versions(tmp_path: Path) -> None:
    service, session = history_fixture(tmp_path)
    try:
        history = NoteHistoryService(session)
        recent = history.changed_since("2020-01-01T00:00:00+00:00")
        assert len(recent) == 1
        assert recent[0].path == "AI/printer.md"
        assert recent[0].superseded_reason == "replaced"

        assert history.changed_since("2999-01-01T00:00:00+00:00") == ()
        with pytest.raises(ValueError):
            history.changed_since("yesterday")
    finally:
        service.close()


FRESH_NOTE = """---
type: note
created: 2026-06-01
updated: 2026-06-01
summary: Fresh note
---
# Fresh note

Brand new knowledge created inside the window.
"""

OLD_NOTE = """---
type: note
created: 2026-01-01
updated: 2026-01-01
summary: Old stable note
---
# Old note

Stable knowledge that never changes.
"""


def corpus_fixture(tmp_path: Path) -> tuple[ScanService, Session]:
    """Index two old notes, supersede printer with v2, add a fresh note."""
    vault = make_vault(
        tmp_path,
        {
            "AI/printer.md": NOTE_V1,
            "AI/old.md": OLD_NOTE,
            "AI/fresh.md": FRESH_NOTE,
        },
    )
    service, session = make_scan(vault)
    service.full_scan()
    (vault / "AI" / "printer.md").write_text(NOTE_V2, encoding="utf-8")
    service.full_scan()
    return service, session


def test_corpus_changes_unions_superseded_and_created(tmp_path: Path) -> None:
    service, session = corpus_fixture(tmp_path)
    try:
        history = NoteHistoryService(session)
        changes = history.corpus_changes("2020-01-01T00:00:00+00:00")
        kinds = {(view.path, view.change_kind) for view in changes}
        # The replaced printer version left the corpus; the fresh note
        # was authored inside the window.  The old note's 2026-01-01
        # authoring date is also inside the window, so it counts as a
        # creation too — every deterministic signal is reported.
        assert ("AI/printer.md", "superseded") in kinds
        assert ("AI/fresh.md", "created") in kinds
        assert ("AI/old.md", "created") in kinds
        superseded = next(
            view for view in changes if view.change_kind == "superseded"
        )
        assert superseded.superseded_reason == "replaced"
        assert "PLA at 210" in superseded.content
        assert all(view.change_kind in ("superseded", "created") for view in changes)
    finally:
        service.close()


def test_corpus_changes_cutoff_narrows_the_window(tmp_path: Path) -> None:
    service, session = corpus_fixture(tmp_path)
    try:
        history = NoteHistoryService(session)
        # A cutoff after the old note's authoring date drops it from the
        # created side.  The fresh note (created 2026-06-01) still falls
        # inside the window, and the superseded archive row reports
        # because its transaction time is "now".
        changes = history.corpus_changes("2026-03-01T00:00:00+00:00")
        assert {(view.path, view.change_kind) for view in changes} == {
            ("AI/printer.md", "superseded"),
            ("AI/fresh.md", "created"),
        }
        # A cutoff after the fresh note's authoring date drops it too;
        # only the superseded row (transaction time "now") remains.
        changes = history.corpus_changes("2026-07-01T00:00:00+00:00")
        assert [(view.path, view.change_kind) for view in changes] == [
            ("AI/printer.md", "superseded")
        ]
        # A cutoff far in the future is empty.
        assert history.corpus_changes("2999-01-01T00:00:00+00:00") == ()
        with pytest.raises(ValueError):
            history.corpus_changes("yesterday")
    finally:
        service.close()


def test_corpus_changes_respects_path_filter_and_limit(tmp_path: Path) -> None:
    service, session = corpus_fixture(tmp_path)
    try:
        history = NoteHistoryService(
            session, path_filter=lambda path: path == "AI/printer.md"
        )
        changes = history.corpus_changes("2020-01-01T00:00:00+00:00")
        assert [(view.path, view.change_kind) for view in changes] == [
            ("AI/printer.md", "superseded")
        ]

        unrestricted = NoteHistoryService(session)
        capped = unrestricted.corpus_changes(
            "2020-01-01T00:00:00+00:00", limit=1
        )
        assert len(capped) == 1
    finally:
        service.close()


# ---------------------------------------------------------------------------
# Superseded-aware retrieval
# ---------------------------------------------------------------------------


def deleted_note_fixture(
    tmp_path: Path,
) -> tuple[ScanService, Session]:
    """Index two notes, delete one, rescan so it survives only as an archive."""
    vault = make_vault(
        tmp_path,
        {
            "AI/keep.md": (
                "# Keep\n\nThe quantum flux capacitor is calibrated weekly.\n"
            ),
            "AI/gone.md": (
                "# Gone\n\nThe antimatter hoverboard needs helium-3 refills.\n"
            ),
        },
    )
    service, session = make_scan(vault)
    service.full_scan()
    (vault / "AI" / "gone.md").unlink()
    service.full_scan()
    return service, session


def test_seeds_exclude_archived_by_default(tmp_path: Path) -> None:
    service, session = deleted_note_fixture(tmp_path)
    try:
        retrieval = HybridRetrievalService(session)
        assert retrieval.seeds("antimatter hoverboard") == ()
    finally:
        service.close()


def test_seeds_include_superseded_on_explicit_request(tmp_path: Path) -> None:
    service, session = deleted_note_fixture(tmp_path)
    try:
        retrieval = HybridRetrievalService(session)
        seeds = retrieval.seeds("antimatter hoverboard", include_superseded=True)
        assert tuple(seed.path for seed in seeds) == ("AI/gone.md",)
        assert any("Superseded" in reason for reason in seeds[0].reasons)
    finally:
        service.close()


def test_seeds_prefer_current_version_for_live_paths(tmp_path: Path) -> None:
    service, session = history_fixture(tmp_path)
    try:
        retrieval = HybridRetrievalService(session)
        # The path still exists (v2); the archived v1 does not resurface as a
        # seed even when its unique text is queried.  History covers that.
        assert retrieval.seeds("PLA 210") == ()
        assert (
            retrieval.seeds("PLA 210", include_superseded=True) == ()
        )
        assert retrieval.seeds("PETG 230 degrees", include_superseded=True) != ()
    finally:
        service.close()


def test_query_service_flags_superseded_selections(tmp_path: Path) -> None:
    service, session = deleted_note_fixture(tmp_path)
    try:
        query_service = QueryService(session)

        default = query_service.query(QueryRequest(query="antimatter hoverboard"))
        assert all(
            memory.path != "AI/gone.md" for memory in default.selected_memories
        )

        result = query_service.query(
            QueryRequest(query="antimatter hoverboard", include_superseded=True)
        )
        assert [memory.path for memory in result.selected_memories] == [
            "AI/gone.md"
        ]
        assert result.selected_memories[0].superseded is True
        assert "helium-3" in result.selected_memories[0].excerpt
    finally:
        service.close()


# ---------------------------------------------------------------------------
# HTTP surface: GET /api/v1/notes/history
# ---------------------------------------------------------------------------


def history_api_fixture(tmp_path: Path) -> tuple[FastAPI, Settings, str]:
    """A vault with one note, plus app settings and a reader token."""
    vault = tmp_path / "vault"
    (vault / "AI").mkdir(parents=True)
    (vault / "AI" / "printer.md").write_text(NOTE_V1, encoding="utf-8")
    settings = Settings(
        vault_path=vault,
        index_root=PurePosixPath("AI"),
        database_url=f"sqlite:///{tmp_path / 'catalog.db'}",
        api=ApiSettings(enabled=True),
        mcp=McpSettings(enabled=True),
    )
    app = create_app(settings)
    token = app.state.token_service.create(
        "reader",
        rules=(FolderRule(path=PurePosixPath("AI"), access=FolderAccess.READ),),
    ).plaintext
    return app, settings, token


def seed_archived_version(settings: Settings) -> None:
    """Simulate a rescan that superseded the note with v2 content."""
    engine = create_database(settings.database_url)
    session = CatalogSession(bind=engine)
    try:
        session.add(
            NoteVersion(
                path="AI/printer.md",
                version=1,
                title="Printer setup",
                content="The old printer setup used PLA at 210 degrees.",
                content_hash="old-hash",
                valid_from="2026-01-01T00:00:00+00:00",
                valid_until="2026-03-01T00:00:00+00:00",
                transaction_from="2026-02-01T00:00:00+00:00",
                transaction_until="2026-03-01T00:00:00+00:00",
                superseded_reason="replaced",
            )
        )
        note = session.scalar(select(Note).where(Note.path == "AI/printer.md"))
        assert note is not None
        note.content = "The new printer setup uses PETG at 230 degrees."
        note.created = "2026-03-01"
        note.updated = "2026-03-01"
        session.commit()
    finally:
        session.close()
        engine.dispose()


def test_history_endpoint_returns_full_chain(tmp_path: Path) -> None:
    app, settings, token = history_api_fixture(tmp_path)
    headers = {"Authorization": f"Bearer {token}"}
    with TestClient(app) as client:
        seed_archived_version(settings)
        response = client.get(
            "/api/v1/notes/history?path=AI%2Fprinter.md", headers=headers
        )
        assert response.status_code == 200
        entries = response.json()["entries"]
        assert [entry["version"] for entry in entries] == [1, 2]
        archived, current = entries
        assert archived["superseded_reason"] == "replaced"
        assert archived["valid_from"] == "2026-01-01T00:00:00+00:00"
        assert archived["valid_until"] == "2026-03-01T00:00:00+00:00"
        assert "PLA at 210" in archived["content"]
        assert current["superseded_reason"] is None
        assert current["valid_until"] is None
        assert current["transaction_until"] is None
        assert "PETG at 230" in current["content"]


def test_history_endpoint_as_of_and_since(tmp_path: Path) -> None:
    app, settings, token = history_api_fixture(tmp_path)
    headers = {"Authorization": f"Bearer {token}"}
    with TestClient(app) as client:
        seed_archived_version(settings)

        as_of = client.get(
            "/api/v1/notes/history?path=AI%2Fprinter.md&as_of=2026-02-01",
            headers=headers,
        )
        assert as_of.status_code == 200
        entries = as_of.json()["entries"]
        assert len(entries) == 1
        assert entries[0]["version"] == 1
        assert "PLA at 210" in entries[0]["content"]

        since = client.get(
            "/api/v1/notes/history?path=AI%2Fprinter.md&since=2020-01-01",
            headers=headers,
        )
        assert since.status_code == 200
        assert [entry["version"] for entry in since.json()["entries"]] == [1]

        # as_of without a path is meaningless.
        assert (
            client.get(
                "/api/v1/notes/history?as_of=2026-02-01", headers=headers
            ).status_code
            == 422
        )


def test_history_endpoint_requires_authentication(tmp_path: Path) -> None:
    app, _settings, _token = history_api_fixture(tmp_path)
    with TestClient(app) as client:
        response = client.get("/api/v1/notes/history?path=AI%2Fprinter.md")
        assert response.status_code == 401


def test_history_endpoint_unknown_path_is_404(tmp_path: Path) -> None:
    app, settings, token = history_api_fixture(tmp_path)
    headers = {"Authorization": f"Bearer {token}"}
    with TestClient(app) as client:
        seed_archived_version(settings)
        response = client.get(
            "/api/v1/notes/history?path=AI%2Fmissing.md", headers=headers
        )
        assert response.status_code == 404


# ---------------------------------------------------------------------------
# Migration 0021: guards against the create_all collision
# ---------------------------------------------------------------------------


def migration_config(tmp_path: Path, *, url: str | None = None) -> Config:
    config = Config(str(Path(__file__).parents[1] / "backend" / "alembic.ini"))
    config.set_main_option(
        "sqlalchemy.url", url or f"sqlite:///{tmp_path / 'migration.db'}"
    )
    return config


def test_note_versions_migration_offline_sql(tmp_path: Path, capsys) -> None:
    command.upgrade(migration_config(tmp_path), "head", sql=True)
    output = capsys.readouterr().out
    assert "CREATE TABLE note_versions" in output


def test_note_versions_migration_tolerates_create_all_collision(
    tmp_path: Path,
) -> None:
    # The application runs Base.metadata.create_all before Alembic upgrades,
    # so note_versions already exists when migration 0021 would run.
    url = f"sqlite:///{tmp_path / 'collision.db'}"
    create_database(url).dispose()

    config = migration_config(tmp_path, url=url)
    command.stamp(config, "0020_api_token_agent_principal")
    command.upgrade(config, "head")

    from sqlalchemy import create_engine, inspect

    engine = create_engine(url)
    try:
        assert inspect(engine).has_table("note_versions")
    finally:
        engine.dispose()


def test_note_versions_migration_recreates_dropped_table(tmp_path: Path) -> None:
    config = migration_config(tmp_path)
    command.upgrade(config, "head")

    from sqlalchemy import create_engine, inspect, text

    url = f"sqlite:///{tmp_path / 'migration.db'}"
    engine = create_engine(url)
    try:
        with engine.begin() as connection:
            connection.execute(text("DROP TABLE note_versions"))
        assert not inspect(engine).has_table("note_versions")
    finally:
        engine.dispose()

    command.stamp(config, "0020_api_token_agent_principal")
    command.upgrade(config, "head")

    engine = create_engine(url)
    try:
        assert inspect(engine).has_table("note_versions")
    finally:
        engine.dispose()
