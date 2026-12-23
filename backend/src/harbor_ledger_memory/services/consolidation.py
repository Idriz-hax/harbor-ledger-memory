# Author: Idriz Haxhimolla — https://github.com/Idriz-hax
"""Deterministic, gated consolidation: duplicate merges, supersessions,
and cluster summaries proposed into the existing approve queue.

No LLM at write time: every detector is a pure function of the catalog
ledger, and nothing reaches the vault unless a human approves the
proposal (or the folder policy is ``auto-write``).
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import PurePosixPath
from typing import Any, cast

import yaml
from sqlalchemy import select
from sqlalchemy.orm import Session

from harbor_ledger_memory.catalog.models import MemoryWriteProposal, Note
from harbor_ledger_memory.services.access import AccessPolicy
from harbor_ledger_memory.services.vault_mutations import (
    VaultMutationService,
    VaultWriteDenied,
)
from harbor_ledger_memory.vault.boundary import VaultBoundary

_STANDARD_FIELDS = (
    "type",
    "status",
    "tags",
    "created",
    "updated",
    "summary",
    "parent",
    "graph_color",
)
_CONSOLIDATION_EXTRAS = ("duplicate_of", "superseded_by")
_TOKEN_RE = re.compile(r"[a-z0-9]+")
_CONSOLIDATION_KINDS = frozenset(
    {"duplicate-merge", "supersede", "cluster-summary"}
)
_NON_TERMINAL_STATUSES = ("pending", "applying")
_UNCHANGED_TERMINAL_STATUSES = ("rejected", "failed")


@dataclass(frozen=True)
class ConsolidationReport:
    """Counts of what one consolidation pass proposed (or refused to)."""

    duplicates: int = 0
    supersessions: int = 0
    clusters: int = 0
    denied: int = 0
    skipped: int = 0

    @property
    def proposals(self) -> int:
        return self.duplicates + self.supersessions + self.clusters

    def to_dict(self) -> dict[str, int]:
        return {
            "duplicates": int(self.duplicates),
            "supersessions": int(self.supersessions),
            "clusters": int(self.clusters),
            "denied": int(self.denied),
            "skipped": int(self.skipped),
            "proposals": int(self.proposals),
        }


@dataclass(frozen=True)
class _Row:
    """One catalog note with its parsed frontmatter and token sets."""

    path: str
    folder: str
    frontmatter: dict[str, Any]
    extra: dict[str, Any]
    summary: str
    tokens: frozenset[str]
    title: str


class ConsolidationService:
    """Run the deterministic consolidation detectors over the catalog.

    Reads catalog ``Note`` rows only (``Note.path`` is the key — never
    ``session.get(Note, path)``), proposes stub writes through
    :class:`VaultMutationService`, and reports the outcome counts.
    """

    def __init__(
        self,
        boundary: VaultBoundary,
        session: Session,
        mutations: VaultMutationService,
        *,
        now: Callable[[], str] | None = None,
        similarity_threshold: float = 0.75,
        cluster_min_members: int = 3,
    ) -> None:
        self._boundary = boundary
        self._session = session
        self._mutations = mutations
        self._now = now or _default_now
        self._similarity_threshold = similarity_threshold
        self._cluster_min_members = cluster_min_members
        self._report: _MutableReport = _MutableReport()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def run(self, policy: AccessPolicy | None = None) -> ConsolidationReport:
        """Run every detector and return the proposal counts."""
        self._report = _MutableReport()
        rows = self._load_rows()
        # Batch mode: detection runs against rows loaded above, and every
        # auto-write apply would otherwise trigger a full vault rescan.
        # Defer those scans; one scan indexes the whole batch on exit.
        with self._mutations.deferred_scans():
            self._detect_duplicates(rows, policy)
            self._detect_supersessions(rows, policy)
            self._detect_clusters(rows, policy)
        report = self._report
        return ConsolidationReport(
            duplicates=report.duplicates,
            supersessions=report.supersessions,
            clusters=report.clusters,
            denied=report.denied,
            skipped=report.skipped,
        )

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _load_rows(self) -> list[_Row]:
        notes = self._session.scalars(select(Note).order_by(Note.path)).all()
        rows: list[_Row] = []
        for note in notes:
            if note.type == "secret":
                continue
            frontmatter: dict[str, Any] = {}
            try:
                parsed = json.loads(note.frontmatter or "{}")
            except json.JSONDecodeError:
                parsed = {}
            if isinstance(parsed, dict):
                frontmatter = cast(dict[str, Any], parsed)
            extra: dict[str, Any] = {}
            raw_extra = frontmatter.get("extra")
            if isinstance(raw_extra, dict):
                extra = cast(dict[str, Any], raw_extra)
            rows.append(
                _Row(
                    path=note.path,
                    folder=PurePosixPath(note.path).parent.as_posix(),
                    frontmatter=frontmatter,
                    extra=dict(extra),
                    summary=note.summary or _first_content_line(note.content),
                    tokens=frozenset(_TOKEN_RE.findall(note.content.lower())),
                    title=note.title or PurePosixPath(note.path).stem,
                )
            )
        return rows

    def _guard_state(self) -> dict[str, set[str]]:
        """Classify catalog paths already touched by consolidation.

        ``rejected_pairs`` holds order-independent keys (see
        ``_pair_key``) for duplicate-merge pairs a human rejected;
        those stay blocked regardless of content-hash drift.  Phone
        sync resurrects stubs nightly, breaking byte-identity with
        ``expected_source_hash`` and re-opening the same merge.
        """
        state: dict[str, set[str]] = {
            "extra": set(),
            "pending": set(),
            "unchanged": set(),
            "rejected_pairs": set(),
        }
        notes = self._session.scalars(select(Note)).all()
        for note in notes:
            try:
                frontmatter = json.loads(note.frontmatter or "{}")
            except json.JSONDecodeError:
                continue
            raw_extra: Any = None
            if isinstance(frontmatter, dict):
                raw_extra = cast(dict[str, Any], frontmatter).get("extra")
            if isinstance(raw_extra, dict):
                extra = cast(dict[str, Any], raw_extra)
                if any(key in extra for key in _CONSOLIDATION_EXTRAS):
                    state["extra"].add(note.path)
        proposals = self._session.scalars(select(MemoryWriteProposal)).all()
        hashes = {note.path: note.content_hash for note in notes}
        for proposal in proposals:
            data = proposal.proposal_data
            kind: object = None
            duplicate_of: object = None
            if isinstance(data, dict):
                kind = data.get("kind")
                duplicate_of = data.get("duplicate_of")
            if kind not in _CONSOLIDATION_KINDS:
                continue
            if proposal.status in _NON_TERMINAL_STATUSES:
                state["pending"].add(proposal.path)
            elif proposal.status in _UNCHANGED_TERMINAL_STATUSES:
                if (
                    proposal.expected_source_hash is not None
                    and proposal.expected_source_hash == hashes.get(proposal.path)
                ):
                    state["unchanged"].add(proposal.path)
            if (
                proposal.status == "rejected"
                and kind == "duplicate-merge"
                and isinstance(duplicate_of, str)
            ):
                # Hash-independent: the rejection is a human decision
                # about this pair of notes, not about a content state.
                state["rejected_pairs"].add(
                    _pair_key(proposal.path, duplicate_of)
                )
        return state

    def _detect_duplicates(
        self, rows: list[_Row], policy: AccessPolicy | None
    ) -> None:
        state = self._guard_state()
        blocked = state["extra"] | state["pending"] | state["unchanged"]
        rejected_pairs = state["rejected_pairs"]
        by_folder: dict[str, list[_Row]] = {}
        for row in rows:
            by_folder.setdefault(row.folder, []).append(row)
        used: set[str] = set()
        for folder in sorted(by_folder):
            group = by_folder[folder]
            for index, first in enumerate(group):
                if first.path in used:
                    continue
                for second in group[index + 1 :]:
                    if first.path in used:
                        break
                    if second.path in used:
                        continue
                    if not first.tokens or not second.tokens:
                        continue
                    overlap = len(first.tokens & second.tokens)
                    union = len(first.tokens | second.tokens)
                    if union == 0 or overlap / union < self._similarity_threshold:
                        continue
                    if not _titles_compatible(first.title, second.title):
                        continue
                    used.add(first.path)
                    used.add(second.path)
                    keeper, loser = self._keeper(first, second)
                    if (
                        keeper.path in blocked
                        or loser.path in blocked
                        or _pair_key(loser.path, keeper.path) in rejected_pairs
                    ):
                        self._report.skipped += 1
                        continue
                    self._propose(
                        loser,
                        self._stub_content(
                            loser,
                            "duplicate_of",
                            keeper.path,
                            f"Merged into [[{keeper.path}]] during consolidation.",
                        ),
                        policy,
                        {"kind": "duplicate-merge", "duplicate_of": keeper.path},
                        "duplicates",
                    )

    @staticmethod
    def _keeper(first: _Row, second: _Row) -> tuple[_Row, _Row]:
        """Newer ``updated`` wins; otherwise the smaller path keeps.

        Path order compares suffix-stripped stems first (so a copy such
        as ``print-baseline-copy.md`` never beats its original
        ``print-baseline.md`` on punctuation order), then the full path.
        """
        first_updated = first.frontmatter.get("updated")
        second_updated = second.frontmatter.get("updated")
        if isinstance(first_updated, str) and isinstance(second_updated, str):
            if first_updated != second_updated:
                newer, older = (
                    (first, second)
                    if first_updated > second_updated
                    else (second, first)
                )
                return newer, older
        elif isinstance(first_updated, str):
            return first, second
        elif isinstance(second_updated, str):
            return second, first
        first_key = (PurePosixPath(first.path).stem, first.path)
        second_key = (PurePosixPath(second.path).stem, second.path)
        if first_key <= second_key:
            return first, second
        return second, first

    def _detect_supersessions(
        self, rows: list[_Row], policy: AccessPolicy | None
    ) -> None:
        state = self._guard_state()
        blocked = state["extra"] | state["pending"] | state["unchanged"]
        by_path = {row.path: row for row in rows}
        target_taken: set[str] = set()
        for source in rows:
            declared: Any = source.extra.get("supersedes")
            targets: list[str] = []
            if isinstance(declared, str):
                targets = [declared]
            elif isinstance(declared, list):
                targets = [
                    item
                    for item in cast(list[Any], declared)
                    if isinstance(item, str)
                ]
            else:
                continue
            for target_path in targets:
                target = by_path.get(target_path)
                if target is None or target_path in target_taken:
                    continue
                target_taken.add(target_path)
                if target.path in blocked:
                    self._report.skipped += 1
                    continue
                self._propose(
                    target,
                    self._stub_content(
                        target,
                        "superseded_by",
                        source.path,
                        f"Superseded by [[{source.path}]] during consolidation.",
                    ),
                    policy,
                    {"kind": "supersede", "superseded_by": source.path},
                    "supersessions",
                )

    def _detect_clusters(
        self, rows: list[_Row], policy: AccessPolicy | None
    ) -> None:
        state = self._guard_state()
        blocked = {
            path.lower()
            for path in state["extra"] | state["pending"] | state["unchanged"]
        }
        # Case-insensitive: on a case-insensitive filesystem
        # ``Backend-cluster.md`` and ``backend-cluster.md`` are the same
        # file, so a proposed twin must not be seeded again.
        existing_paths = {row.path.lower() for row in rows}
        groups: dict[tuple[str, str], list[_Row]] = {}
        for row in rows:
            raw_tags = row.frontmatter.get("tags")
            if not isinstance(raw_tags, list):
                continue
            for tag in cast(list[Any], raw_tags):
                if isinstance(tag, str) and tag:
                    # Group on lowercased tags: ``Backend`` and
                    # ``backend`` are the same tag, not two clusters.
                    groups.setdefault((row.folder, tag.lower()), []).append(row)
        for (folder, tag_key), members in sorted(groups.items()):
            if len(members) < self._cluster_min_members:
                continue
            canonical_tag = _canonical_tag(members, tag_key)
            cluster_path = f"{folder}/{canonical_tag}-cluster.md"
            if cluster_path.lower() in existing_paths:
                continue
            if cluster_path.lower() in blocked:
                self._report.skipped += 1
                continue
            content = self._cluster_content(canonical_tag, members)
            self._propose(
                _Row(
                    path=cluster_path,
                    folder=folder,
                    frontmatter={},
                    extra={},
                    summary="",
                    tokens=frozenset(),
                    title="",
                ),
                content,
                policy,
                {"kind": "cluster-summary", "tag": canonical_tag},
                "clusters",
            )

    def _cluster_content(self, tag: str, members: list[_Row]) -> str:
        frontmatter = {"type": "note", "tags": [tag]}
        lines = [f"- {member.path} — {member.summary}" for member in sorted(
            members, key=lambda member: member.path
        )]
        body = "\n".join([f"# {tag}", *lines])
        return f"---\n{_render_yaml(frontmatter)}---\n\n{body}\n"

    def _stub_content(
        self, row: _Row, marker_key: str, marker_value: str, pointer: str
    ) -> str:
        frontmatter: dict[str, Any] = {}
        for field in _STANDARD_FIELDS:
            value = row.frontmatter.get(field)
            if value is not None:
                frontmatter[field] = value
        frontmatter["updated"] = self._now()
        for key, value in sorted(row.extra.items()):
            frontmatter[key] = value
        frontmatter[marker_key] = marker_value
        return f"---\n{_render_yaml(frontmatter)}---\n\n{pointer}\n"

    def _propose(
        self,
        row: _Row,
        content: str,
        policy: AccessPolicy | None,
        proposal_data: dict[str, Any],
        counter: str,
    ) -> None:
        try:
            proposal = self._mutations.request(row.path, content, policy=policy)
        except VaultWriteDenied:
            self._report.denied += 1
            return
        proposal.proposal_data = dict(proposal_data)
        self._session.commit()
        current = getattr(self._report, counter)
        setattr(self._report, counter, current + 1)


@dataclass
class _MutableReport:
    duplicates: int = 0
    supersessions: int = 0
    clusters: int = 0
    denied: int = 0
    skipped: int = 0

    @property
    def proposals(self) -> int:
        return self.duplicates + self.supersessions + self.clusters


def _render_yaml(mapping: dict[str, Any]) -> str:
    return yaml.safe_dump(
        mapping,
        sort_keys=False,
        default_flow_style=False,
        allow_unicode=True,
        width=4096,
    )


def _canonical_tag(members: list[_Row], tag_key: str) -> str:
    """Canonical casing for a case-variant-collapsed tag group.

    Vault tags carry inconsistent casing (``Backend`` vs ``backend``).
    The cluster filename must be identical no matter which casing
    variant a member note carries, so the group's most frequent
    original casing wins (ties broken by first appearance).  On a
    case-insensitive filesystem one canonical name also means the old
    twins collapse into a single file once the duplicates are cleaned.
    """
    counts: dict[str, int] = {}
    order: list[str] = []
    for member in members:
        raw_tags = member.frontmatter.get("tags")
        if not isinstance(raw_tags, list):
            continue
        for tag in cast(list[Any], raw_tags):
            if isinstance(tag, str) and tag.lower() == tag_key:
                if tag not in counts:
                    counts[tag] = 0
                    order.append(tag)
                counts[tag] += 1
    if not order:
        return tag_key
    return max(order, key=lambda tag: (counts[tag], -order.index(tag)))


def _first_content_line(content: str) -> str:
    """First non-blank line of ``content``, or the empty string."""
    for line in content.splitlines():
        stripped = line.strip()
        if stripped:
            return stripped
    return ""


_REJECTED_PAIR_SEP = "\x1f"


def _pair_key(first: str, second: str) -> str:
    """Order-independent key for a duplicate-merge pair.

    The rejected-pair guard matches on the pair, not the direction:
    the keeper rule can flip which note is the loser once a
    resurrected note carries a newer ``updated`` stamp, and the human
    rejection was about the two notes, not the merge direction.
    """
    return _REJECTED_PAIR_SEP.join(sorted((first, second)))


def _titles_compatible(first_title: str, second_title: str) -> bool:
    """Title-token containment gate for duplicate pairing.

    The 2026-12-12 batch merged different calendar events that share
    Google-Holidays boilerplate ("Remembrance Day" into "Boxing Day"):
    body-token Jaccard cannot separate notes whose structure is
    near-identical.  Requiring one title's tokens to be a subset of the
    other's keeps genuine duplicates mergeable (a copy adds tokens to
    the original; a recurring series shares a title) while blocking
    pairs whose titles name different things.  An empty token set on
    either side carries no title evidence and does not block.
    """
    first_tokens = frozenset(_TOKEN_RE.findall(first_title.lower()))
    second_tokens = frozenset(_TOKEN_RE.findall(second_title.lower()))
    if not first_tokens or not second_tokens:
        return True
    return first_tokens <= second_tokens or second_tokens <= first_tokens


def _default_now() -> str:
    return datetime.now(UTC).isoformat()


__all__ = ["ConsolidationReport", "ConsolidationService"]