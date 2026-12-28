"""Small JSON state files of the polling triggers (`state/…/<project>__<loop>.json`)."""

from __future__ import annotations

import json
from pathlib import Path

from .atomicfile import write_atomic


def load(path: Path) -> dict:
    """The stored mapping; a missing, unreadable or malformed file is empty."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save(path: Path, data: dict) -> None:
    """Replace the file atomically (no half-written state after a crash)."""
    write_atomic(path, json.dumps(data))
