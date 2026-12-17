"""Engine-driven gate-fix rounds (ADR 0097): visible records, per-round commits, connection resolution."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from fabrikant import connections, engine
from fabrikant.engine import run_loop
from fabrikant.i18n import t
from fabrikant.steprecords import EXTRA_RECORDS_KEY, effective_status

_STEPS = """\
- name: changes
  type: agent
  backend: opencode
  model: m
  prompt: build it
  extra_context:
    - {name: builder_note, value: "builder context body"}
- name: test
  type: shell
  cmd: test -f fixed
  failure_kind: outcome
  fix_round: {max: 2, agent: changes}
- name: ship
  type: shell
  cmd: echo shipped
"""


def _spec(projects_dir, tmp_path, name: str, steps: str = _STEPS, project_extra: str = ""):
    root = tmp_path / f"root-{name}"
    root.mkdir()
    for args in (["init", "-q"], ["config", "user.email", "t@e"], ["config", "user.name", "t"]):
        subprocess.run(["git", "-C", str(root), *args], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-q", "--allow-empty", "-m", "init"], check=True)
    body = "\n".join("    " + ln for ln in steps.splitlines())
    project = f"extra_context:\n{project_extra}" if project_extra else ""
    (projects_dir / f"{name}.fabrikant.yaml").write_text(
        f"name: {name}\nroot: {root}\n{project}loops:\n  s:\n    steps:\n{body}\n"
    )
    return root


@pytest.fixture
def fake_agent(monkeypatch):
    """The loop's own agent step passes; fix sessions run the scripted ``fixes`` (callables on the root)."""
    calls: dict = {"fixes": [], "sessions": [], "connections": []}
    orig_dispatch = engine._dispatch_step

    def dispatch(ctx, step, emit):
        if step["type"] == "agent":
            return {"ok": True, "summary": "built"}
        return orig_dispatch(ctx, step, emit)

    def session(ctx, step, emit, backend, prompt):
        calls["sessions"].append((step["name"], backend, prompt))
        return calls["fixes"].pop(0)(ctx)

    orig_apply = connections.apply_to_step

    def apply(step):
        calls["connections"].append(step.get("name"))
        return orig_apply(step)

    monkeypatch.setattr(engine, "_dispatch_step", dispatch)
    monkeypatch.setattr(engine, "_step_agent_backend", session)
    monkeypatch.setattr(connections, "apply_to_step", apply)
    return calls


def _write_fix(ctx):
    (Path(ctx["workdir"]) / "fixed").write_text("x")
    return {"ok": True, "summary": "fixed", "usage": {"total_tokens": 7, "model": "m"}}


def _noop_fix(ctx):
    return {"ok": True, "summary": "tried"}


def _names(n):
    return [t("gate_fix.fix_name", gate="test", n=n), t("gate_fix.retry_name", gate="test", n=n)]


def test_gate_fixed_in_one_round_continues_to_ship(runs_dir, projects_dir, tmp_path, fake_agent):
    root = _spec(projects_dir, tmp_path, "gf_one")
    fake_agent["fixes"] = [_write_fix]
    rec = run_loop("gf_one", "s")
    assert rec["status"] == "pass"
    test = next(s for s in rec["steps"] if s["name"] == "test")
    assert test["status"] == "fail" and test["failure_kind"] == "outcome"  # the original record is kept
    extras = test[EXTRA_RECORDS_KEY]
    assert [e["name"] for e in extras] == _names(1)
    assert [e["status"] for e in extras] == ["pass", "pass"]
    assert extras[0]["usage"]["total_tokens"] == 7 and "fixed" in extras[0]["output"]
    assert effective_status(test) == "pass"
    assert rec["steps"][-1]["name"] == "ship" and rec["steps"][-1]["status"] == "pass"
    log = subprocess.run(["git", "-C", str(root), "log", "--format=%s"], capture_output=True, text=True).stdout
    assert log.splitlines()[0] == "fix(gate): test round 1"
    # The fix session resolves its agent step through the connection layer, named like its record.
    assert t("gate_fix.fix_name", gate="test", n=1) in fake_agent["connections"]
    name, backend, prompt = fake_agent["sessions"][0]
    assert name == _names(1)[0] and backend == "opencode" and "test -f fixed" in prompt
    assert "builder context body" in prompt  # the builder step's extra_context is kept
    # Stored records round-trip with their extra records (store + API read the same record).
    stored = engine.get_run(rec["id"], "gf_one")
    assert [e["name"] for e in next(s for s in stored["steps"] if s["name"] == "test")[EXTRA_RECORDS_KEY]] == _names(1)


def test_second_failure_fails_the_run_as_today(runs_dir, projects_dir, tmp_path, fake_agent):
    _spec(projects_dir, tmp_path, "gf_two")
    fake_agent["fixes"] = [_noop_fix, _noop_fix]
    rec = run_loop("gf_two", "s")
    assert rec["status"] == "fail"
    test = next(s for s in rec["steps"] if s["name"] == "test")
    assert [e["name"] for e in test[EXTRA_RECORDS_KEY]] == _names(1) + _names(2)
    assert effective_status(test) == "fail"
    assert all(s["name"] != "ship" for s in rec["steps"])


def test_invalid_connection_fails_the_fix_session_as_environment(
    runs_dir, projects_dir, tmp_path, fake_agent, monkeypatch
):
    _spec(projects_dir, tmp_path, "gf_conn")

    def bad(step):
        if step["type"] == "agent":
            raise connections.InvalidConnection("unknown connection 'x'")
        return step

    monkeypatch.setattr(connections, "apply_to_step", bad)
    rec = run_loop("gf_conn", "s")
    test = next(s for s in rec["steps"] if s["name"] == "test")
    fix = test[EXTRA_RECORDS_KEY][0]
    assert rec["status"] == "fail" and fix["status"] == "fail" and fix["failure_kind"] == "environment"
    assert not fake_agent["sessions"]


def test_agent_step_without_backend_fails_the_fix_session(runs_dir, projects_dir, tmp_path, fake_agent, monkeypatch):
    _spec(projects_dir, tmp_path, "gf_nobe")
    monkeypatch.setattr(engine, "agent_backend_name", lambda step: "")
    rec = run_loop("gf_nobe", "s")
    fix = next(s for s in rec["steps"] if s["name"] == "test")[EXTRA_RECORDS_KEY][0]
    assert fix["failure_kind"] == "environment" and fix["status"] == "fail"


def test_fix_session_gets_project_extra_context(runs_dir, projects_dir, tmp_path, fake_agent):
    _spec(
        projects_dir,
        tmp_path,
        "gf_project_ctx",
        project_extra='  - {name: project_note, value: "project context body"}\n',
    )
    fake_agent["fixes"] = [_write_fix]
    rec = run_loop("gf_project_ctx", "s")
    assert rec["status"] == "pass"
    prompt = fake_agent["sessions"][0][2]
    assert "project context body" in prompt and "builder context body" in prompt


def test_without_fix_round_the_gate_fails_without_extra_records(runs_dir, projects_dir, tmp_path, fake_agent):
    _spec(projects_dir, tmp_path, "gf_off", _STEPS.replace("  fix_round: {max: 2, agent: changes}\n", ""))
    rec = run_loop("gf_off", "s")
    test = next(s for s in rec["steps"] if s["name"] == "test")
    assert rec["status"] == "fail" and EXTRA_RECORDS_KEY not in test and not fake_agent["sessions"]


def test_gate_retry_reporting_done_ends_the_run(runs_dir, projects_dir, tmp_path, fake_agent):
    steps = _STEPS.replace("cmd: test -f fixed", 'cmd: "test -f fixed && echo ::fabrikant-done::"').replace(
        "  failure_kind: outcome\n", "  done_marker: true\n  failure_kind: outcome\n", 1
    )
    _spec(projects_dir, tmp_path, "gf_done", steps)
    fake_agent["fixes"] = [_write_fix]
    rec = run_loop("gf_done", "s")
    assert rec["status"] == "pass"
    test = next(s for s in rec["steps"] if s["name"] == "test")
    assert effective_status(test) == "pass"
    assert test[EXTRA_RECORDS_KEY][-1]["name"] == _names(1)[1] and test[EXTRA_RECORDS_KEY][-1]["status"] == "pass"
    ship = next(s for s in rec["steps"] if s["name"] == "ship")
    assert ship["status"] == "skipped"
