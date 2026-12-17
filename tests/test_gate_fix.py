"""Gate fix round (ADR 0097): shell gate `fix_round` config, agent resolution, prompt and loop."""

import pytest

from fabrikant import steps
from fabrikant.steps import shell
from fabrikant.steps.gate_fix import (
    FixRound,
    applies,
    fix_prompt,
    merge_usage,
    parse_fix_round,
    resolve_fix_agent,
    run_fix_session,
)

NOOP = lambda m: None  # noqa: E731


def _ctx(tmp_path, **extra):
    return {"workdir": str(tmp_path), **extra}


# ---------------------------------------------------------------- parse_fix_round
def test_parse_fix_round_valid():
    fr = parse_fix_round({"fix_round": {"max": 2, "agent": "builder"}})
    assert fr == FixRound(max=2, agent="builder", timeout=None)


def test_parse_fix_round_timeout():
    fr = parse_fix_round({"fix_round": {"max": 1, "agent": "builder", "timeout": 120}})
    assert fr.timeout == 120


def test_parse_fix_round_absent_and_malformed():
    assert parse_fix_round({}) is None
    assert parse_fix_round({"fix_round": None}) is None
    assert parse_fix_round({"fix_round": {"max": 0, "agent": "b"}}) is None
    assert parse_fix_round({"fix_round": {"max": 1, "agent": ""}}) is None
    assert parse_fix_round({"fix_round": {"max": "x", "agent": "b"}}) is None
    assert parse_fix_round({"fix_round": {"max": 1, "agent": "b", "timeout": "x"}}) is None
    assert parse_fix_round({"fix_round": {"max": 1, "agent": "b", "timeout": 0}}) is None
    assert parse_fix_round({"fix_round": {"max": 1, "agent": "b", "timeout": -5}}) is None


# ---------------------------------------------------------------- resolve_fix_agent
def test_resolve_fix_agent_by_name():
    steps_ = [{"name": "changes", "type": "agent"}, {"name": "lint", "type": "shell"}]
    assert resolve_fix_agent(steps_, "changes") == {"name": "changes", "type": "agent"}
    assert resolve_fix_agent(steps_, "missing") is None
    assert resolve_fix_agent(None, "changes") is None


def test_resolve_fix_agent_requires_agent_type():
    """A shell/git step that shares the name is not a usable fix agent (ADR 0097)."""
    steps_ = [{"name": "lint", "type": "shell", "cmd": "make lint"}]
    assert resolve_fix_agent(steps_, "lint") is None


# ---------------------------------------------------------------- applies / prompt
def test_applies_only_outcome():
    assert applies({"failure_kind": "outcome"}) is True
    assert applies({"failure_kind": "environment"}) is False
    assert applies({"failure_kind": "transient"}) is False


def test_fix_prompt_marks_output_as_untrusted_data():
    prompt = fix_prompt("make test", "1 failed")
    assert "make test" in prompt and "1 failed" in prompt
    assert "UNTRUSTED DATA" in prompt and "commit" in prompt


# ---------------------------------------------------------------- run_fix_session
def test_run_fix_session_uses_agent_step_and_timeout(monkeypatch, tmp_path):
    seen = {}

    def _agent(ctx, step, emit, backend, prompt):
        seen.update(step=step, backend=backend, prompt=prompt)
        return {"ok": True, "summary": "fixed", "usage": {"model": "m"}}

    monkeypatch.setattr("fabrikant.backends.agent_backend_name", lambda step: "opencode")
    monkeypatch.setattr("fabrikant.steps.agent._step_agent_backend", _agent)
    agent = {"name": "changes", "backend": "opencode", "model": "m", "timeout": 3600}
    res = run_fix_session(
        _ctx(tmp_path), agent, FixRound(max=1, agent="changes", timeout=120), "make test", "boom", NOOP
    )
    assert res["ok"] is True
    assert seen["backend"] == "opencode"
    assert seen["step"]["timeout"] == 120
    assert seen["step"]["name"] == "changes-gate-fix"
    assert "boom" in seen["prompt"]


def test_run_fix_session_defaults_to_agent_timeout(monkeypatch, tmp_path):
    seen = {}

    def _agent(ctx, step, emit, backend, prompt):
        seen["step"] = step
        return {"ok": True}

    monkeypatch.setattr("fabrikant.backends.agent_backend_name", lambda step: "opencode")
    monkeypatch.setattr("fabrikant.steps.agent._step_agent_backend", _agent)
    run_fix_session(
        _ctx(tmp_path), {"name": "c", "backend": "x", "timeout": 77}, FixRound(max=1, agent="c"), "cmd", "o", NOOP
    )
    assert seen["step"]["timeout"] == 77


def test_run_fix_session_without_backend_returns_none(tmp_path):
    res = run_fix_session(_ctx(tmp_path), {"name": "c"}, FixRound(max=1, agent="c"), "cmd", "o", NOOP)
    assert res is None


# ---------------------------------------------------------------- merge_usage
def test_merge_usage_sums_tokens_and_cost_and_keeps_last_text():
    merged = merge_usage(
        [
            {"model": "a", "provider": "p1", "prompt_tokens": 10, "completion_tokens": 3, "cost_usd": 0.1},
            {"model": "b", "prompt_tokens": 20, "completion_tokens": 5, "total_tokens": 25, "cache_read_tokens": 7},
            {"billing": "api", "prompt_tokens": 1},
        ]
    )
    assert merged == {
        "model": "b",
        "provider": "p1",
        "prompt_tokens": 31,
        "completion_tokens": 8,
        "total_tokens": 25,
        "cache_read_tokens": 7,
        "cost_usd": 0.1,
        "billing": "api",
    }


def test_merge_usage_ignores_non_dicts_and_unknown_cost():
    assert merge_usage([None, {"prompt_tokens": 5}, {"cost_usd": None}]) == {"prompt_tokens": 5}
    assert merge_usage([None, None]) is None


# ---------------------------------------------------------------- the loop (via _step_shell)
def _fixing_session(tmp_path):
    def _run(ctx, agent_step, fr, gate_cmd, gate_output, emit):
        (tmp_path / "fixed").write_text("x")
        return {"ok": True, "summary": "fixed"}

    return _run


def _ctx_with_agent(tmp_path, agent=None, **fix):
    return {
        "workdir": str(tmp_path),
        "_loop_steps": [agent or {"name": "builder", "type": "agent", "backend": "opencode", "model": "m"}],
        **fix,
    }


def test_gate_fixed_in_one_round_continues(tmp_path, monkeypatch):
    monkeypatch.setattr(steps.shell, "run_fix_session", _fixing_session(tmp_path))
    step = {
        "type": "shell",
        "cmd": "test -f fixed && echo ok",
        "failure_kind": "outcome",
        "fix_round": {"max": 1, "agent": "builder"},
    }
    res = shell._step_shell(_ctx_with_agent(tmp_path), step, NOOP)
    assert res["ok"] is True
    assert res["fix_rounds"] == 1
    assert "ok" in res["output"]


def test_second_failure_fails_the_run_as_today(tmp_path, monkeypatch):
    calls = []

    def _no_fix(ctx, agent_step, fr, gate_cmd, gate_output, emit):
        calls.append(1)
        return {"ok": True, "summary": "tried"}

    monkeypatch.setattr(steps.shell, "run_fix_session", _no_fix)
    step = {"type": "shell", "cmd": "exit 1", "failure_kind": "outcome", "fix_round": {"max": 2, "agent": "builder"}}
    res = shell._step_shell(_ctx_with_agent(tmp_path), step, NOOP)
    assert res["ok"] is False
    assert res["failure_kind"] == "outcome"
    assert len(calls) == 2  # bounded by max


def test_non_outcome_failure_skips_fix_round(tmp_path, monkeypatch):
    monkeypatch.setattr(steps.shell, "run_fix_session", lambda *a, **k: pytest.fail("no fix round"))
    step = {"type": "shell", "cmd": "exit 127", "failure_kind": "outcome", "fix_round": {"max": 1, "agent": "builder"}}
    res = shell._step_shell(_ctx_with_agent(tmp_path), step, NOOP)
    assert res["ok"] is False and res["failure_kind"] == "environment"  # 127 → environment, no fix


def test_missing_agent_step_skips_and_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(steps.shell, "run_fix_session", lambda *a, **k: pytest.fail("no fix round"))
    step = {"type": "shell", "cmd": "exit 1", "failure_kind": "outcome", "fix_round": {"max": 1, "agent": "nope"}}
    emitted = []
    res = shell._step_shell(_ctx_with_agent(tmp_path), step, emitted.append)
    assert res["ok"] is False
    # The warning is i18n'd (en/de); the agent name (repr) is the language-independent marker.
    assert any("'nope'" in m for m in emitted)


def test_gate_fix_no_backend_skips_and_fails_as_today(tmp_path, monkeypatch):
    """A resolved agent step without a usable backend (legacy `cmd`) is skipped, never a failure."""
    monkeypatch.setattr(steps.shell, "run_fix_session", lambda *a, **k: None)
    step = {"type": "shell", "cmd": "exit 1", "failure_kind": "outcome", "fix_round": {"max": 1, "agent": "builder"}}
    emitted = []
    res = shell._step_shell(_ctx_with_agent(tmp_path), step, emitted.append)
    assert res["ok"] is False
    assert res["failure_kind"] == "outcome"  # the gate's own class, not environment
    assert any("'builder'" in m for m in emitted)


def test_gate_fix_attributes_usage_on_success(tmp_path, monkeypatch):
    def _fix(ctx, agent_step, fr, gate_cmd, gate_output, emit):
        (tmp_path / "fixed").write_text("x")
        return {"ok": True, "summary": "fixed", "usage": {"model": "m", "prompt_tokens": 7}}

    monkeypatch.setattr(steps.shell, "run_fix_session", _fix)
    step = {
        "type": "shell",
        "cmd": "test -f fixed && echo ok",
        "failure_kind": "outcome",
        "fix_round": {"max": 2, "agent": "builder"},
    }
    res = shell._step_shell(_ctx_with_agent(tmp_path), step, NOOP)
    assert res["ok"] is True
    assert res["fix_rounds"] == 1
    assert res["usage"] == {"model": "m", "prompt_tokens": 7}


def test_gate_fix_exhaustion_attributes_usage_and_rounds(tmp_path, monkeypatch):
    calls = []

    def _fix(ctx, agent_step, fr, gate_cmd, gate_output, emit):
        calls.append(1)
        return {"ok": True, "summary": "tried", "usage": {"prompt_tokens": 3, "completion_tokens": 1}}

    monkeypatch.setattr(steps.shell, "run_fix_session", _fix)
    step = {"type": "shell", "cmd": "exit 1", "failure_kind": "outcome", "fix_round": {"max": 2, "agent": "builder"}}
    res = shell._step_shell(_ctx_with_agent(tmp_path), step, NOOP)
    assert res["ok"] is False
    assert res["failure_kind"] == "outcome"
    assert len(calls) == 2
    assert res["fix_rounds"] == 2
    assert res["usage"] == {"prompt_tokens": 6, "completion_tokens": 2}


def test_gate_fix_session_failure_attributes_usage_and_rounds(tmp_path, monkeypatch):
    def _fix(ctx, agent_step, fr, gate_cmd, gate_output, emit):
        return {"ok": False, "summary": "boom", "failure_kind": "environment", "usage": {"prompt_tokens": 9}}

    monkeypatch.setattr(steps.shell, "run_fix_session", _fix)
    step = {"type": "shell", "cmd": "exit 1", "failure_kind": "outcome", "fix_round": {"max": 2, "agent": "builder"}}
    res = shell._step_shell(_ctx_with_agent(tmp_path), step, NOOP)
    assert res["ok"] is False
    assert res["failure_kind"] == "environment"  # the fix session's own class
    assert res["fix_rounds"] == 1
    assert res["usage"] == {"prompt_tokens": 9}
