"""CLI public surface: command callables, parser builder and entrypoint.

The implementation is split by responsibility across sibling modules:
:mod:`fabrikant.cli.common` (shared constants and presentation helpers),
:mod:`fabrikant.cli.runs` (run/replay/golden/eval/history commands),
:mod:`fabrikant.cli.decisions` (decision/approval/request commands),
:mod:`fabrikant.cli.memory` (memory/chat/alert commands),
:mod:`fabrikant.cli.system` (project/spec/service/user/fetch/egress commands)
and :mod:`fabrikant.cli.parser` (parser builder and main entrypoint).

This package keeps the former ``fabrikant.cli`` API: names are resolved from the split
modules, and rebinding an attribute here updates every split module holding that name, so
existing patch points stay live for the implementation.
"""

from __future__ import annotations

import sys
import types
from typing import Any

from . import common, decisions, memory, parser, runs, system

_SUBMODULES = (common, decisions, memory, parser, runs, system)


def __getattr__(name: str) -> Any:
    """Resolve a former ``cli.py`` attribute from the split modules."""
    for module in _SUBMODULES:
        if name in module.__dict__:
            return module.__dict__[name]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


class _CliPackage(types.ModuleType):
    """Package module forwarding attribute rebinding to the split implementation modules.

    Callers and tests historically monkeypatched ``fabrikant.cli.<name>`` and expected the live
    implementation to see the patch. Setting an attribute on this package therefore updates the
    same attribute on every split module that defines or imports it.
    """

    def __setattr__(self, name: str, value: object) -> None:
        if not name.startswith("__"):
            for module in _SUBMODULES:
                if name in module.__dict__:
                    setattr(module, name, value)
        super().__setattr__(name, value)


sys.modules[__name__].__class__ = _CliPackage
