# Author: Idriz Haxhimolla — https://github.com/Idriz-hax
"""Deterministic temporal parsing for bi-temporal reconciliation.

Everything here is pure string work — no LLM at write time.  Frontmatter
dates arrive as ISO-8601 strings (the parser normalizes YAML dates to text);
anything unparseable yields ``None`` so callers can fall back to scan
timestamps instead of guessing.
"""

from __future__ import annotations

from datetime import UTC, datetime


def parse_instant(value: object) -> datetime | None:
    """Parse an ISO-8601 instant into an aware UTC datetime, or ``None``.

    Naive values are read as UTC; a trailing ``Z`` is accepted.  Non-string
    input, empty strings, and unparseable text all return ``None``.
    """
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = f"{text[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def version_valid_from(created: str | None, updated: str | None) -> str | None:
    """Return the deterministic valid-from instant for a note version.

    ``created`` wins; ``updated`` is the fallback.  The result is a
    normalized ISO-8601 UTC string, or ``None`` when neither parses.
    """
    for candidate in (created, updated):
        instant = parse_instant(candidate)
        if instant is not None:
            return instant.isoformat()
    return None