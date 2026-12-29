"""Every local run entry point starts a serialized RunRequest through the launcher (ADR 0075, #648)."""

from __future__ import annotations

import json
import threading

import pytest
from helpers import put_run

from fabrikant import cli, engine, engine_worker, replay, runs
from fabrikant.launcher import InProcessLauncher, RunHandle, RunOutcome
from fabrikant.runrequest import RunRequest
from fabrikant.sandbox import SandboxEnvironment


def _write_spec(projects_dir, name="p", loop="l"):
    root = projects_dir.parent / f"root-{name}"
    root.mkdir(parents=True, exist_ok=True)
    (projects_dir / f"{name}.fabrikant.yaml").write_text(
        f'name: {name}\nroot: {root}\nloops:\n  {loop}:\n    steps:\n      - {{"type": "report", "text": "ok"}}\n'
    )


class _SpyLauncher:
    """Wraps a real in-process launcher and records every serialized request."""

    def __init__(self, inner):
        self.inner = inner
        self.raw: list[str] = []
        self.requests: list[RunRequest] = []

    def start(self, request):
        self.raw.append(request.to_json())
        self.requests.append(RunRequest.from_json(request.to_json()))
        return self.inner.start(request)

    def __getattr__(self, name):
        return getattr(self.inner, name)


@pytest.fixture
def spy(monkeypatch):
    pool = engine._WorkerPool(2)
    inner = InProcessLauncher(pool_factory=lambda: pool, pool_or_none=lambda: pool)
    wrapper = _SpyLauncher(inner)
    monkeypatch.setattr(engine, "_get_launcher", lambda: wrapper)
    yield wrapper
    inner.shutdown(timeout=1)
    pool.shutdown()


def _assert_serialized(spy: _SpyLauncher) -> list[RunRequest]:
    assert spy.requests, "entry point did not call launcher.start"
    assert len(spy.raw) == len(spy.requests)
    for raw in spy.raw:
        json.loads(raw)  # really serialized JSON
    return spy.requests


def test_cli_run_goes_through_run_request(spy, projects_dir, monkeypatch):
    _write_spec(projects_dir)
    with pytest.raises(SystemExit) as exc:
        cli.cmd_run(type("A", (), {"project": "p", "loop": "l", "note": "hi", "var": []})())
    assert exc.value.code == 0
    request = _assert_serialized(spy)[0]
    assert (request.project, request.loop, request.trigger, request.note) == ("p", "l", "cli", "hi")
    assert request.held_scope


def test_trigger_run_goes_through_run_request(spy, projects_dir, runs_dir, monkeypatch):
    _write_spec(projects_dir)
    monkeypatch.setattr(engine, "_system_lane", lambda _p, _l: False)
    done = threading.Event()
    engine._safe_run("p", "l", "on_issue:#5", {"issue_number": "5"}, done=done)
    assert done.wait(5)
    request = _assert_serialized(spy)[0]
    assert request.trigger == "on_issue:#5"
    assert request.initial_vars == {"issue_number": "5"}
    assert request.held_scope


def test_replay_run_goes_through_run_request(spy, projects_dir, runs_dir):
    _write_spec(projects_dir)
    put_run(
        "p",
        {
            "id": "orig-1",
            "project": "p",
            "loop": "l",
            "status": "pass",
            "started": "2024-01-01T00:00:00Z",
            "spec_hash": "h",
            "vars": {"issue_number": 7},
            "steps": [],
            # The run recorded the environment it ran in; replay refuses an unknown one (#860).
            "sandbox": SandboxEnvironment.current().to_dict(),
        },
    )
    _orig, rec = replay.replay_run("orig-1", project="p", actor="tester", held_scope="p")
    assert rec["status"] == "pass"
    request = _assert_serialized(spy)[0]
    assert request.trigger == "replay"
    assert request.replay_of == "orig-1"
    assert request.actor == "tester"
    assert request.held_scope == "p"
    assert request.initial_vars == {"issue_number": 7}


def test_run_loop_claims_self_and_marks_request_held(spy, projects_dir):
    _write_spec(projects_dir)
    rec = engine.run_loop("p", "l", claim=True)
    assert rec["status"] == "pass"
    request = _assert_serialized(spy)[0]
    assert request.held_scope == "p"
    assert request.claim_held is True
    assert request.nested_under == ""


def test_nested_alert_route_marks_hotfix_request_and_bypasses_a_full_loop_limit(spy, projects_dir):
    root = projects_dir.parent / "root-alert"
    root.mkdir()
    (projects_dir / "p.fabrikant.yaml").write_text(
        json.dumps(
            {
                "name": "p",
                "root": str(root),
                "loops": {
                    "triage": {
                        "worktree": False,
                        "steps": [{"name": "route", "type": "alert_route", "routes": {"bug": "hotfix"}}],
                    },
                    "hotfix": {
                        "worktree": False,
                        "max_parallel": 1,
                        "steps": [{"type": "report", "text": "hotfix ok"}],
                    },
                },
            }
        )
    )
    held = runs.claim_run("p", "hotfix", {"alert_fingerprint": "other"})
    assert held is not None
    try:
        triage = engine.run_loop("p", "triage", initial_vars={"category": "bug"}, claim=True)
    finally:
        held.release()
    assert triage["status"] == "pass", triage
    requests = _assert_serialized(spy)
    assert len(requests) == 2
    outer = next(r for r in requests if r.loop == "triage")
    hotfix = next(r for r in requests if r.loop == "hotfix")
    assert outer.claim_held is True
    assert outer.nested_under == ""
    assert hotfix.nested_under == triage["id"]
    assert hotfix.claim_held is False


def test_run_loop_serializes_resume_and_retry_fields(spy, projects_dir):
    _write_spec(projects_dir)
    rec = engine.run_loop(
        "p",
        "l",
        trigger="cron",
        note="retry",
        run_id="retry-1",
        attempt=2,
        retry_of="prev-1",
        chain_key="chain-1",
        resume_id=None,
    )
    assert rec["status"] == "pass"
    request = _assert_serialized(spy)[0]
    assert (request.attempt, request.retry_of, request.chain_key, request.run_id) == (2, "prev-1", "chain-1", "retry-1")


def test_retry_attempt_entry_point_goes_through_run_request(spy, projects_dir):
    from fabrikant.retry_attempts import _Attempt
    from fabrikant.retry_chain_store import ChainState, RetryChain

    _write_spec(projects_dir)
    chain = RetryChain(
        project="p", loop="l", trigger_key="cron:* * * * *", state=ChainState.PENDING, last_run_id="prev-1"
    )
    _Attempt(chain=chain, run_id="retry-entry", attempt=1)._execute("p::l", {})
    request = _assert_serialized(spy)[0]
    assert (request.trigger, request.run_id, request.attempt, request.retry_of, request.chain_key) == (
        "cron",
        "retry-entry",
        1,
        "prev-1",
        "cron:* * * * *",
    )


def test_approval_resume_serializes_resume_id(spy, projects_dir):
    _write_spec(projects_dir)
    first = engine.run_loop("p", "l", trigger="on_issue:#1", run_id="resume-1")
    with pytest.raises(RuntimeError):
        engine.run_loop("p", "l", trigger="approve", resume_id=first["id"])
    requests = _assert_serialized(spy)
    assert any(r.trigger == "approve" and r.resume_id == first["id"] for r in requests)


def test_chat_approval_resume_worker_goes_through_run_request(spy, projects_dir, runs_dir):
    import time

    from fabrikant import chat

    _write_spec(projects_dir)
    put_run("p", {"id": "resume-chat", "project": "p", "loop": "l", "status": "needs_approval", "started": "2026"})
    run = {"id": "resume-chat", "project": "p", "loop": "l", "status": "needs_approval"}
    assert chat._start_resume_worker("p", run) is True
    deadline = time.monotonic() + 5
    while "resume-chat" in chat._resume_workers and time.monotonic() < deadline:
        time.sleep(0.01)
    assert "resume-chat" not in chat._resume_workers, "resume worker did not finish"
    request = _assert_serialized(spy)[0]
    assert (request.trigger, request.resume_id) == ("approve", "resume-chat")


class _FakeLauncher:
    def __init__(self, outcome=None):
        self.outcome = outcome
        self.calls = 0

    def start(self, request):
        self.calls += 1
        return RunHandle(request.run_id, request.project, "fake")

    def wait(self, handle, timeout=None):
        return self.outcome


def test_run_request_error_outcome_reraises(monkeypatch):
    monkeypatch.setattr(
        engine, "_get_launcher", lambda: _FakeLauncher(RunOutcome("r", "p", "error", {"id": "r", "error": "boom"}))
    )
    with pytest.raises(RuntimeError, match="boom"):
        engine_worker.run_request("p", "l", run_id="r")


def test_run_request_reraises_original_exception_from_outcome(monkeypatch):
    class _BoomError(ValueError):
        pass

    launcher = _FakeLauncher(RunOutcome("r", "p", "error", {"id": "r", "error": "boom"}, exception=_BoomError("typed")))
    monkeypatch.setattr(engine, "_get_launcher", lambda: launcher)
    with pytest.raises(_BoomError, match="typed"):
        engine_worker.run_request("p", "l", run_id="r")


def test_run_request_missing_outcome_raises(monkeypatch):
    monkeypatch.setattr(engine, "_get_launcher", lambda: _FakeLauncher(None))
    with pytest.raises(RuntimeError, match="Run r"):
        engine_worker.run_request("p", "l", run_id="r")


def test_run_request_falls_back_to_stored_record(monkeypatch, runs_dir):
    put_run("p", {"id": "r", "project": "p", "loop": "l", "status": "pass"})
    monkeypatch.setattr(engine, "_get_launcher", lambda: _FakeLauncher(RunOutcome("r", "p", "pass")))
    rec = engine_worker.run_request("p", "l", run_id="r")
    assert rec["status"] == "pass"


def test_run_request_synthesizes_record_without_store(monkeypatch, runs_dir):
    monkeypatch.setattr(engine, "_get_launcher", lambda: _FakeLauncher(RunOutcome("missing", "p", "pass")))
    rec = engine_worker.run_request("p", "l", run_id="missing")
    assert rec == {"id": "missing", "project": "p", "loop": "l", "status": "pass"}


class _NoStartLauncher:
    def wait(self, handle, timeout=None):
        return None


def test_run_request_falls_back_for_launcher_without_start(monkeypatch):
    monkeypatch.setattr(engine, "_get_launcher", lambda: _NoStartLauncher())
    seen = {}
    monkeypatch.setattr(
        engine,
        "run_loop",
        lambda project, loop, **kw: seen.update({"project": project, "loop": loop, **kw}) or {"status": "pass"},
    )
    assert engine_worker.run_request("p", "l", trigger="cron", run_id="r", held_scope="p") == {"status": "pass"}
    assert seen["project"] == "p" and seen["held_scope"] == "p"


def test_runrequest_held_scope_round_trip_and_validation():
    request = RunRequest(project="p", loop="l", trigger="manual", run_id="r", held_scope="p::l")
    assert RunRequest.from_json(request.to_json()).held_scope == "p::l"
    with pytest.raises(ValueError, match="held_scope"):
        RunRequest(project="p", loop="l", trigger="manual", run_id="r", held_scope=1)  # type: ignore[arg-type]
