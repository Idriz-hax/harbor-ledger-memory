# Author: Idriz Haxhimolla — https://github.com/Idriz-hax
"""Smallest-sufficient context package builder."""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Sequence
from typing import Final, Literal

from sqlalchemy import select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from harbor_ledger_memory.catalog.database import CatalogSession
from harbor_ledger_memory.catalog.models import Note, NoteVersion
from harbor_ledger_memory.domain.retrieval import (
    ActivatedNode,
    ContextMemory,
    SeedCandidate,
)
from harbor_ledger_memory.services.retrieval import distinctive_tokens
from harbor_ledger_memory.services.temporal import believed_notes
from harbor_ledger_memory.vault.links import parse_wikilinks

_TOKEN_RE: Final = re.compile(r"[^\W_]+(?:[''\-_][^\W_]+)*", re.UNICODE)
_CONTENT_WINDOW: Final = 1000
_GAP: Final = 200
_HIGH_RETRIEVAL_THRESHOLD: Final = 0.7
_ACTIVATION_DISCOUNT: Final = 0.5
# English function words. The relevance gate ignores them: a query like
# "what printer does Hax own for 3D printing" must not let activation-only
# notes through merely because they contain "for" or "what".
_STOPWORDS: Final[frozenset[str]] = frozenset(
    """
    a an the and or but nor so if then else when while of to in on at for by
    from with without within into over under about after before above below
    between through during per via vs upon onto is
    are was were be been being am do does did will would can could should
    shall may might must have has had having what which who whom whose how
    where why this that these those there here i you he she it we they me him
    her us them my your his its our their mine yours hers ours theirs not no
    yes as than too very just also up down out off again once any all both
    each few more most other some such only same own
    """.split()
)


def _estimate_tokens(text: str) -> int:
    """Estimate token count as ceil(len / 4)."""
    return math.ceil(len(text) / 4) if text else 0


def _plain_tokens(value: str) -> list[str]:
    """Normalize a string to a list of plain text tokens."""
    return _TOKEN_RE.findall(value)


def _note_overlaps_query(path: str, note: Note, query_tokens: set[str]) -> bool:
    """True when any query token appears in the note's path, title, summary or content.

    Substring prefilter first (cheap), then real tokenization (exact).
    """
    for text in (path, note.title or "", note.summary or "", note.content or ""):
        if not text:
            continue
        lowered = text.lower()
        if not any(token in lowered for token in query_tokens):
            continue
        if query_tokens & {t.lower() for t in _plain_tokens(text)}:
            return True
    return False


class ContextBuilder:
    """Build a smallest-sufficient context package from retrieval results.

    Combines seed candidates and activated nodes, ranks by combined score,
    creates excerpts from indexed content, and respects a token budget.
    """

    def __init__(
        self,
        session: Session | Engine,
        path_filter: Callable[[str], bool] | None = None,
    ) -> None:
        self._session = (
            CatalogSession(bind=session) if isinstance(session, Engine) else session
        )
        self._path_filter = path_filter

    def build(
        self,
        query: str,
        seeds: Sequence[SeedCandidate],
        activated: Sequence[ActivatedNode],
        token_budget: int,
        as_of: str | None = None,
    ) -> tuple[ContextMemory, ...]:
        """Build a ranked context package from retrieval results.

        Args:
            query: The original query text (used for token matching in excerpts).
            seeds: Seed candidates from hybrid retrieval.
            activated: Nodes activated by graph traversal.
            token_budget: Maximum total estimated tokens for the context package.
            as_of: ISO-8601 instant. When set, each candidate path is
                resolved to the note state believed at that instant
                (batched ``believed_notes``): archived versions compete
                with live notes by validity window, and paths with no
                covering version are dropped from the package. When
                None (the default), behaviour is unchanged.

        Returns:
            Ranked tuple of ContextMemory objects within the token budget.
        """
        query_tokens = {t.lower() for t in _plain_tokens(query)}

        # Build lookup maps
        seed_map: dict[str, SeedCandidate] = {s.path: s for s in seeds}
        activated_map: dict[str, ActivatedNode] = {}
        for node in activated:
            # Keep highest activation score per path
            existing = activated_map.get(node.path)
            if existing is None or node.activation_score > existing.activation_score:
                activated_map[node.path] = node

        # Collect all unique candidate paths
        all_paths = set(seed_map) | set(activated_map)
        if not all_paths:
            return ()

        # Bulk-load notes from catalog
        notes_stmt = select(Note).where(Note.path.in_(all_paths))
        note_map: dict[str, Note] = {
            note.path: note for note in self._session.scalars(notes_stmt)
        }

        superseded_paths: set[str] = set()
        if as_of is not None:
            # Temporal retrieval: resolve every candidate path to the
            # note state believed at the instant.  The batch replaces
            # both the live rows and the archived injection, and paths
            # with no covering version vanish from note_map, so they
            # drop out of scoring and selection downstream.
            believed = believed_notes(self._session, all_paths, as_of)
            note_map = {path: item.note for path, item in believed.items()}
            superseded_paths = {
                path for path, item in believed.items() if item.archived
            }
        else:
            # Superseded-aware context: a candidate path that survives only in
            # the version archive (its note was deleted) gets the latest archived
            # version injected as a pseudo-note, so it can still be selected and
            # flagged.  Live paths are never replaced.
            missing_paths = [path for path in all_paths if path not in note_map]
            if missing_paths:
                latest: dict[str, NoteVersion] = {}
                for version_row in (
                    self._session.execute(
                        select(NoteVersion).where(
                            NoteVersion.path.in_(missing_paths)
                        )
                    )
                    .scalars()
                    .all()
                ):
                    best = latest.get(version_row.path)
                    if best is None or version_row.version > best.version:
                        latest[version_row.path] = version_row
                for archived_path, version_row in latest.items():
                    note_map[archived_path] = Note(
                        path=archived_path,
                        title=version_row.title,
                        summary=version_row.summary,
                        frontmatter_json=version_row.frontmatter_json,
                        content=version_row.content,
                    )
                    superseded_paths.add(archived_path)

        # Score and rank candidates. The relevance gate only counts
        # content-word overlap; fall back to all tokens if the query is
        # purely stopwords so it degrades to the old behaviour, not nothing.
        gate_tokens = (query_tokens - _STOPWORDS) or query_tokens
        # Overlap on a corpus-wide-common token ("hax", "server") cannot
        # justify an activation-only note; require a distinctive term, and
        # fall back to the full set when nothing in the query is rare.
        gate_tokens = distinctive_tokens(self._session, gate_tokens) or gate_tokens
        candidates = self._score_candidates(
            seed_map, activated_map, note_map, gate_tokens
        )

        # Create excerpts within budget
        return self._select_with_budget(
            candidates, note_map, query_tokens, token_budget, superseded_paths
        )

    def _score_candidates(
        self,
        seed_map: dict[str, SeedCandidate],
        activated_map: dict[str, ActivatedNode],
        note_map: dict[str, Note],
        query_tokens: set[str],
    ) -> list[_Candidate]:
        """Score and rank candidates by combined score.

        Pure graph activation only enters context when the note shares a
        query token with the question (relevance floor), and is discounted
        against retrieval scores so activation never outranks a real match.

        Returns list of _Candidate sorted by combined_score descending,
        then path ascending.
        """
        results: list[_Candidate] = []

        for path in set(seed_map) | set(activated_map):
            seed = seed_map.get(path)
            activated = activated_map.get(path)

            if seed is None and activated is not None:
                note = note_map.get(path)
                if note is None or not _note_overlaps_query(
                    path, note, query_tokens
                ):
                    continue

            retrieval_score = seed.retrieval_score if seed else 0.0
            activation_score = activated.activation_score if activated else 0.0
            combined = max(retrieval_score, _ACTIVATION_DISCOUNT * activation_score)

            # Build reasons tuple
            reasons: list[str] = []

            # High lexical similarity (only when retrieval score is high)
            if retrieval_score >= _HIGH_RETRIEVAL_THRESHOLD:
                reasons.append("High lexical similarity")

            # Hop-based reasons
            if activated is not None:
                if activated.hop == 1 and activated.via_path:
                    reasons.append(f"One hop from {activated.via_path}")
                elif activated.hop > 1 and activated.via_path:
                    reasons.append(
                        f"Activated from {activated.via_path} at {activated.hop} hops"
                    )

            # Include seed reasons
            if seed:
                reasons.extend(seed.reasons)

            results.append(
                _Candidate(
                    path=path,
                    retrieval_score=retrieval_score,
                    activation_score=activation_score,
                    combined=combined,
                    reasons=tuple(reasons),
                )
            )

        # Sort by combined score descending, then path ascending
        results.sort(key=lambda c: (-c.combined, c.path))
        return results

    def _create_excerpt(
        self, note: Note, query_tokens: set[str]
    ) -> tuple[
        str, Literal["summary", "content_match", "content_start"], tuple[str, ...]
    ]:
        """Create an excerpt from indexed note data.

        Priority:
        1. Summary if it contains a normalized query token
        2. Content window nearest the first query token match
        3. First non-empty content window
        """
        # Priority 1: Summary with query token match
        if note.summary:
            summary_tokens = {t.lower() for t in _plain_tokens(note.summary)}
            if query_tokens & summary_tokens:
                excerpt = self._redact_wikilinks(note.summary)
                return excerpt, "summary", self._matched_terms(excerpt, query_tokens)

        # Build content windows
        content = note.content or ""
        windows = self._content_windows(content)

        if not windows:
            return "", "content_start", ()

        # Priority 2: Window nearest first token match
        first_match_pos = _first_token_match(content, query_tokens)
        if first_match_pos is not None:
            for start, text in windows:
                end = start + len(text)
                if start <= first_match_pos < end:
                    excerpt = self._redact_wikilinks(text)
                    return (
                        excerpt,
                        "content_match",
                        self._matched_terms(excerpt, query_tokens),
                    )

        # Priority 3: First non-empty content window
        excerpt = self._redact_wikilinks(windows[0][1])
        return excerpt, "content_start", self._matched_terms(excerpt, query_tokens)

    def _matched_terms(self, excerpt: str, query_tokens: set[str]) -> tuple[str, ...]:
        """Return sorted query terms that remain visible in the excerpt."""
        excerpt_tokens = {token.lower() for token in _plain_tokens(excerpt)}
        return tuple(sorted(query_tokens & excerpt_tokens))

    def _redact_wikilinks(self, text: str) -> str:
        """Hide wikilink targets the caller cannot read without changing notes."""
        if self._path_filter is None:
            return text
        for link in parse_wikilinks(text):
            if not self._path_filter(link.target):
                text = text.replace(link.raw, "[[REDACTED]]")
        return text

    def _content_windows(self, content: str) -> list[tuple[int, str]]:
        """Split content into bounded windows.

        Returns list of (start_position, text) tuples.
        """
        windows: list[tuple[int, str]] = []
        pos = 0
        while pos < len(content):
            end = min(pos + _CONTENT_WINDOW, len(content))
            text = content[pos:end]
            if text:
                windows.append((pos, text))
            pos = end + _GAP
        return windows

    def _select_with_budget(
        self,
        candidates: list[_Candidate],
        note_map: dict[str, Note],
        query_tokens: set[str],
        token_budget: int,
        superseded_paths: set[str] | None = None,
    ) -> tuple[ContextMemory, ...]:
        """Select candidates within the token budget.

        Returns at least one candidate if it individually fits the budget.
        """
        superseded = superseded_paths or set()
        selected: list[ContextMemory] = []
        total_tokens = 0
        first_fit = False

        for candidate in candidates:
            note = note_map.get(candidate.path)
            if note is None:
                continue

            excerpt, citation_source, matched_terms = self._create_excerpt(
                note, query_tokens
            )
            tokens = _estimate_tokens(excerpt)

            # Check budget — skip if exceeds (unless no first fit yet)
            if total_tokens + tokens > token_budget:
                continue

            selected.append(
                ContextMemory(
                    path=candidate.path,
                    title=note.title,
                    summary=(
                        self._redact_wikilinks(note.summary)
                        if note.summary is not None
                        else None
                    ),
                    excerpt=excerpt,
                    retrieval_score=candidate.retrieval_score,
                    activation_score=candidate.activation_score,
                    reasons=candidate.reasons,
                    estimated_tokens=tokens,
                    citation_source=citation_source,
                    matched_terms=matched_terms,
                    superseded=candidate.path in superseded,
                )
            )
            total_tokens += tokens
            if not first_fit:
                first_fit = True

        return tuple(selected)


class _Candidate:
    """Internal scoring candidate for context selection."""

    __slots__ = ("path", "retrieval_score", "activation_score", "combined", "reasons")

    def __init__(
        self,
        path: str,
        retrieval_score: float,
        activation_score: float,
        combined: float,
        reasons: tuple[str, ...],
    ) -> None:
        self.path = path
        self.retrieval_score = retrieval_score
        self.activation_score = activation_score
        self.combined = combined
        self.reasons = reasons


def _first_token_match(content: str, tokens: set[str]) -> int | None:
    """Return the position of the first occurrence of any token in content."""
    best: int | None = None
    for token in tokens:
        pos = content.find(token)
        if pos != -1:
            if best is None or pos < best:
                best = pos
    return best
