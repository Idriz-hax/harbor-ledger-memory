# Author: Idriz Haxhimolla — https://github.com/Idriz-hax
"""Hermes profile setup without touching profile secrets."""

import json
import os
import tempfile
from importlib.resources import files
from pathlib import Path
from typing import Any, cast


def setup(*, hermes_home: Path | None = None) -> Path:
    home = hermes_home or Path(os.environ.get("HERMES_HOME", Path.home() / ".hermes"))
    home = home.expanduser().resolve()
    plugin = (home / "plugins" / "hlm").resolve()
    if not plugin.is_relative_to(home):
        raise ValueError("Hermes plugin path escapes selected profile")
    plugin.mkdir(mode=0o700, parents=True, exist_ok=True)
    source = files("harbor_ledger_memory").joinpath("hermes", "hlm")
    if not (source / "__init__.py").is_file():
        source = Path(__file__).resolve().parents[4] / "integrations" / "hermes" / "hlm"
    for name in ("__init__.py", "client.py", "config_schema.py", "plugin.yaml"):
        src = source / name
        if not src.is_file():
            raise FileNotFoundError(f"Hermes integration resource missing: {src}")
        target = plugin / name
        fd, temp = tempfile.mkstemp(dir=plugin)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(src.read_bytes())
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, target)
        finally:
            if os.path.exists(temp):
                os.unlink(temp)
    config = plugin / "config.json"
    value: dict[str, Any] = {}
    if config.exists():
        parsed = json.loads(config.read_text(encoding="utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError(f"{config} must contain a JSON object")
        value = cast(dict[str, Any], parsed)
    value.setdefault("base_url", "http://127.0.0.1:8765")
    fd, temp = tempfile.mkstemp(dir=plugin)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, config)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)
    return config
