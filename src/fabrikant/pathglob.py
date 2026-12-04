"""Repo-relative path globs as used by spec keys (relay ``allowed_paths``, git ``approval_paths``).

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
