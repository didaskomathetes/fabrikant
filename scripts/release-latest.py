#!/usr/bin/env python3
"""Decide whether a release tag gets the Docker ``latest`` tag (issue #145).

Usage: ``git ls-remote --tags --refs origin 'v*' | release-latest.py vX.Y.Z`` prints ``true`` or ``false``.

``true`` only for a release (``vX.Y.Z``, no pre-release suffix) that is the highest release among the given tags
and itself: a patch of an older line (0.2.5 after 0.3.0) or a pre-release must not move ``latest`` back.
Tags are read one per line from stdin, bare (``v0.3.0``) or as ``git ls-remote`` lines (``<sha> refs/tags/v0.3.0``);
anything that is not a ``vX.Y.Z`` release (pre-releases, other tags) is ignored.
"""

from __future__ import annotations

import re
import sys
from collections.abc import Iterable

RELEASE = re.compile(r"v(\d+)\.(\d+)\.(\d+)")


def release_version(tag: str) -> tuple[int, int, int] | None:
    """``(X, Y, Z)`` for a ``vX.Y.Z`` tag, ``None`` for a pre-release or any other tag."""
    fields = tag.split()
    if not fields:
        return None
    match = RELEASE.fullmatch(fields[-1].removeprefix("refs/tags/"))
    return (int(match[1]), int(match[2]), int(match[3])) if match else None


def is_latest(tag: str, tags: Iterable[str]) -> bool:
    version = release_version(tag)
    if version is None:
        return False
    return all(other is None or other <= version for other in map(release_version, tags))


def main(argv: list[str], stdin: Iterable[str]) -> int:
    if len(argv) != 1:
        print("Usage: release-latest.py vX.Y.Z < tags", file=sys.stderr)
        return 2
    print("true" if is_latest(argv[0], stdin) else "false")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:], sys.stdin))
