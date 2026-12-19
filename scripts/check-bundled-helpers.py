#!/usr/bin/env python3
"""Check that every helper script a bundled template runs ships with the installed ``fabrikant`` package.

Used by ``scripts/smoke-wheel.sh`` (against the built wheel, with ``python -I``) and by the test suite
(against the checkout): the one place that knows how templates refer to helper scripts.
"""

from __future__ import annotations

import re
import subprocess
import sys
from collections.abc import Iterable
from pathlib import Path

from fabrikant import config

RUNNERS = {".py": sys.executable, ".sh": "bash"}
PACKAGED_REF = re.compile(r"\{fabrikant_scripts\}/([\w./-]+)")
# `scripts/…` of a checkout, either `{fabrikant_home}/scripts/x.py` or a bare relative `scripts/x.py` (the
# lookbehind skips `{fabrikant_scripts}/…` and longer paths): it does not exist next to an installed wheel.
CHECKOUT_REF = re.compile(r"(?:\{fabrikant_home\}/|(?<![\w./}-]))scripts/[\w-]+\.(?:py|sh)")


def bundled_templates() -> list[Path]:
    """The template files shipped inside the package."""
    return sorted((config.PACKAGE_DIR / "templates").glob(f"*{config.TEMPLATE_SUFFIX}"))


def referenced_helpers(templates: Iterable[Path]) -> set[str]:
    """Names of the packaged helpers the templates run (comment lines are ignored).

    Raises ``ValueError`` if a template uses a checkout's ``scripts/`` path, or if no template references
    a helper at all (the check would test nothing).
    """
    referenced: set[str] = set()
    for template in templates:
        lines = template.read_text(encoding="utf-8").splitlines()
        code = "\n".join(line for line in lines if not line.lstrip().startswith("#"))
        if CHECKOUT_REF.search(code):
            raise ValueError(f"{template.name}: use {{fabrikant_scripts}}/..., a checkout's scripts/ is not shipped")
        referenced.update(PACKAGED_REF.findall(code))
    if not referenced:
        raise ValueError("no bundled template references {fabrikant_scripts}: this check tests nothing")
    return referenced


def main() -> None:
    """Run ``--help`` on every referenced helper of the installed package."""
    try:
        names = referenced_helpers(bundled_templates())
    except ValueError as exc:
        sys.exit(str(exc))
    for name in sorted(names):
        script = config.shipped_scripts_dir() / name
        if not script.is_file():
            sys.exit(f"{name}: referenced by a bundled template but not installed ({script})")
        runner = RUNNERS.get(script.suffix)
        if runner is None:
            sys.exit(f"{name}: no runner for {script.suffix!r} helpers (add it to RUNNERS)")
        subprocess.run([runner, str(script), "--help"], check=True, stdout=subprocess.DEVNULL)
        print(f"helper script OK: {name}")


if __name__ == "__main__":
    main()
