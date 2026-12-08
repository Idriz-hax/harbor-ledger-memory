"""Shared pytest configuration for the project tests."""

import os
import pwd
import shutil
import tempfile
import time
import uuid
from pathlib import Path, PurePosixPath

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.engine import make_url

from harbor_ledger_memory.api.app import create_app
from harbor_ledger_memory.catalog.database import resolve_database_url
from harbor_ledger_memory.config import (
    ApiSettings,
    FolderAccess,
    FolderRule,
    Settings,
)
from harbor_ledger_memory.vault.boundary import VaultBoundary

#: Where relative database URLs (e.g. the default ``data/memory.db``) resolve.
_LIVE_CONFIG_ROOT = Path.home() / ".config" / "harbor-ledger-memory"


def resolve_uv() -> str:
    """Locate the ``uv`` binary for wheel-building tests.

    PATH first, then common install locations. Not every agent shell has
    the directory holding ``uv`` on PATH (on this host it lives in
    ``~/.hermes/bin``), and resolving it explicitly keeps these tests
    environment-independent. The real home comes from the password
    database so a test that overrides ``HOME`` does not break the
    fallback lookup.
    """
    found = shutil.which("uv")
    if found:
        return found
    real_home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    for candidate in (
        real_home / ".hermes" / "bin" / "uv",
        real_home / ".local" / "bin" / "uv",
        Path("/usr/local/bin/uv"),
    ):
        if candidate.is_file():
            return str(candidate)
    raise AssertionError("uv not found on PATH or in common install locations")


@pytest.fixture(autouse=True)
def isolate_hlm_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Prevent developer-specific HLM configuration from leaking into tests.

    Structural database hermeticity: any database URL that resolves into
    the live config root is redirected into the test's ``tmp_path``.
    Modules bind ``resolve_database_url`` at import time, so every
    importing module's symbol is patched; function-local imports (e.g.
    ``api/app.py``) pick the patched symbol up at call time.  Tests that
    pass an explicit ``tmp_path`` database URL, or that patch ``HOME`` to
    a synthetic config root, resolve outside the live root and are left
    untouched.
    """
    monkeypatch.delenv("HLM_VAULT_PATH", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)

    from harbor_ledger_memory import catalog as catalog_package
    from harbor_ledger_memory import migrate as migrate_module
    from harbor_ledger_memory.catalog import database as database_module
    from harbor_ledger_memory.catalog import migrate as catalog_migrate_module

    original = database_module.resolve_database_url
    live_root = _LIVE_CONFIG_ROOT.resolve()

    def isolated(url: str, *, base_dir: Path | None = None) -> str:
        resolved = original(url, base_dir=base_dir) if base_dir else original(url)
        database = make_url(resolved).database
        if database is None or database == ":memory:":
            return resolved
        path = Path(database).expanduser()
        if path.is_absolute() and path.is_relative_to(live_root):
            return f"sqlite:///{tmp_path / 'isolated-memory.db'}"
        return resolved

    for module in (
        database_module,
        catalog_migrate_module,
        migrate_module,
        catalog_package,
    ):
        if hasattr(module, "resolve_database_url"):
            monkeypatch.setattr(module, "resolve_database_url", isolated)


@pytest.fixture
def mock_embedding_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    from harbor_ledger_memory.services import embeddings as embeddings_module

    monkeypatch.setattr(
        embeddings_module,
        "embedding_runtime_available",
        lambda: True,
    )
    # Isolate module-level model state. Without this, a `_MODEL_AVAILABLE`
    # entry left by an earlier test (e.g. a broken-model probe, or another
    # suite using the same model name) leaks into the next and silently
    # disables semantic search. monkeypatch restores both afterwards.
    monkeypatch.setattr(embeddings_module, "_MODEL_AVAILABLE", {})
    monkeypatch.setattr(embeddings_module, "_MODEL_CACHE", {})


@pytest.fixture
def boundary(tmp_path: Path) -> VaultBoundary:
    """Provide a boundary rooted in an isolated test vault."""
    (tmp_path / "AI").mkdir()
    return VaultBoundary(Settings(vault_path=tmp_path, index_root=PurePosixPath("AI")))


def _isolated_db_url(settings: Settings) -> str:
    """A database URL that never touches the live config store.

    Explicit isolated URLs (e.g. a ``tmp_path`` SQLite file the test seeds
    directly) are kept so the app and the test's own seeding share one
    database. Only URLs that resolve into the live config directory are
    redirected to an isolated per-call file — under the test's vault when
    available, else a fresh temp directory.
    """
    database = make_url(resolve_database_url(settings.database_url)).database
    if database is not None and database != ":memory:":
        path = Path(database).expanduser()
        if path.is_absolute() and path.is_relative_to(_LIVE_CONFIG_ROOT.resolve()):
            vault = Path(settings.vault_path)
            base = vault if vault.is_dir() else Path(tempfile.mkdtemp())
            return f"sqlite:///{base / 'test-memory.db'}"
    return settings.database_url


def authed_client(settings: Settings) -> TestClient:
    """Build an authenticated :class:`TestClient` for a ``Settings`` object.

    REST is always locked (Task 2), so functional tests need a caller. This
    creates an admin token via the app's token service and returns a
    ``TestClient`` whose default headers carry it. The returned client can be
    used directly or as a context manager (``with``). The token name is
    unique per call so tests that build two clients against the same database
    (e.g. to compare before/after state) never hit a duplicate-name error.

    The app's ``database_url`` is redirected away from the live config
    database so token creation never accumulates in (or locks) it.
    """
    settings = settings.model_copy(
        update={
            "api": ApiSettings(enabled=True),
            "database_url": _isolated_db_url(settings),
        }
    )
    app = create_app(settings)
    name = f"test-admin-{uuid.uuid4().hex}"
    token = app.state.token_service.create(
        name,
        rules=[FolderRule(path=PurePosixPath("."), access=FolderAccess.AUTO_WRITE)],
        admin=True,
    ).plaintext
    return TestClient(app, headers={"Authorization": f"Bearer {token}"})


def wait_for_initial_scan(app: FastAPI) -> None:
    """Wait until the initial scan and its activity publication have finished."""
    deadline = time.monotonic() + 15
    while not hasattr(app.state, "vault_watcher"):
        if time.monotonic() >= deadline:
            raise AssertionError("initial scan did not complete within 15 seconds")
        time.sleep(0.01)
