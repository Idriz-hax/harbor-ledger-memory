# HLM — Harbor Ledger Memory for Hermes

![Harbor Ledger Memory — a local-first memory graph connecting agent context routes](../../../docs/assets/harbor-ledger-memory.png)

**Self-hosted long-term memory for Hermes agents, built on your Markdown vault.**
Your notes stay Markdown. HLM indexes them, your agent recalls them automatically,
and everything the agent writes back is a *proposal* a human approves. No
third-party endpoints, no telemetry, no cloud dependency — your memory lives on
your machine, in files you own.

Works with an existing Markdown vault; [Obsidian](https://obsidian.md) is a
compatible vault app, not a requirement.

## What this plugin gives your agent

The plugin registers the **HLM memory provider** with Hermes:

- **Automatic recall.** Every turn, HLM retrieves relevant approved notes from
  your vault and injects them into the agent's context under a configurable
  character budget — the agent starts conversations already knowing your
  projects, decisions, and preferences.
- **On-demand memory tools.** The agent can search and read your notes while
  working:

  | Tool | What it does |
  | --- | --- |
  | `hlm_query` | Search approved shared memories (lexical + optional semantic) |
  | `hlm_get_note` | Read one full Markdown note |
  | `hlm_get_notes_batch` | Read up to 10 selected notes in one call |
  | `hlm_propose_write` | Propose a Markdown note for human review |
  | `hlm_propose_folder` | Propose a new folder for human review |
  | `hlm_pending_proposals` | List proposals awaiting approval |

- **Human-in-the-loop writes.** The agent never rewrites your vault directly.
  Writes and new folders land in an approval queue; you accept or reject them in
  the HLM web UI. Rejections are remembered, so the same proposal doesn't keep
  coming back.

## What HLM is

[Harbor Ledger Memory](https://github.com/Idriz-hax/harbor-ledger-memory) is a
local-first memory server for AI agents. It turns a directory of Markdown files
into a rebuildable memory index — your files stay authoritative, always.

The parts people come for:

- **Memory you can audit.** Every note is a Markdown file you own; the index is
  a disposable projection you can delete and rebuild. Retrieval returns sources,
  and retrieval quality is guarded by a committed evaluation gate (recall@k,
  MRR) — updates can't silently regress recall.
- **Hybrid retrieval.** Lexical search plus optional semantic similarity and
  knowledge-graph context linking related notes. Runs fully offline; the
  optional embedding model is the only download.
- **Human-approved writes.** Proposals land in an approval queue with version
  conflict detection; rejected duplicate pairs are remembered, so the same
  proposal never nags twice.
- **Self-tending memory.** A nightly consolidation pass proposes merges for
  duplicate notes and clusters related notes by tag — the vault gets cleaner
  while you sleep, with every change reviewable before it lands.
- **Encrypted secrets at rest.** Credentials stored in the vault are encrypted
  (AES-256-GCM) before they touch disk; the master key lives outside the vault.
- **Per-agent privacy.** Optional agent-private memory (off by default) with
  principal-bound tokens: agents share approved knowledge, but their private
  notes stay private. Folder-scoped tokens bound what each agent can read.
- **Multi-host friendly.** Run it on a home server, a NAS, or a laptop; agents
  connect over loopback or HTTPS. Case-insensitive filesystems and
  Syncthing-synced vaults are handled — no conflict storms from tag casing.
- **More than one host.** The same server backs Hermes (this plugin), any MCP
  client, and an OpenClaw plugin.

## Requirements

- Hermes **>= 0.22**
- A reachable HLM server — on your own machine (default
  `http://127.0.0.1:8765`) or remote over HTTPS
- An `HLM_TOKEN` for the profile running the plugin
- For the server itself: Python 3.12+ and [uv](https://docs.astral.sh/uv/)
  (no `sudo`, no system-wide changes)

## Quickstart

### 1. Install the plugin

```sh
hermes plugins install hlm
```

### 2. Run an HLM server

If you already run HLM, skip to step 3. Otherwise:

```sh
git clone https://github.com/Idriz-hax/harbor-ledger-memory.git
cd harbor-ledger-memory
./scripts/install.sh   # installs the `hlm` CLI and builds the web UI
hlm setup              # point it at your Markdown notes directory
hlm serve              # serves http://127.0.0.1:8765
```

Prefer installers? Grab a package from
[GitHub Releases](https://github.com/Idriz-hax/harbor-ledger-memory/releases).
Full server documentation: [the repository README](../../../README.md).

### 3. Connect Hermes to HLM

Create a token for the profile that should use the memory (in the HLM web UI or
with `hlm token`), then run the interactive setup and paste it when asked:

```sh
hermes memory setup    # choose HLM, set the server URL, provide HLM_TOKEN
```

The setup writes non-secret settings to `<hermes_home>/hlm/config.json` and the
token to the profile's secret store. Never put the token in a config file or
commit it.

### 4. Verify

```sh
hermes memory status
```

Then ask your agent something it should remember. If recall is wired up, the
context block appears in its memory context automatically.

## Configuration

Non-secret keys live in `<hermes_home>/hlm/config.json`:

| Key | Default | Meaning |
| --- | --- | --- |
| `base_url` | `http://127.0.0.1:8765` | HLM server URL. Plain HTTP is accepted for loopback hosts only; remote servers must use HTTPS. |
| `review_url` | `base_url` | URL shown alongside pending proposals. |
| `timeout_seconds` | `30` | Per-request timeout for HLM API calls. |
| `prefetch_char_budget` | `4000` | Maximum characters of memory context injected per turn; excess is truncated with an explicit notice. |

`HLM_TOKEN` is a profile-scoped Hermes secret, not a config key. Each Hermes
profile reads its own config and its own token, so different profiles can point
at different vaults or folder scopes.

## Security and privacy

- **Your server only.** Recall queries, note content, and proposals go to the
  base URL you configure — default loopback. No third-party endpoints, no
  telemetry, no analytics.
- **Transport rules.** Plain HTTP is accepted only for `localhost`/loopback;
  remote HLM must be HTTPS. The provider refuses HTTP redirects, so your
  Authorization header can't be forwarded to another host.
- **Least privilege.** Tokens are scoped to folders server-side. The plugin
  can only read and propose what its token allows.
- **Proposals, not edits.** The agent cannot mutate the vault directly; every
  write is reviewable before it lands.
- **Secrets stay secret.** The token is read through the Hermes profile secret
  scope, never from config, and never written to logs.

## Troubleshooting

- **"Hermes profile secret HLM_TOKEN is not configured"** — run
  `hermes memory setup` for that profile, or add the token to the profile's
  secret store manually.
- **Connection refused / timeouts** — check the server is running
  (`hlm serve`, or your service manager) and that `base_url` matches. Plain
  HTTP to a non-loopback host is rejected by design; use HTTPS.
- **401 / forbidden on queries** — the token is invalid, revoked, or not scoped
  to the folder you're querying. Recreate it with `hlm token` or in the HLM UI.
- **No recall in conversations** — confirm the provider is active with
  `hermes memory status`; only one external memory provider can be active at a
  time.
- **Empty results** — the vault may not be indexed yet. Re-scan from the HLM UI
  or CLI, and check the token's folder scope covers the notes you expect.

## Links

- Repository, issues, releases:
  <https://github.com/Idriz-hax/harbor-ledger-memory>
- Server documentation and CLI reference: [repository README](../../../README.md)
- Guided HLM setup and manual install: [Hermes integration guide](../README.md)
- List in the Hermes plugin catalog: `hermes plugins install hlm`

Keywords: agent memory · long-term memory · self-hosted memory · Markdown
knowledge base · Obsidian-compatible · RAG · retrieval · recall · context
injection · knowledge graph · human-approved writes · local-first AI.