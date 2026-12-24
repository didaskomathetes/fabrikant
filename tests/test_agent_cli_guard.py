"""The default guard against starting real agent CLIs in tests (#88)."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
from conftest import (
    AGENT_CLI_GUARD_EXIT_CODE,
    AGENT_CLIS,
    STUB_CLIS,
    STUB_DIR,
    agent_cli_guard_failure,
    install_agent_cli_guard,
    path_without,
)


def test_guard_wrappers_refuse_to_start_every_agent_cli(tmp_path):
    guard_dir = tmp_path / "guard"
    marker = install_agent_cli_guard(guard_dir)

    for program in AGENT_CLIS:
        result = subprocess.run([str(guard_dir / program)], capture_output=True, text=True)

        assert result.returncode == AGENT_CLI_GUARD_EXIT_CODE
        assert program in result.stderr
        assert "fabrikant test guard" in result.stderr

    assert marker.read_text().splitlines() == list(AGENT_CLIS)
    failure = agent_cli_guard_failure(marker)
    assert failure is not None
    for program in AGENT_CLIS:
        assert program in failure
    assert "mock the backend or use the agent_runtime fixture" in failure


def test_guard_is_active_by_default():
    for program in AGENT_CLIS:
        found = shutil.which(program)
        assert found is not None
        assert Path(found).parent.name == "_agent-cli-guard"


@pytest.mark.parametrize("content", [None, "", "\n\n"])
def test_guard_failure_is_none_without_attempts(tmp_path, content):
    marker = tmp_path / "attempted"
    if content is not None:
        marker.write_text(content)
    assert agent_cli_guard_failure(marker) is None


def test_guard_failure_deduplicates_and_sorts_program_names(tmp_path):
    marker = tmp_path / "attempted"
    marker.write_text("opencode\nclaude\nopencode\n")
    assert agent_cli_guard_failure(marker).startswith("real agent CLI would be started: claude, opencode ")


def test_stand_ins_win_and_isolated_paths_drop_the_guard(monkeypatch):
    """A test that prepends the stand-ins shadows the guard; isolated runtimes remove the guard with the host CLIs."""
    monkeypatch.setenv("PATH", f"{STUB_DIR}{os.pathsep}{os.environ['PATH']}")
    claude = shutil.which("claude")
    assert claude is not None
    assert Path(claude) == STUB_DIR / "claude"
    assert "_agent-cli-guard" not in path_without(STUB_CLIS).split(os.pathsep)
