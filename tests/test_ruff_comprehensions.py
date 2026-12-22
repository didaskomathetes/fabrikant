"""Lint gate: flake8-comprehensions (C4) selected (#906)."""

from __future__ import annotations

import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PYPROJECT = ROOT / "pyproject.toml"


def test_c4_selected():
    with open(PYPROJECT, "rb") as f:
        lint = tomllib.load(f)["tool"]["ruff"]["lint"]
    assert "C4" in lint["select"]
