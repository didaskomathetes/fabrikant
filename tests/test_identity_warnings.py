"""Validation error for `github_identity` tokens that an agent or a sandboxed step can read (0.3.0).

Since 0.3.0 (ADR 0054 amendment) a step with `github_identity` on an agent or
sandboxed shell step is a validation error unless it opts in with
`allow_agent_token: true`. The old warning is gone; the check is now in
`_validate_step_common`.
"""

from __future__ import annotations

import pytest
import yaml

from fabrikant import cli, specs
from fabrikant.i18n import t

AGENT = {"type": "agent", "prompt": "x", "github_identity": "dev"}
AGENT_OPTIN = {"type": "agent", "prompt": "x", "github_identity": "dev", "allow_agent_token": True}
SANDBOXED = {"type": "shell", "cmd": "true", "sandboxed": True, "github_identity": "reviewer"}
SANDBOXED_OPTIN = {
    "type": "shell",
    "cmd": "true",
    "sandboxed": True,
    "github_identity": "reviewer",
    "allow_agent_token": True,
}
QUIET = [
    {"type": "agent", "prompt": "x"},
    {"type": "shell", "cmd": "true", "github_identity": "dev"},
    {"type": "shell", "cmd": "true", "sandboxed": False, "github_identity": "dev"},
    {"type": "shell", "cmd": "true", "sandboxed": True},
]


def _spec(root, *steps):
    return {"name": "p", "root": str(root), "loops": {"l": {"steps": list(steps)}}}


def _error(where):
    return t("specs.github_identity_requires_opt_in", where=where)


def test_identity_warnings_no_longer_includes_github_identity(tmp_path):
    """The github_identity warning is a validation error since 0.3.0; identity_warnings
    only carries the deprecated `protected` key and push-branch template warnings."""
    verify = {"type": "verify", "checks": [QUIET[0], SANDBOXED]}
    spec = _spec(tmp_path, AGENT, *QUIET, SANDBOXED, verify)
    # No github_identity warnings — they are errors now, not warnings.
    assert specs.identity_warnings(spec) == []


def test_malformed_loops_are_ignored():
    assert specs.identity_warnings({"loops": {"a": None, "b": {"steps": "x"}, "c": {"steps": [1]}}}) == []


def test_validate_fails_for_agent_without_optin(tmp_path, capsys):
    path = tmp_path / "p.fabrikant.yaml"
    path.write_text(yaml.safe_dump(_spec(tmp_path, AGENT)), encoding="utf-8")
    args = type("A", (), {"specs": [str(path)], "offline": True})()
    with pytest.raises(SystemExit) as exit_info:
        cli.cmd_validate(args)
    assert exit_info.value.code != 0
    out = capsys.readouterr().out
    assert _error("loop l step 0") in out


def test_validate_succeeds_for_agent_with_optin(tmp_path, capsys):
    path = tmp_path / "p.fabrikant.yaml"
    path.write_text(yaml.safe_dump(_spec(tmp_path, AGENT_OPTIN)), encoding="utf-8")
    args = type("A", (), {"specs": [str(path)], "offline": True})()
    with pytest.raises(SystemExit) as exit_info:
        cli.cmd_validate(args)
    assert exit_info.value.code == 0
    assert "allow_agent_token" not in capsys.readouterr().out  # no error mentioned


def test_validate_fails_for_sandboxed_shell_without_optin(tmp_path, capsys):
    path = tmp_path / "p.fabrikant.yaml"
    path.write_text(yaml.safe_dump(_spec(tmp_path, SANDBOXED)), encoding="utf-8")
    args = type("A", (), {"specs": [str(path)], "offline": True})()
    with pytest.raises(SystemExit) as exit_info:
        cli.cmd_validate(args)
    assert exit_info.value.code != 0
    assert _error("loop l step 0") in capsys.readouterr().out


def test_validate_succeeds_for_sandboxed_shell_with_optin(tmp_path, capsys):
    path = tmp_path / "p.fabrikant.yaml"
    path.write_text(yaml.safe_dump(_spec(tmp_path, SANDBOXED_OPTIN)), encoding="utf-8")
    args = type("A", (), {"specs": [str(path)], "offline": True})()
    with pytest.raises(SystemExit) as exit_info:
        cli.cmd_validate(args)
    assert exit_info.value.code == 0


def test_non_sandboxed_shell_with_github_identity_is_fine(tmp_path, capsys):
    """A non-sandboxed shell step with github_identity does not need the opt-in
    (the token is not readable by arbitrary code)."""
    step = {"type": "shell", "cmd": "true", "github_identity": "dev"}
    path = tmp_path / "p.fabrikant.yaml"
    path.write_text(yaml.safe_dump(_spec(tmp_path, step)), encoding="utf-8")
    args = type("A", (), {"specs": [str(path)], "offline": True})()
    with pytest.raises(SystemExit) as exit_info:
        cli.cmd_validate(args)
    assert exit_info.value.code == 0


def test_allow_agent_token_must_be_boolean(tmp_path, capsys):
    step = {"type": "agent", "prompt": "x", "github_identity": "dev", "allow_agent_token": "yes"}
    path = tmp_path / "p.fabrikant.yaml"
    path.write_text(yaml.safe_dump(_spec(tmp_path, step)), encoding="utf-8")
    args = type("A", (), {"specs": [str(path)], "offline": True})()
    with pytest.raises(SystemExit) as exit_info:
        cli.cmd_validate(args)
    assert exit_info.value.code != 0
    assert "allow_agent_token" in capsys.readouterr().out


def test_both_catalogs_name_the_remedies():
    from fabrikant.messages import de, en

    key = "specs.github_identity_requires_opt_in"
    assert "allow_agent_token" in en.MESSAGES[key]
    assert "allow_agent_token" in de.MESSAGES[key]
