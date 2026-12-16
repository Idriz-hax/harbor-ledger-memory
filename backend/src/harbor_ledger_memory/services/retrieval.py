# Author: Idriz Haxhimolla — https://github.com/Idriz-hax
"""Deterministic hybrid seed retrieval over the catalog."""

from __future__ import annotations

import json
import math
from collections.abc import Callable, Iterable
from typing import Any, cast

from sqlalchemy import select
from sqlalchemy import text as sa_text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from harbor_ledger_memory.catalog.database import CatalogSession
from harbor_ledger_memory.catalog.models import Note, NoteEmbedding, NoteVersion
from harbor_ledger_memory.config import MemorySettings
from harbor_ledger_memory.domain.retrieval import QuerySettings, SeedCandidate
from harbor_ledger_memory.services.embeddings import (
    EmbeddingService,
    RemoteEmbeddingService,
    batched_cosine_similarity,
    effective_embedding_model,
    numpy_module,
)
from harbor_ledger_memory.services.search import plain_tokens, quote_fts_token

_MAX_QUERY_LENGTH = 512
_FTS_CONTRIB = 0.50
_PATH_TOKEN_WEIGHT = 1.00
_TITLE_TOKEN_WEIGHT = 0.80
_TAG_WEIGHT = 0.65
_SUMMARY_TOKEN_WEIGHT = 0.55
_PROJECT_WEIGHT = 0.35
_EMBEDDING_WEIGHT = 0.60
# A token spread across more than this fraction of the corpus is as
# undiscriminating as a stopword (the user's own name, "server", ...) and
# cannot justify pulling an activation-only note into a context package.
_GATE_MAX_DF_RATIO = 0.10
# Path-admission memo ceiling: the catalog is bounded well below this.
_ADMISSION_CACHE_MAX = 20000
# Semantic candidates beyond this rank never reach the final cut
# (max_seed_nodes defaults to 10; 5x headroom keeps ranking stable when
# metadata boosts reorder the tail). The whole-corpus candidate set made
# the scoring pass the hot path on large vaults.
_SEMANTIC_TOP_K = 50
# Decoded embedding-matrix cache: key is (database url, model name,
# COUNT(*), MAX(created_at)) of the model's rows — insert, delete and
# re-embed all change the fingerprint. Oldest entries are evicted past
# the cap.
_EMBEDDING_MATRIX_CACHE: dict[
    tuple[str, str, int, str], tuple[tuple[str, ...], Any, Any]
] = {}
_EMBEDDING_MATRIX_CACHE_MAX = 8
# Note-tag cache: key is (database url, COUNT(*), MAX(updated),
# MAX(scan_timestamp)) of the notes table — inserts, deletes, re-scans and
# frontmatter edits all change the fingerprint. Maps note path to its
# lowercased tag set for tagged notes only. Same trust model as the
# embedding-matrix cache above.
_NOTE_TAGS_CACHE: dict[tuple[str, int, str, str], dict[str, frozenset[str]]] = {}
_NOTE_TAGS_CACHE_MAX = 8


def _normalize_fts_scores(scores: list[float]) -> dict[int, float]:
    """Normalize bm25 scores (negative floats) to [0, 1] per result index."""
    if not scores:
        return {}
    best = min(scores)
    if best >= 0:
        return {i: 1.0 for i in range(len(scores))}
    return {i: max(0.0, s / best) for i, s in enumerate(scores)}


def _tokens_for_string(value: str) -> set[str]:
    """Return lowercased tokens from a string."""
    tokens: list[str] = plain_tokens(value)  # type: ignore[assignment]
    return {t.lower() for t in tokens}


def _tags_from_frontmatter(frontmatter_json: str) -> list[str]:
    """Extract the lowercased tag list from a note's frontmatter JSON."""
    try:
        fm = json.loads(frontmatter_json or "{}")
        tags = fm.get("tags", [])
        if isinstance(tags, list):
            tag_items = cast(list[object], tags)
            return [str(t).lower() for t in tag_items]
    except (json.JSONDecodeError, TypeError):
        pass
    return []


def _term_salience(session: Session, tokens: Iterable[str]) -> dict[str, float]:
    """IDF-style salience per query token, normalized so the rarest term is 1.0.

    A token spread across the corpus contributes almost nothing; a token that
    appears in a handful of notes carries the query. Tokens missing from the
    FTS index (metadata-only matches) get the highest salience — they are
    maximally distinctive by definition.
    """
    total_row = session.execute(sa_text("SELECT count(*) FROM notes")).first()
    total = int(total_row[0]) if total_row else 0
    raw: dict[str, float] = {}
    for token in tokens:
        key = token.lower()
        if key in raw:
            continue
        df_row = session.execute(
            sa_text("SELECT count(*) FROM note_fts WHERE note_fts MATCH :q"),
            {"q": quote_fts_token(token)},
        ).first()
        df = int(df_row[0]) if df_row else 0
        raw[key] = math.log((total + 1.0) / (df + 0.5))
    if not raw:
        return {}
    best = max(raw.values())
    if best <= 0.0:
        return dict.fromkeys(raw, 0.0)
    return {key: value / best for key, value in raw.items()}


def _best_salience(matched: set[str], salience: dict[str, float]) -> float:
    """Salience of the most distinctive token in a matched set."""
    return max((salience.get(token, 0.0) for token in matched), default=0.0)


def distinctive_tokens(
    session: Session, tokens: Iterable[str], max_df_ratio: float = _GATE_MAX_DF_RATIO
) -> set[str]:
    """Subset of ``tokens`` rare enough to carry a relevance claim.

    Document frequency comes from the FTS index (same source as
    :func:`_term_salience`). Tokens missing from the index count as
    distinctive (df = 0) — they are maximally specific by definition.
    """
    total_row = session.execute(sa_text("SELECT count(*) FROM notes")).first()
    total = int(total_row[0]) if total_row else 0
    lowered = {token.lower() for token in tokens}
    if total <= 0:
        return set(lowered)
    distinctive: set[str] = set()
    for token in sorted(lowered):
        df_row = session.execute(
            sa_text("SELECT count(*) FROM note_fts WHERE note_fts MATCH :q"),
            {"q": quote_fts_token(token)},
        ).first()
        df = int(df_row[0]) if df_row else 0
        if df <= max_df_ratio * total:
            distinctive.add(token)
    return distinctive


class HybridRetrievalService:
    """Retrieve seed candidates using deterministic hybrid scoring.

    Combines FTS5 full-text search with catalog metadata signals to produce
    ranked, reproducible seed candidates for downstream activation.
    """

    def __init__(
        self,
        session: Session | Engine,
        settings: QuerySettings | None = None,
        memory_settings: MemorySettings | None = None,
        path_filter: Callable[[str], bool] | None = None,
    ) -> None:
        self._session = (
            CatalogSession(bind=session) if isinstance(session, Engine) else session
        )
        self._settings = settings or QuerySettings()
        self._memory_settings = memory_settings or MemorySettings()
        self._path_filter = path_filter
        self._admission_cache: dict[str, bool] = {}

    def _admitted(self, path: str) -> bool:
        """Return whether *path* passes the configured path filter.

        The filter is a pure predicate over the path string for the
        lifetime of this service (folder rules are frozen when the
        boundary is constructed), so the verdict is memoised: the same
        catalog path is otherwise re-checked up to three times per query.
        The cache is bounded; once full, new paths bypass it (no eviction).
        """
        if self._path_filter is None:
            return True
        cached = self._admission_cache.get(path)
        if cached is not None:
            return cached
        admitted = self._path_filter(path)
        if len(self._admission_cache) < _ADMISSION_CACHE_MAX:
            self._admission_cache[path] = admitted
        return admitted

    def _tag_map(self) -> dict[str, frozenset[str]]:
        """Path -> lowercased tags for every tagged note, fingerprint-cached.

        The tag-match phase of seed retrieval otherwise loads and parses
        the whole catalog (one ``Note`` construction plus a JSON parse per
        note) on every query. The fingerprint (COUNT, MAX(updated),
        MAX(scan_timestamp)) invalidates the cache on any scan or edit —
        same trust model as the embedding-matrix cache.
        """
        fingerprint_row = self._session.execute(
            sa_text(
                "SELECT COUNT(*), COALESCE(MAX(updated), ''), "
                "COALESCE(MAX(scan_timestamp), '') FROM notes"
            )
        ).one()
        cache_key = (
            str(self._session.get_bind().engine.url),
            int(fingerprint_row[0]),
            str(fingerprint_row[1]),
            str(fingerprint_row[2]),
        )
        cached = _NOTE_TAGS_CACHE.get(cache_key)
        if cached is not None:
            return cached
        tag_map: dict[str, frozenset[str]] = {}
        for path, frontmatter_json in self._session.execute(
            select(Note.path, Note.frontmatter_json)
        ):
            tags = _tags_from_frontmatter(str(frontmatter_json))
            if tags:
                tag_map[str(path)] = frozenset(tags)
        _NOTE_TAGS_CACHE[cache_key] = tag_map
        while len(_NOTE_TAGS_CACHE) > _NOTE_TAGS_CACHE_MAX:
            _NOTE_TAGS_CACHE.pop(next(iter(_NOTE_TAGS_CACHE)))
        return tag_map

    def _semantic_similarities(
        self, emb_model: str, query_text: str
    ) -> dict[str, float]:
        """Semantic similarities of one query against the embedded corpus.

        The decoded corpus matrix is cached per (database, model,
        fingerprint); the fingerprint is ``COUNT(*)`` and
        ``MAX(created_at)`` of the model's rows, so inserts, deletes and
        re-embeds all invalidate it. Without numpy — or on a mixed-
        dimension corpus — the per-pair path is kept.
        """
        if self._memory_settings.embedding_backend == "openai":
            embedding_svc: EmbeddingService | RemoteEmbeddingService = (
                RemoteEmbeddingService(
                    emb_model,
                    self._memory_settings.embedding_base_url or "",
                    api_key=self._memory_settings.embedding_api_key,
                )
            )
        else:
            embedding_svc = EmbeddingService(emb_model)
        query_vector = embedding_svc.encode(query_text[:_MAX_QUERY_LENGTH])

        numpy = numpy_module()
        fingerprint_row = self._session.execute(
            sa_text(
                "SELECT COUNT(*), COALESCE(MAX(created_at), '') "
                "FROM note_embeddings WHERE model_name = :model"
            ),
            {"model": emb_model},
        ).one()
        cache_key = (
            str(self._session.get_bind().engine.url),
            emb_model,
            int(fingerprint_row[0]),
            str(fingerprint_row[1]),
        )
        cached = _EMBEDDING_MATRIX_CACHE.get(cache_key)
        if cached is not None:
            paths, matrix, row_norms = cached
        else:
            emb_rows = self._session.execute(
                select(NoteEmbedding.note_path, NoteEmbedding.embedding_blob).where(
                    NoteEmbedding.model_name == emb_model
                )
            ).all()
            dim = len(query_vector)
            uniform = all(len(row[1]) == dim * 4 for row in emb_rows)
            if numpy is None or not emb_rows or not uniform:
                return batched_cosine_similarity(
                    query_vector,
                    [
                        (str(row[0]), bytes(row[1]))
                        for row in emb_rows
                        if self._admitted(str(row[0]))
                    ],
                )
            paths = tuple(str(row[0]) for row in emb_rows)
            matrix = (
                numpy.frombuffer(
                    b"".join(bytes(row[1]) for row in emb_rows), dtype="<f4"
                )
                .reshape(len(emb_rows), dim)
                .astype(numpy.float64)
            )
            row_norms = numpy.linalg.norm(matrix, axis=1)
            _EMBEDDING_MATRIX_CACHE[cache_key] = (paths, matrix, row_norms)
            while len(_EMBEDDING_MATRIX_CACHE) > _EMBEDDING_MATRIX_CACHE_MAX:
                _EMBEDDING_MATRIX_CACHE.pop(next(iter(_EMBEDDING_MATRIX_CACHE)))

        query_array = numpy.asarray(query_vector, dtype=numpy.float64)
        query_norm = float(numpy.linalg.norm(query_array))
        if query_norm == 0.0:
            return {}
        dots = matrix @ query_array
        scaled = numpy.zeros_like(dots)
        nonzero = row_norms > 0.0
        scaled[nonzero] = dots[nonzero] / (row_norms[nonzero] * query_norm)
        return {
            path: float(similarity)
            for path, similarity in zip(paths, scaled.tolist())
            if similarity > 0.0 and self._admitted(path)
        }

    def seeds(
        self,
        query: str,
        active_project: str | None = None,
        recent_paths: dict[str, float] | None = None,
        *,
        include_superseded: bool = False,
    ) -> tuple[SeedCandidate, ...]:
        """Return ranked seed candidates for a query string.

        Never passes raw user input to FTS — tokens are normalised first.
        Queries FTS once, then enriches with metadata from the catalog.
        Does not read source files or call the parser.
        """
        tokens = plain_tokens(query[:_MAX_QUERY_LENGTH])
        if not tokens:
            return ()

        token_set = {t.lower() for t in tokens}
        fts_query = " OR ".join(quote_fts_token(t) for t in tokens)

        # --- Phase 1: FTS search (capped candidate set) ---
        # bm25 ordering puts the strongest lexical matches first; the cap
        # bounds the scoring pass (the hot path on large vaults). Tag and
        # semantic candidates are unioned in below, so notes missed here
        # still surface through those signals.
        fts_statement = sa_text(
            """
            SELECT notes.path, bm25(note_fts) AS score
            FROM notes
            JOIN note_fts ON note_fts.rowid = notes.id
            WHERE note_fts MATCH :query
            ORDER BY score, notes.path
            LIMIT 200
            """
        )
        fts_rows = self._session.execute(fts_statement, {"query": fts_query}).mappings()
        fts_results: list[tuple[str, float]] = [
            (str(row["path"]), float(row["score"]))
            for row in fts_rows
            if self._admitted(str(row["path"]))
        ]
        fts_paths = {path for path, _ in fts_results}
        fts_score_map: dict[str, float] = {}
        for idx, (path, raw_score) in enumerate(fts_results):
            fts_score_map[path] = raw_score

        # Normalize FTS scores to [0, 1]
        raw_scores = [score for _, score in fts_results]
        norm_fts = _normalize_fts_scores(raw_scores)
        # Build normalized FTS score per path
        norm_fts_map: dict[str, float] = {}
        for idx, (path, _) in enumerate(fts_results):
            norm_fts_map[path] = norm_fts.get(idx, 0.0)

        # --- Phase 2: Collect tag-match candidates outside FTS results ---
        # Notes whose tags match query tokens but that FTS missed. The
        # path -> tag map is fingerprint-cached (same pattern as the
        # embedding matrix), so the whole-catalog scan happens once per
        # catalog change instead of once per query.
        tag_map = self._tag_map()
        tag_match_paths: set[str] = set()
        for path, tags in tag_map.items():
            if not self._admitted(path):
                continue
            if path in fts_paths:
                continue
            if token_set & tags:
                tag_match_paths.add(path)

        active_project_paths: set[str] = set()
        recent_paths_for_project = recent_paths or {}
        active_note = None
        if active_project:
            active_note = self._session.scalar(
                select(Note.path).where(Note.path == active_project)
            )
            project_directory = (
                active_project.rpartition("/")[0] if active_note else active_project
            )
            recent_paths_for_project = {
                path: boost
                for path, boost in recent_paths_for_project.items()
                if project_directory and path.startswith(
                    project_directory.rstrip("/") + "/"
                )
            }
        if active_project:
            if active_note is not None and self._admitted(active_note):
                active_project_paths.add(active_note)

        # --- Phase 3: Bulk-load all candidate notes from catalog ---
        candidate_paths = (
            fts_paths
            | tag_match_paths
            | active_project_paths
            | {path for path in recent_paths_for_project if self._admitted(path)}
        )
        # --- Embedding lookup (optional semantic signal) ---
        # Similarities for the whole admitted corpus are computed in one
        # batched pass (a numpy matmul when available) instead of per
        # candidate inside the scoring loop.
        embedding_map: dict[str, float] = {}
        emb_model = effective_embedding_model(
            self._memory_settings.embedding_model,
            backend=self._memory_settings.embedding_backend,
            base_url=self._memory_settings.embedding_base_url,
        )
        if emb_model:
            try:
                embedding_map = self._semantic_similarities(emb_model, query)
            except Exception:
                embedding_map = {}
            if embedding_map:
                # Only the strongest semantic matches join the candidate
                # set; promoting the whole embedded corpus made the
                # scoring pass the hot path on large vaults.
                top_k = max(_SEMANTIC_TOP_K, 5 * self._settings.max_seed_nodes)
                ranked = sorted(
                    embedding_map.items(), key=lambda item: (-item[1], item[0])
                )
                candidate_paths.update(path for path, _similarity in ranked[:top_k])

        # --- Superseded-aware seeds (opt-in) ---
        # Paths whose note is gone but whose content survives only in the
        # version archive.  The latest archived version becomes a pseudo-
        # note so downstream scoring, activation, and budget selection are
        # identical to live candidates.  Live paths never resurface here.
        archived_notes: dict[str, Note] = {}
        if include_superseded:
            archived_only = (
                self._session.execute(
                    select(NoteVersion.path)
                    .where(NoteVersion.path.notin_(select(Note.path)))
                    .distinct()
                )
                .scalars()
                .all()
            )
            archived_only_paths = [
                str(path) for path in archived_only if self._admitted(str(path))
            ]
            if archived_only_paths:
                latest: dict[str, NoteVersion] = {}
                for version_row in (
                    self._session.execute(
                        select(NoteVersion).where(
                            NoteVersion.path.in_(archived_only_paths)
                        )
                    )
                    .scalars()
                    .all()
                ):
                    best = latest.get(version_row.path)
                    if best is None or version_row.version > best.version:
                        latest[version_row.path] = version_row
                for archived_path, version_row in latest.items():
                    candidate_paths.add(archived_path)
                    archived_notes[archived_path] = Note(
                        path=archived_path,
                        title=version_row.title,
                        summary=version_row.summary,
                        frontmatter_json=version_row.frontmatter_json,
                        content=version_row.content,
                    )

        if not candidate_paths:
            return ()

        # Column-only load: live-candidate scoring reads title, summary and
        # tags — never the (multi-KB) body — so hydrating full Note rows for
        # the whole candidate set is pure overhead. Archived notes carry
        # their own content below.
        notes_stmt = select(
            Note.path, Note.title, Note.summary, Note.frontmatter_json
        ).where(Note.path.in_(candidate_paths))
        candidate_notes: dict[str, Note] = {
            str(path): Note(
                path=str(path),
                title=str(title),
                summary=summary,
                frontmatter_json=str(frontmatter_json),
                content="",
                content_hash="",
            )
            for path, title, summary, frontmatter_json in self._session.execute(
                notes_stmt
            )
            if self._admitted(str(path))
        }
        candidate_notes.update(archived_notes)

        # --- Phase 4: Score each candidate ---
        # Metadata matches are weighted by term salience: generic words like
        # "for" stop stacking path/title/summary bonuses over distinctive terms.
        salience = _term_salience(self._session, tokens)
        candidates: list[tuple[str, float, list[str]]] = []

        for path, note in candidate_notes.items():
            score = 0.0
            reasons: list[str] = []

            if path in archived_notes:
                # Archived content is absent from note_fts, so the live FTS
                # path cannot see it; score deterministic content overlap
                # instead and always label the candidate as superseded.
                matched_content = _tokens_for_string(note.content or "") & token_set
                coverage = len(matched_content) / len(token_set) if token_set else 0.0
                score = _FTS_CONTRIB * coverage
                reasons.append("Superseded version")
                if score > 0:
                    candidates.append((path, score, reasons))
                continue

            # FTS contribution
            if path in norm_fts_map:
                fts_contribution = _FTS_CONTRIB * norm_fts_map[path]
                if fts_contribution > 0:
                    score += fts_contribution
                    reasons.append("Full-text match")

            # Exact path token match
            path_segments: set[str] = set()
            for part in path.replace(".md", "").split("/"):
                for seg in plain_tokens(part):
                    path_segments.add(seg.lower())
            matched_path = token_set & path_segments
            if matched_path:
                score += _PATH_TOKEN_WEIGHT * _best_salience(matched_path, salience)
                reasons.append("Exact path match")

            # Title/filename token match
            matched_title = _tokens_for_string(note.title or "") & token_set
            if matched_title:
                score += _TITLE_TOKEN_WEIGHT * _best_salience(matched_title, salience)
                reasons.append("Title match")

            # Tag match (the tag map is fingerprint-cached; untagged notes
            # are absent from it, which is the same empty-tag verdict)
            matching_tags = token_set & tag_map.get(path, frozenset())
            if matching_tags:
                score += _TAG_WEIGHT * _best_salience(matching_tags, salience)
                for tag in sorted(matching_tags):
                    reasons.append(f"Tag match: {tag}")

            # Summary token match
            if note.summary:
                matched_summary = _tokens_for_string(note.summary) & token_set
                if matched_summary:
                    score += (
                        _SUMMARY_TOKEN_WEIGHT
                        * _best_salience(matched_summary, salience)
                    )
                    reasons.append("Summary match")

            # Active project match
            if path in active_project_paths:
                reasons.append("Active project anchor")
            if active_project and active_project in path:
                score += _PROJECT_WEIGHT
                reasons.append("Active project match")

            # Short-term cache boost
            if path in recent_paths_for_project:
                boost = recent_paths_for_project[path]
                score += boost
                reasons.append(f"Short-term cache (+{boost:.2f})")

            # Semantic similarity (precomputed in one batched pass above;
            # the map only holds positive similarities)
            similarity = embedding_map.get(path)
            if similarity is not None:
                score += _EMBEDDING_WEIGHT * similarity
                reasons.append(f"Semantic similarity ({similarity:.2f})")

            if score > 0:
                candidates.append((path, score, reasons))

        # --- Phase 5: Sort and truncate ---
        candidates.sort(key=lambda c: (-c[1], c[0]))
        scale = max(1.0, candidates[0][1]) if candidates else 1.0
        max_nodes = self._settings.max_seed_nodes
        candidates = candidates[:max_nodes]

        return tuple(
            SeedCandidate(
                path=path,
                retrieval_score=round(score / scale, 4),
                reasons=tuple(reasons),
            )
            for path, score, reasons in candidates
        )
