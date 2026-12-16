# Author: Idriz Haxhimolla — https://github.com/Idriz-hax
"""Optional LLM-backed maintenance: corpus tidy-up and lesson distillation.

The maintenance pass points HLM at an OpenAI-compatible chat completions
endpoint and uses it for its own upkeep:

* ``tidy``    — review a bounded set of catalog notes and propose merges
  of near-duplicates, tombstones of stale facts, and structural rewrites;
* ``claims``  — extract sentence-level factual claims from note bodies
  (bi-temporal claim layer phase 2b) and write them back as frontmatter
  ``claims:`` blocks, annotating contradictions against active claims;
* ``distill`` — extract durable lessons/memories from a chat transcript
  or arbitrary text and store them as notes, optionally scoped to one
  agent under ``AgentPrivate/<agent>/``.

Every write goes through
:class:`~harbor_ledger_memory.services.vault_mutations.VaultMutationService`
(propose -> approve/auto-apply), so nothing bypasses the normal pipeline,
the vault boundary, or the folder access rules.  Without configuration
(``MaintenanceSettings.enabled`` false) the feature is absent: no
network calls and zero behaviour change anywhere else.

Maintenance is a first-party HLM function: when the caller passes no
explicit policy (the CLI and in-process system path), the service builds
an internal :class:`~harbor_ledger_memory.services.access.AccessPolicy`
that combines the configured folder rules with a catch-all rule at ``"."``
granted ``AUTO_WRITE``, so any vault-included path is writable.  Deeper
explicit folder rules still win by deepest match, and ``AgentPrivate``
stays principal-gated: only a distill scoped to an agent carries that
agent's principal.  An explicit policy (token-scoped API/MCP calls) keeps
exactly its own semantics.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import urllib.error
import urllib.request
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import PurePosixPath
from typing import Any, Protocol, cast

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from harbor_ledger_memory.catalog.models import (
    Claim,
    MemoryWriteProposal,
    Note,
)
from harbor_ledger_memory.config import FolderAccess, FolderRule, Settings
from harbor_ledger_memory.services.access import AccessPolicy
from harbor_ledger_memory.services.activity import ActivityService
from harbor_ledger_memory.services.claims import LLM_CLAIM_MAX_TEXT_CHARS
from harbor_ledger_memory.services.vault_mutations import (
    STATUS_APPLIED,
    STATUS_PENDING,
    VaultMutationService,
    VaultWriteDenied,
)

logger = logging.getLogger(__name__)

# Frontmatter fields carried over when rewriting an existing note.
# Mirrors services.consolidation._STANDARD_FIELDS.
_STANDARD_FIELDS = (
    "type",
    "status",
    "tags",
    "created",
    "updated",
    "summary",
    "parent",
    "graph_color",
)

# Hard caps keep a single run bounded even when the caller raises limits.
MAX_NOTES_HARD_CAP = 500
# Transcript input and LLM-provided content are truncated to these sizes.
MAX_INPUT_CHARS = 65_536
MAX_CONTENT_CHARS = 65_536
# Per-note body excerpt included in the tidy prompt.
CANDIDATE_BODY_CHARS = 600
# Per-note body excerpt included in the claims prompt: sentence-level
# extraction needs real sentences, so it reads far more of the body than
# the tidy pass does.
CLAIM_BODY_CHARS = 4000

_TIDY_SYSTEM_PROMPT = """\
You are the maintenance pass of Harbor Ledger Memory, a memory service over
an Obsidian vault. You review the notes listed in the user message and
propose upkeep actions as JSON.

Action kinds:
- "merge": two notes overlap heavily. Set "path" to the duplicate to stub
  and "target" to the note to keep. Optionally set "content" to a merged
  body for the kept note (it replaces the kept note's body verbatim).
- "tombstone": the note's claims are stale or superseded. Set "path" and
  optionally "reason" (one short sentence).
- "rewrite": the note's structure is poor but its facts are current. Set
  "path" and "content" (the full replacement body).

Rules:
- Only use note paths from the list; never invent paths.
- Keep merged or rewritten content faithful to the sources; add no new facts.
- Set "reason" to one short sentence describing the change.
- Prefer few, high-confidence actions; an empty list is a valid answer.

Respond with ONLY a JSON object of the form:
{"actions": [{"kind": "merge", "path": "...", "target": "...",
              "content": "...", "reason": "..."},
             {"kind": "tombstone", "path": "...", "reason": "..."},
             {"kind": "rewrite", "path": "...", "content": "...", "reason": "..."}]}
"""

_DISTILL_SYSTEM_PROMPT = """\
You extract durable lessons and memories from chat transcripts or text for
an AI agent's long-term memory store.

A durable memory is a fact, lesson, decision, preference, or constraint
that should outlive the conversation. Skip small talk, transient status,
secrets, and anything already obvious from the surrounding context.

Each memory needs a short descriptive "title" and "content" (one or more
sentences, self-contained, no conversational references), and optionally a
"tags" list of short keywords.

Respond with ONLY a JSON object of the form:
{"memories": [{"title": "...", "content": "...", "tags": ["..."]}]}
An empty list is a valid answer when nothing durable is present.
"""

_CLAIMS_SYSTEM_PROMPT = """\
You are the claim-extraction pass of Harbor Ledger Memory, a memory
service over an Obsidian vault. You review the notes listed in the user
message and extract the factual claims each note asserts as structured
triples.

Each claim:
- "subject": the entity the fact is about — a short noun phrase (e.g.
  "hlm-release", "print-baseline"), not a sentence.
- "predicate": a short lowercase snake_case key for the fact (e.g.
  "version", "owner", "deadline", "temperature_baseline").
- "value": the value of the fact, kept as close to the note's wording
  as possible and short.
- "claim_text": a verbatim sentence or span of the note's body that
  supports the claim.
- "valid_from": an ISO date (YYYY-MM-DD) when the fact became true, or
  null when the note does not say.
- "confidence": 0.0-1.0, your confidence that the note asserts this fact.

Rules:
- Only facts the note explicitly states; no inference, no outside
  knowledge.
- Skip frontmatter-derived facts (status, parent, tags, decisions) —
  another pass already covers those.
- Prefer few, high-confidence claims; at most 5 per note. An empty list
  is a valid answer.

Respond with ONLY a JSON object of the form:
{"claims": [{"path": "...", "subject": "...", "predicate": "...",
             "value": "...", "claim_text": "...", "valid_from": "...",
             "confidence": 0.0}]}
"""

_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*\})\s*```", re.DOTALL)
_SLUG_RE = re.compile(r"[^a-z0-9]+")
_MAINTENANCE_KINDS = frozenset({"merge", "tombstone", "rewrite"})


class MaintenanceLLMError(RuntimeError):
    """The maintenance LLM endpoint failed or returned unusable output."""


class MaintenanceNotConfiguredError(RuntimeError):
    """The maintenance LLM is not configured (no base URL or model)."""


class MaintenanceLLMClient(Protocol):
    """Minimal chat-completions interface the maintenance service needs."""

    @property
    def model_name(self) -> str: ...

    def complete(
        self, messages: list[dict[str, str]], *, temperature: float = 0.0
    ) -> str: ...


class MaintenanceLLM:
    """OpenAI-compatible ``/chat/completions`` client for the maintenance pass.

    Mirrors :class:`~harbor_ledger_memory.services.embeddings.RemoteEmbeddingService`:
    plain ``urllib`` JSON POST, optional bearer key, no SDK dependency.
    """

    def __init__(
        self,
        model_name: str,
        base_url: str,
        api_key: str | None = None,
        *,
        timeout: float = 60.0,
        max_tokens: int = 2048,
    ) -> None:
        if not base_url:
            raise ValueError("MaintenanceLLM requires a base_url")
        if not model_name:
            raise ValueError("MaintenanceLLM requires a model name")
        self._model_name = model_name
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._timeout = timeout
        self._max_tokens = max(1, max_tokens)

    @property
    def model_name(self) -> str:
        return self._model_name

    def complete(
        self, messages: list[dict[str, str]], *, temperature: float = 0.0
    ) -> str:
        """Return the first choice's message content for one chat request."""
        payload: dict[str, Any] = {
            "model": self._model_name,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": self._max_tokens,
        }
        data = json.dumps(payload).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        request = urllib.request.Request(
            f"{self._base_url}/chat/completions",
            data=data,
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self._timeout) as response:
                parsed: Any = json.load(response)
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read(400).decode("utf-8", "replace")
            except Exception:  # noqa: BLE001 — best-effort error detail
                pass
            raise MaintenanceLLMError(
                f"maintenance LLM endpoint returned HTTP {exc.code}: {detail.strip()}"
            ) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise MaintenanceLLMError(f"maintenance LLM request failed: {exc}") from exc
        except json.JSONDecodeError as exc:
            raise MaintenanceLLMError(
                "maintenance LLM endpoint returned invalid JSON"
            ) from exc
        if not isinstance(parsed, dict):
            raise MaintenanceLLMError(
                "maintenance LLM endpoint returned a non-object body"
            )
        body = cast(dict[str, Any], parsed)
        content = _first_choice_content(body)
        if content is None or not content.strip():
            raise MaintenanceLLMError(
                f"maintenance LLM returned an empty completion "
                f"(model={self._model_name!r})"
            )
        return content


def _first_choice_content(body: dict[str, Any]) -> str | None:
    raw_choices = body.get("choices")
    if not isinstance(raw_choices, list) or not raw_choices:
        return None
    first = cast(list[Any], raw_choices)[0]
    if not isinstance(first, dict):
        return None
    message = cast(dict[str, Any], first).get("message")
    if not isinstance(message, dict):
        return None
    raw = cast(dict[str, Any], message).get("content")
    return raw if isinstance(raw, str) else None


def build_maintenance_llm(settings: Settings) -> MaintenanceLLM:
    """Return the configured maintenance LLM client.

    Raises :class:`MaintenanceNotConfiguredError` when the maintenance LLM
    is not configured (absent base URL or model name).
    """
    maintenance = settings.maintenance
    if not maintenance.enabled:
        raise MaintenanceNotConfiguredError(
            "maintenance LLM is not configured: set HLM_MAINT_LLM_BASE_URL "
            "and HLM_MAINT_LLM_MODEL (or the [maintenance] section of "
            "~/.config/harbor-ledger-memory/config.toml)"
        )
    return MaintenanceLLM(
        maintenance.llm_model or "",
        maintenance.llm_base_url or "",
        maintenance.llm_api_key,
        timeout=maintenance.llm_timeout_seconds,
        max_tokens=maintenance.llm_max_tokens,
    )


def _extract_json(text: str) -> dict[str, Any]:
    """Parse the first JSON object out of an LLM completion.

    Tolerates code fences and surrounding prose; raises
    :class:`MaintenanceLLMError` when no JSON object is present.
    """
    cleaned = text.strip()
    fenced = _FENCE_RE.search(cleaned)
    if fenced:
        cleaned = fenced.group(1).strip()
    decoder = json.JSONDecoder()
    for index, char in enumerate(cleaned):
        if char != "{":
            continue
        try:
            value, _end = decoder.raw_decode(cleaned[index:])
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            return cast(dict[str, Any], value)
    raise MaintenanceLLMError(
        f"maintenance LLM returned no JSON object: {text[:200]!r}"
    )


def _slugify(title: str) -> str:
    cleaned = _SLUG_RE.sub("-", title.lower()).strip("-")
    return (cleaned[:60].strip("-")) or "memory"


def _agent_slug(agent: str) -> str:
    cleaned = _SLUG_RE.sub("-", agent.strip().lower()).strip("-")
    if not cleaned:
        raise ValueError(f"invalid agent name {agent!r}")
    return cleaned[:64]


def _render_yaml(mapping: dict[str, Any]) -> str:
    import yaml

    return yaml.safe_dump(
        mapping,
        sort_keys=False,
        default_flow_style=False,
        allow_unicode=True,
        width=4096,
    )


def _default_now() -> str:
    return datetime.now(UTC).isoformat()


@dataclass(frozen=True)
class MaintenanceChange:
    """One planned, proposed, applied, denied, or skipped maintenance write."""

    path: str
    action: str
    status: str
    detail: str = ""

    def to_dict(self) -> dict[str, str]:
        return {
            "path": self.path,
            "action": self.action,
            "status": self.status,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class MaintenanceReport:
    """Counts and per-change detail for one maintenance run."""

    mode: str
    dry_run: bool = False
    reviewed: int = 0
    proposed: int = 0
    applied: int = 0
    denied: int = 0
    skipped: int = 0
    changes: tuple[MaintenanceChange, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "dry_run": self.dry_run,
            "reviewed": int(self.reviewed),
            "proposed": int(self.proposed),
            "applied": int(self.applied),
            "denied": int(self.denied),
            "skipped": int(self.skipped),
            "changes": [change.to_dict() for change in self.changes],
        }


def _bounded_limit(requested: int | None, default: int) -> int:
    value = default if requested is None else requested
    return max(1, min(int(value), MAX_NOTES_HARD_CAP))


def _dict_list(items: Any) -> list[dict[str, Any]]:
    """Keep only dict entries of a JSON list, fully typed."""
    result: list[dict[str, Any]] = []
    if not isinstance(items, list):
        return result
    for item in cast(list[Any], items):
        if isinstance(item, dict):
            result.append(cast(dict[str, Any], item))
    return result


class MaintenanceService:
    """Run LLM-backed maintenance passes over the note corpus.

    Reads catalog ``Note`` rows, asks the configured maintenance LLM for
    upkeep actions or distilled memories, and submits every write through
    :class:`VaultMutationService` so the normal propose -> approve
    pipeline, boundary admission, and folder rules all still apply.
    """

    def __init__(
        self,
        session: Session,
        mutations: VaultMutationService,
        llm: MaintenanceLLMClient,
        *,
        now: Any | None = None,
        max_notes_per_run: int = 25,
        settings: Settings | None = None,
    ) -> None:
        self._session = session
        self._mutations = mutations
        self._llm = llm
        self._now: Any = now or _default_now
        self._max_notes_per_run = max(1, int(max_notes_per_run))
        self._settings = settings

    @classmethod
    def from_settings(
        cls,
        session: Session,
        settings: Settings,
        *,
        mutations: VaultMutationService | None = None,
        llm: MaintenanceLLMClient | None = None,
        max_notes_per_run: int | None = None,
        activity_service: ActivityService | None = None,
        live_traversal: Any | None = None,
    ) -> MaintenanceService:
        """Construct from application settings; raises when not configured."""
        if mutations is None:
            mutations = VaultMutationService.from_settings(
                session,
                settings,
                activity_service=activity_service,
                live_traversal=live_traversal,
            )
        if llm is None:
            llm = build_maintenance_llm(settings)
        limit = max_notes_per_run or settings.maintenance.max_notes_per_run
        return cls(session, mutations, llm, max_notes_per_run=limit, settings=settings)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def tidy(
        self,
        policy: AccessPolicy | None = None,
        *,
        dry_run: bool = False,
        max_notes: int | None = None,
    ) -> MaintenanceReport:
        """Review up to ``max_notes`` catalog notes and propose upkeep writes.

        With no explicit ``policy`` this is the first-party system path:
        an internal policy makes every vault-included path writable
        (subject to deeper explicit folder rules), while ``AgentPrivate``
        stays principal-gated and is left alone by an unscoped tidy.
        """
        effective_policy = policy if policy is not None else self._system_policy(None)
        limit = _bounded_limit(max_notes, self._max_notes_per_run)
        candidates = self._load_candidates(limit, effective_policy)
        if not candidates:
            return MaintenanceReport(mode="tidy", dry_run=dry_run, reviewed=0)
        actions = self._ask_tidy(candidates, limit)
        writes, skipped_changes, skipped = self._plan_tidy(actions, limit)
        changes: list[MaintenanceChange] = list(skipped_changes)
        if dry_run:
            for path, _content, action, data in writes:
                changes.append(
                    MaintenanceChange(
                        path=path,
                        action=action,
                        status="planned",
                        detail=str(data.get("reason", "")),
                    )
                )
            return self._report("tidy", True, len(candidates), changes)
        proposed = applied = denied = 0
        with self._mutations.deferred_scans():
            for path, content, action, data in writes:
                try:
                    proposal = self._mutations.request(
                        path, content, policy=effective_policy
                    )
                except VaultWriteDenied as exc:
                    denied += 1
                    changes.append(
                        MaintenanceChange(
                            path=path,
                            action=action,
                            status="denied",
                            detail=str(exc),
                        )
                    )
                    logger.info("maintenance tidy denied %s (%s)", path, exc)
                    continue
                proposal.proposal_data = dict(data)
                self._session.commit()
                reason = str(data.get("reason", ""))
                if proposal.status == STATUS_APPLIED:
                    applied += 1
                    status = "applied"
                else:
                    proposed += 1
                    status = "proposed"
                changes.append(
                    MaintenanceChange(
                        path=path, action=action, status=status, detail=reason
                    )
                )
                logger.info("maintenance tidy %s %s (%s)", status, path, reason)
        return MaintenanceReport(
            mode="tidy",
            dry_run=False,
            reviewed=len(candidates),
            proposed=proposed,
            applied=applied,
            denied=denied,
            skipped=skipped,
            changes=tuple(changes),
        )

    def claims(
        self,
        policy: AccessPolicy | None = None,
        *,
        dry_run: bool = False,
        max_notes: int | None = None,
    ) -> MaintenanceReport:
        """Extract sentence-level claims from catalog notes via the LLM.

        Phase 2b of the bi-temporal claim layer.  Each note's extracted
        claims are written back as a frontmatter ``claims:`` block
        through the normal proposal queue; once applied, the next scan
        reconciles the block into the claims ledger with source
        ``maintenance-llm`` (services.claims).  Contradictions against
        active claims — same subject and predicate, different value, on
        the same or another note — are annotated on the proposal, never
        blocking: the human decides (design note decision 2).
        """
        effective_policy = policy if policy is not None else self._system_policy(None)
        limit = _bounded_limit(max_notes, self._max_notes_per_run)
        candidates = self._load_candidates(
            limit, effective_policy, body_chars=CLAIM_BODY_CHARS
        )
        if not candidates:
            return MaintenanceReport(mode="claims", dry_run=dry_run, reviewed=0)
        entries = self._ask_claims(candidates, limit)
        writes, skipped_changes, skipped = self._plan_claims(entries, limit)
        changes: list[MaintenanceChange] = list(skipped_changes)
        if dry_run:
            for path, _content, action, data in writes:
                claims = data.get("claims")
                count = (
                    len(cast("list[Any]", claims)) if isinstance(claims, list) else 0
                )
                changes.append(
                    MaintenanceChange(
                        path=path,
                        action=action,
                        status="planned",
                        detail=f"{count} claim(s)",
                    )
                )
            return self._report("claims", True, len(candidates), changes)
        proposed = applied = denied = 0
        with self._mutations.deferred_scans():
            for path, content, action, data in writes:
                try:
                    proposal = self._mutations.request(
                        path, content, policy=effective_policy
                    )
                except VaultWriteDenied as exc:
                    denied += 1
                    changes.append(
                        MaintenanceChange(
                            path=path,
                            action=action,
                            status="denied",
                            detail=str(exc),
                        )
                    )
                    logger.info("maintenance claims denied %s (%s)", path, exc)
                    continue
                proposal.proposal_data = dict(data)
                self._session.commit()
                reason = str(data.get("reason", ""))
                if proposal.status == STATUS_APPLIED:
                    applied += 1
                    status = "applied"
                else:
                    proposed += 1
                    status = "proposed"
                changes.append(
                    MaintenanceChange(
                        path=path, action=action, status=status, detail=reason
                    )
                )
                logger.info("maintenance claims %s %s (%s)", status, path, reason)
        return MaintenanceReport(
            mode="claims",
            dry_run=False,
            reviewed=len(candidates),
            proposed=proposed,
            applied=applied,
            denied=denied,
            skipped=skipped,
            changes=tuple(changes),
        )

    def distill(
        self,
        text: str,
        agent: str | None = None,
        policy: AccessPolicy | None = None,
        *,
        dry_run: bool = False,
        max_notes: int | None = None,
    ) -> MaintenanceReport:
        """Distil durable lessons from ``text`` and propose memory notes.

        With ``agent`` set, memories land under ``AgentPrivate/<agent>/``;
        otherwise under the ``Maintenance/`` folder inside the index root.

        With no explicit ``policy`` this is the first-party system path:
        the internal policy makes every vault-included path writable
        (subject to deeper explicit folder rules), and an agent-scoped
        run carries that agent's principal so ``AgentPrivate/<agent>/``
        is writable by it.
        """
        effective_policy = (
            policy if policy is not None else self._system_policy(agent)
        )
        limit = _bounded_limit(max_notes, self._max_notes_per_run)
        cleaned = text.strip()
        if not cleaned:
            raise ValueError("distill requires non-empty text")
        memories = self._ask_distill(cleaned, limit)
        changes: list[MaintenanceChange] = []
        proposed = applied = denied = skipped = 0
        writes: list[tuple[str, str, dict[str, Any]]] = []
        for memory in memories:
            title = str(memory.get("title") or "").strip()[:512]
            content = memory.get("content")
            if not title or not isinstance(content, str) or not content.strip():
                skipped += 1
                changes.append(
                    MaintenanceChange(
                        path="",
                        action="distill",
                        status="skipped",
                        detail="memory missing title or content",
                    )
                )
                continue
            content = content.strip()[:MAX_CONTENT_CHARS]
            path = self._memory_path(title, content, agent)
            writes.append(
                (
                    path,
                    self._render_memory(title, content, memory, agent),
                    {"title": title},
                )
            )
        if dry_run:
            for path, _content, data in writes:
                changes.append(
                    MaintenanceChange(
                        path=path,
                        action="distill",
                        status="planned",
                        detail=str(data.get("title", "")),
                    )
                )
            return self._report("distill", True, len(memories), changes)
        if agent and policy is None:
            self._prepare_agent_folder(agent)
        with self._mutations.deferred_scans():
            for path, content, data in writes:
                try:
                    proposal = self._mutations.request(
                        path, content, policy=effective_policy
                    )
                except VaultWriteDenied as exc:
                    denied += 1
                    changes.append(
                        MaintenanceChange(
                            path=path,
                            action="distill",
                            status="denied",
                            detail=str(exc),
                        )
                    )
                    logger.info("maintenance distill denied %s (%s)", path, exc)
                    continue
                proposal.proposal_data = {
                    "kind": "maintenance-distill",
                    "agent": agent,
                    "model": self._llm.model_name,
                    **data,
                }
                self._session.commit()
                if proposal.status == STATUS_APPLIED:
                    applied += 1
                    status = "applied"
                else:
                    proposed += 1
                    status = "proposed"
                changes.append(
                    MaintenanceChange(
                        path=path,
                        action="distill",
                        status=status,
                        detail=str(data.get("title", "")),
                    )
                )
                logger.info(
                    "maintenance distill %s %s (agent=%s)",
                    status,
                    path,
                    agent or "-",
                )
        return MaintenanceReport(
            mode="distill",
            dry_run=False,
            reviewed=len(memories),
            proposed=proposed,
            applied=applied,
            denied=denied,
            skipped=skipped,
            changes=tuple(changes),
        )

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _system_policy(self, agent: str | None) -> AccessPolicy | None:
        """Build the first-party policy for the system (no-policy) path.

        Maintenance is a first-party HLM function: it may write anywhere
        in the indexed vault.  The catch-all rule at ``"."`` makes every
        vault-included path auto-writable; explicit deeper folder rules
        still win by deepest match, so a folder pinned read-only in the
        configuration stays read-only.  ``AgentPrivate`` stays
        principal-gated: only a distill scoped to agent X carries
        principal X, so an unscoped tidy never reorganises agents'
        private memory.

        Returns ``None`` when the service was built without settings
        (direct in-process construction); callers then fall back to the
        boundary's folder rules, preserving the previous behaviour.
        """
        settings = self._settings
        if settings is None:
            return None
        return AccessPolicy(
            (
                *settings.folder_rules,
                FolderRule(path=PurePosixPath("."), access=FolderAccess.AUTO_WRITE),
            ),
            agent_principal=_agent_slug(agent) if agent else None,
            agent_private_enabled=settings.agent_private_enabled,
            agent_private_root=settings.index_root / "AgentPrivate",
        )

    def _prepare_agent_folder(self, agent: str) -> None:
        """Create ``AgentPrivate/<agent>/`` before an agent-scoped distill.

        The ``AgentPrivate`` namespace root is reserved: paths at or above
        its depth resolve to NONE even for the owning principal, so a
        brand-new agent folder would be denied by its own missing
        ancestors.  Preparing the directory through the boundary first
        leaves the file write itself to pass every normal policy check.
        Only used on the first-party system path; token-scoped policies
        keep their historical first-run behaviour.
        """
        settings = self._settings
        if settings is None or not settings.agent_private_enabled:
            return
        directory = (
            PurePosixPath(self._mutations.boundary.index_relative)
            / "AgentPrivate"
            / _agent_slug(agent)
        )
        self._mutations.boundary.atomic_mkdir(directory)

    def _report(
        self,
        mode: str,
        dry_run: bool,
        reviewed: int,
        changes: Sequence[MaintenanceChange],
    ) -> MaintenanceReport:
        counts = {"proposed": 0, "applied": 0, "denied": 0, "skipped": 0}
        for change in changes:
            if change.status in counts:
                counts[change.status] += 1
        return MaintenanceReport(
            mode=mode,
            dry_run=dry_run,
            reviewed=reviewed,
            proposed=counts["proposed"],
            applied=counts["applied"],
            denied=counts["denied"],
            skipped=counts["skipped"],
            changes=tuple(changes),
        )

    def _load_candidates(
        self,
        limit: int,
        policy: AccessPolicy | None = None,
        *,
        body_chars: int = CANDIDATE_BODY_CHARS,
    ) -> list[dict[str, str]]:
        """Load up to ``limit`` catalog notes as prompt candidates.

        Notes with a pending maintenance proposal are skipped so repeated
        runs do not queue duplicate writes for the same note.
        """
        pending = self._pending_tidy_paths()
        notes = self._session.scalars(
            select(Note).order_by(Note.path).limit(limit * 4)
        ).all()
        rows: list[dict[str, str]] = []
        for note in notes:
            if note.path in pending:
                continue
            if note.type == "secret":
                continue
            if policy is not None and not policy.can_read(PurePosixPath(note.path)):
                continue
            frontmatter = self._frontmatter(note)
            status = str(frontmatter.get("status") or note.status or "")
            summary = str(note.summary or "")[:300] or _first_line(note.content)
            existing = self._existing_claims(frontmatter)
            rows.append(
                {
                    "path": note.path,
                    "status": status,
                    "summary": summary,
                    "excerpt": note.content[:body_chars],
                    "claims": json.dumps(existing) if existing else "none",
                }
            )
            if len(rows) >= limit:
                break
        return rows

    @staticmethod
    def _existing_claims(frontmatter: dict[str, Any]) -> list[dict[str, Any]]:
        """The note's current ``claims:`` block entries, fully typed."""
        claims = frontmatter.get("claims")
        if not isinstance(claims, list):
            return []
        return [
            cast(dict[str, Any], item)
            for item in cast("list[Any]", claims)
            if isinstance(item, dict)
        ]

    def _pending_tidy_paths(self) -> set[str]:
        """Paths with a non-terminal maintenance proposal already queued."""
        proposals = self._session.scalars(select(MemoryWriteProposal)).all()
        paths: set[str] = set()
        for proposal in proposals:
            data = proposal.proposal_data
            if not isinstance(data, dict):
                continue
            kind = data.get("kind")
            if not isinstance(kind, str) or not kind.startswith("maintenance-"):
                continue
            if proposal.status in (STATUS_PENDING, "applying"):
                paths.add(proposal.path)
        return paths

    def _ask_tidy(
        self, candidates: list[dict[str, str]], limit: int
    ) -> list[dict[str, Any]]:
        listing = "\n\n".join(
            f"### {row['path']}\nstatus: {row['status']}\n"
            f"summary: {row['summary']}\nbody: {row['excerpt']}"
            for row in candidates
        )
        user = (
            f"Review these {len(candidates)} notes and propose at most "
            f"{limit} upkeep actions:\n\n{listing}"
        )
        content = self._llm.complete(
            [
                {"role": "system", "content": _TIDY_SYSTEM_PROMPT},
                {"role": "user", "content": user},
            ]
        )
        payload = _extract_json(content)
        actions = payload.get("actions")
        if not isinstance(actions, list):
            raise MaintenanceLLMError("maintenance tidy response has no 'actions' list")
        return _dict_list(actions)[:limit]

    def _plan_tidy(
        self, actions: list[dict[str, Any]], limit: int
    ) -> tuple[
        list[tuple[str, str, str, dict[str, Any]]],
        list[MaintenanceChange],
        int,
    ]:
        """Validate LLM actions and build the write queue.

        Returns ``(writes, skipped_changes, skipped_count)`` where each
        write is ``(path, content, action, proposal_data)``.
        """
        known_paths = {
            str(path) for path in self._session.scalars(select(Note.path)).all()
        }
        writes: list[tuple[str, str, str, dict[str, Any]]] = []
        skipped_changes: list[MaintenanceChange] = []
        skipped = 0
        for action in actions[:limit]:
            kind = action.get("kind")
            path = action.get("path")
            reason = str(action.get("reason") or "").strip()[:300]
            if (
                not isinstance(kind, str)
                or kind not in _MAINTENANCE_KINDS
                or not isinstance(path, str)
                or path not in known_paths
            ):
                skipped += 1
                skipped_changes.append(
                    MaintenanceChange(
                        path=str(path),
                        action=str(kind),
                        status="skipped",
                        detail="unknown kind or path",
                    )
                )
                continue
            note = self._session.scalar(select(Note).where(Note.path == path))
            if note is None:
                skipped += 1
                skipped_changes.append(
                    MaintenanceChange(
                        path=path,
                        action=kind,
                        status="skipped",
                        detail="note vanished from catalog",
                    )
                )
                continue
            if kind == "merge":
                target = action.get("target")
                if (
                    not isinstance(target, str)
                    or target not in known_paths
                    or target == path
                ):
                    skipped += 1
                    skipped_changes.append(
                        MaintenanceChange(
                            path=path,
                            action=kind,
                            status="skipped",
                            detail="merge target missing",
                        )
                    )
                    continue
                writes.append(
                    (
                        path,
                        self._merge_stub(note, target),
                        kind,
                        {
                            "kind": "maintenance-merge",
                            "duplicate_of": target,
                            "reason": reason,
                        },
                    )
                )
                merged_content = action.get("content")
                if isinstance(merged_content, str) and merged_content.strip():
                    target_note = self._session.scalar(
                        select(Note).where(Note.path == target)
                    )
                    if target_note is not None:
                        writes.append(
                            (
                                target,
                                self._rewrite_content(target_note, merged_content),
                                kind,
                                {
                                    "kind": "maintenance-rewrite",
                                    "merged_from": path,
                                    "reason": reason,
                                },
                            )
                        )
            elif kind == "tombstone":
                writes.append(
                    (
                        path,
                        self._tombstone_content(note, reason),
                        kind,
                        {"kind": "maintenance-tombstone", "reason": reason},
                    )
                )
            else:  # rewrite
                raw = action.get("content")
                if not isinstance(raw, str) or not raw.strip():
                    skipped += 1
                    skipped_changes.append(
                        MaintenanceChange(
                            path=path,
                            action=kind,
                            status="skipped",
                            detail="rewrite missing content",
                        )
                    )
                    continue
                writes.append(
                    (
                        path,
                        self._rewrite_content(note, raw[:MAX_CONTENT_CHARS]),
                        kind,
                        {"kind": "maintenance-rewrite", "reason": reason},
                    )
                )
        return writes, skipped_changes, skipped

    def _ask_claims(
        self, candidates: list[dict[str, str]], limit: int
    ) -> list[dict[str, Any]]:
        listing = "\n\n".join(
            f"### {row['path']}\nstatus: {row['status']}\n"
            f"existing claims: {row['claims']}\nbody: {row['excerpt']}"
            for row in candidates
        )
        user = (
            f"Extract factual claims from these {len(candidates)} notes; at "
            f"most {limit * 5} claims total:\n\n{listing}"
        )
        content = self._llm.complete(
            [
                {"role": "system", "content": _CLAIMS_SYSTEM_PROMPT},
                {"role": "user", "content": user},
            ]
        )
        payload = _extract_json(content)
        claims = payload.get("claims")
        if not isinstance(claims, list):
            raise MaintenanceLLMError(
                "maintenance claims response has no 'claims' list"
            )
        return _dict_list(claims)[: limit * 5]

    def _plan_claims(
        self, entries: list[dict[str, Any]], limit: int
    ) -> tuple[
        list[tuple[str, str, str, dict[str, Any]]],
        list[MaintenanceChange],
        int,
    ]:
        """Validate LLM claims and build one write queue entry per note.

        Returns ``(writes, skipped_changes, skipped_count)`` where each
        write is ``(path, content, action, proposal_data)`` — the same
        shape ``_plan_tidy`` produces, so the write loop is shared.
        """
        known_paths = {
            str(path) for path in self._session.scalars(select(Note.path)).all()
        }
        by_path: dict[str, list[dict[str, Any]]] = {}
        skipped_changes: list[MaintenanceChange] = []
        skipped = 0
        for entry in entries[: limit * 5]:
            path = entry.get("path")
            subject = entry.get("subject")
            predicate = entry.get("predicate")
            value = entry.get("value")
            predicate_key = (
                predicate.strip().lower().replace(" ", "_")
                if isinstance(predicate, str)
                else ""
            )
            if (
                not isinstance(path, str)
                or path not in known_paths
                or not isinstance(subject, str)
                or not subject.strip()
                or not predicate_key
                or not isinstance(value, str)
                or not value.strip()
            ):
                skipped += 1
                skipped_changes.append(
                    MaintenanceChange(
                        path=str(path),
                        action="claims",
                        status="skipped",
                        detail="invalid claim entry",
                    )
                )
                continue
            confidence = entry.get("confidence")
            normalized = {
                "subject": subject.strip()[:200],
                "predicate": predicate_key[:128],
                "value": value.strip()[:512],
                "claim_text": (
                    entry["claim_text"].strip()[:LLM_CLAIM_MAX_TEXT_CHARS]
                    if isinstance(entry.get("claim_text"), str)
                    and entry["claim_text"].strip()
                    else f"{predicate_key}: {value.strip()}"
                ),
                "valid_from": (
                    entry["valid_from"].strip()
                    if isinstance(entry.get("valid_from"), str)
                    and entry["valid_from"].strip()
                    else None
                ),
                "confidence": (
                    round(float(confidence), 3)
                    if isinstance(confidence, (int, float))
                    and not isinstance(confidence, bool)
                    and 0.0 <= float(confidence) <= 1.0
                    else None
                ),
            }
            bucket = by_path.setdefault(path, [])
            if any(
                item["subject"] == normalized["subject"]
                and item["predicate"] == normalized["predicate"]
                for item in bucket
            ):
                skipped += 1
                skipped_changes.append(
                    MaintenanceChange(
                        path=path,
                        action="claims",
                        status="skipped",
                        detail="duplicate subject/predicate in run",
                    )
                )
                continue
            bucket.append(normalized)
        writes: list[tuple[str, str, str, dict[str, Any]]] = []
        for path, note_claims in by_path.items():
            note = self._session.scalar(select(Note).where(Note.path == path))
            if note is None:
                skipped += 1
                skipped_changes.append(
                    MaintenanceChange(
                        path=path,
                        action="claims",
                        status="skipped",
                        detail="note vanished from catalog",
                    )
                )
                continue
            contradictions = self._claim_contradictions(path, note_claims)
            data: dict[str, Any] = {
                "kind": "maintenance-claims",
                "model": self._llm.model_name,
                "reason": f"{len(note_claims)} claim(s) extracted",
                "claims": note_claims,
                "contradictions": contradictions,
            }
            writes.append(
                (path, self._claims_content(note, note_claims), "claims", data)
            )
        return writes, skipped_changes, skipped

    def _claim_contradictions(
        self, path: str, claims: Sequence[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Annotate proposed claims that contradict active claims.

        Matches on the same ``(subject, predicate)`` (cross-note
        semantic contradiction — the phase 2b signal) or the same
        ``(note_path, predicate)`` (in-note tier collision), with a
        different value.  Advisory only: the annotation rides the
        proposal, the human decides.
        """
        if not claims:
            return []
        subjects = {str(claim["subject"]) for claim in claims}
        predicates = {str(claim["predicate"]) for claim in claims}
        active = self._session.scalars(
            select(Claim).where(
                Claim.status == "active",
                or_(
                    Claim.note_path == path,
                    Claim.subject.in_(subjects),
                ),
            )
        ).all()
        candidates = [
            claim
            for claim in active
            if claim.predicate in predicates
        ]
        annotations: list[dict[str, Any]] = []
        annotated_ids: set[int] = set()
        for proposed in claims:
            for current in candidates:
                if current.id in annotated_ids:
                    continue
                if current.value == proposed["value"]:
                    continue
                same_subject = (
                    current.subject == proposed["subject"]
                    and current.predicate == proposed["predicate"]
                )
                same_note = current.note_path == path
                if not (same_subject or same_note):
                    continue
                annotations.append(
                    {
                        "subject": proposed["subject"],
                        "predicate": proposed["predicate"],
                        "proposed_value": proposed["value"],
                        "current_value": current.value,
                        "claim_id": current.id,
                        "note_path": current.note_path,
                        "asserted_at": current.asserted_at,
                        "source": current.source,
                        "cross_note": current.note_path != path,
                    }
                )
                annotated_ids.add(current.id)
        return annotations

    def _claims_content(
        self, note: Note, claims: Sequence[dict[str, Any]]
    ) -> str:
        """Rewrite a note with its ``claims:`` frontmatter block merged in.

        Existing block entries with the same ``(subject, predicate)`` are
        replaced; the rest of the block is preserved, and the body is
        untouched.
        """
        frontmatter: dict[str, Any] = {}
        original = self._frontmatter(note)
        for field in _STANDARD_FIELDS:
            value = original.get(field)
            if value is not None:
                frontmatter[field] = value
        for field, value in original.items():
            if field not in _STANDARD_FIELDS:
                frontmatter[field] = value
        merged = self._existing_claims(original)
        for claim in claims:
            replaced = False
            for index, item in enumerate(merged):
                if (
                    item.get("subject") == claim["subject"]
                    and item.get("predicate") == claim["predicate"]
                ):
                    merged[index] = dict(claim)
                    replaced = True
                    break
            if not replaced:
                merged.append(dict(claim))
        frontmatter["claims"] = merged
        frontmatter["updated"] = self._now()
        return f"---\n{_render_yaml(frontmatter)}---\n\n{note.content}\n"

    def _frontmatter(self, note: Note) -> dict[str, Any]:
        try:
            parsed: Any = json.loads(note.frontmatter or "{}")
        except json.JSONDecodeError:
            return {}
        if not isinstance(parsed, dict):
            return {}
        return cast(dict[str, Any], parsed)

    def _merge_stub(self, note: Note, target: str) -> str:
        frontmatter: dict[str, Any] = {}
        original = self._frontmatter(note)
        for field in _STANDARD_FIELDS:
            value = original.get(field)
            if value is not None:
                frontmatter[field] = value
        frontmatter["updated"] = self._now()
        frontmatter["duplicate_of"] = target
        return (
            f"---\n{_render_yaml(frontmatter)}---\n\n"
            f"Merged into [[{target}]] during maintenance.\n"
        )

    def _tombstone_content(self, note: Note, reason: str) -> str:
        frontmatter: dict[str, Any] = {}
        original = self._frontmatter(note)
        for field in _STANDARD_FIELDS:
            value = original.get(field)
            if value is not None:
                frontmatter[field] = value
        frontmatter["status"] = "stale"
        frontmatter["updated"] = self._now()
        if reason:
            frontmatter["tombstone_reason"] = reason
        marker = "Tombstoned during maintenance."
        if reason:
            marker = f"Tombstoned during maintenance — {reason}"
        return f"---\n{_render_yaml(frontmatter)}---\n\n{marker}\n\n{note.content}\n"

    def _rewrite_content(self, note: Note, body: str) -> str:
        frontmatter: dict[str, Any] = {}
        original = self._frontmatter(note)
        for field in _STANDARD_FIELDS:
            value = original.get(field)
            if value is not None:
                frontmatter[field] = value
        frontmatter["updated"] = self._now()
        return f"---\n{_render_yaml(frontmatter)}---\n\n{body.strip()}\n"

    def _ask_distill(self, text: str, limit: int) -> list[dict[str, Any]]:
        bounded = text[:MAX_INPUT_CHARS]
        if len(text) > MAX_INPUT_CHARS:
            bounded += "\n\n[transcript truncated]"
        content = self._llm.complete(
            [
                {"role": "system", "content": _DISTILL_SYSTEM_PROMPT},
                {"role": "user", "content": bounded},
            ]
        )
        payload = _extract_json(content)
        memories = payload.get("memories")
        if not isinstance(memories, list):
            raise MaintenanceLLMError(
                "maintenance distill response has no 'memories' list"
            )
        return _dict_list(memories)[:limit]

    def _memory_path(self, title: str, content: str, agent: str | None) -> str:
        digest = hashlib.sha256(f"{title}\n{content}".encode()).hexdigest()[:8]
        slug = _slugify(title)
        date = self._now()[:10]
        stem = f"{date}-{slug}__{digest}"
        parts = list(self._mutations.boundary.index_relative.parts)
        if agent:
            parts.extend(("AgentPrivate", _agent_slug(agent)))
        else:
            parts.append("Maintenance")
        parts.append(f"{stem}.md")
        return "/".join(parts)

    def _render_memory(
        self,
        title: str,
        content: str,
        memory: dict[str, Any],
        agent: str | None,
    ) -> str:
        date = self._now()[:10]
        tags: list[str] = ["ai-memory"]
        if agent:
            tags.append(_agent_slug(agent))
        else:
            tags.append("maintenance")
        raw_tags = memory.get("tags")
        if isinstance(raw_tags, list):
            for tag in cast(list[Any], raw_tags):
                if isinstance(tag, str) and tag and tag not in tags:
                    tags.append(_slugify(tag))
        frontmatter: dict[str, Any] = {
            "type": "ai-memory",
            "status": "active",
            "tags": tags[:8],
            "created": date,
            "updated": date,
            "summary": title[:300],
        }
        body = f"# {title}\n\n{content}\n"
        return f"---\n{_render_yaml(frontmatter)}---\n\n{body}"


def _first_line(content: str) -> str:
    for line in content.splitlines():
        stripped = line.strip()
        if stripped:
            return stripped[:300]
    return ""


__all__ = [
    "MaintenanceChange",
    "MaintenanceLLM",
    "MaintenanceLLMClient",
    "MaintenanceLLMError",
    "MaintenanceNotConfiguredError",
    "MaintenanceReport",
    "MaintenanceService",
    "build_maintenance_llm",
]
