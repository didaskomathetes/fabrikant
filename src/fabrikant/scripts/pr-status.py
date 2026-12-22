#!/usr/bin/env python3
"""pr-status CLI entrypoint; command usage and dispatch live in `_pr_status_cli`."""

from __future__ import annotations

import sys
import types
from pathlib import Path

try:
    from . import _pr_status_cli as _cli
    from . import _pr_status_common as _common
    from . import _pr_status_escalation as _escalation
    from . import _pr_status_gh as _gh
    from . import _pr_status_replies as _replies
    from . import _pr_status_review as _review
except ImportError:
    _dir = str(Path(__file__).resolve().parent)
    if _dir not in sys.path:
        sys.path.insert(0, _dir)
    import _pr_status_cli as _cli  # pyright: ignore[reportMissingImports]
    import _pr_status_common as _common  # pyright: ignore[reportMissingImports]
    import _pr_status_escalation as _escalation  # pyright: ignore[reportMissingImports]
    import _pr_status_gh as _gh  # pyright: ignore[reportMissingImports]
    import _pr_status_replies as _replies  # pyright: ignore[reportMissingImports]
    import _pr_status_review as _review  # pyright: ignore[reportMissingImports]

# Re-export every name of the focused modules so the loaded script keeps its public surface.
_SIBLING_MODULES = (_cli, _common, _escalation, _gh, _replies, _review)
for _module in _SIBLING_MODULES:
    for _name, _value in vars(_module).items():
        if not _name.startswith("__"):
            globals().setdefault(_name, _value)
del _module, _name, _value

# Explicit aliases used by the entrypoint (also helpful for type checkers).
GhError = _gh.GhError
EX_TEMPFAIL = _gh.EX_TEMPFAIL
main = _cli.main


class _ReExportModule(types.ModuleType):
    """Module whose attribute writes also reach the sibling module that owns the name (monkeypatches)."""

    def __setattr__(self, name: str, value: object) -> None:
        super().__setattr__(name, value)
        if name.startswith("__"):
            return
        for sibling in _SIBLING_MODULES:
            if name in vars(sibling):
                setattr(sibling, name, value)


def _entry() -> int:
    """CLI entry: a gh error that is still transient after all retries ends with EX_TEMPFAIL,
    so that fabrikant classifies it as `transient` (run retry) instead of `unknown`."""
    try:
        return main()
    except GhError as e:
        if not e.transient:
            raise
        print(f"pr-status: {e}", file=sys.stderr)
        return EX_TEMPFAIL


def _install_reexport_proxy() -> None:
    module = sys.modules.get(__name__)
    if module is not None and vars(module) is globals():
        module.__class__ = _ReExportModule


_install_reexport_proxy()

if __name__ == "__main__":
    sys.exit(_entry())
