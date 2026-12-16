"""Secure-storage behaviour locked into the permanent suite.

Ports the checks from the scratch probe
(``cache/scratch/hlm-stress/probe_secure_storage.py``): encrypt/decrypt
round-trip with a ciphertext-only vault file, missing and corrupt key
errors, wrong-key and AAD-binding failures, and catalog indexing plus
retrieval of secret notes.  Adds tamper detection on the stored envelope
and concurrent set/get through the shared store (the commit-lock
serialisation must hold under thread contention).
"""

from __future__ import annotations

import os
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from sqlalchemy import select

from harbor_ledger_memory.catalog.database import CatalogSession, create_database
from harbor_ledger_memory.catalog.models import Note
from harbor_ledger_memory.config import Settings
from harbor_ledger_memory.domain.retrieval import QueryRequest
from harbor_ledger_memory.services import secure_storage as ss
from harbor_ledger_memory.services.query import QueryService
from harbor_ledger_memory.services.scan import ScanService
from harbor_ledger_memory.services.secure_storage import (
    InvalidSecretNoteError,
    SecretCipher,
    SecretKeyMissingError,
    SecretNotFoundError,
    SecretStoreService,
    write_key_file,
)
from harbor_ledger_memory.vault.boundary import VaultBoundary, VaultPathError

_ENVELOPE_IN_NOTE_RE = re.compile(
    r"```hlm-secret\n(hlm1\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+)\n```"
)


def _settings(tmp_path: Path) -> Settings:
    """Settings rooted in an isolated vault with a scratch database."""
    vault = tmp_path / "vault"
    vault.mkdir()
    return Settings(
        vault_path=vault,
        database_url=f"sqlite:///{tmp_path / 'catalog.db'}",
    )


def test_round_trip_is_ciphertext_only_with_owner_only_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp_path)
    key = os.urandom(32)
    keyfile = write_key_file(key, tmp_path / "secret.key")
    monkeypatch.setenv("HLM_SECRET_KEY", key.hex())

    cipher = SecretCipher.load()
    assert cipher.source == "environment:HLM_SECRET_KEY"
    store = SecretStoreService(settings, cipher=cipher)

    entry = store.set("probe-roundtrip", "s3cr3t-value-42", summary="probe")
    assert entry.path.as_posix().endswith("probe-roundtrip.md")
    assert store.get("probe-roundtrip") == "s3cr3t-value-42"

    note_text = (Path(settings.vault_path) / entry.path).read_text(
        encoding="utf-8"
    )
    assert "s3cr3t-value-42" not in note_text
    assert "hlm1." in note_text

    assert keyfile.stat().st_mode & 0o777 == 0o600
    assert keyfile.read_text(encoding="utf-8").strip() == key.hex()

    assert store.delete("probe-roundtrip") is True
    with pytest.raises(SecretNotFoundError):
        store.get("probe-roundtrip")


def test_missing_key_raises_typed_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("HLM_SECRET_KEY", raising=False)
    monkeypatch.setattr(ss, "config_path", lambda: tmp_path / "config.toml")
    monkeypatch.setattr(ss, "default_key_path", lambda: tmp_path / "secret.key")

    with pytest.raises(SecretKeyMissingError):
        SecretCipher.load()


def test_corrupt_key_raises_typed_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("HLM_SECRET_KEY", raising=False)
    keyfile = tmp_path / "secret.key"
    keyfile.write_text("not-a-valid-key-material!!!\n", encoding="utf-8")
    monkeypatch.setattr(ss, "config_path", lambda: tmp_path / "config.toml")
    monkeypatch.setattr(ss, "default_key_path", lambda: keyfile)

    with pytest.raises(SecretKeyMissingError):
        SecretCipher.load()


def test_wrong_key_and_aad_name_mismatch_fail_typed() -> None:
    cipher_a = SecretCipher(os.urandom(32), source="test:a")
    cipher_b = SecretCipher(os.urandom(32), source="test:b")
    envelope = cipher_a.encrypt("hello", aad="probe-wrongkey")

    with pytest.raises(InvalidSecretNoteError):
        cipher_b.decrypt(envelope, aad="probe-wrongkey")
    # An envelope copied between names must also fail (AAD binding).
    with pytest.raises(InvalidSecretNoteError):
        cipher_a.decrypt(envelope, aad="other-name")


def test_bit_flip_in_stored_envelope_fails_authentication(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path)
    store = SecretStoreService(
        settings, cipher=SecretCipher(os.urandom(32), source="test")
    )
    store.set("tamper-me", "original-value")
    note_path = Path(settings.vault_path) / "Secure" / "tamper-me.md"
    original = note_path.read_text(encoding="utf-8")

    envelope = _ENVELOPE_IN_NOTE_RE.search(original)
    assert envelope is not None
    flipped = list(envelope.group(1))
    # Flip a bit inside the ciphertext segment (second base64url group).
    target = flipped.index(".") + 2
    flipped[target] = "A" if flipped[target] != "A" else "B"
    tampered = original.replace(envelope.group(1), "".join(flipped), 1)
    assert tampered != original
    note_path.write_text(tampered, encoding="utf-8")

    with pytest.raises(InvalidSecretNoteError):
        store.get("tamper-me")


def test_secret_note_indexes_and_retrieves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp_path)
    key = os.urandom(32)
    monkeypatch.setenv("HLM_SECRET_KEY", key.hex())

    store = SecretStoreService(settings)
    entry = store.set(
        "probe-indexable",
        "the-value-is-not-indexable",
        summary="Stress probe secret about zephyr-fishing regulations",
    )

    engine = create_database(settings.database_url)
    session = CatalogSession(bind=engine)
    scanner = ScanService(VaultBoundary(settings), session)
    try:
        scanner.full_scan(defer_embeddings=True)
        note = session.scalars(
            select(Note).where(Note.path == entry.path.as_posix())
        ).one_or_none()
        assert note is not None, "secret note not in catalog after scan"
        assert note.type == "secret"
        assert "the-value-is-not-indexable" not in (note.content or "")

        qs = QueryService(session, vault_path=Path(settings.vault_path))
        out = qs.query(QueryRequest(query="zephyr-fishing regulations"))
        paths = [m.path for m in out.selected_memories]
        assert entry.path.as_posix() in paths
    finally:
        scanner.close()
        store.delete("probe-indexable")


def test_concurrent_set_get_round_trips(tmp_path: Path) -> None:
    """Many threads against one shared store: no lost updates, no errors.

    The service-lock commit serialisation (96bace7) must hold: concurrent
    writers over the same boundary and cipher must never corrupt an
    envelope or surface a stale value.
    """
    settings = _settings(tmp_path)
    store = SecretStoreService(
        settings, cipher=SecretCipher(os.urandom(32), source="test")
    )
    count = 24

    def worker(index: int) -> str:
        name = f"concurrent-{index}"
        value = f"value-{index}-" + "x" * 50
        store.set(name, value)
        return store.get(name)

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(worker, range(count)))

    assert results == [f"value-{i}-" + "x" * 50 for i in range(count)]

    # Same-name contention: writers race on one entry.  The boundary's
    # version-checked writes may legitimately reject a racer (create or
    # version race), but no write may corrupt the envelope: the final
    # read must decrypt to one of the written values.
    values = [f"race-{i}" for i in range(8)]

    def racer(value: str) -> bool:
        try:
            store.set("contended", value)
        except VaultPathError:
            return False
        return True

    with ThreadPoolExecutor(max_workers=8) as pool:
        winners = list(pool.map(racer, values))
    assert any(winners), "every racer lost; no write published"

    final = store.get("contended")
    assert final in values