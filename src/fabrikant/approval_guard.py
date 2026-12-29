"""Client-side helpers for guarding irreversible approvals (#661).

The UI (``web/inbox.js``) mirrors :func:`is_irreversible` and :func:`sounds_like_rejection`; this module is the
authoritative version for the CLI and Python callers. The warning is advisory: it never changes a decision.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

#: Default name of a ``pr_merge`` step: marks requests that carry no ``irreversible`` field.
IRREVERSIBLE_STEP = "pr_merge"

#: Words that make an approval note sound like a rejection (English and German, case-insensitive).
_REJECTION_RE = re.compile(
    r"\b(?:reject(?:s|ed|ing|ion)?|ab(?:ge)?lehn\w*|lehn(?:e|en|t)\b[^.!?\n]{0,60}\bab|"
    r"(?:(?:don|can)['’]?t|do\s+not|(?:can)?not(?:\s+be)?|never)\s+(?:merged?|approved?)|"
    r"nicht\s+(?:mergen|gemerged|gemergt|freige(?:ge)?b\w*|genehmig\w*|zusammenführ\w*))\b",
    re.IGNORECASE,
)


def is_irreversible(data: Mapping[str, Any] | None) -> bool:
    """Whether an approval context describes an irreversible action (a merge or an explicit marker)."""
    if not isinstance(data, Mapping):
        return False
    return data.get("irreversible") is True or data.get("step") == IRREVERSIBLE_STEP


def action_text(data: Mapping[str, Any] | None) -> str:
    """A short human-readable name of the action being approved (merge action, else ``what`` / step)."""
    if not isinstance(data, Mapping):
        return ""
    for key in ("merge_action", "what", "step"):
        value = str(data.get(key) or "").strip()
        if value:
            return value
    return ""


def head_sha(data: Mapping[str, Any] | None) -> str:
    """The head SHA an approval is bound to (empty if the gate is not bound to one)."""
    if not isinstance(data, Mapping):
        return ""
    return str(data.get("head_sha") or "").strip()


def sounds_like_rejection(note: str | None) -> bool:
    """Whether an approval note contains a rejection word (English or German); advisory only."""
    return bool(note and _REJECTION_RE.search(note))
