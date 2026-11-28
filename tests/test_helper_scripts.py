"""Packaged helper scripts (`{fabrikant_scripts}`): bundled templates only use shipped scripts, and the
older spellings (`scripts/…`, `{fabrikant_home}/scripts/…`) keep working."""

from __future__ import annotations

import re
import subprocess
import sys

import pytest
from helpers import SCRIPTS_DIR

from fabrikant import config, templates
from fabrikant.spec_sources import resolve_script_paths

SHIM = SCRIPTS_DIR / "pr-status.py"
PACKAGED = config.SCRIPTS_DIR / "pr-status.py"


def _run(script, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, str(script), *args], capture_output=True, text=True, check=False)


@pytest.mark.parametrize("args", [("--help",), ("escalation-check", "--help"), ()])
def test_checkout_shim_behaves_like_the_packaged_script(args):
    shim, packaged = _run(SHIM, *args), _run(PACKAGED, *args)
    assert (shim.returncode, shim.stdout, shim.stderr) == (packaged.returncode, packaged.stdout, packaged.stderr)


def test_bundled_templates_reference_only_packaged_scripts():
    referenced = set()
    for path in templates.template_files().values():
        text = path.read_text(encoding="utf-8")
        assert "{fabrikant_home}/scripts" not in text, path.name
        referenced.update(re.findall(r"\{fabrikant_scripts\}/([\w./-]+)", text))
    assert "pr-status.py" in referenced
    assert all((config.SCRIPTS_DIR / name).is_file() for name in referenced)


def test_relative_script_path_falls_back_to_the_packaged_script(monkeypatch, tmp_path):
    """Installed wheel: neither the spec nor FABRIKANT_HOME has scripts/, the package does."""
    monkeypatch.setattr(config, "FABRIKANT_HOME", tmp_path / "home")
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    cmd = resolve_script_paths("python3 scripts/pr-status.py threads 1", tmp_path / "x.fabrikant.yaml")
    assert cmd == f"python3 {PACKAGED} threads 1"


def test_substituted_packaged_path_is_not_rewritten(tmp_path):
    cmd = f'python3 "{config.SCRIPTS_DIR}/pr-status.py" --help'
    assert resolve_script_paths(cmd, tmp_path / "x.fabrikant.yaml") == cmd
