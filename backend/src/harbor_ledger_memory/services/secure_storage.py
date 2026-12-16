# Author: Idriz Haxhimolla — https://github.com/Idriz-hax
"""Encrypted secure storage for secrets kept alongside ordinary vault notes.

Secrets live as Markdown notes under the configured ``secure_folder``
(default ``Secure/``).  Each note carries one secret value encrypted with
AES-256-GCM inside an ``hlm-secret`` fenced block, so the vault files, the
catalog index, embeddings, note versions, and the activity log all carry
ciphertext only.  The master key never lives in the vault: it is a
32-byte random key in the owner-only config directory (``secret.key``,
mode 0600) or the ``HLM_SECRET_KEY`` environment variable.

The envelope binds the ciphertext to the secret name through AES-GCM
additional authenticated data, so an envelope copied between entries
fails to decrypt.  Renaming a secret note in place therefore breaks
decryption; rename by writing the new name and deleting the old one.

See ``docs/specs/2026-12-14-secure-storage-design.md`` (a local working
document, not tracked in the repository) for the design.
"""

from __future__ import annotations

import base64
import hashlib
import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

import yaml
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from harbor_ledger_memory.config import Settings, config_path
from harbor_ledger_memory.vault.boundary import (
    VaultBoundary,
    VaultFileSnapshot,
    VaultPathError,
)
from harbor_ledger_memory.vault.parser import parse_note_bytes

ENVELOPE_VERSION = "hlm1"
ENVELOPE_LANGUAGE = "hlm-secret"
_KEY_BYTES = 32
_NONCE_BYTES = 12
MAX_SECRET_VALUE_BYTES = 64 * 1024

_ENVELOPE_RE = re.compile(r"^hlm1\.([A-Za-z0-9_-]+)\.([A-Za-z0-9_-]+)$")
_SECRET_FENCE_RE = re.compile(
    r"^```hlm-secret[^\S\n]*\n(.*?)\n```[^\S\n]*$",
    re.MULTILINE | re.DOTALL,
)
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


class SecretStoreError(Exception):
    """Base class for secure-storage failures."""


class SecretKeyMissingError(SecretStoreError):
    """No master key is configured (neither environment nor key file)."""


class SecretNotFoundError(SecretStoreError):
    """No entry exists under the requested name."""


class InvalidSecretNoteError(SecretStoreError):
    """An entry exists but its envelope cannot be parsed or decrypted."""


class SecretNameError(SecretStoreError):
    """The requested secret name is not usable as a vault file name."""


@dataclass(frozen=True)
class SecretEntry:
    """Catalog-safe view of one secure-storage entry.

    Carries metadata only — never the decrypted value — so listings can
    be logged, filtered by policy, and returned over MCP/REST without
    exposing plaintext.
    """

    name: str
    path: PurePosixPath
    summary: str = ""
    created: str | None = None
    updated: str | None = None
    valid: bool = True
    detail: str = ""


def default_key_path() -> Path:
    """Return the owner-only master key file path (config directory)."""
    return config_path().parent / "secret.key"


def decode_key_material(material: str) -> bytes:
    """Decode 64 hex characters or a 32-byte base64 string into a key."""
    cleaned = material.strip()
    if re.fullmatch(r"[0-9a-fA-F]{64}", cleaned):
        return bytes.fromhex(cleaned)
    for decoder in (base64.urlsafe_b64decode, base64.b64decode):
        try:
            raw = decoder(cleaned + "=" * (-len(cleaned) % 4))
        except (ValueError, TypeError):
            continue
        if len(raw) == _KEY_BYTES:
            return raw
    raise ValueError(
        "secret key material must be 64 hex characters "
        "or a 32-byte base64 string"
    )


def write_key_file(key: bytes, path: Path | None = None) -> Path:
    """Persist the master key owner-only (0600) and return its path."""
    target = path or default_key_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(
        target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600
    )
    try:
        os.write(descriptor, key.hex().encode("ascii") + b"\n")
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    # An existing file may have carried looser permission bits.
    os.chmod(target, 0o600)
    return target


def _b64encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64decode(text: str) -> bytes:
    try:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (ValueError, TypeError) as exc:
        raise InvalidSecretNoteError(
            "malformed secret envelope encoding"
        ) from exc


class SecretCipher:
    """AES-256-GCM encrypt/decrypt for secret envelopes.

    The master key is resolved from ``HLM_SECRET_KEY`` (64 hex characters
    or a 32-byte base64 string) when set, otherwise from the owner-only
    key file.  The key never appears in the vault or the catalog.
    """

    def __init__(self, key: bytes, *, source: str) -> None:
        if len(key) != _KEY_BYTES:
            raise ValueError(f"master key must be {_KEY_BYTES} bytes")
        self._key = key
        self._aesgcm = AESGCM(key)
        self.source = source

    # -- key management -------------------------------------------------

    @classmethod
    def load(cls) -> SecretCipher:
        """Resolve the master key: environment first, then the key file."""
        environment = os.environ.get("HLM_SECRET_KEY", "").strip()
        if environment:
            try:
                key = decode_key_material(environment)
            except ValueError as exc:
                raise SecretKeyMissingError(
                    f"invalid HLM_SECRET_KEY: {exc}"
                ) from exc
            return cls(key, source="environment:HLM_SECRET_KEY")
        path = default_key_path()
        if path.is_file():
            try:
                key = decode_key_material(path.read_text(encoding="utf-8"))
            except (ValueError, OSError) as exc:
                raise SecretKeyMissingError(
                    f"unreadable key file {path}: {exc}"
                ) from exc
            return cls(key, source=str(path))
        raise SecretKeyMissingError(
            "no master key configured: run 'hlm secret init-key' "
            "or set HLM_SECRET_KEY"
        )

    @classmethod
    def load_or_create(cls) -> tuple[SecretCipher, bool]:
        """Like :meth:`load` but generates and persists a key when missing.

        Returns the cipher and whether the key file was newly created.
        """
        try:
            return cls.load(), False
        except SecretKeyMissingError:
            key = os.urandom(_KEY_BYTES)
            write_key_file(key)
            return cls(key, source=str(default_key_path())), True

    @property
    def fingerprint(self) -> str:
        """Short sha256 prefix identifying this key without revealing it."""
        return hashlib.sha256(self._key).hexdigest()[:8]

    # -- envelope crypto ------------------------------------------------

    def encrypt(self, plaintext: str, *, aad: str) -> str:
        """Encrypt *plaintext* into an ``hlm1`` envelope bound to *aad*."""
        nonce = os.urandom(_NONCE_BYTES)
        ciphertext = self._aesgcm.encrypt(
            nonce, plaintext.encode("utf-8"), aad.encode("utf-8")
        )
        return f"{ENVELOPE_VERSION}.{_b64encode(nonce)}.{_b64encode(ciphertext)}"

    def decrypt(self, envelope: str, *, aad: str) -> str:
        """Decrypt an envelope, verifying it was bound to *aad*."""
        match = _ENVELOPE_RE.match(envelope.strip())
        if match is None:
            raise InvalidSecretNoteError("malformed secret envelope")
        nonce = _b64decode(match.group(1))
        ciphertext = _b64decode(match.group(2))
        try:
            plaintext = self._aesgcm.decrypt(
                nonce, ciphertext, aad.encode("utf-8")
            )
        except InvalidTag as exc:
            raise InvalidSecretNoteError(
                "envelope failed authentication (wrong key, tampered "
                "value, or name mismatch)"
            ) from exc
        return plaintext.decode("utf-8")


def _serialize_note(
    name: str,
    *,
    summary: str | None,
    envelope: str,
    created: str | None,
    updated: str | None,
) -> str:
    """Render the canonical Markdown for one encrypted secret note."""
    frontmatter: dict[str, Any] = {"type": "secret"}
    if summary:
        frontmatter["summary"] = summary
    if created:
        frontmatter["created"] = created
    if updated:
        frontmatter["updated"] = updated
    dumped = yaml.safe_dump(
        frontmatter,
        sort_keys=False,
        allow_unicode=True,
        default_flow_style=False,
    ).strip()
    fence_open = f"```{ENVELOPE_LANGUAGE}"
    return (
        f"---\n{dumped}\n---\n\n# {name}\n\n{fence_open}\n{envelope}\n```\n"
    )


def _extract_envelope(body: str) -> str | None:
    match = _SECRET_FENCE_RE.search(body)
    return match.group(1).strip() if match else None


class SecretStoreService:
    """Read and write the secure-storage section of the vault.

    All vault access goes through :class:`VaultBoundary` (fd-walked,
    no-follow, version-checked atomic writes and deletes).  Callers own
    policy checks: the CLI is the owner surface, while MCP and REST
    gate each entry with the caller's
    :class:`~harbor_ledger_memory.services.access.AccessPolicy`.
    """

    def __init__(
        self,
        settings: Settings,
        *,
        cipher: SecretCipher | None = None,
    ) -> None:
        self._settings = settings
        self._root = settings.secure_folder
        self._boundary = VaultBoundary(settings)
        self._cipher = cipher

    @property
    def secure_root(self) -> PurePosixPath:
        return self._root

    # -- naming -----------------------------------------------------------

    def entry_path(self, name: str) -> PurePosixPath:
        """Validate *name* and return its vault-relative note path."""
        if not _NAME_RE.fullmatch(name):
            raise SecretNameError(
                "secret name must be 1-128 characters, start with a "
                "letter or digit, and contain only letters, digits, "
                "dots, underscores, or hyphens"
            )
        if name.lower().endswith(".md"):
            raise SecretNameError("secret name must not end with .md")
        return self._root / f"{name}.md"

    def _cipher_or_load(self) -> SecretCipher:
        if self._cipher is None:
            self._cipher = SecretCipher.load()
        return self._cipher

    # -- reads ------------------------------------------------------------

    def list_entries(self) -> list[SecretEntry]:
        """Return every entry under the secure folder, sorted by name.

        Entries that cannot be parsed or carry no envelope are returned
        with ``valid=False`` and a ``detail`` reason; listing never
        requires the master key.
        """
        entries: list[SecretEntry] = []
        for snapshot in self._boundary.iter_admitted_snapshots(
            include_content=False
        ):
            path = snapshot.path
            if not (path == self._root or path.is_relative_to(self._root)):
                continue
            if path.suffix.lower() != ".md":
                continue
            entries.append(self._inspect(path))
        entries.sort(key=lambda entry: entry.name)
        return entries

    def _inspect(self, path: PurePosixPath) -> SecretEntry:
        name = path.stem
        try:
            snapshot = self._boundary.read_file(path)
        except VaultPathError as exc:
            return SecretEntry(
                name=name, path=path, valid=False, detail=str(exc)
            )
        parsed = parse_note_bytes(snapshot.content, path)
        envelope = _extract_envelope(parsed.content)
        if envelope is None:
            return SecretEntry(
                name=name,
                path=path,
                summary=parsed.frontmatter.summary or "",
                valid=False,
                detail=f"no {ENVELOPE_LANGUAGE} envelope found",
            )
        return SecretEntry(
            name=name,
            path=path,
            summary=parsed.frontmatter.summary or "",
            created=parsed.frontmatter.created,
            updated=parsed.frontmatter.updated,
        )

    def get(self, name: str) -> str:
        """Decrypt and return one secret value."""
        path = self.entry_path(name)
        identity = self._boundary.validate_identity(path)
        try:
            snapshot = self._boundary.read_file(identity)
        except VaultPathError as exc:
            raise SecretNotFoundError(f"no secret named {name!r}") from exc
        parsed = parse_note_bytes(snapshot.content, identity)
        envelope = _extract_envelope(parsed.content)
        if envelope is None:
            raise InvalidSecretNoteError(
                f"secret {name!r} has no {ENVELOPE_LANGUAGE} envelope"
            )
        return self._cipher_or_load().decrypt(envelope, aad=name)

    def _read_existing(
        self, identity: PurePosixPath
    ) -> VaultFileSnapshot | None:
        try:
            return self._boundary.read_file(identity)
        except VaultPathError:
            return None

    # -- writes -----------------------------------------------------------

    def set(
        self,
        name: str,
        value: str,
        *,
        summary: str | None = None,
    ) -> SecretEntry:
        """Encrypt *value* and store it under *name*, creating or replacing.

        An existing entry's ``created`` timestamp and summary are
        preserved when no new summary is supplied.
        """
        if len(value.encode("utf-8")) > MAX_SECRET_VALUE_BYTES:
            raise SecretStoreError(
                f"secret value exceeds {MAX_SECRET_VALUE_BYTES} bytes"
            )
        path = self.entry_path(name)
        identity = self._boundary.validate_identity(path)
        cipher, created_key = self._cipher_or_create()
        if created_key and self._cipher is not None:
            self._cipher = cipher
        envelope = cipher.encrypt(value, aad=name)

        existing = self._read_existing(identity)
        created: str | None = None
        effective_summary = summary
        if existing is not None:
            parsed = parse_note_bytes(existing.content, identity)
            created = parsed.frontmatter.created
            if effective_summary is None:
                effective_summary = parsed.frontmatter.summary or None
        updated = datetime.now(UTC).isoformat(timespec="seconds")
        data = _serialize_note(
            name,
            summary=effective_summary,
            envelope=envelope,
            created=created,
            updated=updated,
        ).encode("utf-8")

        if existing is None:
            self._boundary.atomic_mkdir(self._root)
            self._boundary.atomic_create(identity, data)
        else:
            version = existing.version
            if version is not None:
                self._boundary.atomic_replace(identity, data, expected=version)
            else:
                self._boundary.atomic_write(
                    identity,
                    data,
                    expected_size=existing.file_size,
                    expected_mtime_ns=existing.file_mtime_ns,
                )
        return SecretEntry(
            name=name,
            path=path,
            summary=effective_summary or "",
            created=created,
            updated=updated,
        )

    def _cipher_or_create(self) -> tuple[SecretCipher, bool]:
        if self._cipher is not None:
            return self._cipher, False
        return SecretCipher.load_or_create()

    def delete(self, name: str) -> bool:
        """Remove one entry; return False when no such secret exists."""
        path = self.entry_path(name)
        identity = self._boundary.validate_identity(path)
        existing = self._read_existing(identity)
        if existing is None:
            return False
        version = existing.version
        if version is None:
            raise SecretStoreError(
                f"cannot verify the version of {identity.as_posix()} "
                "for deletion"
            )
        result = self._boundary.remove_if_version(identity, expected=version)
        return result.published

    # -- key lifecycle ----------------------------------------------------

    def key_status(self) -> dict[str, Any]:
        """Return key source, fingerprint, and entry counts (no secrets)."""
        entries = self.list_entries()
        valid = sum(1 for entry in entries if entry.valid)
        status: dict[str, Any] = {
            "secure_folder": self._root.as_posix(),
            "entries": len(entries),
            "valid": valid,
            "invalid": len(entries) - valid,
        }
        environment = os.environ.get("HLM_SECRET_KEY", "").strip()
        path = default_key_path()
        if environment:
            try:
                cipher = SecretCipher(
                    decode_key_material(environment),
                    source="environment:HLM_SECRET_KEY",
                )
            except ValueError:
                cipher = None
                status["key_source"] = "invalid:HLM_SECRET_KEY"
        elif path.is_file():
            try:
                cipher = SecretCipher(
                    decode_key_material(path.read_text(encoding="utf-8")),
                    source=str(path),
                )
                mode = path.stat().st_mode & 0o777
                status["key_file_mode"] = oct(mode)
                status["key_file_owner_only"] = not (mode & 0o077)
            except (ValueError, OSError):
                cipher = None
                status["key_source"] = f"invalid:{path}"
        else:
            cipher = None
            status["key_source"] = "missing"
        status["fingerprint"] = cipher.fingerprint if cipher else None
        return status

    def init_key(self, *, force: bool = False) -> tuple[Path, bool]:
        """Create the master key file; return (path, created).

        Raises :class:`SecretStoreError` when the key file exists and
        *force* is False.  ``HLM_SECRET_KEY`` overrides the file, so the
        environment is reported as-is.
        """
        path = default_key_path()
        if os.environ.get("HLM_SECRET_KEY", "").strip():
            return path, False
        if path.is_file() and not force:
            raise SecretStoreError(f"key file already exists: {path}")
        write_key_file(os.urandom(_KEY_BYTES), path)
        return path, True

    def rotate_key(self) -> int:
        """Re-encrypt every valid entry under a fresh master key.

        All entries are decrypted with the old key *before* anything is
        written, the previous key file is kept at ``secret.key.prev``
        (0600) for recovery, and the number of rotated entries is
        returned.  Requires a key-file source: ``HLM_SECRET_KEY`` would
        override the new key, so rotation refuses while it is set.

        A failure part-way through leaves a partially rotated vault;
        restoring ``secret.key.prev`` over ``secret.key`` recovers the
        previous key and the entries not yet rewritten.
        """
        old = self._cipher_or_load()
        if old.source.startswith("environment:"):
            raise SecretStoreError(
                "key rotation requires a key file; HLM_SECRET_KEY "
                "overrides the file and would not match the new key"
            )
        old_key_path = Path(old.source)

        # Decrypt everything first so a read failure leaves the old state.
        planned: list[tuple[str, str | None, str | None, str]] = []
        for entry in self.list_entries():
            if not entry.valid:
                continue
            identity = self._boundary.validate_identity(entry.path)
            snapshot = self._boundary.read_file(identity)
            parsed = parse_note_bytes(snapshot.content, identity)
            envelope = _extract_envelope(parsed.content)
            if envelope is None:
                continue
            value = old.decrypt(envelope, aad=entry.name)
            planned.append(
                (entry.name, parsed.frontmatter.summary, entry.created, value)
            )

        new_key = os.urandom(_KEY_BYTES)
        if old_key_path.is_file():
            previous = old_key_path.with_suffix(".key.prev")
            previous.write_bytes(old_key_path.read_bytes())
            os.chmod(previous, 0o600)
        write_key_file(new_key)
        self._cipher = SecretCipher(new_key, source=str(old_key_path))

        for name, summary, created, value in planned:
            envelope = self._cipher.encrypt(value, aad=name)
            updated = datetime.now(UTC).isoformat(timespec="seconds")
            data = _serialize_note(
                name,
                summary=summary,
                envelope=envelope,
                created=created,
                updated=updated,
            ).encode("utf-8")
            path = self.entry_path(name)
            identity = self._boundary.validate_identity(path)
            existing = self._read_existing(identity)
            if existing is None:  # pragma: no cover - listed a moment ago
                self._boundary.atomic_create(identity, data)
            elif existing.version is not None:
                self._boundary.atomic_replace(
                    identity, data, expected=existing.version
                )
            else:  # pragma: no cover
                self._boundary.atomic_write(
                    identity,
                    data,
                    expected_size=existing.file_size,
                    expected_mtime_ns=existing.file_mtime_ns,
                )
        return len(planned)