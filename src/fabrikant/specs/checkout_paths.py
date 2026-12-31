"""Warnings for spec paths that only exist in a source checkout, not in a container image.

Specs written against a checkout often use ``{fabrikant_home}/scripts/…`` for a helper script or
``{fabrikant_home}/.venv/…`` for the interpreter that can import fabrikant. In a container image
``{fabrikant_home}`` is the data volume and neither path exists. The portable variables are
``{fabrikant_scripts}`` and ``{fabrikant_python}``.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any

from ..i18n import t as _t

#: Checkout-only directories under ``{fabrikant_home}`` and the variable that replaces each of them.
_CHECKOUT_ONLY = {
    "scripts": ("{fabrikant_scripts}", re.compile(r"\{fabrikant_home\}/scripts(?![A-Za-z0-9_.-])")),
    ".venv": ("{fabrikant_python}", re.compile(r"\{fabrikant_home\}/\.venv(?![A-Za-z0-9_.-])")),
}


def checkout_path_warnings(spec: dict) -> list[str]:
    """Warn about checkout-only ``{fabrikant_home}/scripts`` and ``{fabrikant_home}/.venv`` references.

    Warnings only, never validation errors: a checkout deployment still resolves these paths.
    Each warning names the field (for example ``loop build step 1 cmd``) and the portable variable."""
    found: list[str] = []
    for where, text in _walk_strings(spec, ()):
        for kind, (replacement, pattern) in _CHECKOUT_ONLY.items():
            if not pattern.search(text):
                continue
            found.append(
                _t(
                    "specs.checkout_only_path_warning",
                    where=where,
                    path=f"{{fabrikant_home}}/{kind}",
                    replacement=replacement,
                )
            )
    return found


def _walk_strings(value: Any, path: tuple[str | int, ...]) -> Iterator[tuple[str, str]]:
    """Every user-visible string in ``value`` with a readable location, skipping internal ``_`` keys."""
    if isinstance(value, str):
        yield _location(path), value
        return
    if isinstance(value, dict):
        for key, child in value.items():
            if isinstance(key, str) and key.startswith("_"):
                continue  # loader metadata such as _path and _error, not spec content
            yield from _walk_strings(child, (*path, key))
    elif isinstance(value, list):
        for index, child in enumerate(value):
            yield from _walk_strings(child, (*path, index))


def _location(path: tuple[str | int, ...]) -> str:
    """Render a path tuple as ``loop <name> step <i> <field>`` (or dotted for the rest of the spec)."""
    if len(path) >= 4 and path[0] == "loops" and path[2] in ("steps", "triggers") and isinstance(path[3], int):
        kind = "step" if path[2] == "steps" else "trigger"
        base = f"loop {path[1]} {kind} {path[3]}"
        rest = ".".join(str(part) for part in path[4:])
        return f"{base} {rest}".strip()
    return ".".join(str(part) for part in path)
