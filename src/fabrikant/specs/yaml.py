"""Strict YAML loading for specs, loop templates and project files.

PyYAML's ``safe_load`` silently keeps the LAST value of a duplicated mapping
key, so a spec that defines the same loop name twice under ``loops:`` would
validate as OK while dropping the earlier definition — with all its steps.
:func:`load_yaml` is the one loader for every spec, loop template and project
file read: a ``yaml.SafeLoader`` subclass whose mapping constructor raises
:class:`DuplicateKeyError` on a repeated key, naming the key and both line
numbers (1-based, first and repeated occurrence). Merge keys (``<<``) are not
duplicates: they are left to the standard ``SafeConstructor``, so a merge
override keeps the explicit value and ``<<: [*a, *b]`` keeps the earlier
source — exactly as with ``yaml.safe_load``."""

from __future__ import annotations

from collections.abc import Hashable
from typing import Any

import yaml

from ..i18n import t

# Syntactic keys ``flatten_mapping`` expands (merge) or re-tags (value): they are
# resolved by the standard constructor, not ordinary keys for the duplicate check.
_SYNTACTIC_TAGS = frozenset({"tag:yaml.org,2002:merge", "tag:yaml.org,2002:value"})


class DuplicateKeyError(ValueError):
    """A mapping key occurred more than once in one YAML document.

    The message names the key and the line numbers of the first and the
    repeated occurrence. Subclasses :class:`ValueError`, so every existing
    ``except ValueError`` around spec loading keeps working."""


def _construct_mapping(loader: yaml.SafeLoader, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
    """Like the ``SafeLoader`` mapping constructor, but a repeated own key raises :class:`DuplicateKeyError`.

    The duplicate check runs on the node's own key nodes BEFORE ``flatten_mapping``, so
    merge keys never look like duplicates; the mapping itself is then built by
    ``SafeConstructor.construct_mapping``, which keeps the merge semantics (an explicit key
    overrides the merged one, the earlier source wins in ``<<: [*a, *b]``). An unhashable
    key raises PyYAML's ``ConstructorError`` (a ``yaml.YAMLError``), as in the standard
    constructor, instead of a bare ``TypeError`` from the membership test."""
    first_lines: dict[Any, int] = {}
    for key_node, _ in node.value:
        if key_node.tag in _SYNTACTIC_TAGS:
            continue
        key = loader.construct_object(key_node, deep=deep)
        if not isinstance(key, Hashable):
            raise yaml.constructor.ConstructorError(
                "while constructing a mapping", node.start_mark, "found unhashable key", key_node.start_mark
            )
        if key in first_lines:
            raise DuplicateKeyError(
                t("spec_yaml.duplicate_key", key=key, first=first_lines[key], line=key_node.start_mark.line + 1)
            )
        first_lines[key] = key_node.start_mark.line + 1
    return yaml.constructor.SafeConstructor.construct_mapping(loader, node, deep=deep)


class _StrictSafeLoader(yaml.SafeLoader):
    """``SafeLoader`` that rejects duplicate mapping keys (see the module docstring)."""


_StrictSafeLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_mapping)


def load_yaml(text: str) -> Any:
    """Parse one YAML document from ``text``; a duplicate mapping key → :class:`DuplicateKeyError`.

    Same result as ``yaml.safe_load`` for documents without repeated keys."""
    loader = _StrictSafeLoader(text)
    try:
        return loader.get_single_data()
    finally:
        loader.dispose()
