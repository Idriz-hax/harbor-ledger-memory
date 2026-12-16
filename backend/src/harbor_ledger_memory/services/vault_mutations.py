# Author: Idriz Haxhimolla — https://github.com/Idriz-hax
"""Vault mutation policy engine with proposal lifecycle management."""

from __future__ import annotations

import contextlib
import difflib
import hashlib
import inspect
import json
import logging
import posixpath
import re
from collections.abc import Callable, Generator, Mapping
from datetime import UTC, datetime
from pathlib import PurePosixPath
from typing import Any, Literal
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from harbor_ledger_memory.catalog.models import MemoryWriteProposal, Note
from harbor_ledger_memory.config import FolderAccess, Settings
from harbor_ledger_memory.services.access import AccessPolicy
from harbor_ledger_memory.services.activity import ActivityService, graph_refs
from harbor_ledger_memory.services.claims import claim_contradictions
from harbor_ledger_memory.services.live_traversal import (
    NullLiveTraversalPublisher,
    TraversalEvent,
)
from harbor_ledger_memory.services.scan import ScanService
from harbor_ledger_memory.vault.boundary import (
    AdmittedFileSnapshot,
    DirectoryCreationError,
    VaultBoundary,
    VaultPathError,
    WriteResult,
)

logger = logging.getLogger(__name__)


def proposal_diff(path: str, base: str, proposed: str) -> str:
    """Build a compact server-side diff without exposing unrelated vault data."""
    return "".join(
        difflib.unified_diff(
            base.splitlines(keepends=True),
            proposed.splitlines(keepends=True),
            fromfile=path,
            tofile=path,
        )
    )


def _rewrite_move_links(
    content: str,
    note_path: PurePosixPath,
    source: PurePosixPath,
    destination: PurePosixPath,
) -> str:
    """Rewrite absolute, relative, and same-folder extensionless note links."""

    def rewrite(target: str) -> str:
        raw = target.strip()
        if not raw or raw.startswith(("http:", "https:", "mailto:")):
            return target
        parts = urlsplit(raw)
        link_path = parts.path
        relative = link_path.startswith(("./", "../"))
        if link_path.startswith("/") or link_path in {
            source.as_posix(),
            source.with_suffix("").as_posix(),
        }:
            candidate = link_path.lstrip("/")
        elif relative or "/" in link_path:
            candidate = posixpath.normpath(
                posixpath.join(note_path.parent.as_posix(), link_path)
            )
        else:
            candidate = (note_path.parent / link_path).as_posix()
        candidates = {candidate}
        if not PurePosixPath(candidate).suffix:
            candidates.add(candidate + ".md")
        if candidates.isdisjoint(
            {source.as_posix(), source.with_suffix("").as_posix()}
        ):
            return target
        if relative:
            replacement = posixpath.relpath(
                destination.as_posix(), note_path.parent.as_posix()
            )
        elif link_path.startswith("/") or link_path in {
            source.as_posix(),
            source.with_suffix("").as_posix(),
        }:
            replacement = destination.as_posix()
        elif "/" not in link_path and note_path.parent == source.parent:
            replacement = (
                destination.stem
                if not PurePosixPath(link_path).suffix
                else destination.name
            )
        else:
            replacement = destination.as_posix()
        if (
            PurePosixPath(link_path).suffix == ".md"
            and not PurePosixPath(replacement).suffix
        ):
            replacement += ".md"
        elif (
            not PurePosixPath(link_path).suffix
            and PurePosixPath(replacement).suffix == ".md"
        ):
            replacement = replacement[:-3]
        return urlunsplit(
            (parts.scheme, parts.netloc, replacement, parts.query, parts.fragment)
        )

    def wiki(match: re.Match[str]) -> str:
        return f"[[{rewrite(match.group(1))}{match.group(2) or ''}]]"

    def markdown(match: re.Match[str]) -> str:
        return f"]({rewrite(match.group(1))}{match.group(2) or ''})"

    content = re.sub(r"\[\[([^\]|#]+)([#|][^\]]*)?\]\]", wiki, content)
    return re.sub(r"\]\(([^)#]+)(#[^)]*)?\)", markdown, content)


STATUS_PENDING = "pending"
STATUS_APPLYING = "applying"
STATUS_APPLIED = "applied"
STATUS_REJECTED = "rejected"
STATUS_FAILED = "failed"
STATUS_RECONCILIATION_REQUIRED = "reconciliation_required"
STATUS_SUPERSEDED = "superseded"
STATUS_ABANDONED = "abandoned"

# Reasons used by restart reconciliation (recover_interrupted_applies).
_SUPERSEDED_REASON = (
    "superseded: target holds different content written after or around "
    "the proposal; the newer vault state was kept"
)
_ABANDONED_COLLISION_REASON = (
    "abandoned: redundant create — the target no longer exists and the "
    "write that created it was cleaned up"
)
_ABANDONED_LANDED_REASON = (
    "abandoned: the write landed and was indexed, then the target was "
    "removed from the vault; not resurrected"
)
_AMBIGUOUS_UPDATE_REASON = (
    "needs review: target is missing and the interrupted write cannot be "
    "confirmed to have landed or been superseded"
)
_AMBIGUOUS_MOVE_REASON = (
    "needs review: move was interrupted or partially applied; reconcile "
    "the vault manually"
)


class VaultWriteDenied(Exception):
    """Raised when a write is blocked by the configured folder access rule."""


class VaultMutationService:
    """Enforce vault write policies and manage the proposal lifecycle.

    Manual approvals and automatic writes share a single apply path:

    1. revalidate the folder access rule,
    2. re-read the target and pin the :class:`FileVersion` to write
       against (auto-writes additionally pin a semantic
       ``validate_current`` callback for the boundary),
    3. durably record ``status="applying"`` *before* any filesystem
       mutation,
    4. perform the version-checked write via the boundary,
    5. finalize (full rescan published through this service's activity
       service + ``applied``) when the :class:`WriteResult` is durable,
       otherwise roll back using the published write's own version —
       escalating to ``reconciliation_required`` when the rollback fails
       or its durability is uncertain.

    Every terminal transition (``applied`` / ``rejected`` / ``failed`` /
    ``reconciliation_required``) persists its audit event with the state
    change through :meth:`_commit_and_audit`.  When the activity service
    shares the proposal session (the :meth:`from_settings` default) the
    audit event is staged in the same transaction as the state change, so
    a commit failure rolls both back and a terminal state never persists
    without its audit.  When the application injects its own activity
    service (on a separate session) the state commits first and the audit
    is then recorded — and published to that service's live subscribers —
    durably on its own.

    Access decisions come from the caller's per-token
    :class:`AccessPolicy` when one is supplied (the REST and MCP lanes);
    the global ``settings.folder_rules`` are a draft template for the UI
    and never enforce.  Direct in-process callers without a policy fall
    back to the boundary's folder rules evaluated live at call time.
    """

    def __init__(
        self,
        session: Session,
        boundary: VaultBoundary,
        activity_service: ActivityService,
        live_traversal: Any | None = None,
        secure_root: PurePosixPath | None = None,
    ) -> None:
        self._session = session
        self.boundary = boundary
        self.activity_service = activity_service
        self.on_applying: Callable[[MemoryWriteProposal], None] | None = None
        self._secure_root = secure_root
        self._live_traversal = live_traversal or NullLiveTraversalPublisher()
        self._traversal_trace: str | None = None
        self._traversal_sequence = 0
        self._scan_defer_depth = 0
        self._scan_pending = False

    @contextlib.contextmanager
    def deferred_scans(self) -> Generator[None, None, None]:
        """Defer the post-write full scan across a batch of writes.

        A batch operation (consolidation) applies many writes in sequence;
        each apply normally triggers a full vault rescan.  Inside this
        context the per-write scan is skipped and a single scan runs when
        the outermost context exits — even when the body raises — so the
        catalog is indexed exactly once for the whole batch.

        Re-entrant: nested contexts collapse into the outermost one.
        """
        self._scan_defer_depth += 1
        try:
            yield
        finally:
            self._scan_defer_depth -= 1
            if self._scan_defer_depth == 0:
                self._drain_deferred_scan()

    def _drain_deferred_scan(self) -> None:
        """Run one full scan for everything deferred during a batch."""
        if not self._scan_pending:
            return
        self._scan_pending = False
        scan_service = ScanService(
            self.boundary,
            self._session,
            embedding_model=None,
            activity_service=self.activity_service,
            live_traversal=self._live_traversal,
        )
        if "trace_id" in inspect.signature(scan_service.full_scan).parameters:
            scan_result = scan_service.full_scan(
                trace_id=self._traversal_trace,
                sequence_start=self._traversal_sequence,
            )
            self._traversal_sequence += scan_result.files_indexed
        else:
            scan_service.full_scan()

    @classmethod
    def from_settings(
        cls,
        session: Session,
        settings: Settings,
        activity_service: ActivityService | None = None,
        live_traversal: Any | None = None,
    ) -> VaultMutationService:
        """Construct a service from an existing session and application settings.

        ``activity_service`` defaults to one bound to ``session``; the API
        injects the application-owned service so write events reach its
        live subscribers.
        """
        boundary = VaultBoundary(settings)
        return cls(
            session,
            boundary,
            activity_service or ActivityService(session),
            live_traversal,
            secure_root=settings.secure_folder,
        )

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def request(
        self,
        path: str,
        content: str,
        operation: Literal["write", "mkdir"] = "write",
        policy: AccessPolicy | None = None,
        creator_token_id: int | None = None,
    ) -> MemoryWriteProposal:
        """Request a vault write and return the proposal object.

        ``policy`` is the caller's per-token access policy and decides the
        effective access level; direct callers without one fall back to
        the boundary's folder rules.

        Raises :class:`VaultWriteDenied` when the path is denied or
        read-only. For ``auto-write`` access, creates, directories, and
        conflict-free updates are applied immediately. Version conflicts remain
        pending for review.
        """
        identity = self.validate_path(path)
        if (
            operation == "write"
            and self._secure_root is not None
            and (
                identity == self._secure_root
                or identity.is_relative_to(self._secure_root)
            )
        ):
            raise VaultWriteDenied(
                f"{identity.as_posix()} is inside the secure storage section; "
                "proposals would persist plaintext in the catalog — use the "
                "secret surfaces instead (hlm secret set, the secret_set "
                "tool, or PUT /api/v1/secrets/{name})"
            )
        self._start_traversal()
        affected = self.affected_paths(identity)
        access = self._require_writable_paths(policy, affected)
        proposal = self._build_proposal(identity, content, access, operation)
        proposal.creator_token_id = creator_token_id
        proposal.affected_paths = [path.as_posix() for path in affected]
        self._session.add(proposal)
        self._session.commit()
        self.activity_service.record(
            "vault.mutation.requested",
            {
                "proposal_id": proposal.id,
                "path": proposal.path,
                "operation": proposal.operation,
                "access": proposal.rule_access,
                "status": proposal.status,
                "affected_paths": proposal.affected_paths,
                "created_paths": proposal.created_paths,
                "graph_refs": graph_refs([proposal.path]),
            },
        )
        self._publish_traversal(proposal.path)
        # Auto-write: attempt immediate apply through the shared path.
        if access is FolderAccess.AUTO_WRITE and proposal.status == STATUS_PENDING:
            self._apply(proposal, origin="auto", policy=policy)
        return proposal

    def approve(
        self,
        proposal_id: int,
        policy: AccessPolicy | None = None,
    ) -> MemoryWriteProposal:
        """Approve a pending proposal: revalidate, snapshot, write, scan.

        ``policy`` is the approver's per-token access policy; the
        revalidation checks it against the stored path (direct callers
        without one fall back to the boundary's folder rules).
        """
        proposal = self._fetch_proposal(proposal_id)
        self._start_traversal()
        self._check_pending(proposal)
        self.validate_path(proposal.path)
        if proposal.operation in {"move", "delete"}:
            self._apply_relocation(proposal, policy)
            return proposal
        self._apply(proposal, origin="approve", policy=policy)
        return proposal

    def request_move(
        self,
        source: str,
        destination: str,
        policy: AccessPolicy | None = None,
        creator_token_id: int | None = None,
    ) -> MemoryWriteProposal:
        """Create a human-reviewed move with a complete rewrite preview."""
        src, dst = self.validate_path(source), self.validate_path(destination)
        if src == dst or src.suffix.lower() != ".md" or dst.suffix.lower() != ".md":
            raise VaultWriteDenied("move requires distinct markdown note paths")
        # Relocations span a generated rewrite manifest; ordinary folder rules
        # are not a safe boundary for private-to-shared publication.
        if any(self._is_agent_private(path) for path in (src, dst)):
            raise VaultWriteDenied("AgentPrivate relocations are unavailable")
        try:
            source_snapshot = self.boundary.read_file(src)
        except VaultPathError as exc:
            raise VaultWriteDenied("move source unavailable") from exc
        try:
            self.boundary.read_file(dst)
        except VaultPathError:
            pass
        else:
            raise VaultWriteDenied("move destination already exists")
        snapshots: dict[str, dict[str, str | None]] = {
            src.as_posix(): {
                "hash": hashlib.sha256(source_snapshot.content).hexdigest(),
                "content": source_snapshot.content.decode("utf-8"),
            },
            dst.as_posix(): {"hash": None, "content": None},
        }
        for snap in self.boundary.iter_admitted_snapshots():
            path = snap.path.as_posix()
            if path == src.as_posix() or path == dst.as_posix():
                continue
            snap_content = snap.content
            if snap_content is None:
                continue
            try:
                text = snap_content.decode("utf-8")
            except UnicodeDecodeError:
                continue
            changed = _rewrite_move_links(text, snap.path, src, dst)
            if changed != text:
                snapshots[path] = {
                    "hash": hashlib.sha256(snap_content).hexdigest(),
                    "content": changed,
                }
        paths = tuple(PurePosixPath(p) for p in snapshots)
        if policy is not None and any(not policy.can_read(path) for path in paths):
            raise VaultWriteDenied(
                "move preview unavailable: affected paths are unreadable"
            )
        self._require_writable_paths(policy, paths)
        manifest = json.dumps(
            {"destination": dst.as_posix(), "files": snapshots}, ensure_ascii=False
        )
        proposal = MemoryWriteProposal(
            path=src.as_posix(),
            content="",
            operation="move",
            status=STATUS_PENDING,
            rule_access=self._access_for(policy, src).value,
            requested_at=_now(),
        )
        proposal.proposal_data = json.loads(manifest)
        proposal.creator_token_id = creator_token_id
        proposal.affected_paths = [p.as_posix() for p in paths]
        self._session.add(proposal)
        self._session.commit()
        self.activity_service.record(
            "vault.mutation.requested",
            {
                "proposal_id": proposal.id,
                "path": src.as_posix(),
                "operation": "move",
                "status": "pending",
                "affected_paths": proposal.affected_paths,
            },
        )
        return proposal

    def request_delete(
        self,
        path: str,
        policy: AccessPolicy | None = None,
        creator_token_id: int | None = None,
    ) -> MemoryWriteProposal:
        """Create an explicit human-reviewed, version-pinned delete proposal."""
        identity = self.validate_path(path)
        if self._is_agent_private(identity):
            raise VaultWriteDenied("AgentPrivate relocations are unavailable")
        try:
            snap = self.boundary.read_file(identity)
        except VaultPathError as exc:
            raise VaultWriteDenied("delete source unavailable") from exc
        affected = (*self.affected_paths(identity), identity)
        self._require_writable_paths(policy, affected)
        proposal = MemoryWriteProposal(
            path=identity.as_posix(),
            content="",
            operation="delete",
            status=STATUS_PENDING,
            rule_access=self._access_for(policy, identity).value,
            requested_at=_now(),
        )
        proposal.proposal_data = {"hash": hashlib.sha256(snap.content).hexdigest()}
        proposal.creator_token_id = creator_token_id
        proposal.affected_paths = [p.as_posix() for p in affected]
        self._session.add(proposal)
        self._session.commit()
        self.activity_service.record(
            "vault.mutation.requested",
            {
                "proposal_id": proposal.id,
                "path": identity.as_posix(),
                "operation": "delete",
                "status": "pending",
                "affected_paths": proposal.affected_paths,
            },
        )
        return proposal

    def _apply_relocation(
        self, proposal: MemoryWriteProposal, policy: AccessPolicy | None
    ) -> None:
        """Apply version-checked file steps; report partial progress honestly."""
        manifest = proposal.proposal_data or json.loads(proposal.content)
        src = PurePosixPath(proposal.path)
        files = (
            manifest["files"]
            if proposal.operation == "move"
            else {proposal.path: {"hash": manifest["hash"], "content": None}}
        )
        destination = (
            PurePosixPath(manifest["destination"])
            if proposal.operation == "move"
            else None
        )
        manifest_paths = tuple(PurePosixPath(path) for path in files)
        protected_paths = manifest_paths + (
            (destination,) if destination is not None else ()
        )
        if any(self._is_agent_private(path) for path in (src, *protected_paths)):
            reason = "AgentPrivate relocations are unavailable"
            self._fail_proposal(proposal, reason, protected_paths)
            raise VaultWriteDenied(reason)
        identities = tuple(
            PurePosixPath(p) for p, item in files.items() if item["hash"] is not None
        )
        all_affected = identities + ((destination,) if destination is not None else ())
        try:
            self._require_writable_paths(policy, all_affected)
            current = {p.as_posix(): self.boundary.read_file(p) for p in identities}
            for path, snap in current.items():
                expected = files[path]["hash"]
                if (
                    expected is None
                    or hashlib.sha256(snap.content).hexdigest() != expected
                ):
                    raise VaultPathError(f"version conflict: {path}")
            if destination is not None:
                try:
                    self.boundary.read_file(destination)
                except VaultPathError:
                    pass
                else:
                    raise VaultPathError("move destination already exists")
        except (VaultPathError, VaultWriteDenied) as exc:
            self._fail_proposal(proposal, str(exc), identities)
            raise VaultWriteDenied(str(exc)) from exc
        proposal.status = STATUS_APPLYING
        proposal.applying_at = _now()
        self._session.commit()
        done: list[str] = []
        try:
            if destination is not None:
                result = self.boundary.atomic_create(
                    destination, current[src.as_posix()].content
                )
                if not result.durable:
                    raise RuntimeError("destination creation durability uncertain")
                done.append(destination.as_posix())
            for path, planned in files.items():
                identity = PurePosixPath(path)
                if identity == src and destination is not None:
                    continue
                planned_content = planned["content"]
                if planned_content is not None:
                    pinned = current[path].version
                    if pinned is None:
                        raise VaultPathError(f"version conflict: {path}")
                    result = self.boundary.atomic_replace(
                        identity,
                        planned_content.encode(),
                        expected=pinned,
                    )
                    if not result.durable:
                        raise RuntimeError(f"rewrite durability uncertain: {path}")
                    done.append(path)
            source_version = current[src.as_posix()].version
            if source_version is None:
                raise VaultPathError("version conflict: source removal")
            result = self.boundary.remove_if_version(src, expected=source_version)
            if not result.durable:
                raise RuntimeError("source removal durability uncertain")
            done.append(src.as_posix())
            self._session.expire_all()
            ScanService(
                self.boundary,
                self._session,
                embedding_model=None,
                activity_service=self.activity_service,
                live_traversal=self._live_traversal,
            ).full_scan()
            self._mark_applied(proposal, None, all_affected)
        except Exception as exc:
            proposal.created_paths = done
            self._persist_reconciliation(
                proposal,
                "partial apply; completed paths="
                f"{done!r}; reconcile vault manually: {exc}",
                all_affected,
            )

    def recover_interrupted_applies(self) -> int:
        """Resolve proposals a restart left unresolved against live vault state.

        In scope: ``applying`` proposals (the process died mid-apply),
        ``reconciliation_required`` proposals (uncertain outcomes), and
        ``failed`` create collisions (``already exists`` — a redundant
        create whose target's later state decides).  Each is resolved from
        actual vault state by content-hash comparison:

        - target holds the proposed content -> ``applied``, audited
          ``vault.mutation.reconciled``; never rewritten;
        - update target unchanged since the proposal -> the write never
          landed; re-apply it idempotently, then ``applied``;
        - target holds different/newer content -> ``superseded``, audited
          ``vault.mutation.superseded``; the newer state is never clobbered;
        - create target missing and the write clearly never landed ->
          re-apply idempotently, then ``applied``;
        - create target gone after landing (indexed, then removed), or a
          redundant collision create whose target is gone -> ``abandoned``;
        - genuinely ambiguous (partial writes, uncertain rollback, moved or
          deleted sources) -> stays ``reconciliation_required`` (needs
          review) with an actionable reason; the only case that audits
          ``vault.mutation.failed``.

        Folder access is not re-vetted: every proposal in scope was approved
        under the rules of its time, and the global folder rules are a draft
        template that never enforces.  Audit events are emitted only when a
        resolution changes state, so re-running is silent and idempotent.
        """
        in_scope = self._session.scalars(
            select(MemoryWriteProposal).where(
                or_(
                    MemoryWriteProposal.status.in_(
                        (STATUS_APPLYING, STATUS_RECONCILIATION_REQUIRED)
                    ),
                    and_(
                        MemoryWriteProposal.status == STATUS_FAILED,
                        MemoryWriteProposal.failure_reason.like("%already exists%"),
                    ),
                )
            )
        ).all()
        resolved = 0
        for proposal in in_scope:
            try:
                if self._reconcile_one(proposal):
                    resolved += 1
            except Exception:
                # One unresolvable proposal must not strand the rest; its
                # resolution is retried on the next restart.
                logger.exception(
                    "reconciliation failed for proposal %s", proposal.id
                )
                self._session.rollback()
        return resolved

    def _reconcile_one(self, proposal: MemoryWriteProposal) -> bool:
        """Resolve one out-of-band proposal from live vault state.

        Returns ``True`` when the resolution changed the proposal's state
        (and therefore audited it), ``False`` when nothing changed.
        """
        identity = PurePosixPath(proposal.path)
        affected = self._merge_affected_paths(
            self.affected_paths(identity), self._stored_paths(proposal)
        )
        if proposal.operation == "mkdir":
            return self._reconcile_mkdir(proposal, affected)
        if proposal.operation == "move":
            # Partial moves are reported honestly by _apply_relocation; a
            # restart cannot establish how far the relocation got.
            return self._keep_needs_review(
                proposal, _AMBIGUOUS_MOVE_REASON, affected
            )
        if proposal.operation == "delete":
            return self._reconcile_delete(proposal, affected)

        content_bytes = proposal.content.encode("utf-8")
        try:
            snapshot = self.boundary.read_file(identity)
        except VaultPathError:
            snapshot = None

        if snapshot is not None:
            if snapshot.content == content_bytes:
                self._resolve_reconciled(
                    proposal, "content-matches", content_bytes, affected
                )
                return True
            if (
                proposal.operation == "update"
                and proposal.expected_source_hash is not None
                and hashlib.sha256(snapshot.content).hexdigest()
                == proposal.expected_source_hash
            ):
                # The target is untouched since the proposal: the write
                # never landed.  Re-apply it against the pinned version.
                return self._reapply_update(proposal, content_bytes, affected)
            self._resolve_superseded(proposal, _SUPERSEDED_REASON, affected)
            return True

        if proposal.operation == "create":
            if proposal.status == STATUS_FAILED:
                # Collision failure: the redundant create's target is gone.
                self._resolve_abandoned(
                    proposal, _ABANDONED_COLLISION_REASON, affected
                )
                return True
            if self._catalog_has_note(identity):
                # It landed and was indexed; something removed it afterwards.
                self._resolve_abandoned(
                    proposal, _ABANDONED_LANDED_REASON, affected
                )
                return True
            # Missing with no trace of ever landing: re-apply idempotently.
            return self._reapply_create(proposal, content_bytes, affected)

        # Update with the target missing: genuinely ambiguous.
        return self._keep_needs_review(
            proposal, _AMBIGUOUS_UPDATE_REASON, affected
        )

    def _reconcile_mkdir(
        self,
        proposal: MemoryWriteProposal,
        affected: tuple[PurePosixPath, ...],
    ) -> bool:
        """Re-apply an interrupted directory creation (idempotent)."""
        identity = PurePosixPath(proposal.path)
        try:
            result = self.boundary.atomic_mkdir(identity)
        except VaultPathError as exc:
            return self._keep_needs_review(
                proposal, f"needs review: directory re-apply failed: {exc}", affected
            )
        if not result.durable:
            return self._keep_needs_review(
                proposal,
                "needs review: directory creation durability is uncertain for "
                f"{identity.as_posix()}",
                affected,
            )
        proposal.created_paths = [path.as_posix() for path in result.created_paths]
        self._scan_after_write()
        created = bool(result.created_paths)
        self._resolve_reconciled(
            proposal,
            "re-applied" if created else "goal-state-exists",
            None,
            affected,
            touched=created,
        )
        return True

    def _reapply_create(
        self,
        proposal: MemoryWriteProposal,
        content_bytes: bytes,
        affected: tuple[PurePosixPath, ...],
    ) -> bool:
        """Re-apply an interrupted create whose target clearly never landed."""
        identity = PurePosixPath(proposal.path)
        try:
            result = self.boundary.atomic_create(identity, content_bytes)
        except VaultPathError as exc:
            return self._keep_needs_review(
                proposal, f"needs review: re-apply of create failed: {exc}", affected
            )
        if not result.durable:
            return self._keep_needs_review(
                proposal,
                "needs review: re-applied create durability is uncertain for "
                f"{identity.as_posix()}",
                affected,
            )
        self._scan_after_write()
        self._resolve_reconciled(
            proposal, "re-applied", content_bytes, affected, touched=True
        )
        return True

    def _reapply_update(
        self,
        proposal: MemoryWriteProposal,
        content_bytes: bytes,
        affected: tuple[PurePosixPath, ...],
    ) -> bool:
        """Re-apply an interrupted update whose target is still untouched."""
        identity = PurePosixPath(proposal.path)
        try:
            snapshot = self.boundary.read_file(identity)
            assert snapshot.version is not None
            result = self.boundary.atomic_replace(
                identity, content_bytes, expected=snapshot.version
            )
        except (VaultPathError, AssertionError) as exc:
            return self._keep_needs_review(
                proposal, f"needs review: re-apply of update failed: {exc}", affected
            )
        if not result.durable:
            return self._keep_needs_review(
                proposal,
                "needs review: re-applied update durability is uncertain for "
                f"{identity.as_posix()}",
                affected,
            )
        self._scan_after_write()
        self._resolve_reconciled(
            proposal, "re-applied", content_bytes, affected, touched=True
        )
        return True

    def _reconcile_delete(
        self,
        proposal: MemoryWriteProposal,
        affected: tuple[PurePosixPath, ...],
    ) -> bool:
        """Resolve an interrupted delete against the pinned target hash."""
        identity = PurePosixPath(proposal.path)
        try:
            snapshot = self.boundary.read_file(identity)
        except VaultPathError:
            # The goal state (absence) holds, by this write or another.
            self._resolve_reconciled(
                proposal, "goal-state-holds", None, affected
            )
            return True
        manifest = proposal.proposal_data or {}
        expected_hash = manifest.get("hash")
        if isinstance(expected_hash, str) and (
            hashlib.sha256(snapshot.content).hexdigest() == expected_hash
        ):
            try:
                assert snapshot.version is not None
                result = self.boundary.remove_if_version(
                    identity, expected=snapshot.version
                )
            except (VaultPathError, AssertionError) as exc:
                return self._keep_needs_review(
                    proposal, f"needs review: delete re-apply failed: {exc}", affected
                )
            if not result.durable:
                return self._keep_needs_review(
                    proposal,
                    "needs review: delete re-apply durability is uncertain for "
                    f"{identity.as_posix()}",
                    affected,
                )
            self._scan_after_write()
            self._resolve_reconciled(
                proposal, "re-applied", None, affected, touched=True
            )
            return True
        self._resolve_superseded(
            proposal,
            "superseded: target changed since the delete was proposed: "
            f"{identity.as_posix()}",
            affected,
        )
        return True

    def _catalog_has_note(self, identity: PurePosixPath) -> bool:
        """True when the catalog still indexes a note at ``identity``."""
        return (
            self._session.scalar(
                select(Note).where(Note.path == identity.as_posix())
            )
            is not None
        )

    def _scan_after_write(self) -> None:
        """Rescan through this service's activity fan-out (mirrors _apply)."""
        ScanService(
            self.boundary,
            self._session,
            embedding_model=None,
            activity_service=self.activity_service,
            live_traversal=self._live_traversal,
        ).full_scan()

    def reject(self, proposal_id: int) -> MemoryWriteProposal:
        """Reject a pending proposal without writing to disk."""
        proposal = self._fetch_proposal(proposal_id)
        self._start_traversal()
        self._check_pending(proposal)
        proposal.status = STATUS_REJECTED
        proposal.resolved_at = _now()
        self._commit_and_audit(
            "vault.mutation.rejected",
            {
                "proposal_id": proposal.id,
                "path": proposal.path,
                "operation": proposal.operation,
                "affected_paths": proposal.affected_paths,
                "created_paths": proposal.created_paths,
                "graph_refs": graph_refs([proposal.path]),
            },
        )
        self._publish_traversal(proposal.path)
        return proposal

    # ------------------------------------------------------------------
    # Single apply path
    # ------------------------------------------------------------------

    def _apply(
        self,
        proposal: MemoryWriteProposal,
        *,
        origin: str,
        policy: AccessPolicy | None = None,
        traversal_trace: str | None = None,
    ) -> None:
        """Apply one proposal (origin: ``"approve"`` or ``"auto"``).

        ``policy`` is the caller's per-token access policy for the
        revalidation (direct callers without one fall back to the
        boundary's folder rules).

        Approvals are terminal: any rejection or failure resolves the
        proposal (``failed`` / ``reconciliation_required``) and rule
        rejections raise :class:`VaultWriteDenied`.  Auto-writes are
        best-effort: semantic rejections simply leave the proposal
        ``pending`` for a later retry.
        """
        identity = PurePosixPath(proposal.path)
        affected = self._merge_affected_paths(
            self.affected_paths(identity), self._stored_paths(proposal)
        )
        try:
            access = self._require_writable_paths(policy, affected)
        except VaultWriteDenied as exc:
            if origin == "approve":
                self._fail_proposal(proposal, str(exc), affected)
                raise
            return

        # (1) Revalidate the access rule.
        if origin == "approve":
            if access not in (
                FolderAccess.PROPOSE_WRITE,
                FolderAccess.AUTO_WRITE,
            ):
                label = "denied" if access is FolderAccess.DENY else "read-only"
                reason = f"path is now {label} by access rule: {identity.as_posix()}"
                self._fail_proposal(proposal, reason, affected)
                raise VaultWriteDenied(reason)
        else:
            if access is not FolderAccess.AUTO_WRITE:
                return  # Access no longer allows auto-writes — keep pending.
            if any(
                self._access_for(policy, path) is not FolderAccess.AUTO_WRITE
                for path in affected
            ):
                return  # Every affected path must grant auto-write.

        # (2) Re-read the target and pin the version to write against.
        snapshot: AdmittedFileSnapshot | None = None
        if proposal.operation == "mkdir":
            snapshot = None
        elif proposal.operation == "update":
            try:
                snapshot = self.boundary.read_file(identity)
            except VaultPathError:
                if origin == "approve":
                    self._fail_proposal(
                        proposal,
                        "version conflict: file no longer exists on disk",
                        affected,
                    )
                return  # Auto: file gone — keep pending.

            if snapshot.version is None:
                if origin == "approve":
                    self._fail_proposal(
                        proposal, "could not determine file version on disk", affected
                    )
                return

            if proposal.expected_source_hash:
                current_hash = hashlib.sha256(snapshot.content).hexdigest()
                if current_hash != proposal.expected_source_hash:
                    if origin == "approve":
                        self._fail_proposal(
                            proposal,
                            "version conflict: file on disk changed since proposal "
                            "was created",
                            affected,
                        )
                    return  # Auto: changed externally — keep pending.

        validate_current: Callable[[AdmittedFileSnapshot], bool] | None = None
        if origin == "auto":
            validate_current = self._auto_write_validator(identity, snapshot, policy)

        # (3) Durable applying state before any filesystem mutation.
        proposal.status = STATUS_APPLYING
        proposal.applying_at = _now()
        self._session.commit()
        if traversal_trace is not None:
            self._traversal_trace = traversal_trace
        if self._traversal_trace is None:
            self._start_traversal()
        trace = self._traversal_trace
        assert trace is not None
        self._publish_traversal(proposal.path)
        if self.on_applying is not None:
            self.on_applying(proposal)

        # (4) Version-checked write through the boundary.
        content_bytes = proposal.content.encode("utf-8")
        original_content = snapshot.content if snapshot is not None else None
        try:
            if proposal.operation == "mkdir":
                directory_result = self.boundary.atomic_mkdir(identity)
                proposal.created_paths = [
                    path.as_posix() for path in directory_result.created_paths
                ]
                if not directory_result.durable:
                    self._persist_reconciliation(
                        proposal,
                        "directory creation durability is uncertain for "
                        f"{identity.as_posix()}",
                        affected,
                    )
                    return
                write_result = directory_result
            elif proposal.operation == "create":
                write_result = self.boundary.atomic_create(identity, content_bytes)
            else:
                assert snapshot is not None
                assert snapshot.version is not None
                write_result = self.boundary.atomic_replace(
                    identity,
                    content_bytes,
                    expected=snapshot.version,
                    validate_current=validate_current,
                )
        except VaultPathError as exc:
            # Boundary exceptions are always pre-publication: nothing on
            # disk changed, so there is nothing to roll back.
            if proposal.operation == "mkdir":
                if isinstance(exc, DirectoryCreationError):
                    proposal.created_paths = [
                        path.as_posix() for path in exc.created_paths
                    ]
                self._persist_reconciliation(
                    proposal,
                    f"reconciliation-required: mkdir failed: {exc}",
                    affected,
                )
                return
            if origin == "auto" and self._is_semantic_rejection(exc):
                # Transient/semantic rejection: safe to retry later.
                proposal.status = STATUS_PENDING
                self._session.commit()
                return
            self._fail_proposal(proposal, str(exc), affected)
            return
        except Exception as exc:
            # Unknown failure: the write may or may not have published.
            if proposal.operation == "mkdir":
                self._persist_reconciliation(
                    proposal,
                    f"reconciliation-required: mkdir failed: {exc}",
                    affected,
                )
                return
            self._rollback_best_effort(
                proposal, identity, original_content, str(exc), affected
            )
            return

        # (5) Resolve from the explicit WriteResult.
        if not isinstance(write_result, WriteResult):
            self._mark_applied(proposal, None, affected)
            return
        if not write_result.durable:
            primary_reason = (
                f"write published but durability is uncertain for "
                f"{identity.as_posix()} (post-publication fsync failed)"
            )
            self._rollback_and_resolve(
                proposal,
                identity,
                original_content,
                write_result,
                primary_reason,
                affected,
            )
            return

        if self._scan_defer_depth > 0:
            # Batch mode (see deferred_scans): the write is durable and the
            # batch context drains one scan for everything that landed, so
            # skip the per-write full scan here.
            self._scan_pending = True
        else:
            try:
                # Rescan through this service's activity fan-out so the post-
                # write scan event reaches the application's live subscribers
                # (an application-owned service on its own session, or the
                # shared session's service by default).
                scan_service = ScanService(
                    self.boundary,
                    self._session,
                    embedding_model=None,
                    activity_service=self.activity_service,
                    live_traversal=self._live_traversal,
                )
                if "trace_id" in inspect.signature(
                    scan_service.full_scan
                ).parameters:
                    scan_result = scan_service.full_scan(
                        trace_id=trace,
                        sequence_start=self._traversal_sequence,
                    )
                    self._traversal_sequence += scan_result.files_indexed
                else:
                    scan_service.full_scan()
            except Exception as exc:
                if proposal.operation == "mkdir":
                    self._persist_reconciliation(
                        proposal,
                        f"reconciliation-required: {exc}",
                        affected,
                    )
                    return
                self._rollback_and_resolve(
                    proposal,
                    identity,
                    original_content,
                    write_result,
                    str(exc),
                    affected,
                )
                return

        self._mark_applied(
            proposal, None if proposal.operation == "mkdir" else content_bytes, affected
        )

    # ------------------------------------------------------------------
    # Rollback / resolution
    # ------------------------------------------------------------------

    def _rollback_and_resolve(
        self,
        proposal: MemoryWriteProposal,
        identity: PurePosixPath,
        original_content: bytes | None,
        write_result: WriteResult,
        primary_reason: str,
        affected: tuple[PurePosixPath, ...],
    ) -> None:
        """Roll back a published write and resolve the proposal.

        The rollback is pinned to a fresh, coherent read of the target
        and only proceeds when the on-disk bytes are exactly what we
        published: the write's own :class:`FileVersion` was captured
        from the temp file before the rename, and the rename can bump
        the published entry's ctime, so it may no longer describe the
        on-disk entry.  The boundary's version check on the rollback
        write protects against concurrent modification between the read
        and the rollback.

        A durable rollback resolves the proposal as ``failed``; a
        failed, conflicted, or durability-uncertain rollback escalates
        it to ``reconciliation_required``.
        """
        assert write_result.version is not None
        content_bytes = proposal.content.encode("utf-8")
        rollback_error: str | None = None
        rollback_durable: bool | None = None
        try:
            try:
                current = self.boundary.read_file(identity)
            except VaultPathError:
                current = None
            if current is None:
                if proposal.operation == "create":
                    # The created file is already gone: the rollback goal
                    # state (absence) holds.
                    rollback_durable = True
                else:
                    rollback_error = "original file is missing on disk"
            elif current.content != content_bytes:
                rollback_error = "on-disk content no longer matches the published write"
            else:
                assert current.version is not None
                if proposal.operation == "create":
                    rollback_result = self.boundary.remove_if_version(
                        identity, expected=current.version
                    )
                else:
                    assert original_content is not None
                    rollback_result = self.boundary.atomic_replace(
                        identity,
                        original_content,
                        expected=current.version,
                    )
                rollback_durable = rollback_result.durable
        except Exception as exc:
            rollback_error = str(exc)
            rollback_durable = None

        if rollback_error is None and rollback_durable:
            self._fail_proposal(proposal, primary_reason, affected)
        else:
            detail = rollback_error or "rollback durability is uncertain"
            self._persist_reconciliation(
                proposal,
                "reconciliation-required: "
                f"{primary_reason}; rollback failed or conflicted: {detail}",
                affected,
            )

    def _rollback_best_effort(
        self,
        proposal: MemoryWriteProposal,
        identity: PurePosixPath,
        original_content: bytes | None,
        write_error: str,
        affected: tuple[PurePosixPath, ...],
    ) -> None:
        """Recover from a write exception whose publication state is unknown."""
        if original_content is None:
            # Create: there is no original to restore and the exception
            # may have been raised after publication, so the written
            # file's durability was never confirmed.  Persist
            # reconciliation_required -- never an ordinary failed.
            self._persist_reconciliation(
                proposal,
                "reconciliation-required: "
                f"{write_error}; create write raised without a confirmed durable "
                "result",
                affected,
            )
            return
        try:
            current = self.boundary.read_file(identity)
        except VaultPathError:
            current = None
        if current is not None and current.content == original_content:
            # The disk still holds the original — the write never published.
            self._fail_proposal(proposal, write_error, affected)
            return
        try:
            assert current is not None
            assert current.version is not None
            rollback_result = self.boundary.atomic_replace(
                identity,
                original_content,
                expected=current.version,
            )
        except Exception as exc:
            self._persist_reconciliation(
                proposal,
                "reconciliation-required: "
                f"{write_error}; rollback failed or conflicted: {exc}",
                affected,
            )
            return
        if rollback_result.durable:
            self._fail_proposal(proposal, write_error, affected)
        else:
            self._persist_reconciliation(
                proposal,
                "reconciliation-required: "
                f"{write_error}; rollback durability is uncertain",
                affected,
            )

    def _persist_reconciliation(
        self,
        proposal: MemoryWriteProposal,
        reason: str,
        affected: tuple[PurePosixPath, ...] | None = None,
    ) -> None:
        """Persist a reconciliation-required resolution and audit it.

        The terminal state and its audit event are committed together by
        :meth:`_commit_and_audit` (see its contract for the
        application-owned-service case).
        """
        proposal.status = STATUS_RECONCILIATION_REQUIRED
        proposal.resolved_at = _now()
        proposal.failure_reason = reason
        self._commit_and_audit(
            "vault.mutation.failed",
            {
                "proposal_id": proposal.id,
                "path": proposal.path,
                "operation": proposal.operation,
                "failure_reason": reason,
                "affected_paths": [
                    p.as_posix() for p in (affected or self._stored_paths(proposal))
                ],
                "created_paths": proposal.created_paths,
                "graph_refs": graph_refs([proposal.path]),
            },
        )

    # ------------------------------------------------------------------
    # Auto-write semantic validation
    # ------------------------------------------------------------------

    def _auto_write_validator(
        self,
        identity: PurePosixPath,
        snapshot: AdmittedFileSnapshot | None,
        policy: AccessPolicy | None = None,
    ) -> Callable[[AdmittedFileSnapshot], bool]:
        """Build the ``validate_current`` callback for auto-writes.

        Invoked by the boundary on the same coherent
        :class:`AdmittedFileSnapshot` that was version-checked, strictly
        before any write begins.  The decision is derived from that
        coherent snapshot only: the boundary verifies that the on-disk
        file matches the pinned :class:`FileVersion` (whose sha256 was
        computed from *snapshot*) before invoking this callback, so a
        matching content hash proves the coherent bytes equal
        ``snapshot.content``. No second read is needed, avoiding a TOCTOU
        window.

        ``policy`` is the caller's per-token access policy for the
        auto-write check (direct callers without one fall back to the
        boundary's folder rules).

        Rejects (returns ``False``) when the access no longer allows
        auto-writes or the coherent snapshot's version no longer matches
        the pinned snapshot.
        """
        expected_hash: str | None = None
        if snapshot is not None and snapshot.content is not None:
            expected_hash = hashlib.sha256(snapshot.content).hexdigest()

        def validate_current(snapshot: AdmittedFileSnapshot) -> bool:
            try:
                if self._access_for(policy, identity) is not FolderAccess.AUTO_WRITE:
                    return False
                if (
                    snapshot.version is None
                    or expected_hash is None
                    or snapshot.version.sha256 != expected_hash
                ):
                    return False
                return True
            except (VaultPathError, ValueError, OSError):
                return False

        return validate_current

    @staticmethod
    def _is_semantic_rejection(exc: VaultPathError) -> bool:
        """True for rejections that are safe to retry while pending."""
        message = str(exc)
        return (
            "version conflict" in message
            or "validate_current callback rejected" in message
            or "not found on disk" in message
        )

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def validate_path(self, path: str) -> PurePosixPath:
        """Validate vault-relative path; raise VaultWriteDenied on failure."""
        identity = PurePosixPath(path)
        try:
            # Use public API: access_for validates and resolves
            self.boundary.access_for(identity)
        except VaultPathError as exc:
            raise VaultWriteDenied(str(exc)) from exc
        return identity

    def _is_agent_private(self, path: PurePosixPath) -> bool:
        root = (*self.boundary.index_relative.parts, "AgentPrivate")
        return len(path.parts) >= len(root) and tuple(
            part.casefold() for part in path.parts[: len(root)]
        ) == tuple(part.casefold() for part in root)

    def affected_paths(self, identity: PurePosixPath) -> tuple[PurePosixPath, ...]:
        return (*self.boundary.missing_parent_paths(identity), identity)

    @staticmethod
    def _merge_affected_paths(
        current: tuple[PurePosixPath, ...], stored: list[PurePosixPath]
    ) -> tuple[PurePosixPath, ...]:
        merged: list[PurePosixPath] = []
        for path in (*current, *stored):
            if path not in merged:
                merged.append(path)
        return tuple(merged)

    def _require_writable_paths(
        self,
        policy: AccessPolicy | None,
        paths: tuple[PurePosixPath, ...],
    ) -> FolderAccess:
        accesses = [(path, self._access_for(policy, path)) for path in paths]
        denied: tuple[PurePosixPath, FolderAccess] | None = None
        for path, access in accesses:
            if not access.is_writable:
                # Validate every affected path, but report the requested target
                # rather than exposing a missing parent as the denial.
                denied = denied or (path, access)
        if denied is not None:
            target = paths[-1]
            _, access = denied
            self._record_denied(target.as_posix(), access, paths)
            label = "read-only" if access is FolderAccess.READ else "denied"
            raise VaultWriteDenied(
                f"write denied: {target.as_posix()} is {label} by folder rule"
            )
        return accesses[-1][1]

    @staticmethod
    def _stored_paths(proposal: MemoryWriteProposal) -> list[PurePosixPath]:
        return [PurePosixPath(path) for path in proposal.affected_paths]

    def _access_for(
        self, policy: AccessPolicy | None, identity: PurePosixPath
    ) -> FolderAccess:
        """Resolve the effective access level for ``identity``.

        An explicit per-token policy decides; direct in-process callers
        without one fall back to the boundary's folder rules (the global
        draft template) evaluated live at call time.
        """
        if policy is not None:
            return policy.access_for(identity)
        return self.boundary.access_for(identity)

    def _build_proposal(
        self,
        identity: PurePosixPath,
        content: str,
        access: FolderAccess,
        requested_operation: Literal["write", "mkdir"],
    ) -> MemoryWriteProposal:
        """Create a MemoryWriteProposal based on path, content, and access rule."""
        if access is FolderAccess.DENY:
            self._record_denied(identity.as_posix(), access)
            raise VaultWriteDenied(
                f"write denied: {identity.as_posix()} is denied by folder rule"
            )
        if access is FolderAccess.READ:
            self._record_denied(identity.as_posix(), access)
            raise VaultWriteDenied(
                f"write denied: {identity.as_posix()} is read-only (read access)"
            )

        if requested_operation == "mkdir":
            proposal = MemoryWriteProposal(
                path=identity.as_posix(),
                content=content,
                operation="mkdir",
                status=STATUS_PENDING,
                rule_access=access.value,
                requested_at=_now(),
            )
        else:
            expected_source_hash: str | None = None
            base_diff: str | None = None
            try:
                snapshot = self.boundary.read_file(identity)
                expected_source_hash = hashlib.sha256(snapshot.content).hexdigest()
                try:
                    base_diff = proposal_diff(
                        identity.as_posix(), snapshot.content.decode("utf-8"), content
                    )
                except UnicodeDecodeError:
                    base_diff = None
                operation = "update"
            except VaultPathError:
                # File not on disk — check catalog for previously indexed note
                existing_note = self._session.scalar(
                    select(Note).where(Note.path == identity.as_posix())
                )
                operation = "update" if existing_note is not None else "create"

            proposal = MemoryWriteProposal(
                path=identity.as_posix(),
                content=content,
                operation=operation,
                status=STATUS_PENDING,
                rule_access=access.value,
                requested_at=_now(),
                expected_source_hash=expected_source_hash,
                base_diff=base_diff,
            )

        # Bi-temporal phase 2a: approve-queue contradiction annotation.
        # Advisory only — the human decides (design decision 2). Claims
        # themselves stay queryable through the claims table.
        contradictions = claim_contradictions(
            self._session, identity.as_posix(), content
        )
        if contradictions:
            proposal.proposal_data = {
                **(proposal.proposal_data or {}),
                "contradictions": contradictions,
            }
        return proposal

    def _record_denied(
        self,
        path: str,
        access: FolderAccess,
        affected: tuple[PurePosixPath, ...] | None = None,
    ) -> None:
        """Record an activity event for a denied write."""
        self.activity_service.record(
            "vault.mutation.requested",
            {
                "path": path,
                "access": access.value,
                "status": "denied",
                "affected_paths": [
                    p.as_posix() for p in (affected or (PurePosixPath(path),))
                ],
                "created_paths": [],
                "graph_refs": graph_refs([path]),
            },
        )

    def _start_traversal(self) -> None:
        self._traversal_trace = str(uuid4())
        self._traversal_sequence = 0

    def _publish_traversal(self, path: str) -> None:
        if self._traversal_trace is None:
            self._start_traversal()
        assert self._traversal_trace is not None
        self._traversal_sequence += 1
        self._live_traversal.publish(
            TraversalEvent(
                self._traversal_trace, self._traversal_sequence, "write", path
            )
        )

    def _fetch_proposal(self, proposal_id: int) -> MemoryWriteProposal:
        """Fetch a proposal by ID or raise."""
        proposal = self._session.get(MemoryWriteProposal, proposal_id)
        if proposal is None:
            raise ValueError(f"proposal {proposal_id} not found")
        return proposal

    def _check_pending(self, proposal: MemoryWriteProposal) -> None:
        """Ensure the proposal is still pending."""
        if proposal.status != STATUS_PENDING:
            raise ValueError(
                f"proposal {proposal.id} is already {proposal.status!r}, not pending"
            )

    def _commit_and_audit(self, event_type: str, payload: Mapping[str, object]) -> None:
        """Commit the pending state change and persist its audit event.

        Shared-session services (the :meth:`from_settings` default) stage
        the audit event inside the state change's transaction and commit
        both at once, so a failed commit leaves neither behind.  Services
        with an application-owned activity service on its own session
        commit the state first, then record the audit durably — and
        publish it to that service's live subscribers — on its own.
        """
        if self.activity_service.session is self._session:
            message = self.activity_service.stage(event_type, payload)
            self._session.commit()
            self.activity_service.publish(message)
        else:
            self._session.commit()
            self.activity_service.record(event_type, payload)

    def _fail_proposal(
        self,
        proposal: MemoryWriteProposal,
        reason: str,
        affected: tuple[PurePosixPath, ...] | None = None,
    ) -> None:
        """Mark a proposal failed and persist the audit with the state."""
        proposal.status = STATUS_FAILED
        proposal.resolved_at = _now()
        proposal.failure_reason = reason
        self._commit_and_audit(
            "vault.mutation.failed",
            {
                "proposal_id": proposal.id,
                "path": proposal.path,
                "operation": proposal.operation,
                "failure_reason": reason,
                "affected_paths": [
                    p.as_posix() for p in (affected or self._stored_paths(proposal))
                ],
                "created_paths": proposal.created_paths,
                "graph_refs": graph_refs([proposal.path]),
            },
        )
        self._publish_traversal(proposal.path)

    def _mark_applied(
        self,
        proposal: MemoryWriteProposal,
        content_bytes: bytes | None,
        affected: tuple[PurePosixPath, ...] | None = None,
    ) -> None:
        """Mark a proposal applied and persist the audit with the state."""
        proposal.status = STATUS_APPLIED
        proposal.applied_content_hash = (
            hashlib.sha256(content_bytes).hexdigest()
            if content_bytes is not None
            else None
        )
        proposal.resolved_at = _now()
        self._commit_and_audit(
            "vault.mutation.applied",
            {
                "proposal_id": proposal.id,
                "path": proposal.path,
                "operation": proposal.operation,
                "applied_content_hash": proposal.applied_content_hash,
                "affected_paths": [
                    p.as_posix() for p in (affected or self._stored_paths(proposal))
                ],
                "created_paths": proposal.created_paths,
                "graph_refs": graph_refs([proposal.path]),
            },
        )
        self._publish_traversal(proposal.path)

    def _proposal_event_payload(
        self,
        proposal: MemoryWriteProposal,
        extra: Mapping[str, object],
        affected: tuple[PurePosixPath, ...] | None = None,
    ) -> dict[str, object]:
        """Build the audit payload shape shared by resolution events."""
        payload: dict[str, object] = {
            "proposal_id": proposal.id,
            "path": proposal.path,
            "operation": proposal.operation,
        }
        payload.update(extra)
        payload["affected_paths"] = [
            p.as_posix() for p in (affected or self._stored_paths(proposal))
        ]
        payload["created_paths"] = proposal.created_paths
        payload["graph_refs"] = graph_refs([proposal.path])
        return payload

    def _resolve_reconciled(
        self,
        proposal: MemoryWriteProposal,
        resolution: str,
        content_bytes: bytes | None,
        affected: tuple[PurePosixPath, ...] | None = None,
        *,
        touched: bool = False,
    ) -> None:
        """Record a reconciled write whose goal state the vault proves.

        The proposal becomes ``applied`` and the audit event is
        ``vault.mutation.reconciled`` carrying the resolution basis, so the
        trail never calls a reconciled write a failure.
        """
        proposal.status = STATUS_APPLIED
        proposal.applied_content_hash = (
            hashlib.sha256(content_bytes).hexdigest()
            if content_bytes is not None
            else None
        )
        proposal.resolved_at = _now()
        self._commit_and_audit(
            "vault.mutation.reconciled",
            self._proposal_event_payload(
                proposal,
                {
                    "status": STATUS_APPLIED,
                    "resolution": resolution,
                    "applied_content_hash": proposal.applied_content_hash,
                },
                affected,
            ),
        )
        if touched:
            self._publish_traversal(proposal.path)

    def _resolve_superseded(
        self,
        proposal: MemoryWriteProposal,
        reason: str,
        affected: tuple[PurePosixPath, ...] | None = None,
    ) -> None:
        """Resolve a proposal whose target now holds different content.

        The newer vault state wins and is never clobbered; the proposal
        reaches the terminal ``superseded`` state.
        """
        proposal.status = STATUS_SUPERSEDED
        proposal.resolved_at = _now()
        proposal.failure_reason = reason
        self._commit_and_audit(
            "vault.mutation.superseded",
            self._proposal_event_payload(
                proposal,
                {
                    "status": STATUS_SUPERSEDED,
                    "failure_reason": reason,
                },
                affected,
            ),
        )

    def _resolve_abandoned(
        self,
        proposal: MemoryWriteProposal,
        reason: str,
        affected: tuple[PurePosixPath, ...] | None = None,
    ) -> None:
        """Resolve a redundant or removed target as terminal ``abandoned``.

        The write is not resurrected: its goal state was either overtaken
        (redundant collision) or undone after landing (target removed).
        """
        proposal.status = STATUS_ABANDONED
        proposal.resolved_at = _now()
        proposal.failure_reason = reason
        self._commit_and_audit(
            "vault.mutation.abandoned",
            self._proposal_event_payload(
                proposal,
                {
                    "status": STATUS_ABANDONED,
                    "failure_reason": reason,
                },
                affected,
            ),
        )

    def _keep_needs_review(
        self,
        proposal: MemoryWriteProposal,
        reason: str,
        affected: tuple[PurePosixPath, ...] | None = None,
    ) -> bool:
        """Keep (or move) a proposal into the needs-review state.

        The only reconciliation outcome that audits ``vault.mutation.failed``.
        Re-running with the same reason is silent.  Returns ``True`` when the
        state changed and therefore audited.
        """
        if proposal.status == STATUS_RECONCILIATION_REQUIRED:
            if proposal.failure_reason != reason:
                proposal.failure_reason = reason
                self._session.commit()
            return False
        proposal.status = STATUS_RECONCILIATION_REQUIRED
        proposal.resolved_at = _now()
        proposal.failure_reason = reason
        self._commit_and_audit(
            "vault.mutation.failed",
            self._proposal_event_payload(
                proposal,
                {
                    "status": STATUS_RECONCILIATION_REQUIRED,
                    "failure_reason": reason,
                },
                affected,
            ),
        )
        return True


def _now() -> str:
    return datetime.now(UTC).isoformat()


__all__ = ["VaultMutationService", "VaultWriteDenied"]
