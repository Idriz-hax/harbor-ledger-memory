from pathlib import Path

from sqlalchemy.orm import Session

from harbor_ledger_memory.catalog.database import CatalogSession, create_database
from harbor_ledger_memory.config import Settings
from harbor_ledger_memory.graph.builder import GraphBuilder
from harbor_ledger_memory.services.scan import ScanService
from harbor_ledger_memory.services.status import GraphService
from harbor_ledger_memory.vault.boundary import VaultBoundary


def test_graph_marks_explicit_wikilink(tmp_path: Path) -> None:
    ai = tmp_path / "AI"
    (ai / "Knowledge").mkdir(parents=True)
    (ai / "INDEX.md").write_text(
        "---\ntype: root\nstatus: active\n---\n[[AI/Knowledge/INDEX]]\n",
        encoding="utf-8",
    )
    (ai / "Knowledge" / "INDEX.md").write_text(
        "---\ntype: index\nstatus: active\n---\n# Knowledge\n",
        encoding="utf-8",
    )
    engine = create_database(f"sqlite:///{tmp_path / 'catalog.db'}")
    session = CatalogSession(bind=engine)
    try:
        ScanService(
            VaultBoundary(Settings(vault_path=tmp_path)), session
        ).full_scan()
        graph = GraphBuilder(session).build()
        edge = graph.get_edge_data("AI/INDEX.md", "AI/Knowledge/INDEX.md")
        assert edge is not None
        assert any(
            values["edge_type"] == "links_to" and values["explicit"] is True
            for values in edge.values()
        )
        assert graph.nodes["AI/INDEX.md"]["node_type"] == "Root"
        assert graph.nodes["AI/Knowledge/INDEX.md"]["node_type"] == "Index"
    finally:
        session.close()
        engine.dispose()


def test_graph_rebuild_is_equivalent_after_note_change(tmp_path: Path) -> None:
    ai = tmp_path / "AI"
    (ai / "Knowledge").mkdir(parents=True)
    (ai / "INDEX.md").write_text("# Root\n[[AI/Knowledge/example]]\n", encoding="utf-8")
    note = ai / "Knowledge" / "example.md"
    note.write_text(
        "---\ntype: knowledge\nstatus: active\n---\n# One\n", encoding="utf-8"
    )
    engine = create_database(f"sqlite:///{tmp_path / 'catalog.db'}")
    session = CatalogSession(bind=engine)
    try:
        service = ScanService(VaultBoundary(Settings(vault_path=tmp_path)), session)
        service.full_scan()
        note.write_text(
            "---\ntype: knowledge\nstatus: active\n---\n# Two\n", encoding="utf-8"
        )
        service.full_scan()
        actual = set(GraphBuilder(session).build().edges(keys=True))

        clean_engine = create_database(f"sqlite:///{tmp_path / 'clean.db'}")
        clean_session = CatalogSession(bind=clean_engine)
        try:
            ScanService(
                VaultBoundary(Settings(vault_path=tmp_path)), clean_session
            ).full_scan()
            expected = set(GraphBuilder(clean_session).build().edges(keys=True))
        finally:
            clean_session.close()
            clean_engine.dispose()
        assert actual == expected
    finally:
        session.close()
        engine.dispose()


def test_graph_service_returns_deterministic_neighbours(tmp_path: Path) -> None:
    ai = tmp_path / "AI"
    ai.mkdir()
    (ai / "INDEX.md").write_text("# Root\n", encoding="utf-8")
    (ai / "child.md").write_text("# Child\n", encoding="utf-8")
    engine = create_database(f"sqlite:///{tmp_path / 'catalog.db'}")
    session = CatalogSession(bind=engine)
    try:
        ScanService(
            VaultBoundary(Settings(vault_path=tmp_path)), session
        ).full_scan()
        neighbours = GraphService(session).neighbours("AI/INDEX.md")
        assert neighbours[0].path == "AI/child.md"
        assert neighbours[0].edge_type == "contains"
    finally:
        session.close()
        engine.dispose()


def _scan_vault(tmp_path: Path, session: Session) -> ScanService:
    ai = tmp_path / "AI"
    (ai / "Knowledge").mkdir(parents=True, exist_ok=True)
    (ai / "INDEX.md").write_text("# Root\n[[AI/Knowledge/one]]\n", encoding="utf-8")
    (ai / "Knowledge" / "one.md").write_text(
        "---\ntype: knowledge\nstatus: active\n---\n# One\n", encoding="utf-8"
    )
    service = ScanService(VaultBoundary(Settings(vault_path=tmp_path)), session)
    service.full_scan()
    return service


def test_graph_cache_reuses_graph_for_identical_catalog(tmp_path: Path) -> None:
    engine = create_database(f"sqlite:///{tmp_path / 'catalog.db'}")
    session = CatalogSession(bind=engine)
    try:
        _scan_vault(tmp_path, session)
        first = GraphBuilder(session, cache_key=("policy", "a")).build()
        second = GraphBuilder(session, cache_key=("policy", "a")).build()
        assert second is first
        assert set(second.edges(keys=True))
    finally:
        session.close()
        engine.dispose()


def test_graph_cache_invalidates_after_catalog_change(tmp_path: Path) -> None:
    engine = create_database(f"sqlite:///{tmp_path / 'catalog.db'}")
    session = CatalogSession(bind=engine)
    try:
        service = _scan_vault(tmp_path, session)
        before = GraphBuilder(session, cache_key=("policy", "a")).build()
        note = tmp_path / "AI" / "Knowledge" / "two.md"
        note.write_text("---\ntype: knowledge\n---\n# Two\n", encoding="utf-8")
        service.full_scan()
        after = GraphBuilder(session, cache_key=("policy", "a")).build()
        assert after is not before
        assert "AI/Knowledge/two.md" in after.nodes
        assert "AI/Knowledge/two.md" not in before.nodes
    finally:
        session.close()
        engine.dispose()


def test_graph_cache_separates_distinct_cache_keys(tmp_path: Path) -> None:
    engine = create_database(f"sqlite:///{tmp_path / 'catalog.db'}")
    session = CatalogSession(bind=engine)
    try:
        _scan_vault(tmp_path, session)
        public = GraphBuilder(
            session, path_filter=lambda path: not path.startswith("AgentPrivate/"),
            cache_key=("policy", "public"),
        ).build()
        restricted = GraphBuilder(
            session, path_filter=lambda _: True, cache_key=("policy", "full"),
        ).build()
        assert restricted is not public
        # Each graph reflects the filter it was built with.
        assert GraphBuilder(
            session, cache_key=("policy", "public")
        ).build() is public
    finally:
        session.close()
        engine.dispose()


def test_graph_cache_unkeyed_builds_stay_uncached(tmp_path: Path) -> None:
    engine = create_database(f"sqlite:///{tmp_path / 'catalog.db'}")
    session = CatalogSession(bind=engine)
    try:
        _scan_vault(tmp_path, session)
        first = GraphBuilder(session).build()
        second = GraphBuilder(session).build()
        assert second is not first
        assert set(second.edges(keys=True)) == set(first.edges(keys=True))
    finally:
        session.close()
        engine.dispose()
