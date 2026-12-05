"""Repo-relative path globs as used by spec keys (relay ``allowed_paths``, project ``protected_paths``).

``*`` and ``?`` follow :func:`fnmatch.fnmatchcase`, so ``*`` also crosses ``/`` (``.github/*.yml`` matches
``.github/workflows/ci.yml``); a pattern ending in ``/`` or ``/**`` matches the directory and everything below it.
Matching is case-sensitive, like git paths.
"""

from __future__ import annotations

import fnmatch
from collections.abc import Iterable


def matches(path: str, pattern: str) -> bool:
    """Path matches glob; `dir/` and `dir/**` match everything below."""
    stem = pattern.removesuffix("**").rstrip("/")
    if pattern.endswith(("/", "/**")):
        return path == stem or path.startswith(stem + "/")
    return fnmatch.fnmatchcase(path, pattern)


def matches_any(path: str, patterns: Iterable[str]) -> bool:
    """Whether ``path`` matches at least one of ``patterns``."""
    return any(matches(path, p) for p in patterns)


def covered(path: str, patterns: Iterable[str]) -> bool:
    """Whether ``path`` or one of its parent directories matches a glob of ``patterns``.

    The parents make a protecting rule fail closed: ``.github/workflows`` (no trailing ``/``) covers the files
    below it, as a human writing it means, not only a file of that name."""
    patterns = tuple(patterns)
    parts = path.split("/")
    return any(matches_any("/".join(parts[:i]), patterns) for i in range(len(parts), 0, -1))


def can_match(pattern: str) -> bool:
    """Whether ``pattern`` can match a git path at all.

    git paths are relative to the repository root: no leading ``/``, no ``.``/``..`` segments, ``/`` as the
    separator. A glob outside that form would protect nothing, silently."""
    segments = pattern.split("/")
    return bool(pattern.strip()) and not (
        pattern.startswith("/") or "\\" in pattern or any(s in (".", "..") for s in segments)
    )
