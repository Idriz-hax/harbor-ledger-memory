"""HTTP coverage for the on-demand consolidation and surfacing endpoints.

The nightly in-process pass (daily consistency scan + consolidation) and
the ``surface_proactive`` MCP tool share their services with these REST
endpoints; these tests pin the HTTP contract: authentication, report
shape, duplicate detection through the full pipeline, and trigger
validation.
"""

from __future__ import annotations

import asyncio
import os
import sqlite3
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from conftest import authed_client
from harbor_ledger_memory.api import app as app_module
from harbor_ledger_memory.api.app import create_app
from harbor_ledger_memory.config import ApiSettings, Settings
from test_api import FakeWatcher

BASE_BODY = (
    "The printer temperature baseline for PETG prints is two hundred thirty "
    "degrees on the hot end and eighty degrees on the heated bed. The cooling "
    "fan runs at full power above the fifty degree layer threshold. Bed "
    "levelling is verified before every print job is started."
)
EDITED_BODY = BASE_BODY.replace("two hundred thirty", "two hundred twenty five")
OTHER_BODY = (
    "Resin curing times depend on the ambient temperature and the ultraviolet "
    "exposure dose. The wash cycle uses isopropyl alcohol for ten minutes "
    "before the part is cured under direct sunlight."
)


def make_settings(**kwargs: Any) -> Settings:
    """Keep ops-endpoint tests explicitly on the enabled external API."""
    kwargs.setdefault("api", ApiSettings(enabled=True))
    return Settings(**kwargs)


def _note_file(frontmatter_lines: list[str], body: str) -> str:
    lines = ["---"]
    lines.extend(frontmatter_lines)
    lines.append("---")
    lines.append("")
    lines.append(body)
    return "\n".join(lines) + "\n"


def _duplicate_vault(tmp_path: Path) -> None:
    (tmp_path / "AI").mkdir()
    (tmp_path / "AI" / "INDEX.md").write_text(
        "# Index\n\nConsolidation target area.\n", encoding="utf-8"
    )
    (tmp_path / "AI" / "print-baseline.md").write_text(
        _note_file(["type: note", "status: active", "tags: [printers]"], BASE_BODY),
        encoding="utf-8",
    )
    (tmp_path / "AI" / "print-baseline-copy.md").write_text(
        _note_file(["type: note", "status: active", "tags: [printers]"], EDITED_BODY),
        encoding="utf-8",
    )
    (tmp_path / "AI" / "resin-curing.md").write_text(
        _note_file(["type: note", "status: active", "tags: [resin]"], OTHER_BODY),
        encoding="utf-8",
    )


def test_consolidate_endpoint_requires_authentication(tmp_path: Path) -> None:
    settings = make_settings(
        vault_path=tmp_path,
        database_url=f"sqlite:///{tmp_path / 'catalog.db'}",
    )
    app = create_app(settings)
    client = TestClient(app)

    response = client.post("/api/v1/consolidate")

    assert response.status_code == 401


def test_consolidate_endpoint_reports_duplicate_merge(tmp_path: Path) -> None:
    _duplicate_vault(tmp_path)
    settings = make_settings(
        vault_path=tmp_path,
        database_url=f"sqlite:///{tmp_path / 'catalog.db'}",
    )
    client = authed_client(settings)

    scan = client.post("/api/v1/scan")
    assert scan.status_code == 200

    response = client.post("/api/v1/consolidate")

    assert response.status_code == 200
    report = response.json()
    assert report["duplicates"] == 1
    assert report["supersessions"] == 0
    assert report["clusters"] == 0
    assert report["proposals"] == report["duplicates"] + report["clusters"]


def test_consolidate_endpoint_empty_vault_is_all_zero(tmp_path: Path) -> None:
    (tmp_path / "AI").mkdir()
    settings = make_settings(
        vault_path=tmp_path,
        database_url=f"sqlite:///{tmp_path / 'catalog.db'}",
    )
    client = authed_client(settings)

    scan = client.post("/api/v1/scan")
    assert scan.status_code == 200

    response = client.post("/api/v1/consolidate")

    assert response.status_code == 200
    assert response.json() == {
        "duplicates": 0,
        "supersessions": 0,
        "clusters": 0,
        "denied": 0,
        "skipped": 0,
        "proposals": 0,
    }


def test_surface_endpoint_session_start_without_watermark_is_empty(
    tmp_path: Path,
) -> None:
    (tmp_path / "AI").mkdir()
    (tmp_path / "AI" / "note.md").write_text(
        _note_file(["type: note", "status: active"], OTHER_BODY), encoding="utf-8"
    )
    settings = make_settings(
        vault_path=tmp_path,
        database_url=f"sqlite:///{tmp_path / 'catalog.db'}",
    )
    client = authed_client(settings)

    scan = client.post("/api/v1/scan")
    assert scan.status_code == 200

    response = client.post("/api/v1/surface", json={"trigger": "session_start"})

    assert response.status_code == 200
    body = response.json()
    assert body["trigger"] == "session_start"
    assert body["items"] == []


def test_surface_endpoint_changes_trigger_returns_items_shape(
    tmp_path: Path,
) -> None:
    (tmp_path / "AI").mkdir()
    (tmp_path / "AI" / "note.md").write_text(
        _note_file(["type: note", "status: active"], OTHER_BODY), encoding="utf-8"
    )
    settings = make_settings(
        vault_path=tmp_path,
        database_url=f"sqlite:///{tmp_path / 'catalog.db'}",
    )
    client = authed_client(settings)

    scan = client.post("/api/v1/scan")
    assert scan.status_code == 200

    response = client.post("/api/v1/surface", json={"trigger": "changes"})

    assert response.status_code == 200
    body = response.json()
    assert body["trigger"] == "changes"
    assert isinstance(body["items"], list)
    for item in body["items"]:
        assert set(item) == {"path", "trigger_kind", "evidence"}


def test_surface_endpoint_rejects_unknown_trigger(tmp_path: Path) -> None:
    (tmp_path / "AI").mkdir()
    settings = make_settings(
        vault_path=tmp_path,
        database_url=f"sqlite:///{tmp_path / 'catalog.db'}",
    )
    client = authed_client(settings)

    response = client.post("/api/v1/surface", json={"trigger": "bogus"})

    assert response.status_code == 422


def test_surface_endpoint_requires_authentication(tmp_path: Path) -> None:
    settings = make_settings(
        vault_path=tmp_path,
        database_url=f"sqlite:///{tmp_path / 'catalog.db'}",
    )
    app = create_app(settings)
    client = TestClient(app)

    response = client.post("/api/v1/surface", json={"trigger": "changes"})

    assert response.status_code == 401


def _duplicate_merge_proposal(database_url: str) -> dict[str, Any] | None:
    """Return the newest duplicate-merge proposal in the catalog, if any."""
    path = database_url.removeprefix("sqlite:///")
    if not os.path.exists(path):
        return None
    db = sqlite3.connect(path)
    try:
        db.row_factory = sqlite3.Row
        row = db.execute(
            "SELECT id, path, status, operation FROM memory_write_proposals "
            "WHERE json_extract(proposal_data_json, '$.kind') = 'duplicate-merge' "
            "ORDER BY id DESC LIMIT 1"
        ).fetchone()
        return dict(row) if row is not None else None
    finally:
        db.close()


def test_scheduled_consolidation_proposes_with_empty_folder_rules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The nightly pass has no caller token.

    With empty folder rules the boundary defaults every write to
    read-only, so the scheduled pass must carry its own system policy or
    consolidation silently denies everything and proposes nothing — the
    failure mode that kept the nightly pass empty for weeks.
    """
    _duplicate_vault(tmp_path)
    settings = make_settings(
        vault_path=tmp_path,
        database_url=f"sqlite:///{tmp_path / 'catalog.db'}",
        folder_rules=(),
    )

    def _immediate(*_: object) -> int:
        return 0

    monkeypatch.setattr(app_module, "_seconds_until_consistency_scan", _immediate)
    monkeypatch.setattr(app_module, "VaultWatchService", FakeWatcher)
    original_sleep = asyncio.sleep
    sleep_calls = 0

    async def sleep_once_then_wait(delay: float) -> None:
        nonlocal sleep_calls
        sleep_calls += 1
        if sleep_calls == 1:
            await original_sleep(0)
        else:
            await original_sleep(3600)

    monkeypatch.setattr(app_module.asyncio, "sleep", sleep_once_then_wait)

    with TestClient(create_app(settings)):
        deadline = time.monotonic() + 30
        proposal: dict[str, Any] | None = None
        while time.monotonic() < deadline:
            proposal = _duplicate_merge_proposal(settings.database_url)
            if proposal is not None:
                break
            time.sleep(0.5)

    assert proposal is not None, "scheduled consolidation never proposed"
    assert proposal["status"] == "applied"
