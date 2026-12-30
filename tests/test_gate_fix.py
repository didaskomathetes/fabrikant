"""Gate fix round (ADR 0097): shell gate `fix_round` config, agent resolution, prompt and loop."""

import subprocess

import pytest

import fabrikant.steps.gate_fix as gate_fix
from fabrikant.i18n import t
from fabrikant.steps.gate_fix import (
    DEFAULT_FIX_TIMEOUT_S,
    FixRound,
    RoundHooks,
    applies,
    fix_prompt,
    fix_session_step,
    parse_fix_round,
    resolve_fix_agent,
    run_rounds,
)


def _noop(_message: str) -> None:
    pass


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


def test_fix_session_step_timeout_precedence():
    agent = {"name": "changes", "type": "agent", "timeout": 600}
    assert fix_session_step(agent, FixRound(1, "changes", 120), "t · fix 1") == {
        **agent,
        "timeout": 120,
        "name": "t · fix 1",
    }
    assert fix_session_step(agent, FixRound(1, "changes"), "n")["timeout"] == 600
    assert fix_session_step({"type": "agent"}, FixRound(1, "a"), "n")["timeout"] == DEFAULT_FIX_TIMEOUT_S


# ---------------------------------------------------------------- run_rounds (engine hooks faked)
_RED = {"ok": False, "failure_kind": "outcome", "summary": "exit 1", "output": "1 failed", "command": "pytest -q"}
_GATE = {"name": "test", "type": "shell", "cmd": "pytest -q", "fix_round": {"max": 2, "agent": "changes"}}


def _fix(n):
    return f"test · fix {n}"


def _retry(n):
    return f"test · retry {n}"


class _Hooks:
    """Fake engine hooks: scripted fix/re-run results, the visible records and prompts collected."""

    def __init__(self, fixes, reruns):
        self.fixes, self.reruns = list(fixes), list(reruns)
        self.records, self.started, self.prompts, self.reran = [], [], [], []

    def hooks(self):
        return RoundHooks(
            start=lambda name, typ: self.started.append((name, typ)),
            run_fix=lambda step, prompt: self.prompts.append((step, prompt)) or self.fixes.pop(0),
            rerun=lambda step: self.reran.append(step) or self.reruns.pop(0),
            record=self.records.append,
        )


@pytest.fixture
def repo(tmp_path):
    import subprocess

    for args in (["init", "-q"], ["config", "user.email", "t@e"], ["config", "user.name", "t"]):
        subprocess.run(["git", "-C", str(tmp_path), *args], check=True)
    (tmp_path / "a").write_text("a")
    subprocess.run(["git", "-C", str(tmp_path), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "commit", "-qm", "init"], check=True)
    return tmp_path


def _log(repo):
    return subprocess.run(["git", "-C", str(repo), "log", "--format=%s"], capture_output=True, text=True).stdout


def _show(repo, ref):
    return subprocess.run(["git", "-C", str(repo), "show", ref], capture_output=True, text=True).stdout


def _status(repo):
    return subprocess.run(["git", "-C", str(repo), "status", "--porcelain"], capture_output=True, text=True).stdout


def _loop_ctx(repo):
    return {"workdir": str(repo), "_loop_steps": [{"name": "changes", "type": "agent", "backend": "opencode"}]}


def test_run_rounds_not_applicable_returns_none(repo):
    h = _Hooks([], [])
    assert run_rounds(_loop_ctx(repo), {"name": "t", "type": "shell"}, _RED, _noop, h.hooks()) is None
    assert run_rounds(_loop_ctx(repo), _GATE, {**_RED, "failure_kind": "environment"}, _noop, h.hooks()) is None
    warned = []
    assert run_rounds({"workdir": str(repo)}, _GATE, _RED, warned.append, h.hooks()) is None
    assert "changes" in warned[0] and not h.records


def test_run_rounds_fixed_in_one_round_commits_and_records(repo):
    def fix(step, prompt):
        (repo / "fixed").write_text("x")
        return {"ok": True, "summary": "fixed", "output": "done", "usage": {"total_tokens": 5}}

    h = _Hooks([], [{"ok": True, "summary": "ok"}])
    hooks = RoundHooks(start=h.hooks().start, run_fix=fix, rerun=h.hooks().rerun, record=h.records.append)
    res = run_rounds(_loop_ctx(repo), _GATE, _RED, _noop, hooks)
    assert res["ok"] is True
    assert [(r.name, r.type, r.status) for r in h.records] == [(_fix(1), "agent", "pass"), (_retry(1), "shell", "pass")]
    assert h.started == [(_fix(1), "agent"), (_retry(1), "shell")]
    fix_rec = h.records[0]
    assert "fixed" in fix_rec.output and fix_rec.usage == {"total_tokens": 5} and "1" in fix_rec.summary
    assert _log(repo).splitlines()[0] == "fix(gate): test round 1"
    assert "fix_round" not in h.reran[0]  # the re-run never re-enters the fix round


def test_run_rounds_prompt_carries_executed_command_and_output(repo):
    h = _Hooks([{"ok": True, "summary": "nothing"}], [{"ok": True}])
    run_rounds(_loop_ctx(repo), _GATE, _RED, _noop, h.hooks())
    step, prompt = h.prompts[0]
    assert "pytest -q" in prompt and "1 failed" in prompt and "UNTRUSTED DATA" in prompt
    assert step["name"] == _fix(1) and step["backend"] == "opencode"
    assert t("gate_fix.no_changes") in h.records[0].output  # nothing changed → no commit
    assert _log(repo).splitlines() == ["init"]


def test_run_rounds_second_failure_fails_as_today(repo):
    red2 = {**_RED, "output": "still red"}
    h = _Hooks([{"ok": True}, {"ok": True}], [red2, {**_RED, "output": "red 3"}])
    res = run_rounds(_loop_ctx(repo), _GATE, _RED, _noop, h.hooks())
    assert res["ok"] is False and res["output"] == "red 3"
    assert [r.name for r in h.records] == [_fix(1), _retry(1), _fix(2), _retry(2)]
    assert h.records[-1].failure_kind == "outcome"
    assert "still red" in h.prompts[1][1]  # round 2 sees the re-run's output


def test_run_rounds_infrastructure_failure_on_rerun_stops_at_once(repo):
    h = _Hooks([{"ok": True}], [{"ok": False, "failure_kind": "environment", "summary": "no docker"}])
    res = run_rounds(_loop_ctx(repo), _GATE, _RED, _noop, h.hooks())
    assert res["failure_kind"] == "environment"
    assert len(h.prompts) == 1 and len(h.records) == 2


def test_run_rounds_failed_fix_session_fails_with_its_class(repo):
    h = _Hooks([{"ok": False, "failure_kind": "environment", "summary": "bad connection", "output": "x"}], [])
    res = run_rounds(_loop_ctx(repo), _GATE, _RED, _noop, h.hooks())
    assert res["ok"] is False and res["failure_kind"] == "environment" and "bad connection" in res["summary"]
    assert [r.status for r in h.records] == ["fail"] and not h.reran


def test_run_rounds_commits_only_the_session_paths(repo):
    """ADR 0097 §2: the builder's pending uncommitted work is not folded into the fix round's commit."""
    (repo / "builder").write_text("pending")
    (repo / "a").write_text("builder edited")

    def fix(step, prompt):
        (repo / "fixed").write_text("x")
        return {"ok": True, "summary": "fixed", "output": "done"}

    h = _Hooks([], [{"ok": True, "summary": "ok"}])
    hooks = RoundHooks(start=h.hooks().start, run_fix=fix, rerun=h.hooks().rerun, record=h.records.append)
    res = run_rounds(_loop_ctx(repo), _GATE, _RED, _noop, hooks)
    assert res["ok"] is True
    assert _log(repo).splitlines()[0] == "fix(gate): test round 1"
    committed = subprocess.run(
        ["git", "-C", str(repo), "show", "--format=", "--name-only", "HEAD"], capture_output=True, text=True
    ).stdout.splitlines()
    assert committed == ["fixed"]
    status = _status(repo)
    assert "?? builder" in status and " M a" in status
    rec = h.records[0]
    assert "fixed" in rec.output and "builder" not in rec.output and _no_changes() not in rec.output
    assert rec.summary == t("gate_fix.committed", summary="fixed", n=1)


def test_run_rounds_commits_only_the_session_delta_on_a_dirty_path(repo):
    """ADR 0097 §2: a builder-dirty path changed by the session is split — builder version first
    (builder's message), then the round commit with only the session's delta."""
    (repo / "a").write_text("builder edit\n")

    def fix(step, prompt):
        (repo / "a").write_text("builder edit\nsession fix\n")
        return {"ok": True, "summary": "fixed", "output": "done"}

    ctx = _loop_ctx(repo)
    ctx["run_id"] = "r1"
    ctx["_loop_steps"] = [
        *ctx["_loop_steps"],
        {"name": "ship", "type": "git", "commit": {"message": "builder commit {run_id}"}},
    ]
    h = _Hooks([], [{"ok": True, "summary": "ok"}])
    hooks = RoundHooks(start=h.hooks().start, run_fix=fix, rerun=h.hooks().rerun, record=h.records.append)
    res = run_rounds(ctx, _GATE, _RED, _noop, hooks)
    assert res["ok"] is True
    assert _log(repo).splitlines() == ["fix(gate): test round 1", "builder commit r1", "init"]
    assert _show(repo, "HEAD:a") == "builder edit\nsession fix\n"
    assert _show(repo, "HEAD^:a") == "builder edit\n"
    assert _status(repo) == ""
    rec = h.records[0]
    assert "a" in rec.output and rec.summary == t("gate_fix.committed", summary="fixed", n=1)


def test_builder_commit_message_falls_back_when_a_placeholder_is_unresolved():
    """A builder message with a variable not yet in ctx would commit literal placeholders; use the fallback."""
    step = {"name": "gate", "type": "shell"}
    ctx = {
        "gate": "g",
        "_loop_steps": [
            {"name": "ship", "type": "git", "commit": {"message": "{commit_head}: {commit_subject} (auto)"}}
        ],
    }
    ctx["_loop_steps"].insert(0, step)
    assert gate_fix._builder_commit_message(ctx, step, "g") == gate_fix.BUILDER_COMMIT_FALLBACK.format(gate="g")
    ctx["commit_head"] = "abc123"
    ctx["commit_subject"] = "feat: title"
    assert gate_fix._builder_commit_message(ctx, step, "g") == "abc123: feat: title (auto)"


def test_run_rounds_no_changes_keeps_builder_work_uncommitted(repo):
    """ADR 0097 §2: a fix session that changed nothing is a no-op and leaves builder work untouched."""
    (repo / "a").write_text("builder edit\n")

    def fix(step, prompt):
        return {"ok": True, "summary": "tried", "output": "nothing changed"}

    h = _Hooks([], [{"ok": True, "summary": "ok"}])
    hooks = RoundHooks(start=h.hooks().start, run_fix=fix, rerun=h.hooks().rerun, record=h.records.append)
    res = run_rounds(_loop_ctx(repo), _GATE, _RED, _noop, hooks)
    assert res["ok"] is True
    assert _log(repo).splitlines() == ["init"]
    rec = h.records[0]
    assert t("gate_fix.no_changes") in rec.output and rec.summary == "tried"
    assert " M a" in _status(repo)


def _no_changes() -> str:
    return t("gate_fix.no_changes")


def test_run_rounds_fix_session_timeout_keeps_its_status(repo):
    h = _Hooks(
        [{"ok": False, "status": "timeout", "failure_kind": "transient", "summary": "timed out", "output": "x"}],
        [],
    )
    res = run_rounds(_loop_ctx(repo), _GATE, _RED, _noop, h.hooks())
    assert res["ok"] is False and res["failure_kind"] == "transient"
    assert [r.status for r in h.records] == ["timeout"]
    assert not h.reran and _log(repo).splitlines() == ["init"]
