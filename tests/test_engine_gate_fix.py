"""Engine-driven gate-fix rounds (ADR 0097): visible records, per-round commits, connection resolution.

Also covers the timeout class of a step (ADR 0101, proposed): a timed-out step keeps its declared
``failure_kind``, and a timed-out ``outcome`` gate gets its fix rounds like any other outcome failure —
including a cancel inside those rounds, which still ends the run canceled (ADR 0098)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from helpers import stored_run

from fabrikant import cancellation, connections, engine, kpis, runs, secrets
from fabrikant.engine import run_loop
from fabrikant.runmodel import StepStatus, TimeoutReason
from fabrikant.runstore import parse_run
from fabrikant.steprecords import EXTRA_RECORDS_KEY, effective_status, effective_summary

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

    orig_resolve = connections.resolve_step

    def resolve(step):
        calls["connections"].append(step.get("name"))
        return orig_resolve(step)

    monkeypatch.setattr(engine, "_dispatch_step", dispatch)
    monkeypatch.setattr(engine, "_step_agent_backend", session)
    monkeypatch.setattr(connections, "resolve_step", resolve)
    return calls


def _write_fix(ctx):
    (Path(ctx["workdir"]) / "fixed").write_text("x")
    return {"ok": True, "summary": "fixed", "usage": {"total_tokens": 7, "model": "m"}}


def _noop_fix(ctx):
    return {"ok": True, "summary": "tried"}


def _names(n):
    return [f"test · fix {n}", f"test · retry {n}"]


def test_gate_fixed_in_one_round_continues_to_ship(runs_dir, projects_dir, tmp_path, fake_agent):
    root = _spec(projects_dir, tmp_path, "gf_one")
    fake_agent["fixes"] = [_write_fix]
    rec = run_loop("gf_one", "s")
    assert rec["status"] == "pass"
    test = next(s for s in rec["steps"] if s["name"] == "test")
    assert test["status"] == "fail" and test["failure_kind"] == "outcome"  # the original record is kept
    extras = test[EXTRA_RECORDS_KEY]
    assert [e["name"] for e in extras] == _names(1)
    assert [e["kind"] for e in extras] == ["fix", "retry"]
    assert [e["status"] for e in extras] == ["pass", "pass"]
    assert extras[0]["usage"]["total_tokens"] == 7 and "fixed" in extras[0]["output"]
    assert effective_status(test) == "pass"
    assert effective_summary(test) == extras[-1]["summary"]  # the passing retry's summary
    assert rec["steps"][-1]["name"] == "ship" and rec["steps"][-1]["status"] == "pass"
    shown = runs.show_run(rec["id"], "gf_one")
    assert shown is not None and "✔ test" in shown and "✖ test" not in shown
    log = subprocess.run(["git", "-C", str(root), "log", "--format=%s"], capture_output=True, text=True).stdout
    assert log.splitlines()[0] == "fix(gate): test round 1"
    # The fix session resolves its agent step through the connection layer, named like its record.
    assert "test · fix 1" in fake_agent["connections"]
    name, backend, prompt = fake_agent["sessions"][0]
    assert name == _names(1)[0] and backend == "opencode" and "test -f fixed" in prompt
    assert "builder context body" in prompt  # the builder step's extra_context is kept
    # Stored records round-trip with their extra records (store + API read the same record).
    stored = engine.get_run(rec["id"], "gf_one")
    assert [e["name"] for e in next(s for s in stored["steps"] if s["name"] == "test")[EXTRA_RECORDS_KEY]] == _names(1)


def test_gate_fix_rounds_publish_running_extras_to_the_store(runs_dir, projects_dir, tmp_path, fake_agent, monkeypatch):
    """The stored record shows the active fix/retry round as running before the round finishes."""
    from fabrikant.runstore import STORE

    _spec(projects_dir, tmp_path, "gf_live")
    snapshots = []

    def snapshot(ctx, label):
        stored = STORE.get_record(ctx["run_id"], ctx["project"])
        test = next(s for s in stored["steps"] if s["name"] == "test")
        snapshots.append((label, [(e["name"], e["status"]) for e in test.get(EXTRA_RECORDS_KEY, [])]))

    def live_fix(label, fix):
        def run(ctx):
            snapshot(ctx, label)
            return fix(ctx)

        return run

    fake_agent["fixes"] = [live_fix("fix 1", _noop_fix), live_fix("fix 2", _write_fix)]
    dispatch = engine._dispatch_step
    retries = 0

    def spy(ctx, step, emit):
        nonlocal retries
        if step["type"] == "shell" and step.get("name") == "test" and "fix_round" not in step:
            retries += 1
            snapshot(ctx, f"retry {retries}")
        return dispatch(ctx, step, emit)

    monkeypatch.setattr(engine, "_dispatch_step", spy)
    rec = run_loop("gf_live", "s")
    assert rec["status"] == "pass"
    assert snapshots == [
        ("fix 1", [("test · fix 1", "running")]),
        ("retry 1", [("test · fix 1", "pass"), ("test · retry 1", "running")]),
        ("fix 2", [("test · fix 1", "pass"), ("test · retry 1", "fail"), ("test · fix 2", "running")]),
        (
            "retry 2",
            [
                ("test · fix 1", "pass"),
                ("test · retry 1", "fail"),
                ("test · fix 2", "pass"),
                ("test · retry 2", "running"),
            ],
        ),
    ]
    stored = stored_run(rec["id"], "gf_live")
    test = next(s for s in stored["steps"] if s["name"] == "test")
    assert [(e["name"], e["status"]) for e in test[EXTRA_RECORDS_KEY]] == [
        ("test · fix 1", "pass"),
        ("test · retry 1", "fail"),
        ("test · fix 2", "pass"),
        ("test · retry 2", "pass"),
    ]


def test_cancel_during_fix_rounds_drops_the_running_placeholder_from_the_store(
    runs_dir, projects_dir, tmp_path, fake_agent
):
    _spec(projects_dir, tmp_path, "gf_cancel_live")

    def cancel_fix(ctx):
        raise cancellation.RunCanceled("fix-part")

    fake_agent["fixes"] = [cancel_fix]
    rec = run_loop("gf_cancel_live", "s")
    test = next(s for s in rec["steps"] if s["name"] == "test")
    assert test["status"] == "canceled"
    assert test.get(EXTRA_RECORDS_KEY, []) == []
    stored = stored_run(rec["id"], "gf_cancel_live")
    stored_test = next(s for s in stored["steps"] if s["name"] == "test")
    assert stored_test.get(EXTRA_RECORDS_KEY, []) == []


def test_second_failure_fails_the_run_as_today(runs_dir, projects_dir, tmp_path, fake_agent):
    _spec(projects_dir, tmp_path, "gf_two")
    fake_agent["fixes"] = [_noop_fix, _noop_fix]
    rec = run_loop("gf_two", "s")
    assert rec["status"] == "fail"
    test = next(s for s in rec["steps"] if s["name"] == "test")
    assert test["status"] == "fail" and test["failure_kind"] == "outcome"  # still failing after all rounds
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
        return step, ""

    monkeypatch.setattr(connections, "resolve_step", bad)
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


# ------------------------------------------------------------------ step timeouts (ADR 0101, proposed)

_HANG_STEPS = """\
- name: slow
  type: shell
  cmd: echo hanging; echo oops >&2; sleep 30
  timeout: 1
"""

_HANG_GATE = """\
- name: changes
  type: agent
  backend: opencode
  model: m
  prompt: build it
- name: test
  type: shell
  cmd: "test -f fixed || sleep 30"
  timeout: 2
  failure_kind: outcome
  fix_round: {max: 2, agent: changes}
- name: ship
  type: shell
  cmd: echo shipped
"""


def test_timed_out_step_keeps_its_declared_failure_kind(runs_dir, projects_dir, tmp_path):
    """A timed-out shell step with `failure_kind: outcome` is recorded as `outcome` (not `unknown`)."""
    _spec(projects_dir, tmp_path, "to_kind", _HANG_STEPS + "  failure_kind: outcome\n")
    rec = run_loop("to_kind", "s")
    assert rec["status"] == "fail"
    assert rec["failure_kind"] == "outcome"  # the run's class (KPIs, retry) follows the declared kind
    slow = next(s for s in rec["steps"] if s["name"] == "slow")
    assert slow["status"] == "timeout" and slow["failure_kind"] == "outcome"
    # The output read before the kill (stdout + stderr) stays in the record.
    assert slow["output"] == "hanging\n[stderr]\noops"


def test_timeout_failure_result_handles_text_and_missing_output():
    """`TimeoutExpired` carries bytes from `communicate`; a manual/text result and missing stderr stay text."""
    exc = subprocess.TimeoutExpired(["sh", "-c", "x"], 1, output="already text", stderr=None)
    res = engine._timeout_failure_result({"cmd": "x", "timeout": 1, "failure_kind": "outcome"}, "slow", exc, {})
    assert res["ok"] is False and res["status"] == "timeout"
    assert res["failure_kind"] == "outcome" and res["output"] == "already text" and res["command"] == "x"


def test_timeout_failure_result_redacts_output_and_carries_the_executed_command(monkeypatch):
    """The partial output is redacted before record and fix prompt (like a normal shell failure's output);
    the command is the executed one: the `sh -c …` argv when the runtime carries it, else the substituted
    template (another runtime's argv is the container client's, never the shell command)."""
    secret = "super-secret-value-123"
    monkeypatch.setattr(secrets, "_env_secrets", [secret])
    step = {"cmd": "make {target}", "timeout": 1, "failure_kind": "outcome"}
    host_exc = subprocess.TimeoutExpired(
        ["sh", "-c", f"echo {secret}; make test"], 1, output=f"boom {secret}\n".encode(), stderr=None
    )
    res = engine._timeout_failure_result(step, "slow", host_exc, {"target": "test"})
    assert secret not in res["output"] and secrets.REDACTED in res["output"]
    assert res["command"] == f"echo {secrets.REDACTED}; make test"  # the executed command, redacted
    sandbox_exc = subprocess.TimeoutExpired(["docker", "run", "--rm", "img"], 1, output="x", stderr=None)
    res = engine._timeout_failure_result(step, "slow", sandbox_exc, {"target": "unit"})
    assert res["command"] == "make unit"  # substituted template, not the container client's argv


def test_timed_out_step_without_declared_kind_stays_unknown(runs_dir, projects_dir, tmp_path):
    """No declared `failure_kind` → the timeout keeps today's class: `unknown`."""
    _spec(projects_dir, tmp_path, "to_unknown", _HANG_STEPS)
    rec = run_loop("to_unknown", "s")
    assert rec["status"] == "fail"
    assert rec["failure_kind"] == "unknown"  # unchanged default when no kind is declared
    slow = next(s for s in rec["steps"] if s["name"] == "slow")
    assert slow["status"] == "timeout" and slow["failure_kind"] == "unknown"


def test_fix_round_runs_on_a_timed_out_outcome_step(runs_dir, projects_dir, tmp_path, fake_agent):
    """A timed-out `outcome` gate with `fix_round` gets its rounds: the fix unhangs the gate, the run continues."""
    _spec(projects_dir, tmp_path, "gf_timeout", _HANG_GATE)
    fake_agent["fixes"] = [_write_fix]
    rec = run_loop("gf_timeout", "s")
    assert rec["status"] == "pass"
    test = next(s for s in rec["steps"] if s["name"] == "test")
    assert test["status"] == "timeout" and test["failure_kind"] == "outcome"  # the gate's own record stays a timeout
    assert effective_status(test) == "pass"
    assert effective_summary(test) == test[EXTRA_RECORDS_KEY][-1]["summary"]
    assert [e["name"] for e in test[EXTRA_RECORDS_KEY]] == _names(1)
    assert rec["steps"][-1]["name"] == "ship" and rec["steps"][-1]["status"] == "pass"
    # The fix prompt carries the hung gate's command (untrusted data).
    assert "test -f fixed || sleep 30" in fake_agent["sessions"][0][2]


def test_fix_round_on_a_gate_that_keeps_timing_out(runs_dir, projects_dir, tmp_path, fake_agent):
    """A re-run that hangs again fails with the gate's declared kind; the rounds continue until exhausted."""
    steps = _HANG_GATE.replace('cmd: "test -f fixed || sleep 30"', "cmd: sleep 30").replace("timeout: 2", "timeout: 1")
    _spec(projects_dir, tmp_path, "gf_timeout_stuck", steps)
    fake_agent["fixes"] = [_noop_fix, _noop_fix]
    rec = run_loop("gf_timeout_stuck", "s")
    assert rec["status"] == "fail"
    test = next(s for s in rec["steps"] if s["name"] == "test")
    assert test["status"] == "timeout" and test["failure_kind"] == "outcome"
    extras = test[EXTRA_RECORDS_KEY]
    assert [e["name"] for e in extras] == _names(1) + _names(2)
    assert [e["status"] for e in extras if e["type"] == "shell"] == ["timeout", "timeout"]
    assert all(s["name"] != "ship" for s in rec["steps"])


def test_cancel_during_fix_rounds_ends_the_run_canceled(runs_dir, projects_dir, tmp_path, fake_agent):
    """ADR 0098: a cancel inside the fix rounds of a plain (non-timeout) gate failure also ends the
    run `canceled` — and the canceled step must not keep the gate's failure class (the store allows
    `failure_kind` only on fail/timeout/error steps)."""
    _spec(projects_dir, tmp_path, "gf_cancel", _STEPS)

    def cancel_fix(ctx):
        raise cancellation.RunCanceled("fix-part")

    fake_agent["fixes"] = [cancel_fix]
    rec = run_loop("gf_cancel", "s")
    assert rec["status"] == "canceled"
    test = next(s for s in rec["steps"] if s["name"] == "test")
    assert test["status"] == "canceled" and "failure_kind" not in test
    assert "fix-part" in test["output"]
    assert all(s["name"] != "ship" for s in rec["steps"])


def test_cancel_after_a_failed_retry_keeps_the_step_effectively_canceled(runs_dir, projects_dir, tmp_path, fake_agent):
    """ADR 0098: a cancel in a later fix round wins over the earlier failed retry for the read model."""
    _spec(projects_dir, tmp_path, "gf_cancel_retry", _STEPS)

    def cancel_fix(ctx):
        raise cancellation.RunCanceled("fix-2")

    fake_agent["fixes"] = [_noop_fix, cancel_fix]
    rec = run_loop("gf_cancel_retry", "s")
    assert rec["status"] == "canceled"
    test = next(s for s in rec["steps"] if s["name"] == "test")
    assert test["status"] == "canceled" and "failure_kind" not in test
    retries = [e for e in test[EXTRA_RECORDS_KEY] if e["type"] == "shell"]
    assert retries and retries[-1]["status"] == "fail"  # retry 1 failed before fix 2 was canceled
    assert effective_status(test) == "canceled"
    assert effective_summary(test) == test["summary"]


def test_cancel_during_fix_rounds_of_a_timed_out_gate_ends_the_run_canceled(
    runs_dir, projects_dir, tmp_path, fake_agent
):
    """ADR 0098: a cancel inside the fix rounds started from the timeout handler still ends the run
    `canceled` — the timeout branch catches it itself (the sibling `except` cannot reach into it)."""
    _spec(projects_dir, tmp_path, "gf_timeout_cancel", _HANG_GATE)

    def cancel_fix(ctx):
        raise cancellation.RunCanceled("fix-part", "fix-err")

    fake_agent["fixes"] = [cancel_fix]
    rec = run_loop("gf_timeout_cancel", "s")
    assert rec["status"] == "canceled"
    test = next(s for s in rec["steps"] if s["name"] == "test")
    assert test["status"] == "canceled" and "failure_kind" not in test  # the timeout class does not survive the cancel
    assert "fix-part" in test["output"] and "[stderr]" in test["output"] and "fix-err" in test["output"]
    assert all(s["name"] != "ship" for s in rec["steps"])


def test_cancel_during_a_gate_rerun_after_a_timeout_ends_the_run_canceled(
    runs_dir, projects_dir, tmp_path, fake_agent, monkeypatch
):
    """ADR 0098: a cancel while the gate re-run of a fix round executes (like a cancel request arriving
    during a hung gate's re-run) also ends the run `canceled`, not `error`."""
    _spec(projects_dir, tmp_path, "gf_timeout_cancel_rerun", _HANG_GATE)
    fake_agent["fixes"] = [_write_fix]
    fixture_dispatch = engine._dispatch_step

    def dispatch(ctx, step, emit):
        # The gate's own run keeps `fix_round` (it hangs → timeout); the re-run does not — it is
        # canceled here, like a cancel request arriving while the gate re-runs.
        if step["type"] == "shell" and step.get("name") == "test" and "fix_round" not in step:
            raise cancellation.RunCanceled("rerun-part")
        return fixture_dispatch(ctx, step, emit)

    monkeypatch.setattr(engine, "_dispatch_step", dispatch)
    rec = run_loop("gf_timeout_cancel_rerun", "s")
    assert rec["status"] == "canceled"
    test = next(s for s in rec["steps"] if s["name"] == "test")
    assert test["status"] == "canceled"
    assert "rerun-part" in test["output"]


_HANG_ON_RETRY = """\
- name: changes
  type: agent
  backend: opencode
  model: m
  prompt: build it
- name: test
  type: shell
  cmd: "test -f hang || exit 1; sleep 30"
  timeout: 10
  stale_after: 0.3
  failure_kind: outcome
  fix_round: {max: 1, agent: changes}
- name: ship
  type: shell
  cmd: echo shipped
"""


def _hang_fix(ctx):
    (Path(ctx["workdir"]) / "hang").write_text("x")
    return {"ok": True, "summary": "made the gate hang"}


def test_retry_idle_timeout_carries_reason_and_progress_into_the_stored_record(
    runs_dir, projects_dir, tmp_path, fake_agent
):
    """A fix-round re-run that hits the idle rule keeps its reason/progress in the stored extra record."""
    _spec(projects_dir, tmp_path, "gf_retry_idle", _HANG_ON_RETRY)
    fake_agent["fixes"] = [_hang_fix]
    rec = run_loop("gf_retry_idle", "s")
    assert rec["status"] == "fail"
    test = next(s for s in rec["steps"] if s["name"] == "test")
    assert test["status"] == "fail" and "timeout_reason" not in test  # the gate's own record stays its first failure
    retry = next(e for e in test[EXTRA_RECORDS_KEY] if e["type"] == "shell")
    assert retry["status"] == "timeout" and retry["timeout_reason"] == "idle"
    assert retry["progress"]

    stored = stored_run(rec["id"], "gf_retry_idle")
    stored_test = next(s for s in stored["steps"] if s["name"] == "test")
    stored_retry = next(e for e in stored_test[EXTRA_RECORDS_KEY] if e["type"] == "shell")
    assert stored_retry["timeout_reason"] == "idle"
    assert stored_retry["progress"] == retry["progress"]
    typed = parse_run(stored)
    typed_test = next(s for s in typed.steps if s.name == "test")
    assert typed_test.status is StepStatus.TIMEOUT
    assert typed_test.timeout_reason is TimeoutReason.IDLE
    typed_retry = next(e for e in typed_test.extra_records if e.type == "shell")
    assert typed_retry.timeout_reason is TimeoutReason.IDLE and typed_retry.progress
    text = kpis.render_prometheus([typed])
    assert 'fabrikant_shell_step_timeouts_total{project="gf_retry_idle",loop="s",step="test",reason="idle"} 1' in text


def test_timeout_metric_keeps_a_timed_out_gate_after_a_fix_round_passes(runs_dir, projects_dir, tmp_path, fake_agent):
    """A passing retry makes the step effectively pass; its earlier timeout still counts in the metric."""
    _spec(projects_dir, tmp_path, "gf_timeout_metric", _HANG_GATE)
    fake_agent["fixes"] = [_write_fix]
    rec = run_loop("gf_timeout_metric", "s")
    assert rec["status"] == "pass"
    test = next(s for s in rec["steps"] if s["name"] == "test")
    assert test["status"] == "timeout" and test["timeout_reason"] == "deadline"
    typed = parse_run(stored_run(rec["id"], "gf_timeout_metric"))
    typed_test = next(s for s in typed.steps if s.name == "test")
    assert typed_test.status is StepStatus.PASS
    assert typed_test.timeout_reason is TimeoutReason.DEADLINE
    text = kpis.render_prometheus([typed])
    assert (
        'fabrikant_shell_step_timeouts_total{project="gf_timeout_metric",loop="s",step="test",reason="deadline"} 1'
        in text
    )


_BUSY_THEN_SILENT_GATE = """\
- name: changes
  type: agent
  backend: opencode
  model: m
  prompt: build it
- name: test
  type: shell
  cmd: 'if [ -f silent ]; then sleep 30; else while :; do :; done; fi'
  timeout: 1
  stale_after: 0.3
  failure_kind: outcome
  fix_round: {max: 1, agent: changes}
- name: ship
  type: shell
  cmd: echo shipped
"""

_STAGED_RETRY_GATE = """\
- name: changes
  type: agent
  backend: opencode
  model: m
  prompt: build it
- name: test
  type: shell
  cmd: 'if [ ! -f stage1 ]; then exit 1; elif [ ! -f stage2 ]; then sleep 30; elif [ -f stage3 ]; then exit 0; else exit 1; fi'
  timeout: 10
  stale_after: 0.3
  failure_kind: outcome
  fix_round: {max: 2, agent: changes}
- name: ship
  type: shell
  cmd: echo shipped
"""


def _mark_fix(*names):
    def fix(ctx):
        for name in names:
            (Path(ctx["workdir"]) / name).write_text("x")
        return {"ok": True, "summary": "marked " + ", ".join(names)}

    return fix


def test_timeout_metric_counts_own_deadline_and_retry_idle(runs_dir, projects_dir, tmp_path, fake_agent):
    """A gate that hits its deadline and a re-run that ends idle each count once (#675)."""
    _spec(projects_dir, tmp_path, "gf_deadline_idle", _BUSY_THEN_SILENT_GATE)
    fake_agent["fixes"] = [_mark_fix("silent")]
    rec = run_loop("gf_deadline_idle", "s")
    assert rec["status"] == "fail"
    test = next(s for s in rec["steps"] if s["name"] == "test")
    assert test["status"] == "timeout" and test["timeout_reason"] == "deadline"
    retry = next(e for e in test[EXTRA_RECORDS_KEY] if e["type"] == "shell")
    assert retry["status"] == "timeout" and retry["timeout_reason"] == "idle"
    typed = parse_run(stored_run(rec["id"], "gf_deadline_idle"))
    text = kpis.render_prometheus([typed])
    assert (
        'fabrikant_shell_step_timeouts_total{project="gf_deadline_idle",loop="s",step="test",reason="deadline"} 1'
        in text
    )
    assert (
        'fabrikant_shell_step_timeouts_total{project="gf_deadline_idle",loop="s",step="test",reason="idle"} 1' in text
    )


@pytest.mark.parametrize("final_ok", [False, True])
def test_timeout_metric_counts_an_idle_timeout_of_an_earlier_retry(
    runs_dir, projects_dir, tmp_path, fake_agent, final_ok
):
    """A retry that ends idle is counted even when a later retry fails or passes normally (#675)."""
    name = f"gf_retry_idle_{int(final_ok)}"
    _spec(projects_dir, tmp_path, name, _STAGED_RETRY_GATE)
    fix2 = _mark_fix("stage2", *(["stage3"] if final_ok else []))
    fake_agent["fixes"] = [_mark_fix("stage1"), fix2]
    rec = run_loop(name, "s")
    assert rec["status"] == ("pass" if final_ok else "fail")
    test = next(s for s in rec["steps"] if s["name"] == "test")
    retries = [e for e in test[EXTRA_RECORDS_KEY] if e["type"] == "shell"]
    assert [e["status"] for e in retries] == ["timeout", "pass" if final_ok else "fail"]
    assert retries[0]["timeout_reason"] == "idle"
    assert "timeout_reason" not in retries[1]
    typed = parse_run(stored_run(rec["id"], name))
    text = kpis.render_prometheus([typed])
    assert f'fabrikant_shell_step_timeouts_total{{project="{name}",loop="s",step="test",reason="idle"}} 1' in text
    assert 'reason="deadline"' not in text
