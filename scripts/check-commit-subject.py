#!/usr/bin/env python3
"""Check that a commit subject or PR title follows Conventional Commits.

Usage: ``check-commit-subject.py "<subject>"``; without an argument the subject is read from ``PR_TITLE``.
Exit 1 with an explanation if it doesn't fit. CI runs it on PR titles, which become the squash commit on ``main``.
"""

from __future__ import annotations

import os
import re
import sys

# The version bump each type asks for is documented in CONTRIBUTING.md.
TYPES = ("feat", "fix", "perf", "docs", "test", "refactor", "build", "ci", "chore", "style", "revert")
SUBJECT = re.compile(rf"(?:{'|'.join(TYPES)})(?:\([a-z0-9][a-z0-9_./-]*\))?!?: \S.*")


def is_valid(subject: str) -> bool:
    """True for ``type(scope)!: description``; scope and ``!`` (breaking change) are optional."""
    return SUBJECT.fullmatch(subject) is not None


def main(argv: list[str], env: dict[str, str]) -> int:
    subject = argv[0] if argv else env.get("PR_TITLE", "")
    if is_valid(subject):
        return 0
    print(f"Not a Conventional Commits subject: {subject!r}", file=sys.stderr)
    print(f"Expected 'type(scope): description' with type one of: {', '.join(TYPES)}.", file=sys.stderr)
    print("Mark a breaking change with '!' before the colon. See CONTRIBUTING.md.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:], dict(os.environ)))
