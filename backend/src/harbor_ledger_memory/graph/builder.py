# Author: Idriz Haxhimolla — https://github.com/Idriz-hax
"""Build the typed vault graph from explicit links and local folder structure."""

from __future__ import annotations

import json
from collections.abc import Callable, Hashable, Iterable
from enum import StrEnum
from pathlib import PurePosixPath
from typing import Any, cast

import networkx as nx
from sqlalchemy import select
from sqlalchemy import text as sa_text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from harbor_ledger_memory.catalog.database import CatalogSession
from harbor_ledger_memory.catalog.models import Link, Note
from harbor_ledger_memory.services.scan import resolve_target
from harbor_ledger_memory.vault.links import parse_wikilinks

# Fingerprint-cached graphs, keyed by (database URL, caller cache key,
# catalog fingerprint).  A query rebuilds the identical graph on every
# call — ~3k nodes, contains/parent edge resolution — which dominated
# warm query latency.  The fingerprint (notes COUNT/MAX(updated)/
# MAX(scan_timestamp) plus links COUNT/MAX(id)) invalidates on any scan
# or edit; the caller cache key separates graphs built under different
# read policies.  Same trust model as the note-tag cache: the cached
# graph is only as fresh as the fingerprint, and scans bump it.
_GRAPH_CACHE: dict[tuple[Any, ...], nx.MultiDiGraph[str]] = {}
_GRAPH_CACHE_MAX = 8


class NodeType(StrEnum):
    """Node types intentionally supported by the Phase 1 graph."""

    ROOT = "Root"
    INDEX = "Index"
    CATEGORY = "Category"
    PROJECT = "Project"
    KNOWLEDGE = "Knowledge"
    LESSON = "Lesson"
    CONTEXT = "Context"
    CURRENT = "Current"
    SOURCE = "Source"
    INGEST_ITEM = "IngestItem"
    FILE = "File"


_EXPLICIT_TYPES = {
    "root": NodeType.ROOT,
    "index": NodeType.INDEX,
    "category": NodeType.CATEGORY,
    "project": NodeType.PROJECT,
    "knowledge": NodeType.KNOWLEDGE,
    "lesson": NodeType.LESSON,
    "lessons": NodeType.LESSON,
    "context": NodeType.CONTEXT,
    "current": NodeType.CURRENT,
    "source": NodeType.SOURCE,
    "sources": NodeType.SOURCE,
    "ingest": NodeType.INGEST_ITEM,
    "ingestitem": NodeType.INGEST_ITEM,
    "ingest_item": NodeType.INGEST_ITEM,
    "file": NodeType.FILE,
}

_LOCATION_TYPES = {
    "category": NodeType.CATEGORY,
    "categories": NodeType.CATEGORY,
    "project": NodeType.PROJECT,
    "projects": NodeType.PROJECT,
    "knowledge": NodeType.KNOWLEDGE,
    "lessons": NodeType.LESSON,
    "lesson": NodeType.LESSON,
    "context": NodeType.CONTEXT,
    "current": NodeType.CURRENT,
    "source": NodeType.SOURCE,
    "sources": NodeType.SOURCE,
    "ingest": NodeType.INGEST_ITEM,
}


class GraphBuilder:
    """Project catalog notes and explicit relationships into a MultiDiGraph."""

    def __init__(
        self,
        session: Session | Engine,
        *,
        path_filter: Callable[[str], bool] | None = None,
        cache_key: Hashable | None = None,
    ) -> None:
        self._session = (
            CatalogSession(bind=session) if isinstance(session, Engine) else session
        )
        self._path_filter = path_filter
        self._cache_key = cache_key

    def build(self) -> nx.MultiDiGraph[str]:
        """Build the graph, reusing the fingerprint cache when keyed.

        Pass ``cache_key`` only when the same key always implies the same
        ``path_filter`` semantics (e.g. a canonicalised access policy):
        the filter is baked into the graph at build time, so two different
        filters sharing one key would serve each other's graphs.
        """
        if self._cache_key is None:
            return self._build()
        fingerprint = self._session.execute(
            sa_text(
                "SELECT (SELECT COUNT(*) FROM notes),"
                " (SELECT COALESCE(MAX(updated), '') FROM notes),"
                " (SELECT COALESCE(MAX(scan_timestamp), '') FROM notes),"
                " (SELECT COUNT(*) FROM links),"
                " (SELECT COALESCE(MAX(id), 0) FROM links)"
            )
        ).one()
        cache_key = (
            str(self._session.get_bind().engine.url),
            self._cache_key,
            int(fingerprint[0]),
            str(fingerprint[1]),
            str(fingerprint[2]),
            int(fingerprint[3]),
            int(fingerprint[4]),
        )
        cached = _GRAPH_CACHE.get(cache_key)
        if cached is not None:
            return cached
        graph = self._build()
        _GRAPH_CACHE[cache_key] = graph
        while len(_GRAPH_CACHE) > _GRAPH_CACHE_MAX:
            _GRAPH_CACHE.pop(next(iter(_GRAPH_CACHE)))
        return graph

    def _build(self) -> nx.MultiDiGraph[str]:
        # Column-limited load: the graph needs path/title/type/status/summary/
        # frontmatter only — never the content blob.  Links are batch-loaded
        # in one query (grouped by source path) instead of lazily per note;
        # the previous relationship access issued one SELECT per note (~1.9k
        # round-trips on a large vault) and dominated query latency.
        rows = self._session.execute(
            select(
                Note.path,
                Note.title,
                Note.type,
                Note.status,
                Note.summary,
                Note.frontmatter_json,
            ).order_by(Note.path)
        ).all()
        notes = [
            row
            for row in rows
            if self._path_filter is None or self._path_filter(row.path)
        ]
        known_paths = tuple(row.path for row in notes)
        links_by_source = self._resolved_links_by_source()
        graph: nx.MultiDiGraph[str] = nx.MultiDiGraph()
        for row in notes:
            node_type = infer_node_type(row)
            graph.add_node(
                row.path,
                path=row.path,
                title=row.title,
                node_type=node_type.value,
                type=node_type.value,
                kind=node_kind(node_type),
                status=row.status,
                note_type=row.type,
                summary=row.summary,
            )

        self._add_explicit_links(graph, notes, links_by_source)
        self._add_parent_edges(graph, notes, known_paths)
        self._add_contains_edges(graph, notes)
        return graph

    def _resolved_links_by_source(self) -> dict[str, list[Any]]:
        """Explicit, resolved links grouped by source path, ordered by id.

        Ordering preserves the per-note ``Link.id`` sequence the previous
        lazy-loaded relationship produced, so edge insertion order — and
        therefore MultiDiGraph edge keys and activation provenance — is
        unchanged.
        """
        rows = self._session.execute(
            select(
                Link.id,
                Link.source_path,
                Link.normalized_target,
                Link.raw,
            )
            .where(Link.explicit.is_(True), Link.resolution_status == "resolved")
            .order_by(Link.source_path, Link.id)
        ).all()
        grouped: dict[str, list[Any]] = {}
        for row in rows:
            grouped.setdefault(row.source_path, []).append(row)
        return grouped

    def _add_explicit_links(
        self,
        graph: nx.MultiDiGraph[str],
        notes: Iterable[Any],
        links_by_source: dict[str, list[Any]],
    ) -> None:
        for note in notes:
            for link in links_by_source.get(note.path, ()):
                target = link.normalized_target
                if target is None or target not in graph:
                    continue
                graph.add_edge(
                    note.path,
                    target,
                    edge_type="links_to",
                    explicit=True,
                    inferred=False,
                    confidence=1.0,
                    weight=1.0,
                    source="wikilink",
                    raw=link.raw,
                )

    def _add_parent_edges(
        self,
        graph: nx.MultiDiGraph[str],
        notes: Iterable[Any],
        known_paths: tuple[str, ...],
    ) -> None:
        # Full-vault scope: the builder resolves parents against every path
        # it loaded, so it uses the same empty link prefix ScanService uses
        # for a full-vault boundary.  (The previous heuristic — the first
        # path segment — returned e.g. ".trash" and silently rejected every
        # "AI/..." parent, leaving the basename fallback to scan all paths
        # per note and resolve nothing.)
        #
        # Resolution is a pure function of (target, source folder), and the
        # corpus repeats parents heavily (1198 notes -> 146 unique pairs),
        # so memoising keeps the O(n) basename fallback off the hot path.
        cache: dict[tuple[str, str], str | None] = {}
        for note in notes:
            parent = _parent_target(note)
            if parent is None:
                continue
            key = (parent, PurePosixPath(note.path).parent.as_posix())
            if key not in cache:
                resolution = resolve_target(
                    parent, note.path, known_paths, ai_prefix=""
                )
                cache[key] = (
                    resolution.target
                    if resolution.status == "resolved"
                    and resolution.target is not None
                    else None
                )
            parent_path = cache[key]
            if parent_path is None or parent_path not in graph:
                continue
            graph.add_edge(
                parent_path,
                note.path,
                edge_type="parent_of",
                explicit=True,
                inferred=False,
                confidence=1.0,
                weight=1.0,
                source="frontmatter.parent",
            )

    def _add_contains_edges(
        self, graph: nx.MultiDiGraph[str], notes: Iterable[Any]
    ) -> None:
        """Connect every note to its closest enclosing ``index.md``.

        A folder index is a useful structural hub even when authors have not
        manually linked every child.  We use only the *nearest* index so nested
        folders remain local clusters instead of producing an ancestor-wide
        mesh.  An index inside a child folder becomes a child of the next index
        above it.
        """
        paths = tuple(sorted(note.path for note in notes))
        index_for_directory = {
            PurePosixPath(path).parent: path
            for path in paths
            if PurePosixPath(path).name.lower() == "index.md"
        }
        for child_path in paths:
            child = PurePosixPath(child_path)
            for directory in (child.parent, *child.parent.parents):
                index_path = index_for_directory.get(directory)
                if index_path is None or index_path == child_path:
                    continue
                graph.add_edge(
                    index_path,
                    child_path,
                    edge_type="contains",
                    explicit=False,
                    inferred=True,
                    confidence=0.75,
                    weight=0.5,
                    source="filesystem.index",
                )
                break


def infer_node_type(note: Any) -> NodeType:
    """Infer a node type, preferring explicit frontmatter over location.

    Accepts either a ``Note`` ORM object or the column-limited row the
    builder loads (both expose ``.path`` and ``.type``).
    """
    if note.type is not None:
        return _EXPLICIT_TYPES.get(_normalize_type(note.type), NodeType.FILE)

    path = PurePosixPath(note.path)
    if path.name.lower() == "index.md":
        return NodeType.ROOT if path.parent.name == "AI" else NodeType.INDEX
    if len(path.parts) > 1:
        return _LOCATION_TYPES.get(path.parts[1].lower(), NodeType.FILE)
    return NodeType.FILE


def node_kind(node_type: NodeType | str) -> str:
    """Return the stable public kind for a node type.

    Unknown values are deliberately mapped to ``file`` rather than leaking an
    implementation-specific value to clients.
    """
    try:
        value = node_type.value if isinstance(node_type, NodeType) else str(node_type)
        return NodeType(value).value.lower()
    except (ValueError, TypeError):
        return NodeType.FILE.value.lower()


def _parent_target(note: Any) -> str | None:
    try:
        loaded: object = json.loads(note.frontmatter_json)
    except (TypeError, ValueError):
        return None
    if not isinstance(loaded, dict):
        return None
    values = cast(dict[str, Any], loaded)
    parent = values.get("parent")
    if not isinstance(parent, str) or not parent.strip():
        return None
    parsed = parse_wikilinks(parent)
    return parsed[0].target if parsed else parent.strip()


def _normalize_type(value: str) -> str:
    return value.strip().lower().replace("-", "_").replace(" ", "_")


__all__ = ["GraphBuilder", "NodeType", "infer_node_type", "node_kind"]
