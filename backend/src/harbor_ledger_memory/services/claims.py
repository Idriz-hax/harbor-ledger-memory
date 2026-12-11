"""Bi-temporal claim layer — phase 2a: deterministic frontmatter claims.

Claims are supersede-not-delete ledger rows (catalog.models.Claim).
Extraction here is fully deterministic: only frontmatter fields that are
factual assertions become claims.  World time (``valid_from``) reuses the
archive's ``version_valid_from`` derivation; transaction time is the scan
instant.  The maintenance-LLM tier (phase 2b) proposes claims through the
same approve queue and is out of scope for this module.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any, cast

from sqlalchemy import select
from sqlalchemy.orm import Session

from harbor_ledger_memory.catalog.models import Claim
from harbor_ledger_memory.domain.models import Frontmatter
from harbor_ledger_memory.vault.parser import parse_note_bytes
from harbor_ledger_memory.vault.temporal import version_valid_from

# Frontmatter fields treated as factual assertions (phase 2a scope, per the
# design note's decision 1: frontmatter-only; bodies ride the 2b LLM pass).
# ``status`` and ``parent`` are typed Frontmatter fields; the decision fields
# live in ``extra`` when present.
CLAIM_PREDICATES: tuple[str, ...] = (
    "status",
    "parent",
    "decision",
    "decided",
    "decided_on",
    "decision_date",
)

CLAIM_SOURCE = "frontmatter"
CLAIM_CONFIDENCE = 1.0


@dataclass(frozen=True)
class ClaimSpec:
    """One deterministic claim extracted from a note's frontmatter."""

    subject: str
    predicate: str
    value: str
    claim_text: str


def _normalize_value(value: Any) -> str | None:
    """Deterministically render a frontmatter value as a claim value."""
    if value is None:
        return None
    if isinstance(value, (list, tuple)):
        parts = [str(item) for item in cast("Sequence[Any]", value)]
        return ", ".join(parts) if parts else None
    text = str(value).strip()
    return text or None


def _frontmatter_value(frontmatter: Frontmatter, predicate: str) -> Any:
    if predicate in ("status", "parent"):
        return getattr(frontmatter, predicate, None)
    extra = frontmatter.extra
    if predicate in extra:
        return extra[predicate]
    return None


def extract_claim_specs(path: str, frontmatter: Frontmatter) -> tuple[ClaimSpec, ...]:
    """Extract the deterministic claims a note's frontmatter asserts."""
    specs: list[ClaimSpec] = []
    for predicate in CLAIM_PREDICATES:
        value = _normalize_value(_frontmatter_value(frontmatter, predicate))
        if value is None:
            continue
        specs.append(
            ClaimSpec(
                subject=path,
                predicate=predicate,
                value=value,
                claim_text=f"{predicate}: {value}",
            )
        )
    return tuple(specs)


def reconcile_claims(
    session: Session,
    path: str,
    frontmatter: Frontmatter,
    *,
    asserted_at: str,
) -> tuple[Claim, ...]:
    """Supersede-not-delete reconciliation of one note's claims.

    Enforces the invariant: at most one ``active`` claim per
    ``(note_path, predicate)``.

    - A spec with no active claim inserts a new active claim.
    - A spec matching the active claim's value leaves it untouched — the
      original ``asserted_at`` survives (the assertion did not change).
    - A spec contradicting the active claim supersedes it (status, world
      time end, ``superseded_by`` link) and inserts the successor.
    - An active claim whose predicate left the frontmatter is superseded
      with no successor — the note no longer asserts it.
    """
    specs = extract_claim_specs(path, frontmatter)
    valid_from = version_valid_from(frontmatter.created, frontmatter.updated)
    active = list(
        session.scalars(
            select(Claim).where(Claim.note_path == path, Claim.status == "active")
        ).all()
    )
    by_predicate = {claim.predicate: claim for claim in active}
    results: list[Claim] = []

    for spec in specs:
        current = by_predicate.get(spec.predicate)
        if current is None:
            claim = Claim(
                note_path=path,
                subject=spec.subject,
                predicate=spec.predicate,
                value=spec.value,
                claim_text=spec.claim_text,
                valid_from=valid_from,
                asserted_at=asserted_at,
                status="active",
                source=CLAIM_SOURCE,
                confidence=CLAIM_CONFIDENCE,
            )
            session.add(claim)
            results.append(claim)
        elif current.value == spec.value:
            results.append(current)
        else:
            successor = Claim(
                note_path=path,
                subject=spec.subject,
                predicate=spec.predicate,
                value=spec.value,
                claim_text=spec.claim_text,
                valid_from=valid_from,
                asserted_at=asserted_at,
                status="active",
                source=CLAIM_SOURCE,
                confidence=CLAIM_CONFIDENCE,
            )
            session.add(successor)
            session.flush()
            current.status = "superseded"
            current.valid_until = asserted_at
            current.superseded_by = successor.id
            results.append(successor)

    spec_predicates = {spec.predicate for spec in specs}
    for current in active:
        if current.predicate not in spec_predicates:
            current.status = "superseded"
            current.valid_until = asserted_at

    session.flush()
    return tuple(results)


def supersede_claims_for_note(session: Session, path: str, *, at: str) -> int:
    """Supersede every active claim of a deleted note.

    The note no longer asserts anything, so its claims stop being asserted
    too.  ``superseded_by`` stays NULL: there is no successor claim.
    Returns the number of claims superseded.
    """
    active = list(
        session.scalars(
            select(Claim).where(Claim.note_path == path, Claim.status == "active")
        ).all()
    )
    for claim in active:
        claim.status = "superseded"
        claim.valid_until = at
    session.flush()
    return len(active)


def claim_contradictions(
    session: Session, path: str, content: str
) -> list[dict[str, Any]]:
    """Approve-queue annotation: claims the proposed content would supersede.

    Parses the proposed content, extracts its frontmatter claims, and
    compares each against the note's active claims.  Deterministic
    matching only (same predicate, different value); semantic
    contradiction is the phase 2b maintenance-LLM concern.  Annotation is
    advisory — the human decides, per the design note's decision 2.
    """
    if not content or not content.strip():
        return []
    try:
        parsed = parse_note_bytes(content.encode("utf-8"), PurePosixPath(path))
    except (OSError, ValueError):
        return []
    specs = extract_claim_specs(path, parsed.frontmatter)
    if not specs:
        return []
    active = session.scalars(
        select(Claim).where(Claim.note_path == path, Claim.status == "active")
    ).all()
    by_predicate = {claim.predicate: claim for claim in active}
    annotations: list[dict[str, Any]] = []
    for spec in specs:
        current = by_predicate.get(spec.predicate)
        if current is not None and current.value != spec.value:
            annotations.append(
                {
                    "predicate": spec.predicate,
                    "current_value": current.value,
                    "proposed_value": spec.value,
                    "claim_id": current.id,
                    "asserted_at": current.asserted_at,
                    "source": current.source,
                }
            )
    return annotations


__all__ = [
    "CLAIM_CONFIDENCE",
    "CLAIM_PREDICATES",
    "CLAIM_SOURCE",
    "ClaimSpec",
    "claim_contradictions",
    "extract_claim_specs",
    "reconcile_claims",
    "supersede_claims_for_note",
]