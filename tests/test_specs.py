"""Spec validation: all _validate_spec error branches + load_spec/load_projects edge cases.

Complementary to test_core.py (there: root expansion, verify checks). Here: the
remaining validation error paths, so every branch of _validate_spec is covered.
"""

import logging
import re

import pytest
from helpers import escalation_warnings

from fabrikant import config, specs
from fabrikant.backends import known_backends


def _valid_spec(root: str) -> dict:
    """Minimally valid spec (root must be an existing directory)."""
    return {
        "name": "p",
        "root": root,
        "loops": {
            "l1": {
                "steps": [{"type": "shell", "cmd": "echo hi"}],
            }
        },
    }


def _step(spec: dict, step: dict) -> dict:
    """Replace the only step of the only loop and return the spec."""
    spec["loops"]["l1"]["steps"] = [step]
    return spec


# ---------------------------------------------------------------- _validate_spec
def test_validate_ok(tmp_path):
    specs._validate_spec(_valid_spec(str(tmp_path)))  # no raise


def test_sandboxed_shell_requires_worktree(tmp_path):
    spec = _step(_valid_spec(str(tmp_path)), {"type": "shell", "cmd": "true", "sandboxed": True})
    spec["loops"]["l1"]["worktree"] = False
    with pytest.raises(ValueError, match="sandboxed shell"):
        specs._validate_spec(spec)


def test_validate_root_missing(tmp_path):
    with pytest.raises(ValueError, match="root"):
        specs._validate_spec(_valid_spec(str(tmp_path / "nope")))


def test_validate_no_loops(tmp_path):
    s = _valid_spec(str(tmp_path))
    s["loops"] = {}
    with pytest.raises(ValueError, match="loops"):
        specs._validate_spec(s)


def test_validate_loops_not_dict(tmp_path):
    s = _valid_spec(str(tmp_path))
    s["loops"] = ["x"]
    with pytest.raises(ValueError, match="loops"):
        specs._validate_spec(s)


def test_validate_loop_not_mapping(tmp_path):
    s = _valid_spec(str(tmp_path))
    s["loops"]["l1"] = "not-a-dict"
    with pytest.raises(ValueError, match="Mapping erwartet"):
        specs._validate_spec(s)


def test_validate_loop_no_steps(tmp_path):
    s = _valid_spec(str(tmp_path))
    del s["loops"]["l1"]["steps"]
    with pytest.raises(ValueError, match="steps fehlt"):
        specs._validate_spec(s)


def test_validate_bad_tier(tmp_path):
    s = _valid_spec(str(tmp_path))
    s["loops"]["l1"]["tier"] = 9
    with pytest.raises(ValueError, match="tier"):
        specs._validate_spec(s)


def test_validate_bad_step_type(tmp_path):
    # Membership is a semantic check (built-ins + plugins, ADR 0069), not a schema enum.
    with pytest.raises(ValueError, match=r"loop l1 step 0.*'bogus'"):
        specs._validate_spec(_step(_valid_spec(str(tmp_path)), {"type": "bogus"}))


@pytest.mark.parametrize("bad_type", [["shell"], {"type": "shell"}, 42, None])
def test_validate_unhashable_step_type_reports_error_not_crash(tmp_path, bad_type):
    """Unhashable/unusual `type` values (e.g. `type: [shell]` in YAML)
    must yield ValueError, not TypeError."""
    with pytest.raises(ValueError, match="steps/0/type"):
        specs._validate_spec(_step(_valid_spec(str(tmp_path)), {"type": bad_type}))


def test_validate_shell_no_cmd(tmp_path):
    with pytest.raises(ValueError, match="shell ohne cmd"):
        specs._validate_spec(_step(_valid_spec(str(tmp_path)), {"type": "shell"}))


def test_validate_alert_route_ok(tmp_path):
    s = _valid_spec(str(tmp_path))
    s["loops"]["l2"] = {"steps": [{"type": "shell", "cmd": "echo x"}]}
    s["loops"]["l1"]["steps"] = [{"type": "alert_route", "routes": {"bug": "l2"}}]
    specs._validate_spec(s)  # no raise


def test_validate_alert_route_cycle_rejected(tmp_path):
    s = _valid_spec(str(tmp_path))
    s["loops"] = {
        "triage": {"steps": [{"type": "alert_route", "routes": {"bug": "hotfix"}}]},
        "hotfix": {"steps": [{"type": "alert_route", "routes": {"bug": "triage"}}]},
    }
    with pytest.raises(ValueError, match="Route-Zyklus"):
        specs._validate_spec(s)


def test_validate_approval_when_ok(tmp_path):
    step = {"type": "shell", "cmd": "x", "approval_when": {"label": ["needs approval", "close"], "n": 1}}
    specs._validate_spec(_step(_valid_spec(str(tmp_path)), step))  # no raise


@pytest.mark.parametrize(
    ("approval_when", "extra", "match"),
    [
        ({"label": "close"}, {"approval": True}, "schließen sich aus"),
        ({}, {}, "nicht-leeres Mapping"),
        ("label=close", {}, "nicht-leeres Mapping"),
        ({"label": []}, {}, "approval_when.label"),
        ({"label": [{"x": 1}]}, {}, "approval_when.label"),
    ],
)
def test_validate_approval_when_invalid(tmp_path, approval_when, extra, match):
    step = {"type": "shell", "cmd": "x", "approval_when": approval_when, **extra}
    with pytest.raises(ValueError, match=match):
        specs._validate_spec(_step(_valid_spec(str(tmp_path)), step))


def test_validate_approval_reason(tmp_path):
    ok = {"type": "shell", "cmd": "x", "approval": True, "approval_reason": "{reasoning}"}
    specs._validate_spec(_step(_valid_spec(str(tmp_path)), ok))  # no raise
    with pytest.raises(ValueError, match="approval_reason muss ein String"):
        specs._validate_spec(_step(_valid_spec(str(tmp_path)), {**ok, "approval_reason": ["x"]}))


def test_validate_http_no_url(tmp_path):
    with pytest.raises(ValueError, match="http ohne url"):
        specs._validate_spec(_step(_valid_spec(str(tmp_path)), {"type": "http"}))


def test_validate_llm_no_prompt(tmp_path):
    with pytest.raises(ValueError, match="llm ohne prompt"):
        specs._validate_spec(_step(_valid_spec(str(tmp_path)), {"type": "llm"}))


def test_validate_state_bad_action(tmp_path):
    with pytest.raises(ValueError, match="state action"):
        specs._validate_spec(_step(_valid_spec(str(tmp_path)), {"type": "state", "action": "bogus", "key": "k"}))


def test_validate_state_no_key(tmp_path):
    with pytest.raises(ValueError, match="state ohne key"):
        specs._validate_spec(_step(_valid_spec(str(tmp_path)), {"type": "state", "action": "get"}))


def test_validate_agent_no_prompt(tmp_path):
    with pytest.raises(ValueError, match="agent ohne prompt"):
        specs._validate_spec(_step(_valid_spec(str(tmp_path)), {"type": "agent"}))


def test_validate_agent_bad_backend(tmp_path):
    with pytest.raises(ValueError, match="agent backend"):
        specs._validate_spec(_step(_valid_spec(str(tmp_path)), {"type": "agent", "prompt": "x", "backend": "bogus"}))


def test_validate_agent_workdir_not_str(tmp_path):
    with pytest.raises(ValueError, match="workdir muss String"):
        specs._validate_spec(_step(_valid_spec(str(tmp_path)), {"type": "agent", "prompt": "x", "workdir": 5}))


def test_validate_agent_timeout_not_positive(tmp_path):
    with pytest.raises(ValueError, match="timeout"):
        specs._validate_spec(_step(_valid_spec(str(tmp_path)), {"type": "agent", "prompt": "x", "timeout": -1}))


def test_validate_agent_timeout_non_numeric(tmp_path):
    with pytest.raises(ValueError, match="timeout"):
        specs._validate_spec(_step(_valid_spec(str(tmp_path)), {"type": "agent", "prompt": "x", "timeout": "abc"}))


@pytest.mark.parametrize("role", ["dev", "reviewer"])
def test_validate_agent_github_identity_ok(tmp_path, role):
    step = {"type": "agent", "prompt": "x", "github_identity": role, "allow_agent_token": True}
    specs._validate_spec(_step(_valid_spec(str(tmp_path)), step))  # no raise


def test_validate_agent_github_identity_unknown(tmp_path):
    with pytest.raises(ValueError, match="github_identity muss einer von"):
        specs._validate_spec(
            _step(_valid_spec(str(tmp_path)), {"type": "agent", "prompt": "x", "github_identity": "me"})
        )


def test_validate_shell_github_identity_ok(tmp_path):
    step = {"type": "shell", "cmd": "true", "github_identity": "reviewer"}
    specs._validate_spec(_step(_valid_spec(str(tmp_path)), step))  # no raise


def test_validate_shell_github_identity_unknown(tmp_path):
    with pytest.raises(ValueError, match="github_identity muss einer von"):
        specs._validate_spec(
            _step(_valid_spec(str(tmp_path)), {"type": "shell", "cmd": "true", "github_identity": "me"})
        )


@pytest.mark.parametrize("key", ["FABRIKANT_GH_IDENTITY", "FABRIKANT_ENV_FILE", "FABRIKANT_PROJECT_ENV_FILE"])
@pytest.mark.parametrize("sandboxed", [False, True])
def test_validate_shell_env_rejects_identity_control_vars(tmp_path, key, sandboxed):
    step = {"type": "shell", "cmd": "true", "env": {key: "x"}, "sandboxed": sandboxed}
    with pytest.raises(ValueError) as exc:
        specs._validate_spec(_step(_valid_spec(str(tmp_path)), step))
    assert "loop l1 step 0" in str(exc.value) and key in str(exc.value)


def test_validate_shell_env_ok_and_non_mapping_ignored_by_helper(tmp_path):
    specs._validate_spec(_step(_valid_spec(str(tmp_path)), {"type": "shell", "cmd": "true", "env": {"X": "1"}}))
    assert specs._validate_step_shell({"type": "shell", "cmd": "true", "env": ["bad"]}, "w", {}) == []
    assert specs._validate_shell_env({"env": "bad"}, "w") == []


def test_validate_verify_shell_env_rejects_identity_control_vars(tmp_path):
    check = {"type": "shell", "cmd": "true", "env": {"FABRIKANT_GH_IDENTITY": "reviewer"}}
    with pytest.raises(ValueError, match="verify-Check 0.*FABRIKANT_GH_IDENTITY"):
        specs._validate_spec(_step(_valid_spec(str(tmp_path)), {"type": "verify", "checks": [check]}))


def test_validate_github_identity_rejected_on_other_step_types(tmp_path):
    with pytest.raises(ValueError, match="github_identity gilt nur für"):
        specs._validate_spec(_step(_valid_spec(str(tmp_path)), {"type": "git", "github_identity": "dev"}))


def test_validate_agent_restart_on_lost_sandbox(tmp_path):
    step = {"type": "agent", "prompt": "x", "restart_on_lost_sandbox": True}
    specs._validate_spec(_step(_valid_spec(str(tmp_path)), step))
    specs._validate_spec(_step(_valid_spec(str(tmp_path)), {**step, "restart_on_lost_sandbox": False}))
    with pytest.raises(ValueError, match="restart_on_lost_sandbox muss ein Boolean"):
        specs._validate_spec(_step(_valid_spec(str(tmp_path)), {**step, "restart_on_lost_sandbox": "yes"}))


@pytest.mark.parametrize(
    "step",
    [
        {"type": "shell", "cmd": "true", "restart_on_lost_sandbox": True},
        {"type": "review", "model": "m", "restart_on_lost_sandbox": True},
        {"type": "pr_review", "repo": "o/r", "model": "m", "restart_on_lost_sandbox": True},
        {"type": "llm", "prompt": "x", "restart_on_lost_sandbox": False},
    ],
)
def test_validate_restart_on_lost_sandbox_rejected_on_other_step_types(tmp_path, step):
    with pytest.raises(ValueError, match="restart_on_lost_sandbox gilt nur für agent-Steps"):
        specs._validate_spec(_step(_valid_spec(str(tmp_path)), step))


def test_validate_shell_sandboxed(tmp_path):
    specs._validate_spec(_step(_valid_spec(str(tmp_path)), {"type": "shell", "cmd": "true", "sandboxed": True}))
    for bad in (
        {"type": "shell", "cmd": "true", "sandboxed": "yes"},
        {"type": "agent", "prompt": "x", "sandboxed": True},
    ):
        with pytest.raises(ValueError, match="sandboxed gilt nur für shell"):
            specs._validate_spec(_step(_valid_spec(str(tmp_path)), bad))


def test_validate_loop_exclusive_group(tmp_path):
    s = _valid_spec(str(tmp_path))
    s["loops"]["l1"]["exclusive_group"] = "pr-cycle"
    specs._validate_spec(s)  # no raise
    for bad, needle in ((" ", "exclusive_group darf nicht leer"), (5, "is not of type 'string'")):
        s["loops"]["l1"]["exclusive_group"] = bad
        with pytest.raises(ValueError) as exc:
            specs._validate_spec(s)
        # Reported exactly once (schema: type, semantic check: empty), not by both.
        assert sum("exclusive_group" in line for line in str(exc.value).splitlines()[1:]) == 1, str(exc.value)
        assert needle in str(exc.value)  # German: conftest forces `de`


def test_validate_fix_checks_sandboxed(tmp_path):
    ok = {"type": "pr_review", "repo": "o/r", "model": "m", "fix_checks": ["t"], "fix_checks_sandboxed": True}
    specs._validate_spec(_step(_valid_spec(str(tmp_path)), ok))
    for bad in (
        {**ok, "fix_checks_sandboxed": "yes"},
        {"type": "shell", "cmd": "true", "fix_checks_sandboxed": True},
    ):
        with pytest.raises(ValueError, match="fix_checks_sandboxed gilt nur für pr_review"):
            specs._validate_spec(_step(_valid_spec(str(tmp_path)), bad))


def test_validate_escalate_on_fix_failure(tmp_path):
    ok = {"type": "pr_review", "repo": "o/r", "model": "m", "escalate_on_fix_failure": True}
    specs._validate_spec(_step(_valid_spec(str(tmp_path)), ok))
    specs._validate_spec(_step(_valid_spec(str(tmp_path)), {"type": "pr_review", "repo": "o/r", "model": "m"}))
    for bad in (
        {**ok, "escalate_on_fix_failure": "yes"},
        {"type": "shell", "cmd": "true", "escalate_on_fix_failure": True},
    ):
        with pytest.raises(ValueError, match="escalate_on_fix_failure gilt nur für pr_review"):
            specs._validate_spec(_step(_valid_spec(str(tmp_path)), bad))


def _escalation_spec(tmp_path, *, pr_label="bug", item_label="bug", escalate=True, escalation=True):
    spec = _valid_spec(str(tmp_path))
    spec["loops"]["l1"]["steps"] = [
        {"type": "pr", "repo": "o/r", "labels": [pr_label]},
        {"type": "pr_review", "repo": "o/r", "model": "m", "escalate_on_fix_failure": escalate},
    ]
    if escalation:
        spec["loops"]["esc"] = {
            "triggers": [{"type": "on_pr", "repo": "o/r", "labels": [item_label, config.HUMAN_LABEL]}],
            "steps": [{"type": "escalation", "repo": "o/r"}],
        }
    return spec


def _warning_labels(warning: str) -> list[str]:
    """Labels quoted in an escalation warning, in message order."""
    return re.findall(r"'([^']+)'", warning)


def test_escalate_on_fix_failure_warns_without_escalation_loop(tmp_path):
    (warning,) = escalation_warnings(_escalation_spec(tmp_path, escalation=False))
    assert _warning_labels(warning) == sorted({"bug", config.HUMAN_LABEL})


def test_escalate_on_fix_failure_warns_for_another_label(tmp_path):
    (warning,) = escalation_warnings(_escalation_spec(tmp_path, item_label="other"))
    assert _warning_labels(warning) == ["bug"]


def test_escalate_on_fix_failure_accepts_matching_loop(tmp_path):
    assert escalation_warnings(_escalation_spec(tmp_path)) == []


def test_escalate_on_fix_failure_off_does_not_warn(tmp_path):
    assert escalation_warnings(_escalation_spec(tmp_path, escalate=False, escalation=False)) == []


def test_escalate_on_fix_failure_accepts_on_pr_loop_without_pr_step(tmp_path):
    spec = _valid_spec(str(tmp_path))
    spec["loops"]["l1"] = {
        "triggers": [{"type": "on_pr", "repo": "o/r", "labels": ["bug"]}],
        "steps": [{"type": "pr_review", "repo": "o/r", "model": "m", "escalate_on_fix_failure": True}],
    }
    spec["loops"]["esc"] = {
        "triggers": [{"type": "on_pr", "repo": "o/r", "labels": ["bug", config.HUMAN_LABEL]}],
        "steps": [{"type": "escalation", "repo": "o/r"}],
    }
    assert escalation_warnings(spec) == []


def test_escalate_on_fix_failure_warns_for_different_human_label(tmp_path):
    spec = _escalation_spec(tmp_path, escalation=False)
    spec["loops"]["esc"] = {
        "triggers": [{"type": "on_pr", "repo": "o/r", "labels": ["fabrikant", config.HUMAN_LABEL]}],
        "steps": [{"type": "escalation", "repo": "o/r"}],
    }
    spec["loops"]["esc-other"] = {
        "triggers": [{"type": "on_pr", "repo": "o/r", "labels": ["bug", "ask me"]}],
        "steps": [{"type": "escalation", "repo": "o/r", "label": "ask me"}],
    }
    (warning,) = escalation_warnings(spec)
    assert _warning_labels(warning) == [config.HUMAN_LABEL]
    assert "human_label" in warning


def test_escalate_on_fix_failure_ignores_escalation_loop_for_another_repository(tmp_path):
    spec = _escalation_spec(tmp_path, escalation=False)
    spec["loops"]["esc"] = {
        "triggers": [{"type": "on_pr", "repo": "o/other", "labels": ["bug", config.HUMAN_LABEL]}],
        "steps": [{"type": "escalation", "repo": "o/other"}],
    }
    (warning,) = escalation_warnings(spec)
    assert _warning_labels(warning) == sorted({"bug", config.HUMAN_LABEL})


def test_escalate_on_fix_failure_trigger_without_labels_names_escalation_label(tmp_path):
    spec = _escalation_spec(tmp_path, escalation=False)
    spec["loops"]["esc"] = {
        "triggers": [{"type": "on_pr", "repo": "o/r"}],
        "steps": [{"type": "escalation", "repo": "o/r"}],
    }
    (warning,) = escalation_warnings(spec)
    assert _warning_labels(warning) == [config.HUMAN_LABEL]


def test_escalate_on_fix_failure_trigger_without_escalation_label_warns(tmp_path):
    spec = _escalation_spec(tmp_path, escalation=False)
    spec["loops"]["esc"] = {
        "triggers": [{"type": "on_pr", "repo": "o/r", "labels": ["bug"]}],
        "steps": [{"type": "escalation", "repo": "o/r"}],
    }
    (warning,) = escalation_warnings(spec)
    assert _warning_labels(warning) == [config.HUMAN_LABEL]


def test_escalate_on_fix_failure_trigger_excluding_pr_label_warns(tmp_path):
    spec = _escalation_spec(tmp_path, escalation=False)
    spec["loops"]["esc"] = {
        "triggers": [
            {
                "type": "on_pr",
                "repo": "o/r",
                "labels": ["bug", config.HUMAN_LABEL],
                "exclude_labels": ["bug"],
            }
        ],
        "steps": [{"type": "escalation", "repo": "o/r"}],
    }
    (warning,) = escalation_warnings(spec)
    assert _warning_labels(warning) == ["bug"]


def test_escalate_on_fix_failure_closed_only_trigger_warns(tmp_path):
    spec = _escalation_spec(tmp_path, escalation=False)
    spec["loops"]["esc"] = {
        "triggers": [{"type": "on_pr", "repo": "o/r", "labels": ["bug", config.HUMAN_LABEL], "states": ["closed"]}],
        "steps": [{"type": "escalation", "repo": "o/r"}],
    }
    (warning,) = escalation_warnings(spec)
    assert _warning_labels(warning) == sorted({"bug", config.HUMAN_LABEL})


def test_escalate_on_fix_failure_warns_when_escalation_step_uses_another_label(tmp_path):
    spec = _escalation_spec(tmp_path, escalation=False)
    spec["loops"]["esc-first"] = {
        "triggers": [{"type": "on_pr", "repo": "o/r", "labels": ["other", config.HUMAN_LABEL]}],
        "steps": [{"type": "escalation", "repo": "o/r"}],
    }
    spec["loops"]["esc"] = {
        "triggers": [{"type": "on_pr", "repo": "o/r", "labels": ["bug", config.HUMAN_LABEL]}],
        "steps": [{"type": "escalation", "repo": "o/r", "label": "ask me"}],
    }
    (warning,) = escalation_warnings(spec)
    assert _warning_labels(warning) == [config.HUMAN_LABEL]
    assert "human_label" in warning


@pytest.mark.parametrize("review_type", ["review", "pr_review"])
def test_same_builder_and_review_model_warns(tmp_path, review_type):
    spec = _step(_valid_spec(str(tmp_path)), {"type": "agent", "prompt": "x", "model": " m1 "})
    spec["loops"]["l1"]["steps"].append(
        {"type": review_type, "repo": "o/r", "model": "m1", "prompt": "x"}
        if review_type == "pr_review"
        else {"type": review_type, "model": "m1"}
    )
    specs._validate_spec(spec)  # warning only: the spec still loads
    (warning,) = specs._review_model_warnings(spec)
    assert "loop l1 step 1" in warning and "m1" in warning


def test_different_or_unknown_review_model_does_not_warn(tmp_path):
    spec = _valid_spec(str(tmp_path))
    spec["loops"]["l1"]["steps"] = [
        {"type": "agent", "prompt": "x", "model": "m1"},
        {"type": "review", "model": "m2"},
        {"type": "pr_review", "repo": "o/r", "model": "m2"},
        {"type": "agent", "prompt": "x"},
        {"type": "review", "model": "m1"},
        {"type": "review", "model": "m2"},
        {"type": "review"},
    ]
    assert specs._review_model_warnings(spec) == []


def test_review_without_preceding_agent_does_not_warn(tmp_path):
    spec = _step(_valid_spec(str(tmp_path)), {"type": "review", "model": "m1"})
    assert specs._review_model_warnings(spec) == []


def test_review_model_warning_ignores_malformed_loops():
    assert specs._review_model_warnings({"loops": {"a": None, "b": {"steps": "x"}, "c": {"steps": [1]}}}) == []
    checks = [{"type": "verify", "checks": "x"}, {"type": "verify", "checks": [1, None]}]
    assert specs._review_model_warnings({"loops": {"a": {"steps": checks}}}) == []


def test_review_in_a_nested_verify_uses_builder_model():
    review = {"type": "verify", "checks": [{"type": "review", "model": "m1"}]}
    steps = [{"type": "agent", "model": "m1"}, {"type": "verify", "checks": [review]}]
    (warning,) = specs._review_model_warnings({"loops": {"l1": {"steps": steps}}})
    assert "loop l1 step 1: verify-Check 0: verify-Check 0" in warning


@pytest.mark.parametrize(("review_model", "expected"), [("m1", 1), ("m2", 0)])
def test_nested_verify_agent_does_not_update_builder_model(tmp_path, review_model, expected):
    spec = _valid_spec(str(tmp_path))
    spec["loops"]["l1"]["steps"] = [
        {"type": "agent", "prompt": "x", "model": "m1"},
        {"type": "verify", "checks": [{"type": "agent", "prompt": "y", "model": "m2"}]},
        {"type": "review", "model": review_model},
    ]
    specs._validate_spec(spec)
    warnings = specs._review_model_warnings(spec)
    assert len(warnings) == expected
    if expected:
        assert "loop l1 step 2" in warnings[0]


def test_nested_review_in_verify_checks_uses_builder_model(tmp_path):
    spec = _valid_spec(str(tmp_path))
    spec["loops"]["l1"]["steps"] = [
        {"type": "agent", "prompt": "x", "model": "m1"},
        {"type": "verify", "checks": [{"type": "review", "model": "m1"}]},
    ]
    specs._validate_spec(spec)
    (warning,) = specs._review_model_warnings(spec)
    assert "loop l1 step 1: verify-Check 0" in warning


@pytest.mark.parametrize("key", ["tools", "allowed_tools"])
def test_validate_agent_tool_lists(tmp_path, key):
    base = _valid_spec(str(tmp_path))
    specs._validate_spec(_step(base, {"type": "agent", "prompt": "x", key: ["Read", "Edit(/a.json)"]}))
    specs._validate_spec(_step(_valid_spec(str(tmp_path)), {"type": "agent", "prompt": "x", key: "Read,Grep"}))
    with pytest.raises(ValueError, match=f"{key} muss String oder Liste"):
        specs._validate_spec(_step(_valid_spec(str(tmp_path)), {"type": "agent", "prompt": "x", key: [1]}))
    for empty in ("", " ", " , ", [], [" "]):  # would mean "no restriction" — rejected
        with pytest.raises(ValueError, match=f"{key} darf nicht leer sein"):
            specs._validate_spec(_step(_valid_spec(str(tmp_path)), {"type": "agent", "prompt": "x", key: empty}))


def test_validate_agent_variant(tmp_path):
    base = _valid_spec(str(tmp_path))
    specs._validate_spec(_step(base, {"type": "agent", "prompt": "x", "variant": "medium"}))  # no raise
    with pytest.raises(ValueError, match="variant muss String sein"):
        specs._validate_spec(_step(_valid_spec(str(tmp_path)), {"type": "agent", "prompt": "x", "variant": 3}))


def test_validate_review_no_model(tmp_path):
    with pytest.raises(ValueError, match="review ohne model"):
        specs._validate_spec(_step(_valid_spec(str(tmp_path)), {"type": "review"}))


def test_validate_review_bad_backend(tmp_path):
    with pytest.raises(ValueError, match="review backend"):
        specs._validate_spec(_step(_valid_spec(str(tmp_path)), {"type": "review", "model": "m", "backend": "bogus"}))


def test_validate_root_missing_offline(tmp_path):
    specs._validate_spec(_valid_spec(str(tmp_path / "nope")), check_root=False)  # no raise


def test_validate_root_empty_offline(tmp_path):
    spec = _valid_spec(str(tmp_path))
    spec["root"] = ""
    with pytest.raises(ValueError, match="root"):
        specs._validate_spec(spec, check_root=False)


def test_validate_pr_review_ok(tmp_path):
    step = {
        "type": "pr_review",
        "repo": "o/r",
        "model": "m",
        "backend": "claude_code",
        "fix_backend": "opencode",
        "max_rounds": 2,
        "max_findings": 5,
    }
    specs._validate_spec(_step(_valid_spec(str(tmp_path)), step))  # no raise


def test_validate_pr_review_no_repo(tmp_path):
    with pytest.raises(ValueError, match="pr_review ohne repo"):
        specs._validate_spec(_step(_valid_spec(str(tmp_path)), {"type": "pr_review", "model": "m"}))


def test_validate_pr_review_no_model(tmp_path):
    with pytest.raises(ValueError, match="pr_review ohne model"):
        specs._validate_spec(_step(_valid_spec(str(tmp_path)), {"type": "pr_review", "repo": "o/r"}))


@pytest.mark.parametrize("key", ["backend", "fix_backend"])
def test_validate_pr_review_bad_backend(tmp_path, key):
    step = {"type": "pr_review", "repo": "o/r", "model": "m", key: "claude"}
    with pytest.raises(ValueError, match=f"pr_review {key} 'claude' unbekannt"):
        specs._validate_spec(_step(_valid_spec(str(tmp_path)), step))


@pytest.mark.parametrize("key,minimum", [("max_rounds", 0), ("max_findings", 1)])
def test_validate_pr_review_int_field_below_minimum(tmp_path, key, minimum):
    step = {"type": "pr_review", "repo": "o/r", "model": "m", key: minimum - 1}
    with pytest.raises(ValueError, match=f"{key} muss int >= {minimum}"):
        specs._validate_spec(_step(_valid_spec(str(tmp_path)), step))


@pytest.mark.parametrize("value", ["2", 2.0, True])
def test_validate_pr_review_int_field_wrong_type(tmp_path, value):
    step = {"type": "pr_review", "repo": "o/r", "model": "m", "max_rounds": value}
    with pytest.raises(ValueError, match="max_rounds muss int"):
        specs._validate_spec(_step(_valid_spec(str(tmp_path)), step))


@pytest.mark.parametrize("value", [0, 1800])
def test_validate_pr_merge_checks_timeout_ok(tmp_path, value):
    step = {"type": "pr_merge", "repo": "o/r", "update_branch": True, "update_branch_checks_timeout": value}
    specs._validate_spec(_step(_valid_spec(str(tmp_path)), step))  # no raise


@pytest.mark.parametrize("value", [-1, "soon", "60", 1.5, True])
def test_validate_pr_merge_checks_timeout_rejected_at_load(tmp_path, value):
    """`update_branch_checks_timeout` is checked when the spec loads, not when the merge runs."""
    step = {"type": "pr_merge", "repo": "o/r", "update_branch": True, "update_branch_checks_timeout": value}
    with pytest.raises(ValueError, match="update_branch_checks_timeout muss int >= 0"):
        specs._validate_spec(_step(_valid_spec(str(tmp_path)), step))


# ------------------------------------------------- step validation helpers (direct)
def test_step_validators_map_covers_all_inline_types():
    """Every step type with type-specific validation has an entry in the map."""
    assert set(specs._STEP_VALIDATORS) == {
        "shell",
        "git",
        "http",
        "llm",
        "state",
        "verify",
        "agent",
        "review",
        "pr_review",
        "pr_merge",
        "alert_route",
        "ci_run",
    }


def test_validate_step_shell_ok():
    assert specs._validate_step_shell({"type": "shell", "cmd": "x"}, "w", {}) == []


def test_validate_step_shell_missing_cmd():
    assert specs._validate_step_shell({"type": "shell"}, "w", {}) == ["w: shell ohne cmd"]


def test_validate_step_http_missing_url():
    assert specs._validate_step_http({"type": "http"}, "w", {}) == ["w: http ohne url"]


def test_validate_step_llm_missing_prompt():
    assert specs._validate_step_llm({"type": "llm"}, "w", {}) == ["w: llm ohne prompt"]


def test_validate_step_state_ok():
    assert specs._validate_step_state({"type": "state", "action": "set", "key": "k"}, "w", {}) == []


def test_validate_step_state_reports_all_errors():
    errs = specs._validate_step_state({"type": "state", "action": "bogus"}, "w", {})
    assert errs == ["w: state action muss get|set|add sein (ist 'bogus')", "w: state ohne key"]


def test_validate_step_verify_missing_checks():
    assert specs._validate_step_verify({"type": "verify"}, "w", {}) == ["w: verify braucht 'checks' als Liste"]


def test_validate_step_verify_bad_check_type():
    errs = specs._validate_step_verify({"type": "verify", "checks": ["not-a-dict", {"type": "bogus"}]}, "w", {})
    assert len(errs) == 2
    assert "verify-Check 0" in errs[0]
    assert "verify-Check 1" in errs[1]


def test_validate_step_agent_ok():
    step = {"type": "agent", "prompt": "p", "backend": "codex", "workdir": "/x", "timeout": 5}
    assert specs._validate_step_agent(step, "w", {}) == []


def test_validate_step_agent_prompt_file_suffices():
    assert specs._validate_step_agent({"type": "agent", "prompt_file": "p.md"}, "w", {}) == []


def test_validate_step_agent_reports_all_errors():
    errs = specs._validate_step_agent({"type": "agent", "backend": "bogus", "workdir": 5, "timeout": 0}, "w", {})
    assert errs == [
        "w: agent ohne prompt/prompt_file",
        f"w: agent backend 'bogus' unbekannt (verfügbar: {', '.join(known_backends())})",
        "w: agent workdir muss String sein",
        "w: agent timeout muss positive Zahl sein",
    ]


def test_validate_step_agent_timeout_none_ok():
    assert specs._validate_step_agent({"type": "agent", "prompt": "p", "timeout": None}, "w", {}) == []


def test_validate_backend_accepts_empty_and_all_known():
    for backend in (None, "", *known_backends()):
        assert specs._validate_backend({"backend": backend}, "backend", "w", "agent backend") == []


def test_validate_backend_rejects_unknown():
    errs = specs._validate_backend({"backend": "bogus"}, "backend", "w", "review backend")
    assert errs == [f"w: review backend 'bogus' unbekannt (verfügbar: {', '.join(known_backends())})"]


def test_validate_step_review_ok():
    assert specs._validate_step_review({"type": "review", "model": "m", "backend": "opencode"}, "w", {}) == []


def test_validate_step_review_reports_all_errors():
    errs = specs._validate_step_review({"type": "review", "backend": "bogus"}, "w", {})
    assert errs == [
        "w: review ohne model (Pflicht, ≠ Builder-Modell)",
        f"w: review backend 'bogus' unbekannt (verfügbar: {', '.join(known_backends())})",
    ]


def test_validate_step_pr_review_ok():
    step = {
        "type": "pr_review",
        "repo": "o/r",
        "model": "m",
        "backend": "claude_code",
        "fix_backend": "opencode",
        "max_rounds": 2,
        "max_findings": 5,
    }
    assert specs._validate_step_pr_review(step, "w", {}) == []


def test_validate_step_pr_review_reports_all_errors():
    errs = specs._validate_step_pr_review(
        {"type": "pr_review", "backend": "bogus", "max_rounds": -1, "max_findings": 0}, "w", {}
    )
    assert errs == [
        "w: pr_review ohne repo (owner/name)",
        "w: pr_review ohne model (Pflicht, ≠ Builder-Modell)",
        f"w: pr_review backend 'bogus' unbekannt (verfügbar: {', '.join(known_backends())})",
        "w: max_rounds muss int >= 0 sein (ist -1)",
        "w: max_findings muss int >= 1 sein (ist 0)",
    ]


# ---------------------------------------------------------------- trigger validation
def _trigger_spec(root: str, trig: dict, github: str | None = None) -> dict:
    """Spec with one loop that has the given trigger."""
    spec = _valid_spec(root)
    spec["loops"]["l1"]["triggers"] = [trig]
    if github:
        spec["github"] = github
    return spec


def test_validate_on_pr_ok(tmp_path):
    specs._validate_spec(_trigger_spec(str(tmp_path), {"type": "on_pr", "repo": "o/r"}))  # no raise


def test_validate_on_pr_states_ok(tmp_path):
    trig = {"type": "on_pr", "repo": "o/r", "states": ["open", "closed"]}
    specs._validate_spec(_trigger_spec(str(tmp_path), trig))  # no raise


def test_validate_on_pr_repo_from_spec_github(tmp_path):
    """repo may live at spec level (`github`) — a trigger without repo is then ok."""
    specs._validate_spec(_trigger_spec(str(tmp_path), {"type": "on_pr"}, github="o/r"))  # no raise


def test_validate_on_pr_no_repo(tmp_path):
    """on_pr without repo (trigger AND spec level) → config error (no silent no-op)."""
    with pytest.raises(ValueError, match="on_pr ohne repo"):
        specs._validate_spec(_trigger_spec(str(tmp_path), {"type": "on_pr"}))


def test_validate_on_issue_no_repo(tmp_path):
    with pytest.raises(ValueError, match="on_issue ohne repo"):
        specs._validate_spec(_trigger_spec(str(tmp_path), {"type": "on_issue"}))


def test_validate_on_pr_bad_states_value(tmp_path):
    with pytest.raises(ValueError, match="states"):
        specs._validate_spec(_trigger_spec(str(tmp_path), {"type": "on_pr", "repo": "o/r", "states": ["bogus"]}))


def test_validate_on_pr_empty_states(tmp_path):
    with pytest.raises(ValueError, match="states"):
        specs._validate_spec(_trigger_spec(str(tmp_path), {"type": "on_pr", "repo": "o/r", "states": []}))


def test_validate_on_pr_states_not_list(tmp_path):
    with pytest.raises(ValueError, match="states"):
        specs._validate_spec(_trigger_spec(str(tmp_path), {"type": "on_pr", "repo": "o/r", "states": "open"}))


@pytest.mark.parametrize("rec", [True, False, "head", "updated"])
def test_validate_on_pr_reconcile_ok(tmp_path, rec):
    trig = {"type": "on_pr", "repo": "o/r", "reconcile": rec}
    specs._validate_spec(_trigger_spec(str(tmp_path), trig))  # no raise


def test_validate_on_pr_reconcile_bad_value(tmp_path):
    """A typo like `reconcile: heads` → config error instead of silently using PR mode."""
    with pytest.raises(ValueError, match="reconcile"):
        specs._validate_spec(_trigger_spec(str(tmp_path), {"type": "on_pr", "repo": "o/r", "reconcile": "heads"}))


def test_validate_skip_blocked_requires_on_issue_reconcile(tmp_path):
    """ADR 0031: in event mode a blocked issue would be lost → config error."""
    ok = {"type": "on_issue", "repo": "o/r", "reconcile": True, "skip_blocked": True}
    specs._validate_spec(_trigger_spec(str(tmp_path), ok))  # no raise
    for bad in ({**ok, "reconcile": False}, {"type": "on_pr", "repo": "o/r", "reconcile": True, "skip_blocked": True}):
        with pytest.raises(ValueError, match="skip_blocked"):
            specs._validate_spec(_trigger_spec(str(tmp_path), bad))


def test_validate_on_start_only_bool_on_cron(tmp_path):
    ok = {"type": "cron", "cron": "*/30 * * * *", "on_start": True}
    specs._validate_spec(_trigger_spec(str(tmp_path), ok))  # no raise
    for bad in ({**ok, "on_start": "yes"}, {"type": "manual", "on_start": True}):
        with pytest.raises(ValueError, match="on_start"):
            specs._validate_spec(_trigger_spec(str(tmp_path), bad))


def test_validate_unknown_trigger_type(tmp_path):
    with pytest.raises(ValueError, match="triggers/0/type: .* is not one of"):
        specs._validate_spec(_trigger_spec(str(tmp_path), {"type": "bogus"}))


def test_validate_trigger_not_mapping(tmp_path):
    s = _valid_spec(str(tmp_path))
    s["loops"]["l1"]["triggers"] = ["not-a-dict"]
    with pytest.raises(ValueError, match="trigger 0"):
        specs._validate_spec(s)


# ---------------------------------------------------------------- load_spec
def test_load_spec_rejects_non_mapping(tmp_path):
    f = tmp_path / "bad.fabrikant.yaml"
    f.write_text("- a\n- b\n")
    with pytest.raises(ValueError, match="Mapping"):
        specs.load_spec(f)


def test_load_spec_derives_name_from_stem(tmp_path):
    f = tmp_path / "myproj.fabrikant.yaml"
    f.write_text(f"root: {tmp_path}\nloops:\n  l1:\n    steps:\n      - type: shell\n        cmd: echo hi\n")
    spec = specs.load_spec(f)
    assert spec["name"] == "myproj"


# ---------------------------------------------------------------- load_projects
def test_load_projects_missing_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "PROJECTS_DIR", tmp_path / "nope")
    assert specs.load_projects() == {}


def test_load_projects_marks_broken_spec_with_error(projects_dir, tmp_path):
    """A broken spec (invalid step type) is not discarded but marked with
    `_error` — so the UI shows the reason instead of a silent gap."""
    (projects_dir / "broken.fabrikant.yaml").write_text(
        f"root: {tmp_path}\nloops:\n  l1:\n    steps:\n      - type: bogus\n"
    )
    projects = specs.load_projects()
    assert "broken" in projects
    assert "_error" in projects["broken"]
    assert "type" in projects["broken"]["_error"]


def test_load_projects_reuses_parse_and_schema_and_sees_changed_content(projects_dir, tmp_path, monkeypatch):
    """Unchanged files are neither re-parsed nor re-validated by the JSON schema; changed content is
    picked up even when size and mtime stay identical, and mutations of returned specs do not leak."""
    import os

    from fabrikant import spec_yaml, specschema

    spec_yaml._parse_yaml.cache_clear()
    specschema._SCHEMA_CACHE.clear()
    path = projects_dir / "cached.fabrikant.yaml"
    text = f"name: cached\nroot: {tmp_path}\nloops:\n  l:\n    steps:\n      - type: shell\n        cmd: echo hi\n"
    path.write_text(text, encoding="utf-8")

    parse_calls = []
    original_parse = spec_yaml._parse_with

    def parse_spy(loader_type, source):
        parse_calls.append(source)
        return original_parse(loader_type, source)

    monkeypatch.setattr(spec_yaml, "_parse_with", parse_spy)
    schema_calls = []
    validator = specschema._validator()

    class CountingValidator:
        def iter_errors(self, instance):
            schema_calls.append(instance)
            return validator.iter_errors(instance)

    monkeypatch.setattr(specschema, "_validator", CountingValidator)

    first = specs.load_projects()["cached"]
    assert len(parse_calls) == 1
    assert len(schema_calls) == 1
    first["loops"]["l"]["steps"][0]["cmd"] = "mutated"
    first["loops"]["extra"] = {"steps": []}
    second = specs.load_projects()["cached"]
    assert len(parse_calls) == 1
    assert len(schema_calls) == 1
    assert second["loops"]["l"]["steps"][0]["cmd"] == "echo hi"
    assert "extra" not in second["loops"]

    stat = path.stat()
    path.write_text(text.replace("echo hi", "echo yo"), encoding="utf-8")
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    third = specs.load_projects()["cached"]
    assert len(parse_calls) == 2
    assert len(schema_calls) == 2
    assert third["loops"]["l"]["steps"][0]["cmd"] == "echo yo"


# ---------------------------------------------------------------- approval loop (ADR 0011)
def _approval_loop_spec(root: str) -> dict:
    """The `approval` loop from projects/fabrikant.fabrikant.yaml (ADR 0011).

    Pins the structure the approval-request protocol builds on:
    on_pr trigger (reconcile) on 'needs approval' + static approval gate
    on the pr_merge step (merges the stacked ADR PR after approval).
    """
    return {
        "name": "p",
        "root": root,
        "loops": {
            "approval": {
                "tier": 1,
                "triggers": [
                    {
                        "type": "on_pr",
                        "repo": "o/r",
                        "labels": ["fabrikant", "needs approval"],
                        "reconcile": True,
                        "poll": 300,
                    }
                ],
                "steps": [
                    {
                        "name": "merge-adr-pr",
                        "type": "pr_merge",
                        "repo": "o/r",
                        "method": "squash",
                        "approval": True,
                        "approval_reason": "{pr_title}",
                    },
                ],
            }
        },
    }


def test_approval_loop_spec_valid(tmp_path):
    """The approval loop is a valid spec (reconcile trigger + gate + merge)."""
    spec = _approval_loop_spec(str(tmp_path))
    specs._validate_spec(spec)  # no raise
    loop = spec["loops"]["approval"]
    trig = loop["triggers"][0]
    assert trig["type"] == "on_pr"
    # AND filter: only fabrikant PRs with 'needs approval' (not every 'needs approval')
    assert trig["labels"] == ["fabrikant", "needs approval"]
    # reconcile: true is the core — without it the trigger does not fire on
    # existing ADR PRs (the first poll only initializes).
    assert trig["reconcile"] is True
    # The static gate is the core of the protocol: without `approval: true`
    # the run would not pause and approval would never be requested.
    gate = [s for s in loop["steps"] if s.get("approval")]
    assert len(gate) == 1
    merge = [s for s in loop["steps"] if s.get("type") == "pr_merge"]
    assert len(merge) == 1
    assert merge[0].get("method") == "squash"


def test_retry_cron_warning_logged_once(monkeypatch, capsys, caplog):
    """Specs are reloaded every tick — the warning appears only once, via logging (stderr, stdout stays free)."""
    monkeypatch.setattr(specs, "_logged_retry_warnings", set())
    spec = {
        "name": "p",
        "retry": {"max": 3, "backoff": ["25m"]},
        "loops": {"l": {"triggers": [{"type": "cron", "cron": "0 * * * *"}]}},
    }
    ldef = spec["loops"]["l"]
    with caplog.at_level(logging.WARNING, logger="fabrikant.specs"):
        assert specs._validate_retry_cron(spec, "l", ldef) == []
        assert specs._validate_retry_cron(spec, "l", ldef) == []
    assert capsys.readouterr().out == ""  # stdout stays free (list --json, mcp)
    assert sum("Ticks werden übersprungen" in r.getMessage() for r in caplog.records) == 1


@pytest.mark.parametrize(
    "extra",
    [{"fix_timeout": 0}, {"fix_check_timeout": "x"}, {"fix_variant": 3}, {"fix_checks": "make"}, {"fix_checks": [""]}],
)
def test_validate_pr_review_fix_keys_rejected(tmp_path, extra):
    step = {"type": "pr_review", "repo": "o/r", "model": "m", **extra}
    with pytest.raises(ValueError, match=next(iter(extra))):
        specs._validate_spec(_step(_valid_spec(str(tmp_path)), step))


def test_validate_pr_review_fix_keys_ok(tmp_path):
    step = {
        "type": "pr_review",
        "repo": "o/r",
        "model": "m",
        "fix_timeout": 60,
        "fix_variant": "medium",
        "fix_checks": ["ruff check ."],
    }
    specs._validate_spec(_step(_valid_spec(str(tmp_path)), step))


# ---------------------------------------------------------------- done_marker
@pytest.mark.parametrize("value", [True, False])
def test_validate_done_marker_ok(tmp_path, value):
    specs._validate_spec(_step(_valid_spec(str(tmp_path)), {"type": "shell", "cmd": "x", "done_marker": value}))


@pytest.mark.parametrize("value", ["true", 1, None])
def test_validate_done_marker_not_bool(tmp_path, value):
    with pytest.raises(ValueError, match="done_marker muss true/false sein"):
        specs._validate_spec(_step(_valid_spec(str(tmp_path)), {"type": "shell", "cmd": "x", "done_marker": value}))


def test_validate_done_marker_only_shell(tmp_path):
    step = {"type": "http", "url": "http://x", "done_marker": True}
    with pytest.raises(ValueError, match="done_marker gilt nur für shell-Steps"):
        specs._validate_spec(_step(_valid_spec(str(tmp_path)), step))


# ---------------------------------------------------------------- helpers
def test_validate_helpers_ok_on_sandboxed_shell(tmp_path):
    step = {
        "type": "shell",
        "cmd": "bash scripts/scan.sh",
        "sandboxed": True,
        "helpers": ["scripts/probe.py", "report.py"],
    }
    specs._validate_spec(_step(_valid_spec(str(tmp_path)), step))


@pytest.mark.parametrize("helpers", ["scripts/probe.py", [""], ["  "], [3], None])
def test_validate_helpers_must_be_list_of_non_empty_strings(tmp_path, helpers):
    step = {"type": "shell", "cmd": "x", "sandboxed": True, "helpers": helpers}
    with pytest.raises(ValueError, match="helpers muss eine Liste nicht-leerer Skriptpfade sein"):
        specs._validate_spec(_step(_valid_spec(str(tmp_path)), step))


@pytest.mark.parametrize(
    "step",
    [
        {"type": "shell", "cmd": "x", "helpers": ["scripts/probe.py"]},
        {"type": "http", "url": "http://x", "helpers": ["scripts/probe.py"]},
        {"type": "agent", "prompt": "x", "helpers": ["scripts/probe.py"]},
    ],
)
def test_validate_helpers_only_sandboxed_shell(tmp_path, step):
    with pytest.raises(ValueError, match="helpers gilt nur für sandboxed shell-Steps"):
        specs._validate_spec(_step(_valid_spec(str(tmp_path)), step))


def test_validate_helpers_message_english(tmp_path, monkeypatch):
    monkeypatch.setenv("FABRIKANT_LANG", "en")
    step = {"type": "http", "url": "http://x", "helpers": ["scripts/probe.py"]}
    with pytest.raises(ValueError, match="helpers only applies to sandboxed shell steps"):
        specs._validate_spec(_step(_valid_spec(str(tmp_path)), step))
    step = {"type": "shell", "cmd": "x", "sandboxed": True, "helpers": "nope"}
    monkeypatch.setenv("FABRIKANT_LANG", "de")
    with pytest.raises(ValueError, match="helpers muss eine Liste"):
        specs._validate_spec(_step(_valid_spec(str(tmp_path)), step))
    monkeypatch.setenv("FABRIKANT_LANG", "en")
    with pytest.raises(ValueError, match="helpers must be a list"):
        specs._validate_spec(_step(_valid_spec(str(tmp_path)), step))


# ---------------------------------------------------------------- fix_round
def test_validate_fix_round_ok(tmp_path):
    step = {"type": "shell", "cmd": "x", "fix_round": {"max": 2, "agent": "changes", "timeout": 1800}}
    specs._validate_spec(_step(_valid_spec(str(tmp_path)), step))  # kein Raise


def test_validate_fix_round_numeric_strings_ok(tmp_path):
    """Numeric strings from `vars:` substitution are accepted (max/timeout >= 1)."""
    step = {"type": "shell", "cmd": "x", "fix_round": {"max": "2", "agent": "changes", "timeout": "60"}}
    specs._validate_spec(_step(_valid_spec(str(tmp_path)), step))  # kein Raise


def test_validate_fix_round_only_shell(tmp_path):
    step = {"type": "http", "url": "http://x", "fix_round": {"max": 2, "agent": "changes"}}
    with pytest.raises(ValueError, match="fix_round gilt nur für shell-Steps"):
        specs._validate_spec(_step(_valid_spec(str(tmp_path)), step))


@pytest.mark.parametrize("agent", ["", "   ", 3, None])
def test_validate_fix_round_agent_not_string(tmp_path, agent):
    step = {"type": "shell", "cmd": "x", "fix_round": {"max": 2, "agent": agent}}
    with pytest.raises(ValueError, match="fix_round.agent muss ein nicht-leerer String"):
        specs._validate_spec(_step(_valid_spec(str(tmp_path)), step))


@pytest.mark.parametrize("key", ["max", "timeout"])
@pytest.mark.parametrize("value", [0, -1, "0", "2.5", "x", 1.5, True])
def test_validate_fix_round_int_field_rejected(tmp_path, key, value):
    step = {"type": "shell", "cmd": "x", "fix_round": {"max": 2, "agent": "changes", key: value}}
    with pytest.raises(ValueError, match=rf"fix_round.{key} muss ein Integer >= 1"):
        specs._validate_spec(_step(_valid_spec(str(tmp_path)), step))


def test_validate_verify_checks_reject_ignored_sandboxed_key(tmp_path):
    check = {"type": "llm", "prompt": "x", "sandboxed": True}
    with pytest.raises(ValueError, match="verify-Check 0.*sandboxed"):
        specs._validate_spec(_step(_valid_spec(str(tmp_path)), {"type": "verify", "checks": [check]}))


def test_validate_verify_checks_reject_helpers_on_non_sandboxed_shell(tmp_path):
    check = {"type": "shell", "cmd": "x", "helpers": ["scripts/probe.py"]}
    with pytest.raises(ValueError, match="verify-Check 0.*helpers gilt nur"):
        specs._validate_spec(_step(_valid_spec(str(tmp_path)), {"type": "verify", "checks": [check]}))
    invalid = {"type": "shell", "cmd": "x", "sandboxed": True, "helpers": [""]}
    with pytest.raises(ValueError, match="verify-Check 0.*helpers muss eine Liste"):
        specs._validate_spec(_step(_valid_spec(str(tmp_path)), {"type": "verify", "checks": [invalid]}))


def test_pr_review_fix_commit_is_a_message(tmp_path):
    """`fix_commit` is the commit message of fix rounds: a string validates, a boolean is rejected."""
    s = _valid_spec(str(tmp_path))
    step = {"type": "pr_review", "repo": "o/r", "model": "m", "fix_commit": "fix: review of #{issue_number} (auto)"}
    specs._validate_spec(_step(s, step))  # no raise
    with pytest.raises(ValueError, match="fix_commit.*is not of type 'string'"):
        specs._validate_spec(_step(s, {**step, "fix_commit": True}))
