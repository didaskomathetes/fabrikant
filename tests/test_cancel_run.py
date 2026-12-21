"""Cancel a running run (ADR 0098): token/launcher, process cancellation, engine booking,
queued/paused entry points, agent cancellation, CLI, and no retry/alert."""

from __future__ import annotations

import os
import threading
import time
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest
from helpers import put_run, stored_run
from test_engine_worktree import _setup

from fabrikant import cancellation, cli, dashboard, engine, kpis, procs, retry_chains
from fabrikant.decisions import service as decisions_service
from fabrikant.engine import run_loop
from fabrikant.hosting import PullRequest, RequiredChecks
from fabrikant.launcher import InProcessLauncher
from fabrikant.retry import RetryPolicy
from fabrikant.runmodel import DecisionStatus, FailureKind, Run, RunStatus
from fabrikant.runstore import STORE, RunStoreError
from fabrikant.steps import agent as agent_step
from fabrikant.steps import notify as notify_step
from fabrikant.steps import pr_merge as pr_merge_step
from fabrikant.steps import shell as shell_step

# The run store matters here: the SQL store on SQLite, in CI also on PostgreSQL (see conftest).


def _write_spec(projects_dir, tmp_path, name, steps_yaml, extra=""):
    root = tmp_path / f"root-{name}"
    root.mkdir(parents=True, exist_ok=True)
    body = "\n".join("    " + ln for ln in steps_yaml.strip().splitlines())
    text = f"name: {name}\nroot: {root}\nloops:\n  s:\n    steps:\n{body}\n{extra}"
    (projects_dir / f"{name}.fabrikant.yaml").write_text(text)


def _wait(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


# ---------------------------------------------------------------- launcher / token
def test_launcher_stop_calls_registered_callback_and_forgets_it():
    launcher = InProcessLauncher(pool_factory=lambda: None, pool_or_none=lambda: None)
    stopped = []
    launcher.register_run("r1", lambda: stopped.append(1))
    assert launcher.stop("r1") is True
    assert stopped == [1]
    assert launcher.stop("r1") is True  # idempotent callback still registered
    launcher.unregister_run("r1")
    assert launcher.stop("r1") is False


def test_active_token_polls_request_and_stops_through_launcher(monkeypatch):
    project, run_id = "p-active-token", "r-active-token"
    monkeypatch.setattr(cancellation, "POLL_INTERVAL_S", 0.0)
    put_run(project, {"id": run_id, "status": "running", "loop": "l"})
    launcher = InProcessLauncher(pool_factory=lambda: None, pool_or_none=lambda: None)
    with cancellation.active(project, run_id, launcher=launcher) as token:
        assert cancellation.requested(project, run_id) is False
        rec = cancellation.request_cancel(project, run_id, actor="ann")
        assert rec["status"] == "running"
        assert cancellation.current(project, run_id) is token
        assert cancellation.requested(project, run_id) is True
        assert token.event.is_set()
        assert launcher.stop(run_id) is True  # registered stop stays available
    assert cancellation.current(project, run_id) is None
    assert launcher.stop(run_id) is False  # unregistered at context exit


def test_cancel_token_throttles_store_polling(monkeypatch):
    project, run_id = "p-token-throttle", "r-token-throttle"
    put_run(project, {"id": run_id, "status": "running", "loop": "l"})
    token = cancellation.CancelToken(project, run_id)
    calls = []
    orig = cancellation.STORE.get_record
    proxy = SimpleNamespace(get_record=lambda *a, **k: calls.append(a) or orig(*a, **k))
    monkeypatch.setattr(cancellation, "STORE", proxy)
    assert token.check() is False
    assert token.check() is False  # inside POLL_INTERVAL_S: no second lookup
    assert len(calls) == 1
    assert token.check(force=True) is False
    assert len(calls) == 2


# ---------------------------------------------------------------- processes / sandbox
def test_run_group_cancel_kills_process_group(tmp_path):
    pid_file = tmp_path / "child.pid"
    cmd = ["sh", "-c", f"sleep 30 & echo $! > {pid_file}; wait"]
    cancel_flag = threading.Event()

    def cancel():
        if pid_file.exists():
            cancel_flag.set()
            return True
        return False

    started = time.monotonic()
    with pytest.raises(cancellation.RunCanceled):
        procs.run_group(cmd, timeout=20, cancel=cancel)
    assert time.monotonic() - started < 5
    child = int(pid_file.read_text().strip())

    def alive() -> bool:
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            return False
        return True

    # The whole process group is dead and reaped (no sleep 30 left behind).
    assert _wait(lambda: not alive(), timeout=2.0), "child process still alive after cancellation"


def test_engine_between_steps_books_canceled_with_audit_fields(runs_dir, projects_dir, tmp_path, monkeypatch):
    marker = tmp_path / "second-ran"
    _write_spec(
        projects_dir,
        tmp_path,
        "cancel_between",
        f"- name: first\n  type: shell\n  cmd: echo first\n- name: second\n  type: shell\n  cmd: touch {marker}\n",
    )
    orig = engine._dispatch_step

    def dispatch(ctx, step, emit):
        res = orig(ctx, step, emit)
        if step.get("name") == "first":
            cancellation.request_cancel(ctx["project"], ctx["run_id"], actor="ann", note="wrong deploy")
        return res

    monkeypatch.setattr(engine, "_dispatch_step", dispatch)
    rec = run_loop("cancel_between", "s")
    stored = stored_run(rec["id"], "cancel_between")
    assert stored["status"] == "canceled"
    assert stored["cancel_requested_by"] == "ann"
    assert stored["cancel_requested_note"] == "wrong deploy"
    assert stored["cancel_requested_at"]
    assert stored["finished"]
    assert "failure_kind" not in stored
    assert [(s["name"], s["status"]) for s in stored["steps"]] == [("first", "pass")]
    assert not marker.exists()


def test_engine_cancels_a_running_shell_execution(runs_dir, projects_dir, tmp_path):
    started = tmp_path / "started"
    marker = tmp_path / "never"
    _write_spec(
        projects_dir,
        tmp_path,
        "cancel_shell",
        f"- name: long\n  type: shell\n  timeout: 20\n  cmd: echo before-cancel; touch {started}; sleep 30\n"
        f"- name: after\n  type: shell\n  cmd: touch {marker}\n",
    )
    run_id = "20261217T000000Z-cancel_shell"
    result = {}

    def work():
        result["rec"] = run_loop("cancel_shell", "s", run_id=run_id)

    thread = threading.Thread(target=work)
    thread.start()
    assert _wait(started.exists), "shell step did not start"
    t0 = time.monotonic()
    cancellation.request_cancel("cancel_shell", run_id, actor="ann")
    thread.join(timeout=8)
    assert not thread.is_alive(), "cancel did not stop the running shell"
    assert time.monotonic() - t0 < 5
    rec = result["rec"]
    stored = stored_run(run_id, "cancel_shell")
    assert stored["status"] == "canceled"
    assert stored["cancel_requested_by"] == "ann"
    assert stored["cancel_requested_at"]
    assert "failure_kind" not in stored
    assert [(s["name"], s["status"]) for s in stored["steps"]] == [("long", "canceled")]
    assert "before-cancel" in stored["steps"][0]["output"]  # partial output flushed (ADR 0081)
    assert not marker.exists()
    log = (runs_dir / "cancel_shell" / f"{rec['id']}.log").read_text()
    assert "abgebrochen" in log
    assert "before-cancel" in log


def test_engine_cancels_pr_merge_check_wait_without_merging(runs_dir, projects_dir, tmp_path, monkeypatch):
    """Issue #660: a cancel request during `pr_merge`'s check wait ends the run `canceled` within one poll
    interval and the merge API is never called."""
    _write_spec(
        projects_dir,
        tmp_path,
        "cancel_merge",
        "- name: merge\n  type: pr_merge\n  repo: o/r\n  pr: '7'\n  queue: never\n",
    )
    old = "a" * 40
    polled = threading.Event()
    host_calls = {"merge": 0}

    class _Host:
        def get_pr(self, repo, number):
            return PullRequest(7, "t", "", "open", [], "https://host/p/7", "f", old, "main", raw={})

        def required_checks(self, repo, number):
            polled.set()
            return RequiredChecks(head_sha=old, pending=("test",))

        def merge_pr(self, repo, number, *, method="squash", sha=None):
            host_calls["merge"] += 1
            raise AssertionError("merge API must not be called after cancel")

    monkeypatch.setattr(pr_merge_step, "get_provider", lambda repo: _Host())
    monkeypatch.setattr(pr_merge_step, "_UPDATE_CHECKS_POLL_INTERVAL_S", 5)
    monkeypatch.setattr(cancellation, "POLL_INTERVAL_S", 0.05)
    run_id = "20261217T000000Z-cancel_merge"
    result = {}

    def work():
        result["rec"] = run_loop("cancel_merge", "s", run_id=run_id)

    thread = threading.Thread(target=work)
    thread.start()
    assert polled.wait(timeout=5), "pr_merge did not reach the check wait"
    t0 = time.monotonic()
    cancellation.request_cancel("cancel_merge", run_id, actor="ann")
    thread.join(timeout=5)
    assert not thread.is_alive(), "cancel did not stop the pr_merge check wait"
    assert time.monotonic() - t0 < 2
    stored = stored_run(run_id, "cancel_merge")
    assert stored["status"] == "canceled"
    assert [(s["name"], s["status"]) for s in stored["steps"]] == [("merge", "canceled")]
    assert host_calls["merge"] == 0


def test_cancellation_wait_polls_and_raises(monkeypatch):
    monkeypatch.setattr(cancellation, "POLL_INTERVAL_S", 0.02)
    put_run("p", {"id": "r-wait", "status": "running", "loop": "l"})
    with cancellation.active("p", "r-wait"):
        thread = threading.Thread(target=lambda: (time.sleep(0.05), cancellation.request_cancel("p", "r-wait")))
        thread.start()
        with pytest.raises(cancellation.RunCanceled):
            cancellation.wait(5, project="p", run_id="r-wait")
        thread.join(timeout=2)
    cancellation.wait(0)  # no run context, no sleep
    cancellation.wait(0.01, project="p", run_id="missing")  # inactive token: plain bounded sleep
    cancellation.wait(0.01, deadline=time.monotonic() - 1)  # deadline already passed
    monkeypatch.setattr(cancellation, "POLL_INTERVAL_S", 0.0)
    cancellation.wait(0.01)  # zero poll interval still sleeps the delay once


def test_request_cancel_queued_books_canceled_and_run_never_starts(runs_dir, projects_dir, tmp_path):
    marker = tmp_path / "ran"
    _write_spec(projects_dir, tmp_path, "cancel_queued", f"- name: w\n  type: shell\n  cmd: touch {marker}\n")
    run_id = "20261217T000000Z-queued"
    put_run("cancel_queued", {"id": run_id, "project": "cancel_queued", "loop": "s", "status": "queued"})
    rec = cancellation.request_cancel("cancel_queued", run_id, actor="ann")
    assert rec["status"] == "canceled" and rec["finished"]
    assert rec["cancel_requested_by"] == "ann"
    again = run_loop("cancel_queued", "s", run_id=run_id)
    assert again["status"] == "canceled"
    assert not marker.exists()


def test_request_cancel_paused_run_marks_request_stale_and_releases_worktree(
    runs_dir, projects_dir, tmp_path, monkeypatch
):
    monkeypatch.setenv("FABRIKANT_LANG", "en")
    name = _setup(
        projects_dir,
        tmp_path,
        monkeypatch,
        "- {name: w, type: shell, cmd: 'echo pre > pre.txt'}\n- {name: gate, type: shell, cmd: 'true', approval: true}",
        name="cancel_paused",
    )
    rec = run_loop(name, "s")
    assert rec["status"] == "needs_approval"
    request_id = rec["approval"]["decision_request"]
    assert decisions_service.get(request_id).status is DecisionStatus.PENDING
    wt = tmp_path / "wt" / name / rec["id"]
    assert wt.exists()

    canceled = cancellation.request_cancel(name, rec["id"], actor="ann")
    assert canceled["status"] == "canceled"
    assert canceled["cancel_requested_by"] == "ann"
    assert decisions_service.get(request_id).status is DecisionStatus.STALE
    assert "cancelled by a human" in (decisions_service.get(request_id).result or "")
    assert not wt.exists()


def test_agent_step_cancel_cancels_backend_and_flushes_transcript(monkeypatch, tmp_path):
    emits: list[str] = []

    class _FakeBackend:
        name = "fake"

        def __init__(self):
            self.cancelled = False

        def health(self):
            return True

        def diagnose(self):
            return None

        def create_task(self, workdir, title, permissions=None):
            return "ses_fake"

        def send_prompt(self, sid, prompt, workdir):
            pass

        def poll(self, sid, workdir):
            return {"status": "running", "text": "", "tokens": {}, "cost": 0, "tools": []}

        def transcript(self, sid, workdir):
            return [
                {
                    "info": {"role": "assistant", "finish": "stop"},
                    "parts": [{"type": "text", "text": "partial text before cancel"}],
                }
            ]

        def cancel(self, sid, workdir):
            self.cancelled = True

    fake = _FakeBackend()
    monkeypatch.setattr(agent_step, "create_backend", lambda *a, **k: fake)
    monkeypatch.setattr(cancellation, "requested", lambda project, run_id: True)
    ctx = {"project": "p", "run_id": "r1", "workdir": str(tmp_path)}
    step = {
        "name": "agent",
        "backend": "opencode",
        "prompt": "hello",
        "endpoint": "http://e",
        "model": "m",
        "timeout": 10,
    }
    with pytest.raises(cancellation.RunCanceled):
        agent_step._step_agent(ctx, step, emits.append)
    assert fake.cancelled is True
    assert "partial text before cancel" in "\n".join(emits)


def test_cli_cancel_records_request_without_running_loop(runs_dir, projects_dir, tmp_path, monkeypatch, capsys):
    project, run_id = "p-cli-cancel", "r-cli-cancel"
    put_run(project, {"id": run_id, "project": project, "loop": "s", "status": "queued"})
    monkeypatch.setattr(engine, "run_loop", lambda *a, **k: pytest.fail("CLI must not execute the loop"))
    cli.cmd_cancel(SimpleNamespace(run_id=run_id, project=None, note="operator abort"))
    rec = stored_run(run_id, project)
    assert rec["status"] == "canceled"
    assert rec["cancel_requested_at"]
    assert rec["cancel_requested_note"] == "operator abort"
    assert run_id in capsys.readouterr().out


def test_canceled_run_is_never_retried_and_triggers_no_alert(monkeypatch):
    spec = {
        "notify": {"webhooks": [{"name": "x", "url": "http://example.invalid/hook"}]},
        "loops": {"s": {"retry": {"max": 2}}},
    }
    record = {
        "id": "r1",
        "project": "p",
        "loop": "s",
        "status": "canceled",
        "trigger": "manual",
        "trigger_key": "issue:o/r#1",
    }
    monkeypatch.setattr(notify_step, "_http_post", lambda *a, **k: pytest.fail("canceled run alerted"))
    assert notify_step._notify(spec, record) == []

    run = retry_chains.RunEnd(
        run_id="r1",
        status="canceled",
        kind=FailureKind.OUTCOME,
        finished=datetime(2026, 12, 17),
    )
    decision = retry_chains._decide_outcome(None, RetryPolicy(), run)
    assert decision.action is retry_chains.ChainAction.NONE


def test_canceled_run_is_not_counted_as_failure_in_stats():
    run = Run(
        id="r1",
        project="p",
        loop="s",
        status=RunStatus.CANCELED,
        started="2026-12-17T10:00:00+00:00",
        finished="2026-12-17T10:01:00+00:00",
    )
    assert kpis.is_failed(run) is False
    data = dashboard.dashboard_data([run], [])
    assert data["failure_kinds"] == {}
    assert data["statuses"]["failed"] == 0 and data["statuses"]["error"] == 0
    assert data["statuses"]["canceled"] == 1 and data["statuses"]["open"] == 0


# ---------------------------------------------------------------- focused coverage of cancel paths
@pytest.mark.parametrize(
    ("record", "expected"),
    [
        ({"status": "pass"}, "terminal"),
        ({"status": "canceled", "cancel_requested_at": "2026-12-17T00:00:00Z"}, "terminal"),
        ({"status": "running", "cancel_requested_at": "2026-12-17T00:00:00Z"}, "requested"),
        ({"status": "running"}, "open"),
        ({"status": "queued"}, "open"),
        (None, "open"),
    ],
)
def test_cancel_state_classifies_record(record, expected):
    assert cancellation._cancel_state(record) == expected


def test_ensure_cancel_requested_returns_settled_state_without_writing(monkeypatch):
    written: list[object] = []
    monkeypatch.setattr(cancellation, "request_cancel", lambda *a, **k: written.append((a, k)))
    monkeypatch.setattr(cancellation, "_load_record", lambda project, run_id: {"status": "pass"})
    assert cancellation.ensure_cancel_requested("p", "r1") is False
    monkeypatch.setattr(
        cancellation,
        "_load_record",
        lambda project, run_id: {"status": "running", "cancel_requested_at": "2026-12-17T00:00:00Z"},
    )
    assert cancellation.ensure_cancel_requested("p", "r1") is True
    assert written == []


@pytest.mark.parametrize(
    ("record", "expected"),
    [
        ({"status": "pass"}, False),
        ({"status": "running", "cancel_requested_at": "2026-12-17T00:00:00Z"}, True),
    ],
)
def test_ensure_cancel_requested_rechecks_record_after_wait(monkeypatch, record, expected):
    records = iter([None, record])
    calls: list[object] = []
    monkeypatch.setattr(cancellation, "CANCEL_RECORD_POLL_S", 0.0)
    monkeypatch.setattr(cancellation, "_load_record", lambda project, run_id: next(records))

    def _raise(*a, **k):
        calls.append((a, k))
        raise RunStoreError("record not written yet")

    monkeypatch.setattr(cancellation, "request_cancel", _raise)
    assert cancellation.ensure_cancel_requested("p", "r1", finished=threading.Event()) is expected
    assert len(calls) == 1


def test_ensure_cancel_requested_stops_at_deadline(monkeypatch):
    calls: list[object] = []
    monkeypatch.setattr(cancellation, "_load_record", lambda project, run_id: None)

    def _raise(*a, **k):
        calls.append((a, k))
        raise RunStoreError("record not written yet")

    monkeypatch.setattr(cancellation, "request_cancel", _raise)
    deadline = time.monotonic() - 1
    assert cancellation.ensure_cancel_requested("p", "r1", finished=threading.Event(), deadline=deadline) is False
    assert len(calls) == 1


def test_ensure_cancel_requested_stops_when_finished_while_waiting(monkeypatch):
    class _FinishingEvent(threading.Event):
        def wait(self, timeout=None):
            self.set()
            return True

    monkeypatch.setattr(cancellation, "_load_record", lambda project, run_id: None)
    monkeypatch.setattr(
        cancellation,
        "request_cancel",
        lambda *a, **k: (_ for _ in ()).throw(RunStoreError("record not written yet")),
    )
    event = _FinishingEvent()
    assert cancellation.ensure_cancel_requested("p", "r1", finished=event) is False
    assert event.is_set()


def test_cancel_token_stop_and_store_error(monkeypatch):
    token = cancellation.CancelToken("p", "r1")
    token.stop()
    assert token.check() is True  # already signalled
    monkeypatch.setattr(cancellation, "POLL_INTERVAL_S", 0.0)

    class _Boom:
        def get_record(self, *a, **k):
            raise RunStoreError("store down")

    monkeypatch.setattr(cancellation, "STORE", _Boom())
    assert cancellation.CancelToken("p", "r1").check(force=True) is False


def test_request_cancel_paused_clears_checkpoint_and_records_cleanup_error(monkeypatch):
    project, run_id = "p-paused-cleanup", "r-paused-cleanup"
    put_run(project, {"id": run_id, "project": project, "loop": "l", "status": "needs_approval"})
    monkeypatch.setattr("fabrikant.engine_checkpoint._drop_run_checkpoint", lambda *a: True)
    monkeypatch.setattr(
        "fabrikant.engine_checkpoint.cleanup_rejected_run",
        lambda *a: {"worktree_cleanup_error": "busy"},
    )
    rec = cancellation.request_cancel(project, run_id, actor="ann")
    assert rec["status"] == "canceled"
    assert rec["worktree_cleanup_error"] == "busy"
    assert rec["checkpoint_store"] == "" and rec["checkpoint_sha"] == ""


def test_cli_cancel_not_found_and_terminal_run_fail(runs_dir, projects_dir, monkeypatch, capsys):
    monkeypatch.setenv("FABRIKANT_LANG", "en")
    with pytest.raises(SystemExit) as ei:
        cli.cmd_cancel(SimpleNamespace(run_id="missing", project=None))
    assert ei.value.code == 1
    assert "missing" in capsys.readouterr().out

    project, run_id = "p-cli-terminal", "r-cli-terminal"
    put_run(project, {"id": run_id, "project": project, "loop": "s", "status": "pass"})
    with pytest.raises(SystemExit) as ei:
        cli.cmd_cancel(SimpleNamespace(run_id=run_id, project=project))
    assert ei.value.code == 1
    err = capsys.readouterr().out
    assert run_id in err


def test_mark_stale_returns_decided_request_unchanged(monkeypatch):
    req = SimpleNamespace(id="d1", status="applied")
    ds = SimpleNamespace(require=lambda request_id: req)
    monkeypatch.setattr(decisions_service._store, "decision_store", lambda: ds)
    assert decisions_service.mark_stale("d1", actor_name="ann") is req


def test_run_group_cancel_handles_lingering_pipes(monkeypatch):
    class _FakeProc:
        pid = 999_999_999
        returncode = 0

        def __init__(self):
            self.calls = 0
            self.killed = False

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def communicate(self, timeout=None):
            self.calls += 1
            if self.calls <= 2:
                raise procs.subprocess.TimeoutExpired(["x"], timeout or 0)
            return ("partial", "err")

        def kill(self):
            self.killed = True

        def wait(self):
            return 0

    fake = _FakeProc()
    monkeypatch.setattr(procs.subprocess, "Popen", lambda *a, **k: fake)
    with pytest.raises(cancellation.RunCanceled) as ei:
        procs.run_group(["x"], timeout=10, cancel=lambda: True)
    assert fake.killed is True
    assert ei.value.output == "partial" and ei.value.stderr == "err"


def test_runstore_cancel_ops_reject_corrupt_status(runs_dir, monkeypatch):
    def fake_modify(self, project, run_id, mutate):
        return mutate({"id": run_id, "project": project, "status": "weird"})

    monkeypatch.setattr(type(STORE.backend()), "_modify", fake_modify)
    with pytest.raises(RunStoreError, match="corrupt run record"):
        STORE.request_cancel("p", "r1", actor="ann")
    with pytest.raises(RunStoreError, match="corrupt run record"):
        STORE.book_canceled("p", "r1")


@pytest.mark.parametrize("sandboxed", [True])
def test_shell_execute_passes_cancel_to_sandbox(monkeypatch, tmp_path, sandboxed):
    calls = []

    class _Proc:
        stdout = "ok"
        stderr = ""
        returncode = 0

    def fake_run_shell(session_id, cmd, workdir, env, timeout, helpers, **kw):
        calls.append((cmd, kw))
        return _Proc()

    monkeypatch.setattr(shell_step.sandbox, "run_shell", fake_run_shell)

    def cancel() -> bool:
        return False

    p = shell_step._execute("echo hi", str(tmp_path), {}, 5, sandboxed, [], cancel=cancel)
    assert p.stdout == "ok"
    assert calls and calls[0][0] == "echo hi" and calls[0][1]["cancel"] is cancel


def test_agent_cancel_with_run_log_and_partial_output(monkeypatch, tmp_path):
    emits: list[str] = []
    events: list[tuple] = []

    class _Log:
        def event(self, kind, **data):
            events.append((kind, data))

    class _FakeOneShot:
        name = "fake"

        def health(self):
            return True

        def diagnose(self):
            return None

        def create_task(self, workdir, title, permissions=None):
            return "ses_fake"

        def send_prompt(self, sid, prompt, workdir):
            pass

        def poll(self, sid, workdir):
            return {"status": "running", "text": "", "tokens": {}, "cost": 0, "tools": []}

        def transcript(self, sid, workdir):
            return [
                {
                    "info": {"role": "assistant", "finish": "stop"},
                    "parts": [{"type": "text", "text": "partial text before cancel"}],
                }
            ]

        def cancel(self, sid, workdir):
            pass

        def partial_output(self, sid):
            return {"stdout_tail": "tail evidence"}

    fake = _FakeOneShot()
    monkeypatch.setattr(agent_step, "OneShotCliBackend", _FakeOneShot)
    monkeypatch.setattr(agent_step, "create_backend", lambda *a, **k: fake)
    monkeypatch.setattr(cancellation, "requested", lambda project, run_id: True)
    ctx = {"project": "p", "run_id": "r1", "workdir": str(tmp_path), "log": _Log()}
    step = {
        "name": "agent",
        "backend": "opencode",
        "prompt": "hello",
        "endpoint": "http://e",
        "model": "m",
        "timeout": 10,
    }
    with pytest.raises(cancellation.RunCanceled):
        agent_step._step_agent(ctx, step, emits.append)
    assert any(kind == "message" and "partial text before cancel" in str(data) for kind, data in events)
    assert any("tail evidence" in line for line in emits)


def test_engine_cancel_with_stderr_partial_output_and_queued_requested(runs_dir, projects_dir, tmp_path, monkeypatch):
    _write_spec(projects_dir, tmp_path, "cancel_stderr", "- name: boom\n  type: shell\n  cmd: 'true'\n")
    monkeypatch.setattr(
        engine,
        "_dispatch_step",
        lambda ctx, step, emit: (_ for _ in ()).throw(cancellation.RunCanceled("out-part", "err-part")),
    )
    rec = run_loop("cancel_stderr", "s")
    stored = stored_run(rec["id"], "cancel_stderr")
    assert stored["status"] == "canceled"
    output = stored["steps"][0]["output"]
    assert "out-part" in output and "[stderr]" in output and "err-part" in output


def test_engine_cancels_queued_run_with_requested_field(runs_dir, projects_dir, tmp_path):
    _write_spec(projects_dir, tmp_path, "cancel_requested_q", "- name: w\n  type: shell\n  cmd: 'true'\n")
    rid = "20261217T000000Z-requested"
    put_run(
        "cancel_requested_q",
        {
            "id": rid,
            "project": "cancel_requested_q",
            "loop": "s",
            "status": "queued",
            "cancel_requested_at": "2026-12-17T00:00:00Z",
        },
    )
    rec = run_loop("cancel_requested_q", "s", run_id=rid)
    assert rec["status"] == "canceled"


def test_init_record_copies_previous_cancel_request_fields(runs_dir, projects_dir, tmp_path):
    _write_spec(projects_dir, tmp_path, "cancel_prev", "- name: w\n  type: shell\n  cmd: 'true'\n")
    rid = "20261217T000000Z-prev"
    put_run(
        "cancel_prev",
        {
            "id": rid,
            "project": "cancel_prev",
            "loop": "s",
            "status": "running",
            "cancel_requested_at": "2026-12-17T00:00:00Z",
            "cancel_requested_by": "ann",
        },
    )
    rec = run_loop("cancel_prev", "s", run_id=rid)
    stored = stored_run(rid, "cancel_prev")
    assert stored["status"] == "canceled"
    assert stored["cancel_requested_by"] == "ann"
    assert stored["cancel_requested_at"] == "2026-12-17T00:00:00Z"
    assert rec["status"] == "canceled"


def test_cancel_requested_helper_branches(monkeypatch):
    project, run_id = "p-helper-branch", "r-branch"
    rn: Any = SimpleNamespace(project=project, run_id=run_id, record={})
    monkeypatch.setattr(cancellation, "current", lambda *a: None)
    put_run(project, {"id": run_id, "project": project, "loop": "l", "status": "running"})
    cancellation.request_cancel(project, run_id, actor="ann")
    assert engine._cancel_requested(rn) is True
    assert rn.record["cancel_requested_by"] == "ann"

    class _Token:
        def check(self, **kw):
            return False

    monkeypatch.setattr(cancellation, "current", lambda *a: _Token())
    assert engine._cancel_requested(rn) is False

    class _Boom:
        def get_record(self, *a, **k):
            raise RunStoreError("down")

    monkeypatch.setattr(cancellation, "current", lambda *a: None)
    monkeypatch.setattr(engine, "STORE", _Boom())
    assert engine._cancel_requested(rn) is False

    class _Quiet:
        def get_record(self, *a, **k):
            return {"id": "r-branch", "status": "running"}

    monkeypatch.setattr(engine, "STORE", _Quiet())
    assert engine._cancel_requested(rn) is False

    monkeypatch.setattr(engine, "STORE", _Boom())
    engine._copy_cancel_request_fields("p", "r-branch", rn.record)
    assert rn.record["cancel_requested_by"] == "ann"
