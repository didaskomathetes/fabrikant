"""Containment check for paths built from names that come from outside (HTTP requests, run ids)."""

from __future__ import annotations

import os
from pathlib import Path


def path_below(root: Path, *parts: str) -> Path:
    """``root`` joined with ``parts``; :class:`ValueError` if the result is not below ``root``.

    Lexical only (symlinks are not resolved), so a valid result equals ``root.joinpath(*parts)``.
    Callers validate names first (e.g. ``runstore.valid_run_id``); this is the check next to the
    path itself, in the ``normpath`` + ``startswith`` form that static analysis recognises."""
    base = os.path.normpath(root)
    full = os.path.normpath(os.path.join(base, *parts))
    if not full.startswith(os.path.join(base, "")):
        raise ValueError(f"path leaves {base}: {full}")
    return Path(full)
