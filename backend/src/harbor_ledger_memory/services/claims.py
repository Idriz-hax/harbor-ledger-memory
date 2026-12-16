# Author: Idriz Haxhimolla — https://github.com/Idriz-hax
"""Bi-temporal claim layer — extraction of frontmatter claims.

Claims are supersede-not-delete ledger rows (catalog.models.Claim).
Two extraction tiers feed the same reconciliation:

- ``frontmatter`` (phase 2a): fully deterministic — only frontmatter
  fields that are factual assertions become claims.
- ``maintenance-llm`` (phase 2b): the maintenance pipeline's LLM pass
  writes sentence-level claims into a frontmatter ``claims:`` block as an
  approve-queue proposal; once applied, the next scan reconciles the
  block through this same module, tagged with the LLM source.

World time (``valid_from``) reuses the archive's ``version_valid_from``
derivation unless a claim carries an explicit ``valid_from``; transaction
time is the scan instant.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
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

# Phase 2b tier: claims the maintenance LLM writes into a frontmatter
# ``claims:`` block.  The source tag distinguishes the tiers in the
# ledger; the deterministic tier above never produces it.
LLM_CLAIM_SOURCE = "maintenance-llm"
LLM_CLAIM_FIELD = "claims"
# A claim block entry without a confidence is not trustworthy enough to
# gate on, but not worthless either: it lands at a moderate default.
LLM_CLAIM_DEFAULT_CONFIDENCE = 0.7
# Supporting spans are kept verbatim but bounded so one chatty sentence
# cannot bloat the ledger.
LLM_CLAIM_MAX_TEXT_CHARS = 1000


@dataclass(frozen=True)
class ClaimSpec:
    """One claim extracted from a note's frontmatter.

    ``source``, ``valid_from`` and ``confidence`` carry the phase 2b LLM
    tier; the deterministic tier leaves them at their defaults, which
    reproduce the phase 2a behaviour exactly.
    """

    subject: str
    predicate: str
    value: str
    claim_text: str
    valid_from: str | None = None
    confidence: float | None = None
    source: str = CLAIM_SOURCE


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


def _confidence_of(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if 0.0 <= number <= 1.0:
        return number
    return None


def _optional_text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text or None


def _llm_claim_specs(path: str, frontmatter: Frontmatter) -> tuple[ClaimSpec, ...]:
    """Extract the phase 2b LLM tier from a frontmatter ``claims:`` block.

    The block is a list of mappings the maintenance pipeline proposes;
    malformed entries are dropped silently (the propose side validates
    before writing, and a hand-edited block must not crash a scan).
    """
    entries = frontmatter.extra.get(LLM_CLAIM_FIELD)
    if not isinstance(entries, (list, tuple)):
        return ()
    specs: list[ClaimSpec] = []
    for item in cast("Sequence[Any]", entries):
        # Parsed frontmatter deep-freezes nested mappings into
        # FrozenDict (a Mapping, not a dict), so accept any mapping.
        if not isinstance(item, Mapping):
            continue
        entry = cast("Mapping[str, Any]", item)
        predicate = _optional_text(entry.get("predicate"))
        value = _normalize_value(entry.get("value"))
        if predicate is None or value is None:
            continue
        predicate = predicate.lower()
        subject = _optional_text(entry.get("subject")) or path
        claim_text = (
            _optional_text(entry.get("claim_text")) or f"{predicate}: {value}"
        )[:LLM_CLAIM_MAX_TEXT_CHARS]
        specs.append(
            ClaimSpec(
                subject=subject,
                predicate=predicate,
                value=value,
                claim_text=claim_text,
                valid_from=_optional_text(entry.get("valid_from")),
                confidence=_confidence_of(entry.get("confidence")),
                source=LLM_CLAIM_SOURCE,
            )
        )
    return tuple(specs)


def extract_claim_specs(path: str, frontmatter: Frontmatter) -> tuple[ClaimSpec, ...]:
    """Extract every claim a note's frontmatter asserts, both tiers.

    Deterministic frontmatter fields come first; the ``claims:`` block
    (phase 2b) follows.  When both tiers assert the same predicate, the
    LLM tier lands last and therefore supersedes the deterministic one
    during reconciliation — a deliberate, documented precedence.
    """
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
    specs.extend(_llm_claim_specs(path, frontmatter))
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
        # Per-spec temporal and trust fields: the deterministic tier
        # leaves them unset and reproduces the phase 2a behaviour (derived
        # valid_from, full confidence, frontmatter source); the LLM tier
        # carries an explicit valid_from and a confidence it reported.
        spec_valid_from = spec.valid_from or valid_from
        spec_confidence = (
            spec.confidence
            if spec.confidence is not None
            else (
                LLM_CLAIM_DEFAULT_CONFIDENCE
                if spec.source == LLM_CLAIM_SOURCE
                else CLAIM_CONFIDENCE
            )
        )
        # ``by_predicate`` tracks in-pass insertions too: when both tiers
        # assert the same predicate in one pass, the later spec supersedes
        # the earlier claim (the documented LLM-tier precedence) instead
        # of stacking a second active row.
        current = by_predicate.get(spec.predicate)
        if current is None:
            claim = Claim(
                note_path=path,
                subject=spec.subject,
                predicate=spec.predicate,
                value=spec.value,
                claim_text=spec.claim_text,
                valid_from=spec_valid_from,
                asserted_at=asserted_at,
                status="active",
                source=spec.source,
                confidence=spec_confidence,
            )
            session.add(claim)
            by_predicate[spec.predicate] = claim
            results.append(claim)
        elif current.value == spec.value:
            if current not in results:
                results.append(current)
        else:
            successor = Claim(
                note_path=path,
                subject=spec.subject,
                predicate=spec.predicate,
                value=spec.value,
                claim_text=spec.claim_text,
                valid_from=spec_valid_from,
                asserted_at=asserted_at,
                status="active",
                source=spec.source,
                confidence=spec_confidence,
            )
            session.add(successor)
            session.flush()
            current.status = "superseded"
            current.valid_until = asserted_at
            current.superseded_by = successor.id
            current.superseded_at = asserted_at
            by_predicate[spec.predicate] = successor
            results.append(successor)

    spec_predicates = {spec.predicate for spec in specs}
    for current in active:
        if current.predicate not in spec_predicates:
            current.status = "superseded"
            current.valid_until = asserted_at
            current.superseded_at = asserted_at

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
        claim.superseded_at = at
    session.flush()
    return len(active)


def claim_contradictions(
    session: Session, path: str, content: str
) -> list[dict[str, Any]]:
    """Approve-queue annotation: claims the proposed content would supersede.

    Parses the proposed content, extracts its frontmatter claims (both
    tiers), and compares each against the note's active claims.
    Deterministic matching only (same predicate, different value);
    semantic cross-note contradiction is annotated by the phase 2b
    maintenance-LLM pass.  Annotation is advisory — the human decides,
    per the design note's decision 2.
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
    "LLM_CLAIM_DEFAULT_CONFIDENCE",
    "LLM_CLAIM_FIELD",
    "LLM_CLAIM_MAX_TEXT_CHARS",
    "LLM_CLAIM_SOURCE",
    "ClaimSpec",
    "claim_contradictions",
    "extract_claim_specs",
    "reconcile_claims",
    "supersede_claims_for_note",
]