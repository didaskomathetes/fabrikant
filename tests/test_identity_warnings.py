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


# ── GitLab identity warnings (ADR 0062 amendment 2026-12-24) ──

BUILDER_VAR = "FABRIKANT_GITLAB_BUILDER_TOKEN"
REVIEWER_VAR = "FABRIKANT_GITLAB_REVIEWER_TOKEN"
GENERAL_VAR = "FABRIKANT_GITLAB_TOKEN"
BUILDER_SECRET = "glpat-builder-secret-never-print"
REVIEWER_SECRET = "glpat-reviewer-secret-never-print"
GENERAL_SECRET = "glpat-general-secret-never-print"


def _clear_gitlab_tokens(monkeypatch):
    for key in (BUILDER_VAR, REVIEWER_VAR, GENERAL_VAR):
        monkeypatch.delenv(key, raising=False)


def _gitlab_spec(root, *steps):
    spec = _spec(root, *steps)
    spec["hosting"] = "gitlab"
    return spec


@pytest.mark.parametrize(
    ("present_var", "present_secret", "missing_var", "missing_role"),
    [
        (BUILDER_VAR, BUILDER_SECRET, REVIEWER_VAR, "reviewer"),
        (REVIEWER_VAR, REVIEWER_SECRET, BUILDER_VAR, "dev"),
    ],
)
def test_gitlab_one_role_token_warns_about_the_missing_role(
    tmp_path, monkeypatch, present_var, present_secret, missing_var, missing_role
):
    _clear_gitlab_tokens(monkeypatch)
    monkeypatch.setenv(present_var, present_secret)
    spec = _gitlab_spec(tmp_path)
    warnings = specs.identity_warnings(spec)
    expected = t("specs.gitlab_role_token_fallback_warning", role=missing_role, missing=missing_var)
    assert warnings == [expected]
    assert missing_var in warnings[0]
    assert present_secret not in warnings[0]


def test_gitlab_no_role_token_warns_nothing(tmp_path, monkeypatch):
    _clear_gitlab_tokens(monkeypatch)
    assert specs.identity_warnings(_gitlab_spec(tmp_path)) == []


def test_gitlab_both_role_tokens_warn_nothing(tmp_path, monkeypatch):
    _clear_gitlab_tokens(monkeypatch)
    monkeypatch.setenv(BUILDER_VAR, BUILDER_SECRET)
    monkeypatch.setenv(REVIEWER_VAR, REVIEWER_SECRET)
    assert specs.identity_warnings(_gitlab_spec(tmp_path)) == []


def test_gitlab_sandboxed_identity_opt_in_warns_once_per_step(tmp_path, monkeypatch):
    _clear_gitlab_tokens(monkeypatch)
    non_sandboxed_optin = {
        "type": "shell",
        "cmd": "true",
        "sandboxed": False,
        "github_identity": "dev",
        "allow_agent_token": True,
    }
    verify = {"type": "verify", "checks": [AGENT_OPTIN]}
    spec = _gitlab_spec(
        tmp_path,
        AGENT_OPTIN,
        SANDBOXED_OPTIN,
        *QUIET,
        non_sandboxed_optin,
        verify,
    )
    warnings = specs.identity_warnings(spec)
    assert warnings == [
        t("specs.gitlab_sandbox_static_token_warning", where="loop l step 0"),
        t("specs.gitlab_sandbox_static_token_warning", where="loop l step 1"),
        t("specs.gitlab_sandbox_static_token_warning", where="loop l step 7: verify-Check 0"),
    ]


def test_github_project_gets_no_gitlab_identity_warnings(tmp_path, monkeypatch):
    _clear_gitlab_tokens(monkeypatch)
    monkeypatch.setenv(BUILDER_VAR, BUILDER_SECRET)
    spec = _spec(tmp_path, AGENT_OPTIN, SANDBOXED_OPTIN)
    warnings = specs.identity_warnings(spec)
    assert all("GitLab" not in w and "GITLAB" not in w for w in warnings)


def test_validate_gitlab_warnings_never_print_token_values(tmp_path, monkeypatch, capsys):
    _clear_gitlab_tokens(monkeypatch)
    monkeypatch.setenv(BUILDER_VAR, BUILDER_SECRET)
    monkeypatch.setenv(GENERAL_VAR, GENERAL_SECRET)
    spec = _gitlab_spec(tmp_path, SANDBOXED_OPTIN)
    path = tmp_path / "p.fabrikant.yaml"
    path.write_text(yaml.safe_dump(spec), encoding="utf-8")
    args = type("A", (), {"specs": [str(path)], "offline": True})()
    with pytest.raises(SystemExit) as exit_info:
        cli.cmd_validate(args)
    assert exit_info.value.code == 0
    out = capsys.readouterr().out
    assert REVIEWER_VAR in out  # names the missing role token
    assert t("specs.gitlab_sandbox_static_token_warning", where="loop l step 0") in out
    assert BUILDER_SECRET not in out
    assert GENERAL_SECRET not in out
    assert "GITHUB_REVIEWER_TOKEN" not in out
    assert "GITHUB_TOKEN" not in out
