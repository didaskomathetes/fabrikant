"""The dispatcher process: claims queued runs and starts them through the launcher (#165.3)."""

from __future__ import annotations

import socket
import threading
import time
from typing import Any, cast

import pytest
from helpers import put_run, stored_run

from fabrikant import config, dispatch, runs
from fabrikant.launcher import RunHandle, RunOutcome


def _queued(project="p", loop="l", run_id="q1", **extra):
    return put_run(
        project,
        {
            "id": run_id,
            "project": project,
            "loop": loop,
            "status": "queued",
            "trigger": "manual",
            "started": "2026-01-01T00:00:00Z",
            "queued_vars": {"issue_number": "7"},
            **extra,
        },
    )


class _FakeLauncher:
    """Fake launcher recording starts; wait() completes immediately unless ``gate`` is set."""

    name = "fake"

    def __init__(self, gate: threading.Event | None = None, start_error: Exception | None = None, outcome=None):
        self.requests = []
        self.gate = gate
        self.start_error = start_error
        self.outcome = outcome
        self._lock = threading.Lock()

    def start(self, request):
        if self.start_error is not None:
            raise self.start_error
        with self._lock:
            self.requests.append(request)
        return RunHandle(request.run_id, request.project, self.name)

    def wait(self, handle, timeout=None):
        if self.gate is not None:
            self.gate.wait(5)
        if self.outcome is not None:
            return self.outcome
        return RunOutcome(handle.run_id, handle.project, "pass", {"id": handle.run_id, "status": "pass"})


_Launcher: Any = _FakeLauncher


def _wait_for(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        time.sleep(0.01)
    return predicate()


def test_poll_interval_config_default_and_validation():
    assert config.configured_dispatch_poll_interval({}) == config.DEFAULT_DISPATCH_POLL_INTERVAL_S
    assert config.configured_dispatch_poll_interval({"FABRIKANT_DISPATCH_POLL_INTERVAL": " 0.25 "}) == 0.25
    for bad in ("0", "-1", "nan", "inf", "nope"):
        with pytest.raises(ValueError, match="FABRIKANT_DISPATCH_POLL_INTERVAL"):
            config.configured_dispatch_poll_interval({"FABRIKANT_DISPATCH_POLL_INTERVAL": bad})


def test_dispatcher_rejects_non_positive_poll_interval():
    with pytest.raises(ValueError, match="poll_interval"):
        dispatch.Dispatcher(_Launcher(), poll_interval=0)


def test_queued_run_is_claimed_and_started_with_request_fields(runs_dir):
    _queued(note="hello", started_by="ann")
    launcher = _Launcher()
    dispatcher = dispatch.Dispatcher(launcher, poll_interval=0.01)
    try:
        assert dispatcher.run_once() == 1
        assert _wait_for(lambda: not dispatcher._active)
    finally:
        dispatcher.stop()
    assert len(launcher.requests) == 1
    req = launcher.requests[0]
    assert (req.project, req.loop, req.trigger, req.run_id) == ("p", "l", "manual", "q1")
    assert req.initial_vars == {"issue_number": "7"}
    assert (req.note, req.actor, req.held_scope) == ("hello", "ann", "p")


def test_queued_run_starts_within_one_poll_interval(runs_dir):
    launcher = _Launcher()
    dispatcher = dispatch.Dispatcher(launcher, poll_interval=0.05)
    thread = threading.Thread(target=dispatcher.run_forever, daemon=True)
    thread.start()
    _queued()
    assert _wait_for(lambda: len(launcher.requests) == 1, timeout=1.0)
    dispatcher.request_stop()
    thread.join(2)
    assert not thread.is_alive()
    assert len(launcher.requests) == 1


def test_two_dispatchers_never_start_the_same_run(monkeypatch, runs_dir):
    """Forces both dispatchers past the in-process slot claim to exercise the store CAS gate."""
    _queued()

    class _Claim:
        def __init__(self, n):
            self.scope = "p::l"
            self.released = False
            self.n = n

        def release(self):
            self.released = True

    claims = []

    def fake_claim(*_a, **_k):
        c = _Claim(len(claims))
        claims.append(c)
        return c

    monkeypatch.setattr(dispatch.runs, "claim_run", fake_claim)
    launchers = [_Launcher(), _Launcher()]
    dispatchers = [dispatch.Dispatcher(launcher, poll_interval=0.01) for launcher in launchers]
    barrier = threading.Barrier(2)

    def go(d):
        barrier.wait()
        d.run_once()

    threads = [threading.Thread(target=go, args=(d,)) for d in dispatchers]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    for d in dispatchers:
        d.stop()
    started = [r for launcher in launchers for r in launcher.requests]
    assert len(started) == 1 and started[0].run_id == "q1"
    assert sum(not c.released for c in claims) == 0  # loser released its claim too
    assert stored_run("q1", "p")["status"] == "running"


def test_slot_claim_skip_leaves_run_queued(runs_dir, monkeypatch):
    _queued()
    monkeypatch.setattr(dispatch.runs, "claim_run", lambda *_a, **_k: None)
    launcher = _Launcher()
    dispatcher = dispatch.Dispatcher(launcher, poll_interval=0.01)
    assert dispatcher.run_once() == 0
    assert stored_run("q1", "p")["status"] == "queued"


def test_no_listening_socket_is_opened(monkeypatch, runs_dir):
    def boom(*_a, **_k):
        raise AssertionError("dispatcher opened a listening socket")

    monkeypatch.setattr(socket, "socket", boom)
    monkeypatch.setattr(socket, "create_server", boom)
    _queued()
    launcher = _Launcher()
    dispatcher = dispatch.Dispatcher(launcher, poll_interval=0.01)
    assert dispatcher.run_once() == 1
    dispatcher.stop()
    assert launcher.requests


def test_graceful_stop_waits_and_releases_claims(runs_dir):
    _queued()
    gate = threading.Event()
    launcher = _Launcher(gate=gate)
    dispatcher = dispatch.Dispatcher(launcher, poll_interval=0.01)
    thread = threading.Thread(target=dispatcher.run_forever, daemon=True)
    thread.start()
    assert _wait_for(lambda: len(launcher.requests) == 1)
    assert dispatcher._active  # claim is held while the run is still active
    dispatcher.request_stop()
    gate.set()
    thread.join(2)
    assert not thread.is_alive()
    assert not dispatcher._active
    # the slot claim is released again
    free = runs.claim_run("p", "l", {"issue_number": "7"})
    assert free is not None
    free.release()


def test_start_failure_marks_run_error_and_releases_claim(runs_dir):
    _queued()
    launcher = _Launcher(start_error=RuntimeError("cannot start"))
    dispatcher = dispatch.Dispatcher(launcher, poll_interval=0.01)
    assert dispatcher.run_once() == 0
    rec = stored_run("q1", "p")
    assert rec["status"] == "error" and "cannot start" in rec["error"]
    free = runs.claim_run("p", "l", {"issue_number": "7"})
    assert free is not None
    free.release()


def test_wait_error_books_failure(runs_dir):
    _queued()
    outcome = RunOutcome("q1", "p", "error", {"id": "q1", "error": "boom"}, exception=RuntimeError("boom"))
    launcher = _Launcher(outcome=outcome)
    dispatcher = dispatch.Dispatcher(launcher, poll_interval=0.01)
    assert dispatcher.run_once() == 1
    dispatcher.stop()
    rec = stored_run("q1", "p")
    assert rec["status"] == "error" and rec["error"] == "boom"


def test_poll_error_is_logged_and_loop_continues(runs_dir, caplog):
    from fabrikant.runstore import RunStoreError

    class _FlakyStore:
        calls = 0

        def load_records(self, **_k):
            self.calls += 1
            if self.calls == 1:
                raise RunStoreError("down")
            return []

    caplog.set_level("WARNING")
    dispatcher = dispatch.Dispatcher(_Launcher(), poll_interval=0.01, store=cast(Any, _FlakyStore()))
    thread = threading.Thread(target=dispatcher.run_forever, daemon=True)
    thread.start()
    from fabrikant.i18n import t

    assert _wait_for(lambda: t("dispatch.tick_failed", error="down") in caplog.text)
    dispatcher.request_stop()
    thread.join(2)
    assert not thread.is_alive()


def test_wait_returning_no_outcome_books_failure(runs_dir, monkeypatch):
    _queued()
    launcher = _Launcher()
    monkeypatch.setattr(launcher, "wait", lambda handle, timeout=None: None)
    dispatcher = dispatch.Dispatcher(launcher, poll_interval=0.01)
    assert dispatcher.run_once() == 1
    dispatcher.stop()
    assert stored_run("q1", "p")["status"] == "error"


def test_wait_exception_books_failure_and_failure_booking_is_best_effort(runs_dir, monkeypatch):
    _queued()
    launcher = _Launcher()

    def boom(handle, timeout=None):
        raise RuntimeError("wait failed")

    monkeypatch.setattr(launcher, "wait", boom)
    dispatcher = dispatch.Dispatcher(launcher, poll_interval=0.01)
    assert dispatcher.run_once() == 1
    dispatcher.stop()
    assert "wait failed" in stored_run("q1", "p")["error"]

    _queued(run_id="q2")
    dispatcher2 = dispatch.Dispatcher(_Launcher(), poll_interval=0.01)

    def bad_abort(*_a, **_k):
        from fabrikant.runstore import RunStoreError

        raise RunStoreError("write down")

    monkeypatch.setattr(dispatcher2.store, "abort", bad_abort)
    dispatcher2._book_failure("p", "q2", RuntimeError("x"))


def test_cmd_dispatch_runs_loop_installs_and_restores_signals(monkeypatch):
    from fabrikant import cli

    calls = []

    class _FakeDispatcher:
        def request_stop(self):
            calls.append("request_stop")

        def run_forever(self):
            calls.append("run_forever")

        def stop(self):
            calls.append("stop")

    installed = []
    old = {cli.signal.SIGTERM: "old-term", cli.signal.SIGINT: "old-int"}

    def fake_signal(sig, handler):
        installed.append((sig, handler))
        return old.get(sig, handler)

    monkeypatch.setattr(dispatch, "Dispatcher", _FakeDispatcher)
    monkeypatch.setattr(cli.signal, "signal", fake_signal)
    cli.cmd_dispatch(None)
    assert calls == ["run_forever", "stop"]
    assert [sig for sig, _ in installed[:2]] == [cli.signal.SIGTERM, cli.signal.SIGINT]
    installed[0][1](cli.signal.SIGTERM, None)
    assert calls == ["run_forever", "stop", "request_stop"]
    assert installed[2:] == [(cli.signal.SIGTERM, "old-term"), (cli.signal.SIGINT, "old-int")]


def test_cmd_dispatch_reports_init_and_loop_errors(monkeypatch, capsys):
    from fabrikant import cli
    from fabrikant.runstore import RunStoreError

    class _BadInit:
        def __init__(self):
            raise ValueError("bad interval")

    monkeypatch.setattr(dispatch, "Dispatcher", _BadInit)
    with pytest.raises(SystemExit) as exc:
        cli.cmd_dispatch(None)
    assert exc.value.code == 1
    assert "bad interval" in capsys.readouterr().out

    stopped = []

    class _BadLoop:
        def run_forever(self):
            raise RunStoreError("store down")

        def stop(self):
            stopped.append(True)

    monkeypatch.setattr(dispatch, "Dispatcher", _BadLoop)
    with pytest.raises(SystemExit) as exc:
        cli.cmd_dispatch(None)
    assert exc.value.code == 1
    assert "store down" in capsys.readouterr().out
    assert stopped == [True]
