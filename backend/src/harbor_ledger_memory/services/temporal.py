"""Note-history query surface over the bi-temporal version archive."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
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


__all__ = ["NoteHistoryService", "NoteVersionView"]
