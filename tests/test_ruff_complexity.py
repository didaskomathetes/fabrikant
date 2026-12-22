"""Lint gate: mccabe complexity (C90) at threshold 20 (#904)."""

from __future__ import annotations

import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
PYPROJECT = ROOT / "pyproject.toml"


def _ruff_config() -> dict:
    with open(PYPROJECT, "rb") as f:
        return tomllib.load(f)["tool"]["ruff"]


def test_c90_selected_and_threshold_configured():
    lint = _ruff_config()["lint"]
    assert "C90" in lint["select"]
    assert lint["mccabe"]["max-complexity"] == 20


def _complex_function(name: str, branches: int) -> str:
    """A function with cyclomatic complexity 1 + `branches` (each `if` adds one)."""
    body = "\n".join(f"    if x == {i}:\n        x += 1" for i in range(branches))
    return f"def {name}(x):\n{body}\n    return x\n"


@pytest.mark.skipif(shutil.which("ruff") is None, reason="ruff not installed")
def test_ruff_reports_above_threshold_only(tmp_path):
    config = tmp_path / "ruff.toml"
    config.write_text('[lint]\nselect = ["C90"]\n[lint.mccabe]\nmax-complexity = 20\n')
    source = tmp_path / "sample.py"
    source.write_text(_complex_function("at_limit", 19) + "\n\n" + _complex_function("too_complex", 20))
    result = subprocess.run(
        ["ruff", "check", "--no-cache", "--config", str(config), str(source)],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1
    output = result.stdout + result.stderr
    assert "C901" in output
    assert "too_complex" in output
    assert "at_limit" not in output


@pytest.mark.skipif(shutil.which("ruff") is None, reason="ruff not installed")
def test_noqa_on_function_does_not_exempt_other_functions(tmp_path):
    config = tmp_path / "ruff.toml"
    config.write_text('[lint]\nselect = ["C90"]\n[lint.mccabe]\nmax-complexity = 20\n')
    source = tmp_path / "sample.py"
    source.write_text(
        _complex_function("excepted", 20).replace(
            "def excepted(x):", "def excepted(x):  # noqa: C901 - pre-existing (#904)"
        )
        + "\n\n"
        + _complex_function("still_checked", 20)
    )
    result = subprocess.run(
        ["ruff", "check", "--no-cache", "--config", str(config), str(source)],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1
    output = result.stdout + result.stderr
    assert "still_checked" in output
    assert "excepted" not in output
