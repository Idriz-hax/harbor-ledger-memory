# Author: Idriz Haxhimolla — https://github.com/Idriz-hax
"""Rebuildable SQLite persistence for parsed vault projections."""

from .database import (
    CatalogSession,
    archive_note_version,
    create_database,
    persist_parsed_note,
    rebuild_catalog,
    search_fts,
)
from .models import (
    ActivityEvent,
    Base,
    Diagnostic,
    Link,
    Note,
    NoteVersion,
    ScanRun,
)

__all__ = [
    "Base",
    "ActivityEvent",
    "CatalogSession",
    "Diagnostic",
    "Link",
    "Note",
    "NoteVersion",
    "ScanRun",
    "archive_note_version",
    "create_database",
    "persist_parsed_note",
    "rebuild_catalog",
    "search_fts",
]
