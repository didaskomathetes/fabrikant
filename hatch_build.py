"""Hatch build hook: ship the repository's helper scripts inside the ``fabrikant`` package.

The scripts under the repository's ``scripts/`` are helper programs that loops run on the host or in the
agent container (``{fabrikant_scripts}`` / ``scripts/...`` references). Packaging them with the wheel
lets deployments update them with the fabrikant version instead of keeping hand-copied files in spec
directories (ADR 0107). Files already present in ``src/fabrikant/scripts`` win (``pr-status.py`` is
canonical there; the repository copy is a compatibility shim).

The hook only adds files to wheel builds; the sdist keeps the repository's ``scripts/`` directory so a
wheel built from the sdist gets the same files.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from hatchling.builders.hooks.plugin.interface import BuildHookInterface


class CustomBuildHook(BuildHookInterface):
    """Copy repository helper scripts into the wheel under ``fabrikant/scripts/``."""

    def initialize(self, version: str, build_data: dict[str, Any]) -> None:
        """Add every repository script not already packaged to the wheel include map."""
        if self.target_name != "wheel":
            return
        root = Path(self.root)
        source_dir = root / "scripts"
        packaged_dir = root / "src" / "fabrikant" / "scripts"
        if not source_dir.is_dir():
            return
        force_include = build_data.setdefault("force_include", {})
        targets = set(force_include.values())
        for path in sorted(source_dir.rglob("*")):
            if not path.is_file() or path.suffix == ".pyc" or "__pycache__" in path.parts:
                continue
            rel = path.relative_to(source_dir).as_posix()
            dest = f"fabrikant/scripts/{rel}"
            if dest in targets or (packaged_dir / rel).is_file():
                continue
            force_include[str(path)] = dest
            targets.add(dest)
