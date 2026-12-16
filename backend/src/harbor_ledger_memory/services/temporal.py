# Author: Idriz Haxhimolla — https://github.com/Idriz-hax
"""Note-history query surface over the bi-temporal version archive."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from harbor_ledger_memory.catalog.database import CatalogSession
from harbor_ledger_memory.catalog.models import Note, NoteVersion
from harbor_ledger_memory.vault.temporal import parse_instant, version_valid_from


@dataclass(frozen=True)
class NoteVersionView:
    """The intentionally small, non-ORM version history entry."""

    path: str
    version: int
    title: str
    content: str
    content_hash: str
    valid_from: str | None
    valid_until: str | None
    transaction_from: str | None
    transaction_until: str | None
    superseded_reason: str | None
    change_kind: str | None = None


@dataclass(frozen=True)
class BelievedNote:
    """The note state believed for a path at an instant.

    ``archived`` is True when the believed content comes from the
    version archive (the note was deleted or superseded by then) rather
    than from the live note row.
    """

    note: Note
    archived: bool


def believed_notes(
    session: Session | Engine,
    paths: Iterable[str],
    instant: str,
) -> dict[str, BelievedNote]:
    """Batch the presence semantics of ``believed_as_of`` for many paths.

    For each path, the version whose validity window ``[valid_from,
    valid_until)`` contains *instant* wins — the latest ``valid_from``
    among overlaps decides — and the live note competes as the final
    entry of its chain, exactly as ``NoteHistoryService.believed_as_of``
    does for a single path.  Paths with no covering version (not yet
    created, or inside a validity gap) are omitted: a missing key means
    "did not exist at this instant".

    Two queries total (archived versions, then live notes), regardless
    of how many paths are asked about.
    """
    believed_session = (
        CatalogSession(bind=session) if isinstance(session, Engine) else session
    )
    cutoff = parse_instant(instant)
    if cutoff is None:
        raise ValueError(f"unparseable instant: {instant!r}")
    wanted = {path for path in paths if path}
    if not wanted:
        return {}
    archived_by_path: dict[str, list[NoteVersion]] = {}
    for row in believed_session.execute(
        select(NoteVersion).where(NoteVersion.path.in_(wanted))
    ).scalars():
        archived_by_path.setdefault(row.path, []).append(row)
    live_by_path = {
        note.path: note
        for note in believed_session.execute(
            select(Note).where(Note.path.in_(wanted))
        ).scalars()
    }
    result: dict[str, BelievedNote] = {}
    for path in wanted:
        best: tuple[datetime, NoteVersion] | None = None
        for row in archived_by_path.get(path, ()):
            start = parse_instant(row.valid_from)
            if start is None or start > cutoff:
                continue
            end = parse_instant(row.valid_until)
            if end is not None and cutoff >= end:
                continue
            if best is None or start > best[0]:
                best = (start, row)
        current = live_by_path.get(path)
        winner: BelievedNote | None = None
        if current is not None:
            start = parse_instant(
                version_valid_from(current.created, current.updated)
            )
            if start is not None and start <= cutoff and (
                best is None or start > best[0]
            ):
                winner = BelievedNote(note=current, archived=False)
        if winner is None and best is not None:
            row = best[1]
            winner = BelievedNote(
                note=Note(
                    path=path,
                    title=row.title,
                    summary=row.summary,
                    frontmatter_json=row.frontmatter_json,
                    content=row.content,
                ),
                archived=True,
            )
        if winner is not None:
            result[path] = winner
    return result


class NoteHistoryService:
    """Answer "what did I believe before" over the note version archive.

    Archived versions are supersede-not-delete rows with no foreign key to
    the live catalog; the current note (when one exists) is always the
    final entry of a history chain.  All instant comparisons parse to
    aware datetimes — string ordering never decides temporal truth.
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

    def _admitted(self, path: str) -> bool:
        if self._path_filter is None:
            return True
        return self._path_filter(path)

    def history(self, path: str) -> tuple[NoteVersionView, ...]:
        """Return the full version chain for *path*, oldest first.

        The current note, when one exists, is the last entry: its version
        number is ``MAX(archived) + 1`` and its in-window end is open.
        Unknown paths (no archived rows and no live note) return ``()``.
        """
        if not self._admitted(path):
            return ()
        rows = (
            self._session.execute(
                select(NoteVersion)
                .where(NoteVersion.path == path)
                .order_by(NoteVersion.version)
            )
            .scalars()
            .all()
        )
        current = self._session.scalar(select(Note).where(Note.path == path))
        if not rows and current is None:
            return ()
        views = [self._view(row) for row in rows]
        if current is not None:
            next_version = (rows[-1].version + 1) if rows else 1
            views.append(self._current_view(current, next_version))
        return tuple(views)

    def believed_as_of(self, path: str, instant: str) -> NoteVersionView | None:
        """Return the version believed for *path* at *instant*, if any.

        The version whose validity window ``[valid_from, valid_until)``
        contains *instant* wins; when several overlap, the one with the
        latest ``valid_from`` decides.  Returns ``None`` when no version
        covers *instant*.
        """
        cutoff = parse_instant(instant)
        if cutoff is None:
            raise ValueError(f"unparseable instant: {instant!r}")
        if not self._admitted(path):
            return None
        rows = (
            self._session.execute(
                select(NoteVersion)
                .where(NoteVersion.path == path)
            )
            .scalars()
            .all()
        )
        best: tuple[datetime, NoteVersionView] | None = None
        for row in rows:
            start = parse_instant(row.valid_from)
            if start is None or start > cutoff:
                continue
            end = parse_instant(row.valid_until)
            if end is not None and cutoff >= end:
                continue
            if best is None or start > best[0]:
                best = (start, self._view(row))
        current = self._session.scalar(select(Note).where(Note.path == path))
        if current is not None:
            valid_from = version_valid_from(current.created, current.updated)
            start = parse_instant(valid_from)
            if start is not None and start <= cutoff:
                if best is None or start > best[0]:
                    version = (rows[-1].version + 1) if rows else 1
                    return self._current_view(current, version)
        return best[1] if best is not None else None

    def changed_since(self, cutoff: str) -> tuple[NoteVersionView, ...]:
        """Return archived versions superseded at/after *cutoff*.

        Rows are ordered by path then version.  The current note is never
        included: only superseded (archived) rows have a
        ``transaction_until``.
        """
        moment = parse_instant(cutoff)
        if moment is None:
            raise ValueError(f"unparseable instant: {cutoff!r}")
        rows = (
            self._session.execute(
                select(NoteVersion).order_by(
                    NoteVersion.path, NoteVersion.version
                )
            )
            .scalars()
            .all()
        )
        views = [
            self._view(row)
            for row in rows
            if row.transaction_until is not None
            and (tx_until := parse_instant(row.transaction_until)) is not None
            and tx_until >= moment
            and self._admitted(row.path)
        ]
        return tuple(views)

    def corpus_changes(
        self, cutoff: str, limit: int = 500
    ) -> tuple[NoteVersionView, ...]:
        """Return every corpus change at/after *cutoff* — both sides.

        ``changed_since`` answers only the leaving side (superseded
        versions).  A real "what changed since last week" answer needs
        the full picture, so this unions two signals, each labelled with
        a ``change_kind``:

        - ``superseded`` — an archived version whose ``transaction_until``
          is at/after the cutoff: its content left the live corpus
          because the note changed or was deleted within the window
          (the successor is one ``history`` call away);
        - ``created`` — a live note with no archived version whose
          frontmatter ``created`` date is at/after the cutoff.  The
          authoring date is the only deterministic first-appearance
          signal available: ``scanned_at`` is refreshed on every rescan
          and cannot distinguish a new note from an old one.  A note
          back-filled into the vault after its ``created`` date is
          therefore not reported here; it is still reachable through
          ``changed_since`` once it changes.

        There is no separate "updated" kind: a changed note's old
        version always carries ``transaction_until`` at the change
        instant, so every in-window change surfaces as ``superseded``
        (``transaction_from <= transaction_until`` always holds).

        Entries are ordered by path then version and capped at *limit*.
        Superseded entries carry the replaced content; current content is
        one ``history``/``read_note`` call away.
        """
        moment = parse_instant(cutoff)
        if moment is None:
            raise ValueError(f"unparseable instant: {cutoff!r}")
        entries: list[NoteVersionView] = []
        rows = (
            self._session.execute(
                select(NoteVersion).order_by(
                    NoteVersion.path, NoteVersion.version
                )
            )
            .scalars()
            .all()
        )
        archived_paths: set[str] = set()
        for row in rows:
            archived_paths.add(row.path)
            if not self._admitted(row.path):
                continue
            tx_until = parse_instant(row.transaction_until)
            if tx_until is not None and tx_until >= moment:
                entries.append(
                    replace(self._view(row), change_kind="superseded")
                )
        # Created side: live notes with no archived version whose
        # authoring date falls at/after the cutoff.  Created strings are
        # parsed, never string-compared — same rule as everywhere else.
        live_notes = (
            self._session.execute(select(Note).order_by(Note.path))
            .scalars()
            .all()
        )
        for note in live_notes:
            path = note.path
            if path in archived_paths or not self._admitted(path):
                continue
            created = parse_instant(note.created)
            if created is not None and created >= moment:
                entries.append(
                    replace(
                        self._current_view(note, 1), change_kind="created"
                    )
                )
        entries.sort(key=lambda view: (view.path, view.version))
        return tuple(entries[:limit])

    def _view(self, row: NoteVersion) -> NoteVersionView:
        return NoteVersionView(
            path=row.path,
            version=row.version,
            title=row.title,
            content=row.content,
            content_hash=row.content_hash,
            valid_from=row.valid_from,
            valid_until=row.valid_until,
            transaction_from=row.transaction_from,
            transaction_until=row.transaction_until,
            superseded_reason=row.superseded_reason,
        )

    def _current_view(self, current: Note, version: int) -> NoteVersionView:
        return NoteVersionView(
            path=current.path,
            version=version,
            title=current.title,
            content=current.content,
            content_hash=current.content_hash,
            valid_from=version_valid_from(current.created, current.updated),
            valid_until=None,
            transaction_from=None,
            transaction_until=None,
            superseded_reason=None,
        )


__all__ = [
    "BelievedNote",
    "NoteHistoryService",
    "NoteVersionView",
    "believed_notes",
]
