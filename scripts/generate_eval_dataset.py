#!/usr/bin/env python
"""Generate a labelled retrieval eval dataset from the HLM corpus.

Samples notes from the catalog, asks a local LLM to write one natural question
each note answers, and writes a JSONL dataset (query -> gold note path).  Gold
is the source note, so relevance is exact by construction -- no manual
labelling, no circularity.

PRIVACY: the dataset contains real note paths and questions from Hax's private
vault.  The default output lives under ~/.config/harbor-ledger-memory/evals/
(outside the git repo).  Do NOT commit a generated dataset to the public repo;
only the small synthetic fixture under tests/fixtures/ is committed.

The run is crash-safe: records are appended and flushed as they are generated,
and re-running skips notes already present (resumption by source_note).

Usage:
    .venv/bin/python scripts/generate_eval_dataset.py --limit 400
    .venv/bin/python scripts/generate_eval_dataset.py --limit 5   # smoke test
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import urllib.request
from pathlib import Path
from typing import Any

_HLM_DIR = Path.home() / ".config" / "harbor-ledger-memory"
DEFAULT_DB = str(_HLM_DIR / "data" / "memory.db")
DEFAULT_OUT = str(_HLM_DIR / "evals" / "dataset.jsonl")
DEFAULT_BASE_URL = "http://192.168.1.21:30068/v1/chat/completions"
DEFAULT_MODEL = "qwen-8b"

PROMPT_TEMPLATE = """\
You are building a search evaluation for a personal knowledge base. Below is one \
note. Write ONE natural question that a person or an AI agent would ask in order \
to FIND this specific note. The question must be answerable using this note, and \
must not copy or restate the note's title verbatim. Ask it the way someone would \
actually search or ask an assistant.

Note title: {title}

Note content:
{content}

Reply with ONLY the question itself -- no quotes, no preamble, no explanation."""


def load_notes(
    db_path: str, limit: int, min_content: int
) -> list[tuple[str, str, str, str | None]]:
    """Return (path, title, content, summary) for a random sample of usable notes."""
    connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        rows = connection.execute(
            "SELECT path, title, content, summary FROM notes "
            "WHERE length(content) >= ? AND path NOT LIKE '.trash/%' "
            "ORDER BY RANDOM() LIMIT ?",
            (min_content, limit),
        ).fetchall()
    finally:
        connection.close()
    return [(str(p), str(t or ""), str(c or ""), s) for (p, t, c, s) in rows]


def call_llm(messages: list[dict[str, str]], model: str, base_url: str) -> str:
    body = json.dumps(
        {
            "model": model,
            "messages": messages,
            "temperature": 0.8,
            "max_tokens": 500,
            "stream": False,
        }
    ).encode("utf-8")
    request = urllib.request.Request(
        base_url, data=body, headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(request, timeout=90) as response:
        data: dict[str, Any] = json.loads(response.read().decode("utf-8"))
    return str(data["choices"][0]["message"]["content"])


def clean_question(raw: str, title: str) -> str | None:
    """Normalise and sanity-check a generated question; None if unusable."""
    question = raw.strip().strip('"').strip("'").strip()
    # Drop a leading "Question:" label some models add.
    for prefix in ("Question:", "Q:"):
        if question.lower().startswith(prefix.lower()):
            question = question[len(prefix) :].strip()
    if len(question) < 8 or len(question) > 250:
        return None
    if question.lower() == (title or "").strip().lower():
        return None
    return question


def generate_question(
    title: str, content: str, model: str, base_url: str
) -> str | None:
    prompt = PROMPT_TEMPLATE.format(title=title or "(untitled)", content=content[:1200])
    messages = [
        {"role": "system", "content": "You write precise search-evaluation questions."},
        {"role": "user", "content": prompt},
    ]
    for _attempt in range(2):
        try:
            cleaned = clean_question(call_llm(messages, model, base_url), title)
        except Exception as error:  # noqa: BLE001 - a script may skip a flaky note
            print(f"  llm error: {error}", file=sys.stderr)
            continue
        if cleaned is not None:
            return cleaned
    return None


def record_to_json(query: str, gold_path: str, title: str) -> str:
    folder = gold_path.split("/")[0] if "/" in gold_path else ""
    return json.dumps(
        {
            "query": query,
            "gold_paths": [gold_path],
            "source_note": gold_path,
            "title": title,
            "folder": folder,
        },
        ensure_ascii=False,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default=DEFAULT_DB)
    parser.add_argument("--out", default=DEFAULT_OUT)
    parser.add_argument("--limit", type=int, default=400)
    parser.add_argument("--min-content", type=int, default=200)
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL)
    args = parser.parse_args()

    out_path = Path(args.out).expanduser()
    out_path.parent.mkdir(parents=True, exist_ok=True)

    notes = load_notes(args.db, args.limit, args.min_content)
    print(f"Sampled {len(notes)} candidate notes from {args.db}")

    done: set[str] = set()
    if out_path.exists():
        for line in out_path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                try:
                    done.add(str(json.loads(line).get("source_note")))
                except json.JSONDecodeError:
                    continue
        print(f"Resuming: {len(done)} records already in {out_path}")

    generated = skipped = 0
    with out_path.open("a", encoding="utf-8") as handle:
        for index, (path, title, content, _summary) in enumerate(notes, start=1):
            if path in done:
                skipped += 1
                continue
            question = generate_question(title, content, args.model, args.base_url)
            if question is None:
                skipped += 1
                print(f"  skip (no valid question): {path}", file=sys.stderr)
                continue
            handle.write(record_to_json(question, path, title) + "\n")
            handle.flush()
            generated += 1
            if generated % 25 == 0:
                print(f"  {generated} generated ({index}/{len(notes)} scanned)")

    print(f"DONE: {generated} generated, {skipped} skipped -> {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
