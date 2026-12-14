"""Containment check for paths built from names that come from outside (HTTP requests, run ids)."""

from __future__ import annotations

import os
from pathlib import Path


def path_below(root: Path, *parts: str) -> Path:
    """Absolute path of ``root`` joined with ``parts``; :class:`ValueError` if it is not below ``root``.

    Lexical only: symlinks are not resolved. A relative ``root`` counts from the working directory.
    Callers validate names first (e.g. ``runstore.valid_run_id``); this is the check next to the
    path itself, in the ``abspath`` + ``startswith`` form that static analysis recognises."""
    base = os.path.abspath(root)
    full = os.path.abspath(os.path.join(base, *parts))
    if not full.startswith(os.path.join(base, "")):
        raise ValueError(f"path leaves {base}: {full}")
    return Path(full)


def real_path_below(root: Path, *parts: str) -> Path:
    """:func:`path_below`, and the path with symlinks resolved stays below the resolved ``root`` too.

    For paths that are written or read where a symlink inside ``root`` (a directory or the file itself) must not
    lead outside it; :class:`ValueError` otherwise. ``root`` itself may be a symlink (e.g. a mounted volume)."""
    full = path_below(root, *parts)
    if not full.resolve().is_relative_to(Path(root).resolve()):
        raise ValueError(f"path leaves {root} through a symlink: {full}")
    return full
