"""Warning for `github_identity` tokens that an agent or a sandboxed step can read."""

from __future__ import annotations

import logging

import pytest
import yaml

from fabrikant import cli, specs
from fabrikant.i18n import t

AGENT = {"type": "agent", "prompt": "x", "github_identity": "dev"}
SANDBOXED = {"type": "shell", "cmd": "true", "sandboxed": True, "github_identity": "reviewer"}
QUIET = [
    {"type": "agent", "prompt": "x"},
    {"type": "shell", "cmd": "true", "github_identity": "dev"},
    {"type": "shell", "cmd": "true", "sandboxed": False, "github_identity": "dev"},
    {"type": "shell", "cmd": "true", "sandboxed": True},
]


def _spec(root, *steps):
    return {"name": "p", "root": str(root), "loops": {"l": {"steps": list(steps)}}}


def _warning(where):
    return t("specs.github_identity_token_readable", where=where)


def test_warns_for_agent_and_sandboxed_shell_steps_only(tmp_path):
    verify = {"type": "verify", "checks": [QUIET[0], SANDBOXED]}
    spec = _spec(tmp_path, AGENT, *QUIET, SANDBOXED, verify)
    expected = ["loop l step 0", "loop l step 5", "loop l step 6: verify-Check 1"]
    assert specs.identity_warnings(spec) == [_warning(where) for where in expected]


def test_malformed_loops_are_ignored():
    assert specs.identity_warnings({"loops": {"a": None, "b": {"steps": "x"}, "c": {"steps": [1]}}}) == []


@pytest.fixture
def spec_file(tmp_path, monkeypatch):
    path = tmp_path / "p.fabrikant.yaml"
    path.write_text(yaml.safe_dump(_spec(tmp_path, AGENT)), encoding="utf-8")
    monkeypatch.setattr(specs.spec_sources, "spec_files", lambda: [path])
    monkeypatch.setattr(specs, "_logged_identity_warnings", set())
    return path


def test_validate_shows_the_warning_and_still_succeeds(spec_file, capsys):
    args = type("A", (), {"specs": [str(spec_file)], "offline": True})()
    with pytest.raises(SystemExit) as exit_info:
        cli.cmd_validate(args)
    assert exit_info.value.code == 0
    assert f"⚠ p: {_warning('loop l step 0')}" in capsys.readouterr().out


@pytest.mark.parametrize("load", [specs.load_projects, lambda: specs.load_project("p")], ids=["all", "one"])
def test_spec_load_logs_the_warning_once(spec_file, caplog, capsys, load):
    with caplog.at_level(logging.WARNING, logger=specs.__name__):
        load()
        load()
    assert [r.getMessage() for r in caplog.records] == [f"[fabrikant] p: {_warning('loop l step 0')}"]
    assert "github_identity" not in capsys.readouterr().out  # stdout stays clean (MCP protocol)


def test_both_catalogs_name_the_remedies():
    from fabrikant.messages import de, en

    key = "specs.github_identity_token_readable"
    assert "separate shell step" in en.MESSAGES[key] and "Shell-Step" in de.MESSAGES[key]
