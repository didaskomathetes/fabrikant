#!/usr/bin/env python3
"""Compatibility shim: the helper lives in the package, ``src/fabrikant/scripts/pr-status.py``.

Keeps ``scripts/pr-status.py`` and ``{fabrikant_home}/scripts/pr-status.py`` working for existing specs and
prompts. It locates the real script relative to its own file (not via ``import fabrikant``), so it runs with
any ``python3`` and always uses the copy of the same checkout. The packaged script needs the package's Python
(``requires-python``); started with an older ``python3`` (e.g. macOS's system Python 3.9), the shim runs it
with the checkout's ``.venv`` interpreter instead. This file itself must stay parseable by old Pythons.
New specs use ``{fabrikant_scripts}/pr-status.py``.
"""

import os
import runpy
import sys
from pathlib import Path

CHECKOUT = Path(__file__).resolve().parents[1]
PACKAGED_SCRIPT = CHECKOUT / "src" / "fabrikant" / "scripts" / "pr-status.py"
MIN_PYTHON = (3, 11)  # pyproject.toml requires-python
EX_CONFIG = 78  # environment error (ADR 0035)


def checkout_python():
    """The checkout's virtualenv interpreter, or None."""
    for name in ("python3", "python"):
        candidate = CHECKOUT / ".venv" / "bin" / name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    return None


def main(argv, version_info=sys.version_info):
    """Run the packaged script with ``argv``: in this interpreter if it is new enough, else in the checkout's."""
    if tuple(version_info[:2]) >= MIN_PYTHON:
        runpy.run_path(str(PACKAGED_SCRIPT), run_name="__main__")
        return
    python = checkout_python()
    if python is None:
        need = ".".join(map(str, MIN_PYTHON))
        sys.stderr.write(
            f"pr-status.py needs Python {need}+ (this is {version_info[0]}.{version_info[1]}) and {CHECKOUT} has no "
            ".venv: run `uv sync` there or call {fabrikant_scripts}/pr-status.py with a newer python3\n"
        )
        sys.exit(EX_CONFIG)
    os.execv(str(python), [str(python), str(PACKAGED_SCRIPT), *argv])


if __name__ == "__main__":
    main(sys.argv[1:])
