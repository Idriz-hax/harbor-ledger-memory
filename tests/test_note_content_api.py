from __future__ import annotations

import hashlib
import json
from pathlib import Path, PurePosixPath
from urllib.parse import quote

from fastapi.testclient import TestClient
from pytest import MonkeyPatch

from harbor_ledger_memory.api.app import create_app
from harbor_ledger_memory.catalog.database import CatalogSession, create_database
from harbor_ledger_memory.catalog.models import Note
from harbor_ledger_memory.config import (
    ApiSettings,
    FolderAccess,
    FolderRule,
    McpSettings,
    Settings,
)
from harbor_ledger_memory.services.scan import ScanService


def test_note_content_read_is_unbounded_authenticated_and_canonical(
    tmp_path: Path,
) -> None:
    vault = tmp_path / "vault"
    (vault / "AI").mkdir(parents=True)
    large_content = "x" * (1024 * 1024 + 1)
    (vault / "AI" / "Café Notes.md").write_text(large_content, encoding="utf-8")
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
    with TestClient(app) as client:
        response = client.get(
            "/api/v1/notes/content?path=AI%2FCaf%C3%A9%20Notes.md",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert response.status_code == 200
        assert response.json() == {
            "path": "AI/Café Notes.md",
            "content": large_content,
            "revision": hashlib.sha256(large_content.encode()).hexdigest(),
        }
        assert response.headers["cache-control"] == "no-store"
        for layers in (2, 3, 4):
            nested = "AI/note.md"
            for _ in range(layers):
                nested = quote(nested, safe="")
            assert (
                client.get(
                    f"/api/v1/notes/content?path={nested}",
                    headers={"Authorization": f"Bearer {token}"},
                ).status_code
                == 422
            )
        assert (
            client.get(
                "/api/v1/notes/content?path=AI%2Fmissing.md",
                headers={"Authorization": f"Bearer {token}"},
            ).status_code
            == 404
        )
        missing = client.get(
            "/api/v1/notes/content?path=AI%2Fmissing.md",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert missing.headers["cache-control"] == "no-store"
        assert (
            client.get(
                "/api/v1/notes/content?path=AI%2Fmissing.txt",
                headers={"Authorization": f"Bearer {token}"},
            ).status_code
            == 422
        )
        assert (
            client.get(
                "/api/v1/notes/content?path=AI%2FCaf%252F%C3%A9.md",
                headers={"Authorization": f"Bearer {token}"},
            ).status_code
            == 422
        )
        assert (
            client.get(
                "/api/v1/notes/content?path=AI%2FCaf%C3%A9%20Notes.md"
            ).status_code
            == 401
        )
        missing_auth = client.get("/api/v1/notes/content?path=AI%2Fmissing.md")
        assert missing_auth.status_code == 401
        assert missing_auth.headers["cache-control"] == "no-store"


def test_denied_and_missing_notes_are_indistinguishable_and_not_cached(
    tmp_path: Path,
) -> None:
    vault = tmp_path / "vault"
    (vault / "AI" / "Secret").mkdir(parents=True)
    (vault / "AI" / "Secret" / "private.md").write_text("private")
    settings = Settings(
        vault_path=vault,
        index_root=PurePosixPath("AI"),
        database_url=f"sqlite:///{tmp_path / 'catalog.db'}",
        api=ApiSettings(enabled=True),
        mcp=McpSettings(enabled=True),
    )
    app = create_app(settings)
    reader_rules = (FolderRule(path=PurePosixPath("AI"), access=FolderAccess.READ),)
    denied_token = app.state.token_service.create(
        "reader-denied",
        rules=(
            *reader_rules,
            FolderRule(path=PurePosixPath("AI/Secret"), access=FolderAccess.NONE),
        ),
    ).plaintext
    allowed_token = app.state.token_service.create(
        "reader-allowed", rules=reader_rules
    ).plaintext
    with TestClient(app) as client:
        missing = client.get(
            "/api/v1/notes/content?path=AI%2Fabsent.md",
            headers={"Authorization": f"Bearer {allowed_token}"},
        )
        denied = client.get(
            "/api/v1/notes/content?path=AI%2FSecret%2Fprivate.md",
            headers={"Authorization": f"Bearer {denied_token}"},
        )
        assert (missing.status_code, missing.json()) == (
            denied.status_code,
            denied.json(),
        )
        assert missing.status_code == 404
        assert missing.headers["cache-control"] == "no-store"
        assert denied.headers["cache-control"] == "no-store"


def test_agent_token_reads_shared_and_only_its_private_notes(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    (vault / "AI").mkdir(parents=True)
    (vault / "AI" / "AgentPrivate" / "alpha").mkdir(parents=True)
    (vault / "AI" / "AgentPrivate" / "beta").mkdir(parents=True)
    (vault / "AI" / "shared.md").write_text("shared", encoding="utf-8")
    (vault / "AI" / "AgentPrivate" / "alpha" / "secret.md").write_text(
        "alpha secret", encoding="utf-8"
    )
    (vault / "AI" / "AgentPrivate" / "beta" / "secret.md").write_text(
        "beta secret", encoding="utf-8"
    )
    settings = Settings(
        vault_path=vault,
        index_root=PurePosixPath("AI"),
        database_url=f"sqlite:///{tmp_path / 'catalog.db'}",
        agent_private_enabled=True,
        api=ApiSettings(enabled=True),
    )
    app = create_app(settings)
    rules = (FolderRule(path=PurePosixPath("."), access=FolderAccess.READ),)
    alpha = app.state.token_service.create(
        "alpha", rules, agent_principal="alpha"
    ).plaintext
    beta = app.state.token_service.create(
        "beta", rules, agent_principal="beta"
    ).plaintext
    unbound = app.state.token_service.create("unbound", rules).plaintext

    with TestClient(app) as client:
        for token in (alpha, beta, unbound):
            shared = client.get(
                "/api/v1/notes/content?path=AI%2Fshared.md",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert (shared.status_code, shared.json()["content"]) == (200, "shared")
        own = client.get(
            "/api/v1/notes/content?path=AI%2FAgentPrivate%2Falpha%2Fsecret.md",
            headers={"Authorization": f"Bearer {alpha}"},
        )
        assert (own.status_code, own.json()["content"]) == (200, "alpha secret")
        for token in (beta, unbound):
            denied = client.get(
                "/api/v1/notes/content?path=AI%2FAgentPrivate%2Falpha%2Fsecret.md",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert denied.status_code == 404
            assert "alpha secret" not in denied.text


def test_disabled_agent_private_scope_does_not_publish_reserved_notes(
    tmp_path: Path,
) -> None:
    (tmp_path / "AI").mkdir()
    (tmp_path / "AgentPrivate" / "alpha").mkdir(parents=True)
    secret_path = tmp_path / "AgentPrivate" / "alpha" / "secret.md"
    secret_path.write_text("still private", encoding="utf-8")
    settings = Settings(
        vault_path=tmp_path,
        database_url=f"sqlite:///{tmp_path / 'catalog.db'}",
        api=ApiSettings(enabled=True),
    )
    app = create_app(settings)
    token = app.state.token_service.create(
        "broad", (FolderRule(path=PurePosixPath("."), access=FolderAccess.READ),)
    ).plaintext
    with TestClient(app) as client:
        response = client.get(
            "/api/v1/notes/content?path=AgentPrivate%2Falpha%2Fsecret.md",
            headers={"Authorization": f"Bearer {token}"},
        )
    assert response.status_code == 404
    assert "still private" not in response.text
    assert secret_path.read_text(encoding="utf-8") == "still private"


def test_invalid_utf8_notes_return_errors(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    (vault / "AI").mkdir(parents=True)
    (vault / "AI" / "invalid.md").write_bytes(b"\xff")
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
    headers = {"Authorization": f"Bearer {token}"}
    with TestClient(app) as client:
        invalid = client.get(
            "/api/v1/notes/content?path=AI%2Finvalid.md", headers=headers
        )
        assert invalid.status_code == 422
        assert invalid.headers["cache-control"] == "no-store"


def test_note_content_works_without_startup_scan(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    vault = tmp_path / "vault"
    (vault / "AI").mkdir(parents=True)
    content = "# Not cataloged\n"
    (vault / "AI" / "disk only.md").write_text(content, encoding="utf-8")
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

    def no_scan(_self: ScanService, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(ScanService, "full_scan", no_scan)
    with TestClient(app) as client:
        engine = create_database(settings.database_url)
        session = CatalogSession(bind=engine)
        assert session.query(Note).count() == 0
        response = client.get(
            "/api/v1/notes/content?path=AI%2Fdisk%20only.md",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert response.status_code == 200
        assert response.json()["content"] == content
        assert session.query(Note).count() == 0
        session.close()
        engine.dispose()


def test_internal_io_error_is_not_reported_as_missing_note(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    vault = tmp_path / "vault"
    (vault / "AI").mkdir(parents=True)
    (vault / "AI" / "note.md").write_text("# Note", encoding="utf-8")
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
    from harbor_ledger_memory.vault.boundary import VaultBoundary

    def fail_read(*_args: object, **_kwargs: object) -> None:
        raise OSError("simulated I/O failure")

    with TestClient(app, raise_server_exceptions=False) as client:
        # Let startup indexing complete before injecting the request-time error.
        monkeypatch.setattr(VaultBoundary, "read_file", fail_read)
        response = client.get(
            "/api/v1/notes/content?path=AI%2Fnote.md",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert response.status_code == 500


def test_note_content_batch_streams_ordered_safe_records(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    (vault / "AI" / "Secret").mkdir(parents=True)
    (vault / "AI" / "one.md").write_text("one" * 500_000, encoding="utf-8")
    (vault / "AI" / "Secret" / "private.md").write_text("private")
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
        rules=(
            FolderRule(path=PurePosixPath("AI"), access=FolderAccess.READ),
            FolderRule(path=PurePosixPath("AI/Secret"), access=FolderAccess.NONE),
        ),
    ).plaintext
    with TestClient(app) as client:
        response = client.post(
            "/api/v1/notes/content/batch",
            headers={"Authorization": f"Bearer {token}"},
            json={
                "paths": [
                    "AI/one.md",
                    "AI/absent.md",
                    "AI/Secret/private.md",
                    "../bad.md",
                ]
            },
        )
        records = [json.loads(line) for line in response.text.splitlines()]
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("application/x-ndjson")
        assert response.headers["cache-control"] == "no-store"
        assert [item["path"] for item in records] == [
            "AI/one.md",
            "AI/absent.md",
            "AI/Secret/private.md",
            "../bad.md",
        ]
        assert records[0] == {
            "path": "AI/one.md",
            "ok": True,
            "content": "one" * 500_000,
            "revision": hashlib.sha256(("one" * 500_000).encode()).hexdigest(),
        }
        assert {key: value for key, value in records[1].items() if key != "path"} == {
            key: value for key, value in records[2].items() if key != "path"
        }
        assert records[1]["ok"] is False
        assert records[3]["ok"] is False
        for payload in (
            {},
            {"paths": []},
            {"paths": [f"AI/{i}.md" for i in range(11)]},
            {"paths": [1]},
        ):
            assert (
                client.post(
                    "/api/v1/notes/content/batch",
                    headers={"Authorization": f"Bearer {token}"},
                    json=payload,
                ).status_code
                == 422
            )


def test_batch_bounds_inputs_and_escapes_surrogate_paths(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    (vault / "AI").mkdir(parents=True)
    (vault / "AI" / "ok.md").write_text("ok", encoding="utf-8")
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
    headers = {"Authorization": f"Bearer {token}"}
    with TestClient(app) as client:
        oversized = client.post(
            "/api/v1/notes/content/batch",
            headers={**headers, "Content-Type": "application/json"},
            content=b"{" + b" " * (256 * 1024) + b"}",
        )
        assert oversized.status_code == 413
        assert oversized.headers["cache-control"] == "no-store"

        response = client.post(
            "/api/v1/notes/content/batch",
            headers=headers,
            content=b'{"paths": ["' + b"x" * 4097 + b'", "AI/ok.md"]}',
        )
        rows = [json.loads(line) for line in response.text.splitlines()]
        assert response.status_code == 200
        assert rows[0]["ok"] is False
        assert rows[1]["ok"] is True

        surrogate = client.post(
            "/api/v1/notes/content/batch",
            headers={**headers, "Content-Type": "application/json"},
            content=b'{"paths": ["\\ud800", "AI/ok.md"]}',
        )
        rows = [json.loads(line) for line in surrogate.text.splitlines()]
        assert surrogate.status_code == 200
        assert rows[0]["path"] == "\ud800"
        assert rows[0]["ok"] is False
        assert rows[1]["ok"] is True
