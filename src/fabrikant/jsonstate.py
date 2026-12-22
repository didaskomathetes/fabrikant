"""Small JSON state files of the polling triggers (`state/…/<project>__<loop>.json`)."""

from __future__ import annotations

import json
from pathlib import Path


def load(path: Path) -> dict:
    """The stored mapping; a missing, unreadable or malformed file is empty."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save(path: Path, data: dict) -> None:
    """Replace the file atomically (no half-written state after a crash)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    tmp.replace(path)
