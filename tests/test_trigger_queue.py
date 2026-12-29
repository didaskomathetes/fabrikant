"""Trigger runs are persisted as `queued` records before they start (ADR 0075 stage 2).

One start use case (`engine.start_run`): scheduler triggers via `_safe_run` (pool/system lane,
discard-if-busy, paused or disabled blocks) and manual runs via `start_priority_run` (priority
thread, only disabled blocks). A trigger queued in the pool must survive a restart
(`requeue_queued_runs`); a placeholder discarded before its claim must not count as done
for reconcile dedup (trigger cleared).
"""

from __future__ import annotations

import logging

import pytest
from helpers import put_run

from fabrikant import engine, runs


class _RecordingLauncher:
    """Launcher that collects submitted work instead of running it."""

    def __init__(self):
        self.pool = []
        self.system = []
        self.priority = []

    def submit(self, work):
        self.pool.append(work)

    def submit_system(self, work):
        self.system.append(work)

    def submit_priority(self, work):
        self.priority.append(work)


@pytest.fixture
def rec_launcher(monkeypatch):
    rec = _RecordingLauncher()
    monkeypatch.setattr(engine, "_get_launcher", lambda: rec)
    monkeypatch.setattr(engine, "_queued_triggers", {})
    monkeypatch.setattr(engine, "_inflight_triggers", {})
    monkeypatch.setattr(engine, "_inflight_waiters", {})
    monkeypatch.setattr(engine, "_restart_cron_gates", {})
    monkeypatch.setattr(engine, "_system_lane", lambda _p, _l: False)
    return rec


def _only_record(project: str) -> dict:
    records = runs.list_runs(project, limit=None)
    assert len(records) == 1
    return records[0]


def _wait_record(project: str, run_id: str, status: str) -> dict:
    import time

    deadline = time.monotonic() + 5
    rec = None
    while time.monotonic() < deadline:
        rec = runs.get_run(run_id, project)
        if rec and rec["status"] == status:
            return rec
        time.sleep(0.01)
    raise AssertionError(f"record {run_id} did not reach {status}: {rec}")


# --- persistence & in-memory dedup ------------------------------------------------


def test_safe_run_persists_queued_record_before_start(runs_dir, rec_launcher):
    engine._safe_run("p", "l", "on_issue:#3", initial_vars={"issue_number": "3"})
    assert len(rec_launcher.pool) == 1
    rec = _only_record("p")
    assert rec["status"] == "queued"
    assert rec["trigger"] == "on_issue:#3"
    assert rec["queued_vars"] == {"issue_number": "3"}


def test_safe_run_duplicate_while_queued_is_ignored(runs_dir, rec_launcher, monkeypatch):
    import threading

    monkeypatch.setattr(engine, "run_loop", lambda *a, **k: None)
    engine._safe_run("p", "l", "cron")
    done = threading.Event()
    engine._safe_run("p", "l", "cron", done=done)
    # Not queued again — but `done` is linked to the in-flight run: setting it now
    # would open the scheduler's on_start gate while that run is still queued.
    assert not done.is_set()
    assert len(rec_launcher.pool) == 1
    assert len(runs.list_runs("p", limit=None)) == 1
    rec_launcher.pool[0]()
    assert done.is_set()


def test_safe_run_queued_vars_redacted_in_record(runs_dir, rec_launcher):
    from fabrikant import secrets

    secret = "sk-SECRET-XYZ999"
    secrets.register_secret(secret)
    variables = {"issue_body": f"token {secret} leak", "issue_number": "3"}
    try:
        engine._safe_run("p", "l", "on_issue:#3", initial_vars=variables)
    finally:
        secrets.unregister_secret(secret)
    rec = _only_record("p")
    assert secret not in str(rec["queued_vars"])  # persisted record carries no secret
    assert "[REDACTED]" in rec["queued_vars"]["issue_body"]
    assert rec["queued_vars"]["issue_number"] == "3"
    assert variables["issue_body"] == f"token {secret} leak"  # caller's payload untouched


def test_safe_run_write_failure_cleans_up(runs_dir, rec_launcher, monkeypatch):
    def boom(*a, **k):
        raise OSError("store down")

    monkeypatch.setattr(engine, "_write_queued_record", boom)
    with pytest.raises(OSError, match="store down"):
        engine._safe_run("p", "l", "cron")
    assert engine._queued_triggers == {}
    assert rec_launcher.pool == []


def test_safe_run_submit_failure_fails_placeholder(runs_dir, monkeypatch):
    class _BoomLauncher(_RecordingLauncher):
        def submit(self, work):
            raise RuntimeError("shut down")

    monkeypatch.setattr(engine, "_get_launcher", lambda: _BoomLauncher())
    monkeypatch.setattr(engine, "_queued_triggers", {})
    monkeypatch.setattr(engine, "_system_lane", lambda _p, _l: False)
    with pytest.raises(RuntimeError, match="shut down"):
        engine._safe_run("p", "l", "cron")
    assert engine._queued_triggers == {}
    rec = _only_record("p")
    assert rec["status"] == "error"
    assert rec["trigger"] == ""


# --- execution-time discards (busy / paused / claim error) ------------------------


def test_safe_run_busy_discards_placeholder_and_clears_trigger(runs_dir, rec_launcher, monkeypatch):
    monkeypatch.setattr(runs, "max_parallel_for", lambda _p: 1)
    held = runs.claim_run("p", "holder")
    assert held is not None
    rejected = []
    monkeypatch.setattr(engine, "run_loop", lambda *a, **k: pytest.fail("busy trigger must not run"))
    try:
        engine._safe_run("p", "l", "on_issue:#7", {"issue_number": "7"}, on_rejected=lambda: rejected.append(1))
        rec_launcher.pool[0]()
    finally:
        held.release()
    rec = _only_record("p")
    assert rec["status"] == "error"
    assert rec["trigger"] == ""  # never started → reconcile must fire again
    assert "Slot" in rec["error"]
    assert rejected == [1]


def test_safe_run_paused_discards_placeholder_and_clears_trigger(runs_dir, rec_launcher, monkeypatch):
    monkeypatch.setattr(engine.pause, "effective_state", lambda _p, _l: "paused")
    monkeypatch.setattr(engine, "run_loop", lambda *a, **k: pytest.fail("paused trigger must not run"))
    engine._safe_run("p", "l", "cron")
    rec_launcher.pool[0]()
    rec = _only_record("p")
    assert rec["status"] == "error"
    assert rec["trigger"] == ""
    assert rec["error"] == "paused"


def test_safe_run_claim_check_error_fails_placeholder(runs_dir, rec_launcher, monkeypatch):
    def boom(*a, **k):
        raise PermissionError("store unreadable")

    rejected = []
    monkeypatch.setattr(engine, "_claim_trigger_run_checked", boom)
    engine._safe_run("p", "l", "cron", on_rejected=lambda: rejected.append(1))
    with pytest.raises(PermissionError, match="store unreadable"):
        rec_launcher.pool[0]()
    rec = _only_record("p")
    assert rec["status"] == "error"
    assert rec["trigger"] == ""
    assert rejected == [1]


def test_safe_run_run_loop_failure_after_claim_keeps_trigger(runs_dir, rec_launcher, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("Loop unbekannt: l")

    monkeypatch.setattr(engine, "run_loop", boom)
    engine._safe_run("p", "l", "on_issue:#5", {"issue_number": "5"})
    rec_launcher.pool[0]()
    rec = _only_record("p")
    assert rec["status"] == "error"
    assert rec["trigger"] == "on_issue:#5"  # claimed attempt counts as done (reconcile)
    assert "Loop unbekannt" in rec["error"]


def test_safe_run_failure_logs_with_traceback(runs_dir, rec_launcher, monkeypatch, caplog):
    def boom(*a, **k):
        raise RuntimeError("Loop unbekannt: l")

    monkeypatch.setattr(engine, "run_loop", boom)
    with caplog.at_level(logging.ERROR, logger="fabrikant.engine_worker"):
        engine._safe_run("p", "l", "on_issue:#5", {"issue_number": "5"})
        rec_launcher.pool[0]()
    records = [r for r in caplog.records if r.name == "fabrikant.engine_worker"]
    assert records
    assert records[-1].exc_info is not None
    assert records[-1].getMessage() == "Trigger run p/l failed: Loop unbekannt: l"
    assert _only_record("p")["status"] == "error"


# --- block rules of the one start use case -----------------------------------------


@pytest.mark.parametrize(
    ("trigger", "expected"),
    [
        ("cron", True),
        ("on_file:*.md", True),
        ("on_issue:#1", True),
        ("on_pr:#2", True),
        ("on_slack:C:1", True),
        ("manual", False),
        ("chat", False),
        ("once", False),
        ("webhook", False),
    ],
)
def test_is_trigger_origin(trigger, expected):
    assert engine._is_trigger_origin(trigger) is expected


def test_start_block_reason_rules(monkeypatch):
    state = {"value": "paused"}
    monkeypatch.setattr(engine.pause, "effective_state", lambda _p, _l: state["value"])
    assert engine._start_block_reason("p", "l", trigger_origin=True) == "paused"
    assert engine._start_block_reason("p", "l", trigger_origin=False) is None  # manual: paused allowed
    state["value"] = "disabled"
    assert engine._start_block_reason("p", "l", trigger_origin=True) == "disabled"
    assert engine._start_block_reason("p", "l", trigger_origin=False)  # manual: disabled blocks
    state["value"] = "active"
    assert engine._start_block_reason("p", "l", trigger_origin=True) is None
    assert engine._start_block_reason("p", "l", trigger_origin=False) is None


def test_trigger_start_carries_explicit_note_origin(runs_dir, rec_launcher, monkeypatch):
    calls = []
    monkeypatch.setattr(engine, "run_loop", lambda *a, **k: calls.append(k) or {})
    engine.start_run("p", "l", "cron", run_id="r1", note="MCP NOTE", note_origin="mcp", actor="mcp")
    rec = _only_record("p")
    assert rec["note_origin"] == "mcp"
    assert len(rec_launcher.pool) == 1
    rec_launcher.pool[0]()
    assert calls[0]["note_origin"] == "mcp"


def test_start_run_priority_generates_run_id(runs_dir, monkeypatch):
    import threading

    done = threading.Event()
    calls = []
    monkeypatch.setattr(engine, "run_loop", lambda *a, **k: (calls.append(k), done.set()))
    assert engine.start_run("p", "l", "manual", priority=True) is False
    assert done.wait(5)
    assert calls[0]["run_id"].endswith("-l")


# --- restart requeue ---------------------------------------------------------------


def _queued_record(rid: str, trigger: str, variables=None) -> dict:
    return {
        "id": rid,
        "project": "prio",
        "loop": "l",
        "trigger": trigger,
        "note": "n",
        "status": "queued",
        "queued_vars": variables or {},
        "started": "2026",
    }


def test_requeue_trigger_record_resumes_with_same_id(runs_dir, monkeypatch):
    import threading
    import time

    put_run("prio", _queued_record("r1", "cron", {"k": "v"}))
    done = threading.Event()
    calls = []
    monkeypatch.setattr(engine, "run_loop", lambda *a, **k: (calls.append(k), done.set()))
    assert engine.requeue_queued_runs() == ["r1"]
    assert done.wait(5)
    assert calls[0]["run_id"] == "r1"
    assert calls[0]["trigger"] == "cron"
    assert calls[0]["initial_vars"] == {"k": "v"}
    deadline = time.monotonic() + 5
    while (claim := runs.claim_run("prio", "probe")) is None and time.monotonic() < deadline:
        time.sleep(0.01)
    assert claim is not None
    claim.release()


def test_requeue_paused_trigger_record_discards(runs_dir, monkeypatch):
    monkeypatch.setattr(engine, "_restart_cron_gates", {})
    put_run("prio", _queued_record("r1", "cron"))
    monkeypatch.setattr(engine.pause, "effective_state", lambda _p, _l: "paused")
    monkeypatch.setattr(engine, "run_loop", lambda *a, **k: pytest.fail("paused requeue must not run"))
    assert engine.requeue_queued_runs() == ["r1"]
    rec = _wait_record("prio", "r1", "error")
    assert rec["trigger"] == ""
    assert rec["error"] == "paused"
    # Discarded before its claim: no restart gate — the Scheduler's on_start fire
    # stays due and fires on the first active tick after the resume.
    assert engine.restart_cron_gate("prio", "l") is None


def test_requeue_cron_registers_restart_gate_on_claim(runs_dir, rec_launcher, monkeypatch):
    put_run("prio", _queued_record("r1", "cron"))
    monkeypatch.setattr(engine, "run_loop", lambda *a, **k: None)
    assert engine.requeue_queued_runs() == ["r1"]
    assert engine.restart_cron_gate("prio", "l") is None  # still queued, not claimed
    inflight = engine.inflight_trigger_event("prio", "l", "cron")
    assert inflight is not None and not inflight.is_set()
    rec_launcher.pool[0]()  # claims and runs
    gate = engine.restart_cron_gate("prio", "l")
    assert gate is not None and gate.is_set()  # retained after the run finished
    assert engine.inflight_trigger_event("prio", "l", "cron") is None


def test_requeue_trigger_record_already_queued_in_memory_skips(runs_dir, monkeypatch):
    put_run("prio", _queued_record("r1", "cron"))
    monkeypatch.setattr(engine, "_queued_triggers", {("prio", "l", "cron"): 1.0})
    assert engine.requeue_queued_runs() == []
    assert runs.get_run("r1", "prio")["status"] == "queued"


def test_requeue_trigger_submit_failure_keeps_record_error(runs_dir, monkeypatch):
    put_run("prio", _queued_record("r1", "on_file:*.md"))

    class _BoomLauncher(_RecordingLauncher):
        def submit(self, work):
            raise RuntimeError("pool down")

    monkeypatch.setattr(engine, "_get_launcher", lambda: _BoomLauncher())
    monkeypatch.setattr(engine, "_queued_triggers", {})
    monkeypatch.setattr(engine, "_system_lane", lambda _p, _l: False)
    assert engine.requeue_queued_runs() == []
    rec = runs.get_run("r1", "prio")
    assert rec["status"] == "error"
    assert rec["trigger"] == ""


def test_requeue_slack_record_rebuilds_claimed_callback(runs_dir, monkeypatch):
    import threading

    variables = {"alert_text": "hilfe", "alert_channel": "C1", "alert_ts": "1.5"}
    put_run("prio", _queued_record("r1", "on_slack:C1:1.5", variables))
    seen = []
    monkeypatch.setattr(engine.slack, "mark_started", lambda path, alert: seen.append((path, alert)))
    done = threading.Event()
    monkeypatch.setattr(engine, "run_loop", lambda *a, **k: done.set())
    assert engine.requeue_queued_runs() == ["r1"]
    assert done.wait(5)
    assert len(seen) == 1
    _path, alert = seen[0]
    assert (alert.channel, alert.ts, alert.text) == ("C1", "1.5", "hilfe")


def test_slack_claimed_callback_none_cases():
    assert engine._slack_claimed_callback("p", "l", "cron", {"alert_channel": "C1", "alert_ts": "1"}) is None
    assert engine._slack_claimed_callback("p", "l", "on_slack:C1:1", None) is None
    assert engine._slack_claimed_callback("p", "l", "on_slack:C1:1", {"alert_channel": "C1"}) is None
