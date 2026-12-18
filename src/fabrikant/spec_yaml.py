"""Strict YAML loading for specs, loop templates and project files.

PyYAML's ``safe_load`` silently keeps the LAST value of a duplicated mapping
key, so a spec that defines the same loop name twice under ``loops:`` would
validate as OK while dropping the earlier definition — with all its steps.
:func:`load_yaml` is the one loader for every spec, loop template and project
file read: a ``yaml.SafeLoader`` subclass whose mapping constructor raises
:class:`DuplicateKeyError` on a repeated key, naming the key and both line
numbers (1-based, first and repeated occurrence)."""

from __future__ import annotations

from typing import Any

import yaml

from .i18n import t


class DuplicateKeyError(ValueError):
    """A mapping key occurred more than once in one YAML document.

    The message names the key and the line numbers of the first and the
    repeated occurrence. Subclasses :class:`ValueError`, so every existing
    ``except ValueError`` around spec loading keeps working."""


def _construct_mapping(loader: yaml.SafeLoader, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
    """Like the ``SafeLoader`` mapping constructor, but a repeated key raises :class:`DuplicateKeyError`."""
    loader.flatten_mapping(node)
    mapping: dict[Any, Any] = {}
    first_lines: dict[Any, int] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        value = loader.construct_object(value_node, deep=deep)
        if key in first_lines:
            raise DuplicateKeyError(
                t("spec_yaml.duplicate_key", key=key, first=first_lines[key], line=key_node.start_mark.line + 1)
            )
        first_lines[key] = key_node.start_mark.line + 1
        mapping[key] = value
    return mapping


class _StrictSafeLoader(yaml.SafeLoader):
    """``SafeLoader`` that rejects duplicate mapping keys (see the module docstring)."""


_StrictSafeLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_mapping)


def load_yaml(text: str) -> object:
    """Parse one YAML document from ``text``; a duplicate mapping key → :class:`DuplicateKeyError`.

    Same result as ``yaml.safe_load`` for documents without repeated keys."""
    loader = _StrictSafeLoader(text)
    try:
        return loader.get_single_data()
    finally:
        loader.dispose()
