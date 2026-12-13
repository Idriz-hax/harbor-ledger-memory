# Hermes HLM memory provider

Supported Hermes release: **v0.22.6** (the plugin manifest declares `requires_hermes: >=0.22`; newer releases are not verified here). The host supports user-directory providers in `$HERMES_HOME/plugins/<name>/`; this integration deliberately does not use an unverified Python entry point. It uses Hermes profile-scoped `get_secret("HLM_TOKEN")` and the stdlib HTTP client only.

## Install

### Plugin catalog (recommended)

The repository ships a Hermes plugin manifest (`plugin.yaml`), a `register()`
entrypoint, and a declarative config panel (`hlm/config_schema.py`). Install
from the Hermes plugin catalog:

```sh
hermes plugins install hlm
```

Then run `hermes memory setup` (or open the dashboard memory panel) to set the
HLM server URL and provide a profile-scoped `HLM_TOKEN`. The panel writes
non-secret settings to `<HERMES_HOME>/hlm/config.json` and the token to the
profile's secret store.

### Guided HLM setup

For guided setup, enable MCP in `hlm setup`, choose Hermes, then provide a token
name and at least one folder to scope its read access. Setup installs the
provider files and configures the profile's `base_url`; you must add `HLM_TOKEN`
separately to that profile's Hermes secret store. HLM cannot create that host
secret, and the token value is never written to host config. Manage or revoke it
later with `hlm token` or the HLM UI. The manual steps below are for standalone
installation.

### Manual

From the HLM repository root, with Hermes installed and `HERMES_HOME` set to the
intended profile directory (defaults to `~/.hermes`):

```sh
HERMES_HOME="${HERMES_HOME:-$HOME/.hermes}"
mkdir -p "$HERMES_HOME/plugins/hlm"
cp integrations/hermes/hlm/*.py "$HERMES_HOME/plugins/hlm/"
```

Configure the profile's Hermes secret `HLM_TOKEN` (never put the value in config or logs). Create `$HERMES_HOME/plugins/hlm/config.json`:

```json
{
  "base_url": "http://127.0.0.1:8765"
}
```

Each profile reads its own config and Hermes secret scope. If `review_url` is omitted, pending proposal results link to that profile's configured `base_url` and include the instruction: “Open HLM and select Approvals in the navigation.” The default service URL is `http://127.0.0.1:8765`.

### Provider configuration keys

The provider reads `<HERMES_HOME>/hlm/config.json` first (written by
`hermes memory setup` / the dashboard) and falls back to the legacy
`<HERMES_HOME>/plugins/hlm/config.json` (written by `hlm setup` and manual
installs). Recognised keys:

| Key | Default | Meaning |
| --- | --- | --- |
| `base_url` | `http://127.0.0.1:8765` | HLM server base URL. Plain HTTP is accepted for loopback hosts only. |
| `review_url` | `base_url` | URL shown with pending proposals. |
| `timeout_seconds` | `30` | Per-request timeout for HLM API calls. |
| `prefetch_char_budget` | `4000` | Maximum characters of memory context injected per turn; excess is truncated with an explicit notice. |

`HLM_TOKEN` is a profile-scoped Hermes secret, never a config key.

Agent-private memory is an optional HLM server feature and is off by default.
When enabled with `HLM_AGENT_PRIVATE_ENABLED=true`, bind this profile's HLM
token to a stable principal using `hlm token create` or `hlm token update` and
`--agent-principal <lowercase-id>`. Use distinct principal-bound tokens for
profiles that must not read one another's private notes; shared notes remain
available to each token subject to its folder rules. The provider does not send
an agent ID in requests—the verified HLM token determines the principal. See
the HLM README's “Optional agent-private memory” section for the reserved path
and disable/re-enable behavior.

Use a locally running HLM service for local setups. Plain HTTP is accepted only for `localhost` and IP loopback addresses; remote HLM must use HTTPS. Base URLs containing user information, query strings, or fragments are rejected. The provider refuses HTTP redirects so an Authorization header cannot be forwarded to another host. For remote HLM, set `base_url` to its HTTPS URL and use the same profile-scoped token. That token grants only the read/proposal permissions assigned by HLM; provider writes are proposals, never direct vault mutation. Network/auth/API failures are surfaced as tool failures; the provider does not substitute Hermes' other long-term memory.

## Review and optional chat approval

The provider uses `POST /api/v1/queries`, `GET /api/v1/notes/content`, `POST /api/v1/notes/content/batch`, `POST /api/v1/agent/writes`, and summary-only paginated `GET /api/v1/agent/writes/pending` (`limit` defaults to 20, with optional `before_id`). Proposal JSON is capped at 512KiB, content at 64KiB UTF-8, paths at 4KiB UTF-8. The `hlm_get_notes_batch` tool sends 1–10 explicit paths and returns independent per-path results. Single and batch note reads return full, untruncated content without an application-level response byte cap; other JSON responses remain capped at 8MiB. `hlm_pending_proposals` includes the configured review URL and navigation instruction; HLM's web UI remains the safe fallback for all approval. The provider exposes no approval/rejection tools. Any optional gated chat resolution must go through host-gated routes, use the same `HLM_TOKEN` identity that created the proposals, and have HLM's `approve_own_proposals` enabled for that token; optional legacy MCP chat approval is separate from the bounded provider API.

The provider performs query-only prefetch and does not ingest conversation turns. Prefetch sends Hermes' query string unchanged to HLM. It does not infer or attach project/workspace context, and session identity does not widen HLM token scope. Hermes' selected HLM provider is the shared long-term memory source; configure the host not to treat a separate long-term store as a fallback authority. Host initialization/prefetch failures are handled as unavailable context by the pinned MemoryManager; direct provider calls still raise errors.

## Development

From the HLM repository root, run fast tests using host stubs:

```sh
uv run pytest integrations/hermes/tests -q
```

The host API test skips cleanly when Hermes v0.22.6 is not installed. v0.22.6 is
newer than the latest PyPI release (0.19.0) and its git wheel omits the
top-level `hermes_yaml` module, so run against a Hermes source checkout
(a git install keeps one at `$HERMES_HOME/hermes-agent`):

```sh
PYTHONPATH="$HOME/.hermes/hermes-agent" uv run --with ruamel.yaml \
  pytest integrations/hermes/tests -q
```

The second command runs against a read-only Hermes source checkout; tests create a temporary profile and never inspect or alter a live Hermes profile. Hermes is not a runtime dependency of the provider directory. Run `uv run ruff check integrations/hermes` and `uv run pyright integrations/hermes` for lint and type checks.
