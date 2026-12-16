# Author: Idriz Haxhimolla — https://github.com/Idriz-hax
"""Proactive recall: deterministic, trigger-based surfacing over existing signals.

The service answers two agent-initiated questions without an LLM and without
touching the vault:

* ``session_start`` — which indexed paths changed in the vault since this
  scope was last active (the scope's activity watermark)?
* ``mark_retrigger`` — which retrieval candidates sit adjacent to the
  scope's own pinned notes?

Misfire noise is the risk, so the design is quiet by construction: no
watermark (nothing recorded for the scope) surfaces nothing, no pins surface
nothing, results are hard-capped, and a per-scope, per-trigger cooldown
suppresses repeat surfacing.  Every returned :class:`ProactiveItem` carries
its trigger kind and human-readable evidence so the calling agent can judge
whether to read the note.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import PurePosixPath
from typing import cast

from sqlalchemy import select
from sqlalchemy.orm import Session

from harbor_ledger_memory.catalog.models import ActivityEvent
from harbor_ledger_memory.services.activity import ActivityService
from harbor_ledger_memory.services.digest import change_digest
from harbor_ledger_memory.services.memory_marks import (
    MemoryMarkScope,
    MemoryMarkService,
)
from harbor_ledger_memory.services.retrieval import HybridRetrievalService

MAX_ITEMS = 5
DEFAULT_COOLDOWN = timedelta(hours=1)
TRIGGERS = frozenset({"session_start", "mark_retrigger", "changes"})
SURFACED_EVENT = "proactive_surfaced"


@dataclass(frozen=True)
class ProactiveItem:
    """One surfaced memory with its trigger kind and evidence."""

    path: str
    trigger_kind: str
    evidence: str


def _parse_timestamp(value: str) -> datetime | None:
    """Parse an ISO-8601 activity timestamp; naive values are UTC."""
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _string_list(value: object) -> list[str]:
    """Coerce a decoded JSON value into a list of strings, dropping noise."""
    if not isinstance(value, list):
        return []
    items = cast(list[object], value)
    return [str(item) for item in items if item]


def _parent_folder(path: str) -> str:
    """Return the parent folder of a vault-relative path."""
    return PurePosixPath(path).parent.as_posix()


class ProactiveSurfacingService:
    """Surface capped, evidenced memories for an explicit trigger.

    Deterministic and pull-based: the caller invokes
    :meth:`surface` (via the ``surface_proactive`` MCP tool or directly) and
    receives at most :data:`MAX_ITEMS` items.  Nothing is pushed, no LLM is
    called, and no vault file is written.
    """

    def __init__(
        self,
        session: Session,
        *,
        can_read: Callable[[str], bool],
        activity: ActivityService,
        marks: MemoryMarkService,
        retrieval: HybridRetrievalService,
        now: Callable[[], datetime] | None = None,
        cooldown: timedelta = DEFAULT_COOLDOWN,
    ) -> None:
        self._session = session
        self._can_read = can_read
        self._activity = activity
        self._marks = marks
        self._retrieval = retrieval
        self._now = now or (lambda: datetime.now(UTC))
        self._cooldown = cooldown

    def surface(
        self,
        scope: MemoryMarkScope,
        *,
        trigger: str,
        query: str | None = None,
    ) -> list[ProactiveItem]:
        """Return surfaced items for *trigger*, recording one activity event.

        Returns an empty list — quietly — when the trigger is in cooldown,
        the scope has no watermark (session_start), the scope has no pins
        (mark_retrigger), or nothing qualifies.  A non-empty result is
        persisted as a single ``proactive_surfaced`` activity event carrying
        the scope's ``agent_id`` so it both feeds the cooldown and advances
        the watermark for the next call.
        """
        if trigger not in TRIGGERS:
            raise ValueError(f"unknown proactive trigger '{trigger}'")
        if self._in_cooldown(scope, trigger):
            return []
        watermark = self._watermark(scope)
        if trigger == "session_start":
            items, candidate_watermark = self._session_start(scope, watermark)
        elif trigger == "changes":
            items = self._changes(scope, watermark)
            candidate_watermark = watermark
        else:
            items = self._mark_retrigger(scope, query)
            candidate_watermark = watermark
        if items:
            self._record(scope, trigger, items, candidate_watermark)
        return items

    # -- session_start ---------------------------------------------------

    def _session_start(
        self, scope: MemoryMarkScope, watermark: datetime | None
    ) -> tuple[list[ProactiveItem], datetime | None]:
        """Surface scan-touched paths recorded strictly after the watermark."""
        if watermark is None:
            return [], None
        events = [
            row
            for row in self._session.scalars(
                select(ActivityEvent).where(ActivityEvent.event_type == "scan")
            ).all()
            if (occurred := _parse_timestamp(row.created_at)) is not None
            and occurred > watermark
        ]
        # Most recent event first; ties break on descending id.
        events.sort(
            key=lambda row: (
                _parse_timestamp(row.created_at) or datetime.min.replace(tzinfo=UTC),
                row.id,
            ),
            reverse=True,
        )
        items: list[ProactiveItem] = []
        seen: set[str] = set()
        latest: datetime | None = None
        for row in events:
            occurred = _parse_timestamp(row.created_at)
            if occurred is not None and (latest is None or occurred > latest):
                latest = occurred
            for path in self._graph_refs(row):
                if path in seen or not self._can_read(path):
                    continue
                seen.add(path)
                items.append(
                    ProactiveItem(
                        path=path,
                        trigger_kind="session_start",
                        evidence=f"scan event {row.id} at {row.created_at}",
                    )
                )
                if len(items) >= MAX_ITEMS:
                    return items, latest
        return items, latest

    @staticmethod
    def _graph_refs(row: ActivityEvent) -> list[str]:
        """Return the scan event's touched paths.

        The scan pipeline stores ``graph_refs`` in the dedicated
        ``graph_refs_json`` column (a bare JSON list) and in the payload JSON
        (a ``graph_refs`` key); read whichever is populated.
        """
        for raw in (row.graph_refs_json, row.payload_json):
            if not raw:
                continue
            try:
                decoded = json.loads(raw)
            except (json.JSONDecodeError, TypeError):
                continue
            if isinstance(decoded, list):
                return _string_list(cast(list[object], decoded))
            if isinstance(decoded, dict):
                value = cast(dict[str, object], decoded).get("graph_refs")
                if isinstance(value, list):
                    return _string_list(cast(list[object], value))
        return []

    # -- changes -----------------------------------------------------------

    def _changes(
        self, scope: MemoryMarkScope, watermark: datetime | None
    ) -> list[ProactiveItem]:
        """Surface corpus changes and claim supersessions since the watermark.

        The feed is :func:`change_digest` — the "what changed" digest —
        so the items carry the full corpus picture (created, superseded
        and claim-superseded), not just scan-touched paths.  Quiet by
        construction: no watermark surfaces nothing.  Like
        ``mark_retrigger``, this trigger does not advance the
        watermark: the same window stays re-readable once the
        per-scope cooldown expires.
        """
        if watermark is None:
            return []
        digest = change_digest(
            self._session, watermark.isoformat(), limit=MAX_ITEMS * 4
        )
        items: list[ProactiveItem] = []
        seen: set[tuple[str, str]] = set()
        for entry in digest.entries:
            key = (entry.path, entry.kind)
            if key in seen or not self._can_read(entry.path):
                continue
            seen.add(key)
            items.append(
                ProactiveItem(
                    path=entry.path,
                    trigger_kind="changes",
                    evidence=entry.detail,
                )
            )
            if len(items) >= MAX_ITEMS:
                break
        return items

    # -- mark_retrigger ----------------------------------------------------

    def _mark_retrigger(
        self, scope: MemoryMarkScope, query: str | None
    ) -> list[ProactiveItem]:
        """Surface retrieval candidates adjacent to the scope's pinned notes."""
        if not query:
            return []
        pinned = sorted(
            {
                mark.path
                for mark in self._marks.list_marks(scope, self._can_read)
                if mark.kind == "pin"
            }
        )
        if not pinned:
            return []
        # Representative pin per folder (first in sorted order) for evidence.
        representative: dict[str, str] = {}
        for path in pinned:
            representative.setdefault(_parent_folder(path), path)
        pinned_paths = set(pinned)
        items: list[ProactiveItem] = []
        seen: set[str] = set()
        for candidate in self._retrieval.seeds(query):
            path = candidate.path
            if path in seen or path in pinned_paths:
                continue
            if not self._can_read(path):
                continue
            pin_path = representative.get(_parent_folder(path))
            if pin_path is None:
                continue
            seen.add(path)
            items.append(
                ProactiveItem(
                    path=path,
                    trigger_kind="mark_retrigger",
                    evidence=f"near pinned {pin_path}",
                )
            )
            if len(items) >= MAX_ITEMS:
                break
        return items

    # -- scope state -------------------------------------------------------

    def _watermark(self, scope: MemoryMarkScope) -> datetime | None:
        """Return the latest activity timestamp recorded for the scope."""
        latest: datetime | None = None
        for value in self._session.scalars(
            select(ActivityEvent.created_at).where(
                ActivityEvent.agent_id == scope.scope_id
            )
        ).all():
            occurred = _parse_timestamp(str(value))
            if occurred is not None and (latest is None or occurred > latest):
                latest = occurred
        return latest

    def _in_cooldown(self, scope: MemoryMarkScope, trigger: str) -> bool:
        """Return whether the scope already surfaced this trigger recently."""
        now = self._now()
        latest: datetime | None = None
        for row in self._session.scalars(
            select(ActivityEvent).where(
                ActivityEvent.event_type == SURFACED_EVENT,
                ActivityEvent.agent_id == scope.scope_id,
            )
        ).all():
            try:
                payload = json.loads(row.payload_json)
            except (json.JSONDecodeError, TypeError):
                continue
            if not isinstance(payload, dict):
                continue
            if cast(dict[str, object], payload).get("trigger") != trigger:
                continue
            occurred = _parse_timestamp(row.created_at)
            if occurred is not None and (latest is None or occurred > latest):
                latest = occurred
        return latest is not None and now - latest < self._cooldown

    def _record(
        self,
        scope: MemoryMarkScope,
        trigger: str,
        items: list[ProactiveItem],
        watermark: datetime | None,
    ) -> None:
        """Persist one ``proactive_surfaced`` event for the scope.

        The event is stamped at the surfaced watermark (when known) rather
        than wall-clock now, so it advances the scope watermark to exactly
        the point it has covered — the next call surfaces only what changed
        after that, never what this call already reported.
        """
        self._activity.record(
            SURFACED_EVENT,
            {
                "trigger": trigger,
                "paths": [item.path for item in items],
                "watermark": watermark.isoformat() if watermark is not None else None,
            },
            occurred_at=watermark,
            metadata={"agent_id": scope.scope_id},
        )


__all__ = [
    "DEFAULT_COOLDOWN",
    "MAX_ITEMS",
    "ProactiveItem",
    "ProactiveSurfacingService",
    "TRIGGERS",
]