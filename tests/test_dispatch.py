"""The dispatcher process: claims queued runs and starts them through the launcher (#165.3)."""

from __future__ import annotations

import socket
import threading
import time
from typing import Any, cast

import pytest
from helpers import put_run, stored_run

from fabrikant import config, dispatch, run_lease, runs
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


def test_dispatcher_cancels_active_run_once_on_cancel_request(runs_dir):
    from fabrikant.runstore import STORE

    _queued()
    gate = threading.Event()
    canceled: list[tuple[str, str]] = []

    class _CancellableLauncher(_FakeLauncher):
        def cancel(self, handle):
            canceled.append((handle.run_id, handle.project))
            return True

    launcher = _CancellableLauncher(gate=gate)
    dispatcher = dispatch.Dispatcher(cast(Any, launcher), poll_interval=0.01)
    try:
        assert dispatcher.run_once() == 1
        assert _wait_for(lambda: len(launcher.requests) == 1)
        STORE.request_cancel("p", "q1", actor="ann", note="wrong deploy")
        dispatcher.run_once()
        dispatcher.run_once()
    finally:
        gate.set()
        dispatcher.stop()
    assert canceled == [("q1", "p")]
    stored = stored_run("q1", "p")
    assert stored["cancel_requested_by"] == "ann"
    assert stored["cancel_requested_note"] == "wrong deploy"


def test_dispatcher_retries_cancel_after_failure(runs_dir, caplog):
    from fabrikant.i18n import t
    from fabrikant.runstore import STORE

    _queued()
    gate = threading.Event()
    attempts: list[tuple[str, str]] = []

    class _FlakyCancelLauncher(_FakeLauncher):
        def cancel(self, handle):
            attempts.append((handle.run_id, handle.project))
            if len(attempts) == 1:
                raise RuntimeError("cancel down")
            return True

    launcher = _FlakyCancelLauncher(gate=gate)
    dispatcher = dispatch.Dispatcher(cast(Any, launcher), poll_interval=0.01)
    caplog.set_level("WARNING")
    try:
        assert dispatcher.run_once() == 1
        assert _wait_for(lambda: len(launcher.requests) == 1)
        STORE.request_cancel("p", "q1", actor="ann", note="wrong deploy")
        dispatcher.run_once()
        assert _wait_for(lambda: t("dispatch.cancel_failed", run_id="q1", error="cancel down") in caplog.text)
        assert len(attempts) == 1
        dispatcher.run_once()  # the failure cleared the flag, so the next tick retries
        assert len(attempts) == 2
        dispatcher.run_once()
        assert len(attempts) == 2  # success is not repeated
    finally:
        gate.set()
        dispatcher.stop()
    assert attempts == [("q1", "p"), ("q1", "p")]


def test_dispatcher_retries_cancel_when_cancel_returns_false(runs_dir):
    from fabrikant.runstore import STORE

    _queued()
    gate = threading.Event()
    attempts: list[tuple[str, str]] = []

    class _UnavailableCancelLauncher(_FakeLauncher):
        def cancel(self, handle):
            attempts.append((handle.run_id, handle.project))
            return len(attempts) > 1

    launcher = _UnavailableCancelLauncher(gate=gate)
    dispatcher = dispatch.Dispatcher(cast(Any, launcher), poll_interval=0.01)
    try:
        assert dispatcher.run_once() == 1
        assert _wait_for(lambda: len(launcher.requests) == 1)
        STORE.request_cancel("p", "q1", actor="ann", note="wrong deploy")
        dispatcher.run_once()
        assert len(attempts) == 1
        dispatcher.run_once()  # the False return cleared the flag, so the next tick retries
        assert len(attempts) == 2
        dispatcher.run_once()
        assert len(attempts) == 2  # success is not repeated
    finally:
        gate.set()
        dispatcher.stop()
    assert attempts == [("q1", "p"), ("q1", "p")]


def test_dispatcher_logs_cancel_poll_failure(runs_dir, caplog):
    from fabrikant.i18n import t
    from fabrikant.runstore import RunStoreError

    class _FailingGetStore:
        def get_record(self, *_a, **_k):
            raise RunStoreError("store down")

    launcher = _Launcher()
    dispatcher = dispatch.Dispatcher(cast(Any, launcher), poll_interval=0.01, store=cast(Any, _FailingGetStore()))
    dispatcher._active[("p", "q1")] = dispatch._Active(
        handle=RunHandle("q1", "p", launcher.name), claim=cast(Any, object())
    )
    caplog.set_level("WARNING")
    dispatcher._poll_cancel_requests()
    assert t("dispatch.cancel_poll_failed", run_id="q1", error="store down") in caplog.text


def test_forward_cancel_reports_nothing_sent_and_ignores_repeated_calls(runs_dir):
    put_run(
        "p",
        {"id": "q1", "project": "p", "loop": "l", "status": "running", "started": "2026-01-01T00:00:00Z"},
    )
    canceled: list[str] = []

    class _CancelLauncher(_FakeLauncher):
        def cancel(self, handle):
            canceled.append(handle.run_id)
            return True

    launcher = _CancelLauncher()
    dispatcher = dispatch.Dispatcher(cast(Any, launcher), poll_interval=0.01)
    entry = dispatch._Active(handle=RunHandle("q1", "p", launcher.name), claim=cast(Any, object()))

    assert dispatcher._forward_cancel("p", "q1", entry) is False  # no cancel requested
    put_run("p", {**stored_run("q1", "p"), "cancel_requested_at": "2026-01-01T00:00:01Z"})
    no_cancel = dispatch.Dispatcher(cast(Any, _FakeLauncher()), poll_interval=0.01)
    assert no_cancel._forward_cancel("p", "q1", entry) is False  # launcher cannot cancel
    assert entry.cancel_sent is False
    assert dispatcher._forward_cancel("p", "q1", entry) is True
    assert dispatcher._forward_cancel("p", "q1", entry) is False  # not sent twice
    assert canceled == ["q1"]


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

    put_run("p", {"id": "q2", "project": "p", "loop": "l", "status": "running"})
    dispatcher2 = dispatch.Dispatcher(_Launcher(), poll_interval=0.01)
    lease = run_lease.acquire("p", "q2")

    def bad_abort(*_a, **_k):
        from fabrikant.runstore import RunStoreError

        raise RunStoreError("write down")

    from fabrikant.runstore import sql_store

    # Patch the concrete backend, not the lazy STORE proxy: restoring the proxy's bound method would leak
    # this test's store into later tests.
    monkeypatch.setattr(sql_store(dispatcher2.store), "abort", bad_abort)
    try:
        dispatcher2._book_failure("p", "q2", RuntimeError("x"), lease)
    finally:
        lease.release()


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


def test_dispatcher_fails_paused_trigger_queued_record_at_start(runs_dir):
    from fabrikant import run_lease
    from fabrikant.runstore import STORE

    STORE.loop_state_put("p", "l", "paused", None)
    _queued(trigger="cron")
    launcher = _Launcher()
    dispatcher = dispatch.Dispatcher(launcher, poll_interval=0.01)
    assert dispatcher.run_once() == 0
    rec = stored_run("q1", "p")
    assert rec["status"] == "error"
    assert rec["trigger"] == ""
    assert rec["error"] == "paused"
    assert launcher.requests == []
    assert not run_lease.is_held("p", "q1")


def test_dispatcher_manual_queued_record_starts_while_paused(runs_dir):
    from fabrikant.runstore import STORE

    STORE.loop_state_put("p", "l", "paused", None)
    _queued()
    launcher = _Launcher()
    dispatcher = dispatch.Dispatcher(launcher, poll_interval=0.01)
    try:
        assert dispatcher.run_once() == 1
    finally:
        dispatcher.stop()
    assert len(launcher.requests) == 1


def test_dispatcher_fails_disabled_manual_queued_record_at_start(runs_dir):
    from fabrikant.runstore import STORE

    STORE.loop_state_put("p", "l", "disabled", None)
    _queued()
    launcher = _Launcher()
    dispatcher = dispatch.Dispatcher(launcher, poll_interval=0.01)
    assert dispatcher.run_once() == 0
    rec = stored_run("q1", "p")
    assert rec["status"] == "error"
    assert rec["trigger"] == "manual"
    assert rec["error"]
    assert launcher.requests == []


def test_dispatcher_acquires_run_lease_before_running_claim(runs_dir, monkeypatch):
    from fabrikant import run_lease

    _queued()
    launcher = _Launcher()
    dispatcher = dispatch.Dispatcher(launcher, poll_interval=0.01)
    seen = []
    original = dispatcher._claim_record

    def checking(record):
        seen.append((run_lease.is_held("p", "q1"), stored_run("q1", "p")["status"]))
        return original(record)

    monkeypatch.setattr(dispatcher, "_claim_record", checking)
    try:
        assert dispatcher.run_once() == 1
    finally:
        dispatcher.stop()
    assert seen == [(True, "queued")]
    assert launcher.requests[0].lease_token
    assert not run_lease.is_held("p", "q1")


def test_dispatcher_releases_slot_and_lease_if_claim_record_raises(runs_dir, monkeypatch):
    from fabrikant import run_lease

    _queued()
    dispatcher = dispatch.Dispatcher(_Launcher(), poll_interval=0.01)

    def boom(_record):
        raise RuntimeError("store write failed")

    monkeypatch.setattr(dispatcher, "_claim_record", boom)
    with pytest.raises(RuntimeError, match="store write failed"):
        dispatcher.run_once()
    assert not dispatcher._active
    free = runs.claim_run("p", "l", {"issue_number": "7"})
    assert free is not None
    free.release()
    assert not run_lease.is_held("p", "q1")
    lease = run_lease.acquire("p", "q1")
    lease.release()
    assert stored_run("q1", "p")["status"] == "queued"


def test_book_failure_requires_live_lease_ownership(runs_dir):
    from fabrikant import run_lease

    put_run("p", {"id": "q1", "project": "p", "loop": "l", "status": "running", "trigger": "manual"})
    dispatcher = dispatch.Dispatcher(_Launcher(), poll_interval=0.01)

    lost = run_lease.acquire("p", "q1")
    lost.release()
    dispatcher._book_failure("p", "q1", RuntimeError("stale watcher"), lost)
    assert stored_run("q1", "p")["status"] == "running"
    dispatcher._book_failure("p", "q1", RuntimeError("no lease"))
    assert stored_run("q1", "p")["status"] == "running"

    lease = run_lease.acquire("p", "q1")
    try:
        dispatcher._book_failure("p", "q1", RuntimeError("owner failed"), lease)
    finally:
        lease.release()
    rec = stored_run("q1", "p")
    assert rec["status"] == "error"
    assert rec["error"] == "owner failed"

    put_run("p", {"id": "q2", "project": "p", "loop": "l", "status": "running", "trigger": "manual"})
    handed = run_lease.acquire("p", "q2")
    assert run_lease.release_handoff("p", "q2", handed.token)
    dispatcher._book_failure("p", "q2", RuntimeError("job failed"), handed)
    assert stored_run("q2", "p")["status"] == "error"


@pytest.mark.parametrize(
    ("record", "expected_error"),
    [(None, "q1"), ({"id": "q1", "error": "boom"}, "boom")],
    ids=["no-record", "partial-record"],
)
def test_watch_books_failure_for_error_outcome_without_full_record(runs_dir, record, expected_error):
    _queued()
    outcome = RunOutcome("q1", "p", "error", record)
    launcher = _Launcher(outcome=outcome)
    dispatcher = dispatch.Dispatcher(launcher, poll_interval=0.01)
    assert dispatcher.run_once() == 1
    dispatcher.stop()
    rec = stored_run("q1", "p")
    assert rec["status"] == "error"
    assert expected_error in rec["error"]


def test_dispatcher_hands_lease_to_in_process_engine(runs_dir, projects_dir, tmp_path):
    from fabrikant import engine

    root = tmp_path / "root"
    root.mkdir()
    (projects_dir / "p.fabrikant.yaml").write_text(
        f"name: p\nroot: {root}\nloops:\n  l:\n    steps:\n      - name: w\n        type: shell\n        cmd: 'true'\n"
    )
    _queued(loop="l")

    class _EngineLauncher:
        name = "engine"

        def __init__(self):
            self.requests = []

        def start(self, request):
            self.requests.append(request)
            return RunHandle(request.run_id, request.project, self.name)

        def wait(self, handle, timeout=None):
            req = self.requests[-1]
            engine._enter_launcher_runner()
            try:
                rec = engine.run_loop(
                    req.project,
                    req.loop,
                    trigger=req.trigger,
                    note=req.note,
                    initial_vars=req.initial_vars,
                    run_id=req.run_id,
                    actor=req.actor,
                    held_scope=req.held_scope or None,
                    lease_token=req.lease_token,
                )
            finally:
                engine._leave_launcher_runner()
            return RunOutcome(handle.run_id, handle.project, rec["status"], rec)

    launcher = _EngineLauncher()
    dispatcher = dispatch.Dispatcher(cast(Any, launcher), poll_interval=0.01)
    assert dispatcher.run_once() == 1
    dispatcher.stop()
    rec = stored_run("q1", "p")
    assert rec["status"] == "pass"
    assert launcher.requests[0].lease_token
