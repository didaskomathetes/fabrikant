"""engine.start_priority_run / requeue_queued_runs: queue manual runs instead of discarding them (ADR 0015)."""

from __future__ import annotations

import logging
import threading
import time

import pytest
from helpers import not_none, put_run, wait_until

from fabrikant import chat, engine, runs

# The run store matters here: the SQL store on SQLite, in CI also on PostgreSQL (see conftest).


class _FailingThread:
    def __init__(self, *a, **k):
        pass

    def start(self):
        raise RuntimeError("boom")


@pytest.fixture
def held(runs_dir, monkeypatch):
    """Occupied single run slot (simulates a running trigger run)."""
    monkeypatch.setattr(runs, "max_parallel_for", lambda _p: 1)
    claim = runs.claim_run("prio", "hold")
    assert claim is not None
    yield claim
    claim.release()


@pytest.fixture(autouse=True)
def _no_worker_left():
    """Wait for the test's priority workers: a late release would free the slot that the next test holds."""
    yield
    assert wait_until(lambda: not any(t.name == "fabrikant-priority" for t in threading.enumerate()))


def _wait_free(name: str) -> None:
    """Wait until the worker has released its claim (finally after run_loop) and a new run can start."""
    assert wait_until(lambda: not runs.slot_snapshot()["slots_used"].get(name))
    claim = runs.claim_run(name, "probe")
    assert claim is not None
    claim.release()


def _wait_status(rid: str, status: str) -> dict:
    deadline = time.monotonic() + 5
    while (rec := not_none(runs.get_run(rid, "prio")))["status"] != status and time.monotonic() < deadline:
        time.sleep(0.01)
    return rec


def test_start_priority_run_free_lock_runs_immediately(runs_dir, monkeypatch):
    done = threading.Event()
    calls = []
    monkeypatch.setattr(engine, "run_loop", lambda *a, **k: (calls.append((a, k)), done.set()))
    queued = engine.start_priority_run("prio", "l", "manual", run_id="r1", note="n", initial_vars={"a": "1"})
    assert queued is False
    assert done.wait(5)
    assert calls[0][1] == {
        "trigger": "manual",
        "note": "n",
        "initial_vars": {"a": "1"},
        "run_id": "r1",
        "held_scope": "prio",
        "claim_held": True,
        "actor": None,
    }
    assert runs.get_run("r1", "prio") is None, "no queued placeholder on immediate start"
    _wait_free("prio")


def test_start_priority_run_busy_queues_with_priority(held, runs_dir, monkeypatch):
    """Busy → queued record + priority: after the lock is released, a trigger run gives way."""
    started = threading.Event()
    finish = threading.Event()

    def fake_run_loop(*a, **k):
        started.set()
        finish.wait(5)

    monkeypatch.setattr(engine, "run_loop", fake_run_loop)
    assert engine.start_priority_run("prio", "l", "manual", run_id="r1", initial_vars={"x": "y"}) is True
    rec = runs.get_run("r1", "prio")
    assert rec["status"] == "queued"
    assert rec["queued_vars"] == {"x": "y"}
    assert runs.has_priority_waiter("prio")

    held.release()  # running run ends
    assert runs.claim_run("prio", "trigger") is None, "trigger run must give way to the queued run"
    assert started.wait(5)
    assert not runs.has_priority_waiter("prio")
    finish.set()
    _wait_free("prio")


def test_start_priority_run_busy_transports_distinct_operator_note(held, runs_dir, monkeypatch):
    from fabrikant.runrequest import QUEUED_OPERATOR_NOTE_KEY

    started = threading.Event()
    finish = threading.Event()
    calls = []

    def fake_run_loop(*a, **k):
        calls.append(k)
        started.set()
        finish.wait(5)

    monkeypatch.setattr(engine, "run_loop", fake_run_loop)
    assert (
        engine.start_priority_run(
            "prio", "l", "manual", run_id="r1", note="relay #7", operator_note="", initial_vars={"x": "y"}
        )
        is True
    )
    rec = runs.get_run("r1", "prio")
    assert rec["note"] == "relay #7"  # display label unchanged
    assert rec["queued_vars"] == {"x": "y", QUEUED_OPERATOR_NOTE_KEY: ""}
    held.release()
    assert started.wait(5)
    assert calls[0]["note"] == "relay #7"
    assert calls[0]["operator_note"] == ""
    assert calls[0]["initial_vars"] == {"x": "y"}
    finish.set()
    _wait_free("prio")


def test_start_priority_run_transports_mcp_note_origin_when_queued(held, runs_dir, monkeypatch):
    started = threading.Event()
    finish = threading.Event()
    calls = []

    def fake_run_loop(*a, **k):
        calls.append(k)
        started.set()
        finish.wait(5)

    monkeypatch.setattr(engine, "run_loop", fake_run_loop)
    assert (
        engine.start_priority_run(
            "prio",
            "l",
            "manual",
            run_id="r1",
            note="MCP NOTE",
            note_origin="mcp",
            initial_vars={"x": "y"},
        )
        is True
    )
    rec = runs.get_run("r1", "prio")
    assert rec["note_origin"] == "mcp"
    held.release()
    assert started.wait(5)
    assert calls[0]["note_origin"] == "mcp"
    finish.set()
    _wait_free("prio")


def test_requeue_preserves_recorded_mcp_note_origin(held, runs_dir, monkeypatch):
    put_run(
        "prio",
        {
            "id": "r1",
            "project": "prio",
            "loop": "l",
            "trigger": "approve",
            "note": "MCP NOTE",
            "note_origin": "mcp",
            "status": "queued",
            "queued_vars": {"k": "v"},
            "started": "2026",
        },
    )
    done = threading.Event()
    calls = []
    monkeypatch.setattr(engine, "run_loop", lambda *a, **k: (calls.append(k), done.set()))
    assert engine.requeue_queued_runs() == ["r1"]
    held.release()
    assert done.wait(5)
    assert calls[0]["note_origin"] == "mcp"
    _wait_free("prio")


def test_requeue_queued_runs_decodes_operator_note(held, runs_dir, monkeypatch):
    from fabrikant.runrequest import QUEUED_OPERATOR_NOTE_KEY

    put_run(
        "prio",
        {
            "id": "r1",
            "project": "prio",
            "loop": "l",
            "trigger": "chat",
            "note": "relay #7",
            "status": "queued",
            "queued_vars": {"k": "v", QUEUED_OPERATOR_NOTE_KEY: "user note"},
            "started": "2026",
        },
    )
    done = threading.Event()
    calls = []
    monkeypatch.setattr(engine, "run_loop", lambda *a, **k: (calls.append(k), done.set()))
    assert engine.requeue_queued_runs() == ["r1"]
    held.release()
    assert done.wait(5)
    assert calls[0]["note"] == "relay #7"
    assert calls[0]["operator_note"] == "user note"
    assert calls[0]["initial_vars"] == {"k": "v"}
    _wait_free("prio")


def test_start_priority_run_failure_marks_queued_record_error(held, runs_dir, monkeypatch, caplog):
    """run_loop fails before writing (e.g. unknown loop) → queued record becomes error."""

    def boom(*a, **k):
        raise RuntimeError("unknown loop: l")

    monkeypatch.setattr(engine, "run_loop", boom)
    with caplog.at_level(logging.ERROR, logger="fabrikant.engine_worker"):
        engine.start_priority_run("prio", "l", "manual", run_id="r1")
        held.release()
        rec = _wait_status("r1", "error")
    assert rec["status"] == "error"
    assert "unknown loop" in rec["error"]
    records = [r for r in caplog.records if r.name == "fabrikant.engine_worker"]
    assert records
    assert records[-1].exc_info is not None
    assert records[-1].getMessage() == "Run prio/l failed: unknown loop: l"


def test_start_priority_run_thread_start_fails_cleans_up(held, runs_dir, monkeypatch):
    monkeypatch.setattr(engine.threading, "Thread", _FailingThread)
    with pytest.raises(engine.EnqueueError):
        engine.start_priority_run("prio", "l", "manual", run_id="r1")
    assert not runs.has_priority_waiter("prio")
    assert runs.get_run("r1", "prio")["status"] == "error"


def test_start_priority_run_unexpected_runtime_error_from_store_propagates(held, runs_dir, monkeypatch):
    """A RuntimeError from the queued-record callback is a bug, not a worker-start failure."""

    def boom(*a, **k):
        raise RuntimeError("store bug")

    monkeypatch.setattr(engine, "_write_queued_record", boom)
    with pytest.raises(RuntimeError, match="store bug") as exc:
        engine.start_priority_run("prio", "l", "manual", run_id="r1")
    assert not isinstance(exc.value, engine.EnqueueError)
    assert not runs.has_priority_waiter("prio")


def test_requeue_queued_runs(held, runs_dir, monkeypatch):
    """Server restart: queued records are queued again with their variables."""
    rec = {"id": "r1", "project": "prio", "loop": "l", "trigger": "chat", "note": "n", "status": "queued"}
    put_run("prio", {**rec, "queued_vars": {"k": "v"}, "started": "2026"})
    put_run("prio", {**rec, "id": "r2", "status": "pass", "started": "2026"})
    done = threading.Event()
    calls = []
    monkeypatch.setattr(engine, "run_loop", lambda *a, **k: (calls.append(k), done.set()))
    assert engine.requeue_queued_runs() == ["r1"]
    held.release()
    assert done.wait(5)
    assert calls == [
        {
            "trigger": "chat",
            "note": "n",
            "initial_vars": {"k": "v"},
            "run_id": "r1",
            "held_scope": "prio",
            "claim_held": True,
            "actor": None,
        }
    ]
    _wait_free("prio")


def test_chat_start_run_reports_queued(monkeypatch):
    monkeypatch.setattr(chat, "start_priority_run", lambda *a, **k: True)
    assert "eingereiht" in chat._chat_start_run("prio", "l", "")
    monkeypatch.setattr(chat, "start_priority_run", lambda *a, **k: False)
    assert "gestartet" in chat._chat_start_run("prio", "l", "")


def test_chat_start_run_thread_start_fails(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("no thread")

    monkeypatch.setattr(chat, "start_priority_run", boom)
    assert "Worker-Start fehlgeschlagen" in chat._chat_start_run("prio", "l", "")


# --- spawn_priority_worker -------------------------------------------------


def _wait_event(ev: threading.Event) -> None:
    assert ev.wait(5)


def test_spawn_priority_worker_free_slot_passes_claim_and_releases(runs_dir, monkeypatch):
    monkeypatch.setattr(runs, "max_parallel_for", lambda _p: 1)
    claim = runs.claim_run("prio", "l")
    assert claim is not None
    got, done = [], threading.Event()

    def work(held):
        got.append(held)
        done.set()

    engine.spawn_priority_worker("prio", "l", None, claim=claim, work=work)
    _wait_event(done)
    assert got == [claim]
    _wait_free("prio")


def test_spawn_priority_worker_waits_with_priority(held, runs_dir):
    scope = runs.lock_key("prio", "l")
    done = threading.Event()
    engine.spawn_priority_worker("prio", "l", None, claim=None, work=lambda _h: done.set())
    time.sleep(0.1)
    assert not done.is_set()  # slot busy: worker waits
    held.release()
    _wait_event(done)
    _wait_free("prio")
    assert scope  # blocking claim (registered) tears down the waiter counter


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_spawn_priority_worker_releases_claim_when_work_raises(runs_dir, monkeypatch):
    monkeypatch.setattr(runs, "max_parallel_for", lambda _p: 1)
    claim = runs.claim_run("prio", "l")
    done = threading.Event()
    threads = []
    real_thread = engine.threading.Thread

    def capture(*a, **k):
        t = real_thread(*a, **k)
        threads.append(t)
        return t

    monkeypatch.setattr(engine.threading, "Thread", capture)

    def work(_held):
        done.set()
        raise ValueError("boom")

    engine.spawn_priority_worker("prio", "l", None, claim=claim, work=work)
    _wait_event(done)
    for t in threads:
        t.join(5)  # thread must be dead before the test ends: the excepthook (warning) fires in this test
    _wait_free("prio")


def test_spawn_priority_worker_start_error_rolls_back(runs_dir, monkeypatch):
    monkeypatch.setattr(runs, "max_parallel_for", lambda _p: 1)
    monkeypatch.setattr(engine.threading, "Thread", _FailingThread)
    calls = []
    claim = runs.claim_run("prio", "l")
    with pytest.raises(RuntimeError):
        engine.spawn_priority_worker(
            "prio", "l", None, claim=claim, work=lambda _h: None, on_start_error=lambda: calls.append(1)
        )
    assert calls == [1]
    _wait_free("prio")  # claim was released


def test_spawn_priority_worker_start_error_without_claim_resets_waiter(held, monkeypatch):
    monkeypatch.setattr(engine.threading, "Thread", _FailingThread)
    seen = []
    monkeypatch.setattr(engine, "mark_priority_waiter", lambda scope, d: seen.append(d))
    with pytest.raises(RuntimeError):
        engine.spawn_priority_worker("prio", "l", None, claim=None, work=lambda _h: None)
    assert seen == [1, -1]


def test_spawn_priority_worker_queued_callback_error_rolls_back(held, monkeypatch):
    seen = []
    monkeypatch.setattr(engine, "mark_priority_waiter", lambda scope, d: seen.append(d))
    on_start_error = []

    def on_queued():
        raise OSError("queued record failed")

    with pytest.raises(OSError, match="queued record failed"):
        engine.spawn_priority_worker(
            "prio",
            "l",
            None,
            work=lambda _h: None,
            on_queued=on_queued,
            on_start_error=lambda: on_start_error.append(True),
        )

    assert seen == [1, -1]
    assert on_start_error == [True]


def test_start_priority_run_disabled_while_queued_is_dropped(held, runs_dir, monkeypatch):
    """Disabled while waiting (ADR 0019) → no start, queued record becomes error."""
    calls = []
    monkeypatch.setattr(engine, "run_loop", lambda *a, **k: calls.append(a))
    engine.start_priority_run("prio", "l", "manual", run_id="r1")
    monkeypatch.setattr(engine.pause, "manual_block_reason", lambda _p, _l: "prio/l is disabled")
    held.release()
    rec = _wait_status("r1", "error")
    assert rec["error"] == "prio/l is disabled"
    assert calls == []
    _wait_free("prio")


def test_start_priority_run_paused_while_queued_still_starts(held, runs_dir, monkeypatch):
    """Only `paused` (not `disabled`) → manual runs remain allowed (ADR 0019)."""
    calls = []
    monkeypatch.setattr(engine, "run_loop", lambda *a, **k: calls.append(a))
    engine.start_priority_run("prio", "l", "manual", run_id="r1")
    monkeypatch.setattr(engine.pause, "effective_state", lambda _p, _l: "paused")
    held.release()
    deadline = time.monotonic() + 5
    while not calls and time.monotonic() < deadline:
        time.sleep(0.01)
    assert calls, "manual run discarded despite only being `paused`"
    _wait_free("prio")
