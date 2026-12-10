# Maintenance LLM (optional)

HLM can point at an OpenAI-compatible chat-completions endpoint and use it
for its own upkeep. The feature is **off by default**: with no configuration
nothing changes — no network calls, no new behaviour, no new CLI surface
errors. Configure it and two new operations become available:

- **tidy** — review a bounded set of catalog notes and propose merges of
  near-duplicates, tombstones of stale facts, and structural rewrites.
- **distill** — extract durable lessons/memories from a chat transcript or
  arbitrary text and file them as memory notes, optionally scoped to one
  agent under `AgentPrivate/<agent>/`.

## Configuration

Environment variables (mirroring the existing `HLM_*` conventions):

| Variable | Meaning | Default |
| --- | --- | --- |
| `HLM_MAINT_LLM_BASE_URL` | OpenAI-compatible base URL (e.g. `http://truenas:8080/v1`) | unset → feature disabled |
| `HLM_MAINT_LLM_MODEL` | Model name to request | unset → feature disabled |
| `HLM_MAINT_LLM_API_KEY` | Bearer token for the endpoint | unset (no `Authorization` header) |
| `HLM_MAINT_LLM_TIMEOUT_SECONDS` | Per-request timeout | `120` |
| `HLM_MAINT_LLM_MAX_TOKENS` | `max_tokens` for completions | `2048` |
| `HLM_MAINT_MAX_NOTES_PER_RUN` | Safety bound on notes reviewed per tidy run | `25` |

The same keys can be persisted in `~/.config/harbor-ledger-memory/config.toml`
under `[maintenance]` (`llm_base_url`, `llm_model`, `llm_api_key`,
`llm_timeout_seconds`, `llm_max_tokens`, `max_notes_per_run`). Environment
wins over TOML. The feature is enabled only when both base URL and model are
set; `GET /api/v1/settings` reports it under `maintenance` (the API key is
never echoed).

## Usage

### CLI

```sh
# Review up to 25 notes and report what would change (writes nothing).
hlm maintain --dry-run

# Real run: applies upkeep through the normal pipeline (first-party
# auto-write by default; deeper folder rules can pin folders to
# propose-write or read-only).
hlm maintain

# Distill lessons from inline text, scoped to an agent.
hlm distill "chat transcript or notes here" --agent merlin

# Distill from a file.
hlm distill transcript.txt --agent merlin --dry-run
```

Every run prints a bounded summary (`mode/reviewed/proposed/applied/denied/
skipped`) plus one line per change; `--json` emits the machine-readable
report. Writes go through the normal note pipeline: each change is a
`MemoryWriteProposal` (propose → approve/self-approve), except where the
folder policy is `auto-write`, which applies immediately.

### REST

```
POST /api/v1/maintenance/tidy     {"dry_run": bool, "max_notes": int?}
POST /api/v1/maintenance/distill  {"text": str, "agent": str?, "dry_run": bool, "max_notes": int?}
```

Both require a write-capable token (`require_any_write`). `409` when the
feature is not configured, `502` when the LLM call fails, `422` for empty
distill input.

### MCP

The `maintain` and `distill` tools are registered alongside the existing
tools; they return the same JSON report and a tool error when unconfigured.

## Safety properties

- **Bounded runs** — tidy reviews at most `max_notes_per_run` notes
  (`HLM_MAINT_MAX_NOTES_PER_RUN` or a per-request `max_notes`), and the LLM
  can only act on the notes it was shown; unknown paths and unknown action
  kinds are skipped.
- **Nothing bypasses the pipeline** — all vault writes are proposals via
  `VaultMutationService`, so admission checks, folder rules, and the
  approve queue all still apply. Denied writes are reported, not retried.
- **First-party access** — maintenance is a first-party HLM function and
  works on any folder the vault includes. On the system path (CLI and
  in-process; i.e. no explicit token policy), the service builds an
  internal access policy: the configured `folder_rules` plus a catch-all
  rule at `"."` granted `auto-write`. Explicit deeper folder rules still
  win by deepest match, so a folder pinned read-only (or propose-write)
  in the configuration keeps that behaviour and its writes are reported
  denied or queued accordingly. Token-scoped API/MCP calls are unaffected:
  they keep exactly the policy bound to the calling token.
- **Agent scoping** — `distill --agent X` files memories under
  `<index_root>/AgentPrivate/X/`. `AgentPrivate` is principal-gated: a
  system-path distill scoped to agent X carries principal `X` (together
  with `agent_private_enabled` from the configuration), so that run may
  write its own folder and the boundary creates missing agent folders on
  demand. An unscoped tidy carries no principal, so `AgentPrivate/` is
  neither reviewed nor reorganised — agents' private memory stays theirs.
  For token-scoped calls the existing policy decides: a token bound to
  principal `X` can write its own folder; other agents (and unbound
  tokens) are denied, and a denied missing parent blocks the write.
- **Embeddings preserved** — writes flow through the same scan/preserve
  path as every other mutation (the `e6c0af4` fix), so note vectors survive
  maintenance rewrites.
- **Auditability** — each run logs every proposed/applied/denied change and
  records the acting model in the proposal's `proposal_data`.

## Known limitations / open questions

- Tidy proposes one action per note per run (the first action the LLM
  returns for that path); richer multi-action plans are a possible follow-up.
- The LLM sees note titles + bodies of the sampled candidates only; there is
  no global corpus view, so cross-folder duplicate detection is limited to
  the sampled window.
- No automatic scheduling yet — runs are operator/agent-initiated. A cron
  hook (`hlm maintain` on a schedule) is a deliberate non-goal for now.