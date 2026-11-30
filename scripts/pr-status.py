#!/usr/bin/env python3
"""Compatibility shim: the helper lives in the package, ``src/fabrikant/scripts/pr-status.py``.

Keeps ``scripts/pr-status.py`` and ``{fabrikant_home}/scripts/pr-status.py`` working for existing specs and
prompts. It locates the real script relative to its own file (not via ``import fabrikant``), so it runs with
any ``python3`` and always uses the copy of the same checkout. New specs use
``{fabrikant_scripts}/pr-status.py``.
"""

import runpy
from pathlib import Path

PACKAGED_SCRIPT = Path(__file__).resolve().parents[1] / "src" / "fabrikant" / "scripts" / "pr-status.py"

if __name__ == "__main__":
    runpy.run_path(str(PACKAGED_SCRIPT), run_name="__main__")
