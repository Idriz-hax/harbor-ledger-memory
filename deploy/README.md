# Deploying HLM on a host

This directory holds the reference configuration for running Harbor Ledger
Memory as a long-lived service on a machine. It exists because two
performance-critical choices live outside the Python package — in the systemd
unit and in `config.toml` — and a fresh host that starts from application
defaults silently regresses.

## Why this directory exists

Warm-query latency on the production host is **~76 ms**. The same code on a
default host measures **~461 ms**. The gap is two knobs that are easy to lose:

| Knob | Where it lives | Default it replaces | Effect if lost |
|---|---|---|---|
| `embedding_model = "sentence-transformers/all-MiniLM-L6-v2"` | `config.toml` | a larger embedding model | warm query ~76 ms → ~128 ms+ and slower encodes |
| `OMP_NUM_THREADS=2` | systemd unit | unset (or 1) | encode and query latency rise; backfill batches slow |

Both were measured and chosen on 2026-12-12 (see the Operations note in the
vault and `docs/embedding-benchmark.md`). Committing the reference values here
makes the deployment reproducible instead of tribal knowledge.

## Files

- `config.example.toml` — reference `config.toml`. Copy to
  `~/.config/harbor-ledger-memory/config.toml` and set `vault_path` (and the
  `[maintenance]` LLM endpoint) to your host's values.
- `hlm.service` — reference systemd **user** unit. Copy to
  `~/.config/systemd/user/hlm.service` and adjust `WorkingDirectory` and the
  `uv` path.

## Deploy

```sh
# 1. Config
mkdir -p ~/.config/harbor-ledger-memory
cp deploy/config.example.toml ~/.config/harbor-ledger-memory/config.toml
# edit vault_path + [maintenance].llm_base_url for this host

# 2. Service unit
mkdir -p ~/.config/systemd/user
cp deploy/hlm.service ~/.config/systemd/user/hlm.service
# edit WorkingDirectory + the uv path for this host

# 3. Enable
systemctl --user daemon-reload
systemctl --user enable --now hlm.service

# 4. Verify
curl -s http://127.0.0.1:8765/health
```

The service scans the vault before serving, then watches admitted Markdown
files. First boot on an unchanged vault is a few seconds; a cold embedding
cache adds time once.

## The offline flags

`HF_HUB_OFFLINE=1` and `TRANSFORMERS_OFFLINE=1` (in the unit) stop startup from
hanging on a HuggingFace fetch. The embedding model must be pre-cached in
`~/.cache/huggingface`; with the flags set, any network attempt fails fast
instead of blocking boot. Pre-cache it once while online:

```sh
uv run python -c "from sentence_transformers import SentenceTransformer; SentenceTransformer('sentence-transformers/all-MiniLM-L6-v2')"
```

## Changing the embedding model later

Embeddings are keyed per model, so a model switch is reversible without
re-embedding from scratch, but the vault re-embeds on the next scan. Re-run the
eval benchmark before committing to a change:

```sh
uv run python scripts/run_retrieval_benchmark.py --compare-baseline
```

A smaller model can win on quality and speed at once; the committed baseline
predates corpus drift and cannot settle a model choice on its own.