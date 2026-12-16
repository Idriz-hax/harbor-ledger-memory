# Author: Idriz Haxhimolla — https://github.com/Idriz-hax
"""The "what changed" digest: corpus changes plus claim supersessions.

Phase 3 of the bi-temporal claim layer.  :func:`change_digest` merges
two signals into one capped, deterministic, human-readable list:

- note-level changes from :meth:`NoteHistoryService.corpus_changes`
  (``created`` / ``superseded``);
- claim supersessions from the claims ledger — every claim whose
  ``superseded_at`` (transaction time) falls at/after the cutoff,
  labelled ``claim_superseded``.

The digest is the natural feed for proactive recall
(:mod:`harbor_ledger_memory.services.proactive`) and for the
continuity brief: both want "what did the corpus lose or gain since
instant T", and the answer spans notes *and* the facts asserted inside
them.  Claims superseded before ``superseded_at`` existed (the phase
2a back-fill) carry no timestamp and never appear in a windowed
digest; they remain reachable through the claims tables directly.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from harbor_ledger_memory.catalog.models import Claim
from harbor_ledger_memory.services.temporal import NoteHistoryService
from harbor_ledger_memory.vault.temporal import parse_instant

DIGEST_LIMIT = 50

KIND_CREATED = "created"
KIND_SUPERSEDED = "superseded"
KIND_CLAIM_SUPERSEDED = "claim_superseded"


@dataclass(frozen=True)
class ChangeDigestEntry:
    """One digest line: a path plus what happened to it at/after the cutoff."""

    path: str
    kind: str
    detail: str


@dataclass(frozen=True)
class ChangeDigest:
    """A capped, deterministic digest of corpus changes since an instant.

    ``truncated`` is True when more entries qualified than ``limit``
    allows; the caller can raise the limit to see the rest.
    """

    cutoff: str
    entries: tuple[ChangeDigestEntry, ...]
    truncated: bool


def change_digest(
    session: Session, cutoff: str, *, limit: int = DIGEST_LIMIT
) -> ChangeDigest:
    """Return every corpus change and claim supersession at/after *cutoff*.

    Note-level entries reuse :meth:`NoteHistoryService.corpus_changes`
    verbatim (same semantics, same instants); claim entries add the
    facts layer.  Entries are ordered by path then kind, so repeated
    calls over the same window are identical.  An unparseable *cutoff*
    raises :class:`ValueError`.
    """
    moment = parse_instant(cutoff)
    if moment is None:
        raise ValueError(f"unparseable instant: {cutoff!r}")

    entries: list[ChangeDigestEntry] = []
    for view in NoteHistoryService(session).corpus_changes(cutoff, limit=limit):
        if view.change_kind == KIND_CREATED:
            detail = f"note authored {view.valid_from or 'unknown date'}"
        else:
            detail = f"content left the corpus at {view.transaction_until}"
            if view.superseded_reason:
                detail = f"{detail} ({view.superseded_reason})"
        entries.append(
            ChangeDigestEntry(
                path=view.path, kind=view.change_kind or "", detail=detail
            )
        )

    for claim in session.scalars(
        select(Claim).where(
            Claim.status == "superseded",
            Claim.superseded_at.is_not(None),
        )
    ):
        superseded = parse_instant(claim.superseded_at or "")
        if superseded is None or superseded < moment:
            continue
        entries.append(
            ChangeDigestEntry(
                path=claim.note_path,
                kind=KIND_CLAIM_SUPERSEDED,
                detail=(
                    f"claim {claim.predicate} = {claim.value!r} "
                    f"[{claim.source}] superseded at {claim.superseded_at}"
                ),
            )
        )

    entries.sort(key=lambda entry: (entry.path, entry.kind))
    truncated = len(entries) > limit
    return ChangeDigest(
        cutoff=cutoff,
        entries=tuple(entries[:limit]),
        truncated=truncated,
    )


__all__ = [
    "DIGEST_LIMIT",
    "KIND_CLAIM_SUPERSEDED",
    "KIND_CREATED",
    "KIND_SUPERSEDED",
    "ChangeDigest",
    "ChangeDigestEntry",
    "change_digest",
]