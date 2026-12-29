"""FABRIKANT_EXECUTION=dispatcher (#165.4 / #649): server only enqueues, dispatcher executes."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from helpers import put_run, stored_run

from fabrikant import chat, config, dispatch, engine, retry_attempts, retry_chains, run_lease, runs
from fabrikant.launcher import RunHandle, RunOutcome
from fabrikant.retry_attempts import _AttemptVars
from fabrikant.retry_chain_store import ChainState, RetryChain
from fabrikant.retry_triggers import policy_for


@pytest.fixture
def dispatcher_env(monkeypatch):
    monkeypatch.setenv(config.EXECUTION_ENV, config.EXECUTION_DISPATCHER)


class _FakeClaim:
    def __init__(self, scope: str = "p::l"):
        self.scope = scope
        self.released = False

    def release(self):
        self.released = True


class _FakeLauncher:
    name = "fake"

    def __init__(self, gate: threading.Event | None = None):
        self.requests = []
        self.gate = gate

    def start(self, request):
        self.requests.append(request)
        return RunHandle(request.run_id, request.project, self.name)

    def wait(self, handle, timeout=None):
        if self.gate is not None:
            self.gate.wait(5)
        return RunOutcome(handle.run_id, handle.project, "pass", {"id": handle.run_id, "status": "pass"})


_Launcher: Any = _FakeLauncher


def _wait_for(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        time.sleep(0.01)
    return predicate()


# --- configuration ------------------------------------------------------------------


def test_execution_mode_config_defaults_and_validation():
    assert config.configured_execution({}) == config.EXECUTION_INPROCESS
    assert config.configured_execution({"FABRIKANT_EXECUTION": ""}) == config.EXECUTION_INPROCESS
    assert config.configured_execution({"FABRIKANT_EXECUTION": "  "}) == config.EXECUTION_INPROCESS
    assert config.configured_execution({"FABRIKANT_EXECUTION": " DISPATCHER "}) == config.EXECUTION_DISPATCHER
    assert config.configured_execution({"FABRIKANT_EXECUTION": "inprocess"}) == config.EXECUTION_INPROCESS
    with pytest.raises(ValueError, match="FABRIKANT_EXECUTION"):
        config.configured_execution({"FABRIKANT_EXECUTION": "nope"})
    assert not config.execution_is_dispatcher()


def test_execution_is_dispatcher(monkeypatch):
    monkeypatch.setenv(config.EXECUTION_ENV, "dispatcher")
    assert config.execution_is_dispatcher()
    monkeypatch.delenv(config.EXECUTION_ENV)
    assert not config.execution_is_dispatcher()


# --- server enqueue paths -----------------------------------------------------------


def test_priority_start_only_enqueues_in_dispatcher_mode(dispatcher_env, runs_dir, monkeypatch):
    monkeypatch.setattr(engine, "spawn_priority_worker", lambda *a, **k: pytest.fail("must not start a worker"))
    assert (
        engine.start_priority_run("p", "l", "manual", run_id="r1", note="n", initial_vars={"a": "1"}, actor="ann")
        is True
    )
    rec = stored_run("r1", "p")
    assert rec["status"] == "queued"
    assert (rec["trigger"], rec["note"], rec["queued_vars"], rec["started_by"]) == (
        "manual",
        "n",
        {"a": "1"},
        "ann",
    )


def test_trigger_start_only_enqueues_in_dispatcher_mode(dispatcher_env, runs_dir, monkeypatch):
    monkeypatch.setattr(engine, "run_loop", lambda *a, **k: pytest.fail("must not execute in server"))
    monkeypatch.setattr(engine, "_get_launcher", lambda: pytest.fail("must not resolve a launcher"))
    done = threading.Event()
    claimed = []
    rejected = []
    engine._safe_run(
        "p",
        "l",
        "on_issue:#7",
        {"issue_number": "7"},
        done=done,
        on_claimed=lambda: claimed.append(1),
        on_rejected=lambda: rejected.append(1),
    )
    assert done.is_set()
    assert claimed == [1] and rejected == []
    rec = stored_run(list(runs.list_runs("p", limit=None))[0]["id"], "p")
    assert rec["status"] == "queued" and rec["trigger"] == "on_issue:#7"
    assert rec["queued_vars"] == {"issue_number": "7"}


def test_trigger_start_persist_false_does_not_write_record(dispatcher_env, runs_dir, monkeypatch):
    monkeypatch.setattr(engine, "run_loop", lambda *a, **k: pytest.fail("must not execute"))
    claimed = []
    engine.start_run("p", "l", "cron", run_id="r1", persist=False, on_claimed=lambda: claimed.append(1))
    assert claimed == [1]
    assert runs.get_run("r1", "p") is None


def test_trigger_start_dispatcher_records_note_origin(dispatcher_env, runs_dir):
    engine.start_run("p", "l", "cron", run_id="r1", note="MCP NOTE", note_origin="mcp", actor="mcp")
    rec = stored_run("r1", "p")
    assert rec["note_origin"] == "mcp" and rec["note"] == "MCP NOTE"


def test_requeue_queued_runs_is_noop_in_dispatcher_mode(dispatcher_env, runs_dir, monkeypatch):
    put_run("p", {"id": "r1", "project": "p", "loop": "l", "trigger": "manual", "status": "queued"})
    monkeypatch.setattr(engine, "run_loop", lambda *a, **k: pytest.fail("must not execute"))
    assert engine.requeue_queued_runs() == []
    assert stored_run("r1", "p")["status"] == "queued"


def test_write_queued_record_carries_retry_and_replay_metadata(dispatcher_env, runs_dir):
    engine._write_queued_record(
        "p",
        "l",
        "r1",
        "cron",
        "n",
        {"k": "v"},
        "ann",
        attempt=2,
        retry_of="prev",
        replay_of="orig",
        chain_key="cron:* * * * *",
    )
    rec = stored_run("r1", "p")
    assert rec["status"] == "queued"
    assert (rec["attempt"], rec["retry_of"], rec["replay_of"], rec["trigger_key"]) == (
        2,
        "prev",
        "orig",
        "cron:* * * * *",
    )


# --- dispatcher request / claim handling --------------------------------------------


def _claim() -> Any:
    return _FakeClaim()


def test_request_for_passes_queue_metadata_and_sanitizes_fields():
    dispatcher = dispatch.Dispatcher(_Launcher())
    req = dispatcher._request_for(
        {
            "id": "r1",
            "project": "p",
            "loop": "l",
            "trigger": "on_issue:#7",
            "queued_vars": {"issue_number": "7"},
            "attempt": 2,
            "retry_of": "prev",
            "replay_of": "orig",
            "trigger_key": "issue:o/r#7",
            "note": "n",
            "started_by": "ann",
        },
        _claim(),
        "tok",
    )
    assert (req.trigger, req.resume_id, req.attempt, req.retry_of, req.replay_of, req.chain_key) == (
        "on_issue:#7",
        None,
        2,
        "prev",
        "orig",
        "issue:o/r#7",
    )
    assert (req.initial_vars, req.note, req.actor, req.held_scope, req.lease_token) == (
        {"issue_number": "7"},
        "n",
        "ann",
        "p::l",
        "tok",
    )
    bad = dispatcher._request_for(
        {"id": "r2", "project": "p", "loop": "l", "attempt": True, "vars": "not-a-dict"}, _claim()
    )
    assert bad.attempt == 0 and bad.initial_vars == {} and bad.trigger == "manual"


def test_request_for_carries_recorded_and_legacy_mcp_note_origin():
    dispatcher = dispatch.Dispatcher(_Launcher())
    req = dispatcher._request_for(
        {"id": "r1", "project": "p", "loop": "l", "note": "n", "note_origin": "mcp", "trigger": "approve"},
        _claim(),
    )
    assert req.note_origin == "mcp"
    legacy = dispatcher._request_for(
        {"id": "r2", "project": "p", "loop": "l", "note": "n", "trigger": "mcp", "started_by": "mcp"},
        _claim(),
    )
    assert legacy.note_origin == "mcp"
    operator = dispatcher._request_for(
        {"id": "r3", "project": "p", "loop": "l", "note": "n", "trigger": "manual", "started_by": "anna"},
        _claim(),
    )
    assert operator.note_origin == "operator"


def test_request_for_decodes_queued_operator_note_and_strips_reserved_key():
    from fabrikant.runrequest import QUEUED_OPERATOR_NOTE_KEY

    dispatcher = dispatch.Dispatcher(_Launcher())
    req = dispatcher._request_for(
        {
            "id": "r1",
            "project": "p",
            "loop": "l",
            "note": "relay #7 s1",
            "queued_vars": {"issue_number": "7", QUEUED_OPERATOR_NOTE_KEY: ""},
        },
        _claim(),
    )
    assert req.note == "relay #7 s1"
    assert req.operator_note == ""
    assert req.initial_vars == {"issue_number": "7"}


def test_dispatcher_claims_without_reserved_key_and_passes_operator_note(dispatcher_env, runs_dir, monkeypatch):
    from fabrikant.runrequest import QUEUED_OPERATOR_NOTE_KEY

    seen_vars = []
    real_claim = runs.claim_run

    def claim_spy(project, loop, variables=None, *a, **k):
        seen_vars.append(variables)
        return real_claim(project, loop, variables, *a, **k)

    monkeypatch.setattr(runs, "claim_run", claim_spy)
    put_run(
        "p",
        {
            "id": "r1",
            "project": "p",
            "loop": "l",
            "status": "queued",
            "trigger": "manual",
            "note": "relay #7 s1",
            "queued_vars": {"k": "v", QUEUED_OPERATOR_NOTE_KEY: ""},
        },
    )
    launcher = _Launcher()
    dispatcher = dispatch.Dispatcher(launcher, poll_interval=0.01)
    try:
        assert dispatcher.run_once() == 1
        assert _wait_for(lambda: not dispatcher._active)
    finally:
        dispatcher.stop()
    assert seen_vars == [{"k": "v"}]  # reserved key never becomes a trigger variable
    assert launcher.requests[0].initial_vars == {"k": "v"}
    assert launcher.requests[0].note == "relay #7 s1"
    assert launcher.requests[0].operator_note == ""


def test_priority_start_dispatcher_transports_operator_note(dispatcher_env, runs_dir):
    from fabrikant.runrequest import QUEUED_OPERATOR_NOTE_KEY

    assert engine.start_priority_run("p", "l", "manual", run_id="r1", note="relay #7", operator_note="") is True
    rec = stored_run("r1", "p")
    assert rec["note"] == "relay #7"
    assert rec["queued_vars"] == {QUEUED_OPERATOR_NOTE_KEY: ""}


def test_dispatcher_claims_and_starts_queued_record_in_dispatcher_mode(dispatcher_env, runs_dir):
    put_run(
        "p",
        {
            "id": "r1",
            "project": "p",
            "loop": "l",
            "status": "queued",
            "trigger": "manual",
            "queued_vars": {"k": "v"},
        },
    )
    launcher = _Launcher()
    dispatcher = dispatch.Dispatcher(launcher, poll_interval=0.01)
    try:
        assert dispatcher.run_once() == 1
        assert _wait_for(lambda: not dispatcher._active)
    finally:
        dispatcher.stop()
    assert launcher.requests[0].initial_vars == {"k": "v"}
    assert stored_run("r1", "p")["status"] == "running"


def test_manual_retry_queued_record_starts_while_paused(runs_dir, tmp_path, monkeypatch):
    from fabrikant import pause
    from fabrikant.runstore import STORE

    STORE.loop_state_put("p", "l", "paused", None)
    store = retry_chains.ChainStore(path=tmp_path / "chains.json")
    _write_retry_chain(store, state=ChainState.PENDING, claimed_run_id="r1", trigger_key="issue:o/r#7")
    monkeypatch.setattr(retry_chains, "ChainStore", lambda: store)
    monkeypatch.setattr(retry_chains, "load_projects", lambda: {"p": _retry_spec()})
    monkeypatch.setattr(
        retry_chains,
        "_attempt_vars",
        lambda *a, **k: _AttemptVars({"issue_number": 7, "issue_title": "fresh", "issue_commit_type": "chore"}),
    )
    monkeypatch.setattr(pause, "manual_block_reason", lambda *a: None)
    put_run(
        "p",
        {
            "id": "r1",
            "project": "p",
            "loop": "l",
            "status": "queued",
            "trigger": "on_issue:#7",
            "queued_vars": {"issue_number": 7},
            "retry_of": "prev",
            "trigger_key": "issue:o/r#7",
        },
    )
    launcher = _Launcher()
    dispatcher = dispatch.Dispatcher(launcher, poll_interval=0.01)
    try:
        assert dispatcher.run_once() == 1
        assert _wait_for(lambda: not dispatcher._active)
    finally:
        dispatcher.stop()
    req = launcher.requests[0]
    assert (req.trigger, req.attempt, req.retry_of, req.chain_key) == ("on_issue:#7", 0, "prev", "issue:o/r#7")
    assert req.initial_vars == {"issue_number": 7, "issue_title": "fresh", "issue_commit_type": "chore"}


# --- approved resume ---------------------------------------------------------------


def test_resume_worker_only_marks_approval_queued_in_dispatcher_mode(dispatcher_env, runs_dir, monkeypatch):
    monkeypatch.setattr(chat, "spawn_priority_worker", lambda *a, **k: pytest.fail("must not start a worker"))
    put_run(
        "p",
        {
            "id": "r1",
            "project": "p",
            "loop": "l",
            "status": "needs_approval",
            "approved_by": "ann",
            "steps": [],
        },
    )
    run = runs.get_run("r1", "p")
    assert run is not None
    assert chat._start_resume_worker("p", run) is True
    rec = stored_run("r1", "p")
    assert rec["status"] == "needs_approval" and rec["approval_queued"]
    assert rec["approved_by"] == "ann"
    assert run["approval_queued"] and run["approved_by"] == "ann"
    # Second call is idempotent (keeps existing timestamp).
    first = rec["approval_queued"]
    assert chat._start_resume_worker("p", run) is True
    assert stored_run("r1", "p")["approval_queued"] == first


def test_resume_worker_rejects_non_needs_approval_in_dispatcher_mode(dispatcher_env, runs_dir):
    put_run("p", {"id": "r1", "project": "p", "loop": "l", "status": "pass"})
    assert chat._start_resume_worker("p", {"id": "r1", "loop": "l"}) is False
    assert chat._start_resume_worker("p", {"id": "missing", "loop": "l"}) is False


def test_dispatcher_claims_approved_resume_and_engine_handoff_finishes(
    dispatcher_env, runs_dir, projects_dir, tmp_path
):
    root = tmp_path / "root"
    root.mkdir()
    (projects_dir / "p.fabrikant.yaml").write_text(
        f"name: p\nroot: {root}\nloops:\n  l:\n    steps:\n      - name: w\n        type: shell\n        cmd: 'true'\n"
    )
    put_run(
        "p",
        {
            "id": "r1",
            "project": "p",
            "loop": "l",
            "status": "needs_approval",
            "trigger": "manual",
            "approval_queued": "2026-01-01T00:00:00Z",
            "approved_by": "ann",
            "steps": [{"name": "w", "type": "shell", "status": "waiting"}],
        },
    )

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
                    resume_id=req.resume_id,
                    initial_vars=req.initial_vars,
                    run_id=req.run_id,
                    held_scope=req.held_scope or None,
                    lease_token=req.lease_token,
                )
            finally:
                engine._leave_launcher_runner()
            return RunOutcome(handle.run_id, handle.project, rec["status"], rec)

    launcher = _EngineLauncher()
    dispatcher = dispatch.Dispatcher(cast(Any, launcher), poll_interval=0.01)
    try:
        assert dispatcher.run_once() == 1
        assert _wait_for(lambda: not dispatcher._active)
    finally:
        dispatcher.stop()
    req = launcher.requests[0]
    assert (req.trigger, req.resume_id) == ("approve", "r1")
    rec = stored_run("r1", "p")
    assert rec["status"] == "pass" and rec.get("resumed") is True


def test_dispatcher_claim_approved_resume_clears_approval_queued_but_keeps_approved_by(runs_dir):
    put_run(
        "p",
        {
            "id": "r1",
            "project": "p",
            "loop": "l",
            "status": "needs_approval",
            "trigger": "manual",
            "approval_queued": "2026-01-01T00:00:00Z",
            "approved_by": "ann",
        },
    )
    dispatcher = dispatch.Dispatcher(_Launcher(), poll_interval=0.01)
    claimed = dispatcher._claim_record(stored_run("r1", "p"))
    assert claimed is not None
    assert claimed["status"] == "running"
    assert "approval_queued" not in claimed
    assert claimed["approved_by"] == "ann"
    assert "approval_queued" not in stored_run("r1", "p")


def test_dispatcher_does_not_resume_a_later_gate_from_a_stale_approval_queued_marker(
    dispatcher_env, runs_dir, projects_dir, tmp_path
):
    root = tmp_path / "root"
    root.mkdir()
    (projects_dir / "p.fabrikant.yaml").write_text(
        f"name: p\nroot: {root}\nloops:\n  l:\n    steps:\n"
        "      - name: g1\n        type: shell\n        cmd: 'true'\n        approval: true\n"
        "      - name: g2\n        type: shell\n        cmd: 'true'\n        approval: true\n"
    )
    paused = engine.run_loop("p", "l")
    assert paused["status"] == "needs_approval"
    from helpers import approve_gate

    from fabrikant.runstore import STORE

    approve_gate("p", paused["id"])
    rec = stored_run(paused["id"], "p")
    STORE.mark_approval_queued("p", paused["id"], rec, "ann")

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
                    resume_id=req.resume_id,
                    initial_vars=req.initial_vars,
                    run_id=req.run_id,
                    held_scope=req.held_scope or None,
                    lease_token=req.lease_token,
                )
            finally:
                engine._leave_launcher_runner()
            return RunOutcome(handle.run_id, handle.project, rec["status"], rec)

    launcher = _EngineLauncher()
    dispatcher = dispatch.Dispatcher(cast(Any, launcher), poll_interval=0.01)
    try:
        assert dispatcher.run_once() == 1
        assert _wait_for(lambda: not dispatcher._active)
    finally:
        dispatcher.stop()
    rec = stored_run(paused["id"], "p")
    assert rec["status"] == "needs_approval" and rec["waiting_step"] == "g2"
    assert not rec.get("approval_queued")
    assert rec["approved_by"] == "ann"
    assert dispatcher.run_once() == 0  # the later gate waits for its own decision
    assert len(launcher.requests) == 1


def test_dispatcher_revokes_approval_for_disabled_resume(dispatcher_env, runs_dir):
    from fabrikant.runstore import STORE

    STORE.loop_state_put("p", "l", "disabled", None)
    put_run(
        "p",
        {
            "id": "r1",
            "project": "p",
            "loop": "l",
            "status": "needs_approval",
            "trigger": "manual",
            "approval_queued": "2026-01-01T00:00:00Z",
            "approved_by": "ann",
        },
    )
    launcher = _Launcher()
    dispatcher = dispatch.Dispatcher(launcher, poll_interval=0.01)
    assert dispatcher.run_once() == 0
    rec = stored_run("r1", "p")
    assert rec["status"] == "needs_approval"
    assert rec["approved_by"] is None and "approval_queued" not in rec
    assert launcher.requests == []
    assert not run_lease.is_held("p", "r1")


# --- retries -----------------------------------------------------------------------


def _retry_spec():
    return {
        "name": "p",
        "github": "owner/repo",
        "loops": {
            "l": {
                "triggers": [{"type": "on_issue", "repo": "owner/repo"}],
                "retry": {"max": 3, "backoff": ["5m"]},
            }
        },
    }


def _write_retry_chain(store: retry_chains.ChainStore, **fields):
    chain = RetryChain(
        project="p",
        loop="l",
        trigger_key=fields.pop("trigger_key", "cron:* * * * *"),
        state=fields.pop("state", ChainState.EXHAUSTED),
        next_attempt_at=fields.pop("next_attempt_at", ""),
        last_run_id=fields.pop("last_run_id", "r0"),
        claimed_run_id=fields.pop("claimed_run_id", ""),
        created="2026-01-01T12:00:00+00:00",
        updated="2026-01-01T12:00:00+00:00",
    )
    chains = store._load()
    chains[chain.key] = {
        "project": chain.project,
        "loop": chain.loop,
        "trigger_key": chain.trigger_key,
        "state": chain.state.value,
        "next_attempt_at": chain.next_attempt_at,
        "last_run_id": chain.last_run_id,
        "claimed_run_id": chain.claimed_run_id,
        "created": chain.created,
        "updated": chain.updated,
    }
    store._save(chains)
    return store.get(chain.project, chain.loop, chain.trigger_key)


def test_retry_now_enqueues_record_in_dispatcher_mode(dispatcher_env, runs_dir, tmp_path, monkeypatch):
    from fabrikant import pause

    store = retry_chains.ChainStore(path=tmp_path / "chains.json")
    _write_retry_chain(store)
    monkeypatch.setattr(retry_chains, "ChainStore", lambda: store)
    monkeypatch.setattr(retry_chains, "load_projects", lambda: {"p": _retry_spec()})
    monkeypatch.setattr(
        retry_chains, "_attempt_vars", lambda *a, **k: pytest.fail("enqueue must not call the code host")
    )
    monkeypatch.setattr(pause, "manual_block_reason", lambda *a: None)
    monkeypatch.setattr("fabrikant.engine.spawn_priority_worker", lambda *a, **k: pytest.fail("must not spawn"))
    run_id = retry_chains.retry_now("p", "l", "cron:* * * * *", actor="alice")
    assert run_id is not None
    assert store.get("p", "l", "cron:* * * * *").claimed_run_id == run_id
    rec = stored_run(run_id, "p")
    assert rec["status"] == "queued"
    assert (rec.get("attempt", 0), rec["retry_of"], rec["trigger_key"]) == (0, "r0", "cron:* * * * *")
    assert rec["started_by"] == "alice"
    assert rec.get("queued_vars") in (None, {})


def test_retry_now_enqueues_dedupe_vars_for_issue_without_code_host_call(
    dispatcher_env, runs_dir, tmp_path, monkeypatch
):
    from fabrikant import pause

    store = retry_chains.ChainStore(path=tmp_path / "chains.json")
    _write_retry_chain(store, trigger_key="issue:o/r#7", last_run_id="r0")
    monkeypatch.setattr(retry_chains, "ChainStore", lambda: store)
    monkeypatch.setattr(retry_chains, "load_projects", lambda: {"p": _retry_spec()})
    monkeypatch.setattr(
        retry_chains, "_attempt_vars", lambda *a, **k: pytest.fail("enqueue must not call the code host")
    )
    monkeypatch.setattr(pause, "manual_block_reason", lambda *a: None)
    monkeypatch.setattr("fabrikant.engine.spawn_priority_worker", lambda *a, **k: pytest.fail("must not spawn"))
    run_id = retry_chains.retry_now("p", "l", "issue:o/r#7", actor="alice")
    assert run_id is not None
    rec = stored_run(run_id, "p")
    assert rec["status"] == "queued"
    assert rec["queued_vars"] == {"issue_number": 7}


def test_start_due_attempts_enqueues_in_dispatcher_mode(dispatcher_env, runs_dir, tmp_path, monkeypatch):
    from datetime import UTC, datetime, timedelta

    from fabrikant import pause

    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(config, "utcnow", lambda: now)
    store = retry_chains.ChainStore(path=tmp_path / "chains.json")
    _write_retry_chain(store, state=ChainState.PENDING, next_attempt_at=(now - timedelta(minutes=1)).isoformat())
    monkeypatch.setattr(retry_chains, "ChainStore", lambda: store)
    monkeypatch.setattr(retry_chains, "get_run", lambda *a: None)
    monkeypatch.setattr(retry_chains, "load_projects", lambda: {"p": _retry_spec()})
    monkeypatch.setattr(
        retry_chains, "_attempt_vars", lambda *a, **k: pytest.fail("enqueue must not call the code host")
    )
    monkeypatch.setattr(pause, "trigger_blocked", lambda *a: False)
    monkeypatch.setattr("fabrikant.engine._get_run_pool", lambda: pytest.fail("must not submit to pool"))
    started = retry_chains.start_due_attempts()
    assert len(started) == 1
    rec = stored_run(started[0], "p")
    assert rec["status"] == "queued"
    assert (rec["attempt"], rec["retry_of"], rec["trigger_key"]) == (1, "r0", "cron:* * * * *")


def test_submit_and_spawn_manual_enqueue_without_launcher(dispatcher_env, monkeypatch):
    enqueued = []
    attempt = SimpleNamespace(enqueue=lambda: enqueued.append(1))
    monkeypatch.setattr("fabrikant.engine._get_launcher", lambda: pytest.fail("must not resolve launcher"))
    monkeypatch.setattr("fabrikant.engine.spawn_priority_worker", lambda *a, **k: pytest.fail("must not spawn"))
    retry_attempts._submit(cast(Any, attempt))
    retry_attempts._spawn_manual(cast(Any, attempt))
    assert enqueued == [1, 1]


def test_retry_attempt_enqueue_writes_queued_record_without_prepare(dispatcher_env, runs_dir, monkeypatch):
    chain = RetryChain(
        project="p",
        loop="l",
        trigger_key="cron:* * * * *",
        state=ChainState.PENDING,
        last_run_id="r0",
        claimed_run_id="new-run",
    )
    attempt = retry_attempts._Attempt(chain, "new-run", 1, spec=_retry_spec())
    monkeypatch.setattr(retry_attempts._Attempt, "_prepare", lambda _self: pytest.fail("must not prepare at enqueue"))
    attempt.enqueue()
    rec = runs.get_run("new-run", "p")
    assert rec is not None
    assert (rec["status"], rec["trigger"], rec["trigger_key"], rec["attempt"]) == (
        "queued",
        "cron",
        "cron:* * * * *",
        1,
    )


def test_dispatcher_refreshes_retry_vars_and_trigger_before_execution(dispatcher_env, runs_dir, tmp_path, monkeypatch):
    from fabrikant import pause

    store = retry_chains.ChainStore(path=tmp_path / "chains.json")
    _write_retry_chain(store, state=ChainState.PENDING, claimed_run_id="r1", trigger_key="issue:o/r#7")
    monkeypatch.setattr(retry_chains, "ChainStore", lambda: store)
    monkeypatch.setattr(retry_chains, "load_projects", lambda: {"p": _retry_spec()})
    fresh = {
        "issue_number": 7,
        "issue_title": "fresh title",
        "issue_body": "fresh body",
        "issue_commit_type": "fix",
    }
    monkeypatch.setattr(retry_chains, "_attempt_vars", lambda *a, **k: _AttemptVars(fresh))
    monkeypatch.setattr(pause, "manual_block_reason", lambda *a: None)
    put_run(
        "p",
        {
            "id": "r1",
            "project": "p",
            "loop": "l",
            "status": "queued",
            "trigger": "on_issue:#7",
            "queued_vars": {"issue_number": 7},
            "attempt": 0,
            "retry_of": "r0",
            "trigger_key": "issue:o/r#7",
        },
    )
    # A previous run with the same trigger must not trigger once-trigger dedupe for a retry.
    put_run(
        "p",
        {
            "id": "r0",
            "project": "p",
            "loop": "l",
            "status": "fail",
            "trigger": "on_issue:#7",
            "finished": "2026-01-01T00:00:00Z",
        },
    )
    launcher = _Launcher()
    dispatcher = dispatch.Dispatcher(launcher, poll_interval=0.01)
    try:
        assert dispatcher.run_once() == 1
        assert _wait_for(lambda: not dispatcher._active)
    finally:
        dispatcher.stop()
    req = launcher.requests[0]
    assert req.trigger == "on_issue:#7"
    assert req.initial_vars == fresh


def test_dispatcher_discards_retry_record_when_trigger_is_gone(dispatcher_env, runs_dir, tmp_path, monkeypatch):
    from fabrikant import pause

    store = retry_chains.ChainStore(path=tmp_path / "chains.json")
    _write_retry_chain(store, state=ChainState.PENDING, claimed_run_id="r1", trigger_key="issue:o/r#7")
    monkeypatch.setattr(retry_chains, "ChainStore", lambda: store)
    monkeypatch.setattr(retry_chains, "load_projects", lambda: {"p": _retry_spec()})
    monkeypatch.setattr(retry_chains, "_attempt_vars", lambda *a, **k: _AttemptVars(None, dismissed=True))
    monkeypatch.setattr(pause, "manual_block_reason", lambda *a: None)
    put_run(
        "p",
        {
            "id": "r1",
            "project": "p",
            "loop": "l",
            "status": "queued",
            "trigger": "on_issue:#7",
            "queued_vars": {"issue_number": 7},
            "attempt": 0,
            "retry_of": "r0",
            "trigger_key": "issue:o/r#7",
        },
    )
    launcher = _Launcher()
    dispatcher = dispatch.Dispatcher(launcher, poll_interval=0.01)
    assert dispatcher.run_once() == 0
    from fabrikant.i18n import t

    rec = stored_run("r1", "p")
    assert rec["status"] == "error"
    assert rec["trigger"] == "on_issue:#7"  # manual retry keeps its trigger like _Attempt._record_not_started
    assert rec["error"] == t("retry_chains.retry_not_started", reason=t("retry_chains.trigger_no_longer_exists"))
    chain = store.get("p", "l", "issue:o/r#7")
    assert chain is not None and chain.state is ChainState.DISMISSED and chain.claimed_run_id == ""
    assert launcher.requests == []


def test_dispatcher_start_failure_releases_and_books_retry_chain(dispatcher_env, runs_dir, tmp_path, monkeypatch):
    store = retry_chains.ChainStore(path=tmp_path / "chains.json")
    _write_retry_chain(
        store,
        state=ChainState.PENDING,
        claimed_run_id="r1",
        trigger_key="issue:o/r#7",
    )
    monkeypatch.setattr(retry_chains, "ChainStore", lambda: store)
    monkeypatch.setattr(retry_chains, "load_projects", lambda: {"p": _retry_spec()})
    fresh = {"issue_number": 7, "issue_title": "t", "issue_commit_type": "chore"}
    monkeypatch.setattr(retry_chains, "_attempt_vars", lambda *a, **k: _AttemptVars(fresh))
    put_run(
        "p",
        {
            "id": "r1",
            "project": "p",
            "loop": "l",
            "status": "queued",
            "trigger": "on_issue:#7",
            "queued_vars": {"issue_number": 7},
            "attempt": 1,
            "retry_of": "r0",
            "trigger_key": "issue:o/r#7",
        },
    )

    class _FailingLauncher(_FakeLauncher):
        def start(self, request):
            raise ConnectionError("cannot start")

    launcher = cast(Any, _FailingLauncher())
    dispatcher = dispatch.Dispatcher(launcher, poll_interval=0.01)
    assert dispatcher.run_once() == 0
    rec = stored_run("r1", "p")
    assert rec["status"] == "error" and "cannot start" in rec["error"]
    chain = store.get("p", "l", "issue:o/r#7")
    assert chain is not None
    assert chain.claimed_run_id == "" and chain.state is ChainState.PENDING
    assert chain.last_run_id == "r1" and chain.next_attempt_at


def test_dispatcher_aborts_retry_chain_if_blocked_after_prepare(dispatcher_env, runs_dir, tmp_path, monkeypatch):
    from fabrikant.runstore import STORE

    store = retry_chains.ChainStore(path=tmp_path / "chains.json")
    _write_retry_chain(store, state=ChainState.PENDING, claimed_run_id="r1", trigger_key="issue:o/r#7")
    monkeypatch.setattr(retry_chains, "ChainStore", lambda: store)
    monkeypatch.setattr(retry_chains, "load_projects", lambda: {"p": _retry_spec()})
    record = {
        "id": "r1",
        "project": "p",
        "loop": "l",
        "status": "queued",
        "trigger": "on_issue:#7",
        "queued_vars": {"issue_number": 7},
        "attempt": 1,
        "retry_of": "r0",
        "trigger_key": "issue:o/r#7",
    }
    put_run("p", record)
    monkeypatch.setattr(retry_attempts, "prepare_queued_attempt", lambda rec: (rec, None))
    STORE.loop_state_put("p", "l", "paused", None)
    launcher = _Launcher()
    dispatcher = dispatch.Dispatcher(launcher, poll_interval=0.01)
    assert dispatcher.run_once() == 0
    rec = stored_run("r1", "p")
    assert rec["status"] == "error" and rec["trigger"] == "" and rec["error"] == "paused"
    chain = store.get("p", "l", "issue:o/r#7")
    assert chain is not None and chain.claimed_run_id == "" and chain.state is ChainState.PENDING
    assert launcher.requests == []


def test_dispatcher_blocked_issue_stays_queued_without_error_records(dispatcher_env, runs_dir, tmp_path, monkeypatch):
    from datetime import UTC, datetime

    from fabrikant.hosting import Issue
    from fabrikant.runstore import STORE as RUN_STORE

    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(config, "utcnow", lambda: now)
    spec = _retry_spec()
    spec["loops"]["l"]["triggers"][0]["skip_blocked"] = True
    store = retry_chains.ChainStore(path=tmp_path / "chains.json")
    _write_retry_chain(store, state=ChainState.PENDING, claimed_run_id="r1", trigger_key="issue:owner/repo#7")
    monkeypatch.setattr(retry_chains, "ChainStore", lambda: store)
    monkeypatch.setattr(retry_chains, "load_projects", lambda: {"p": spec})
    monkeypatch.setattr(
        retry_chains,
        "_load_item",
        lambda *a, **k: (Issue(7, "t", "b", "open", [], ""), False),
    )
    monkeypatch.setattr(retry_chains, "get_provider", lambda repo, spec=None: object())
    monkeypatch.setattr("fabrikant.scheduler._unresolved_blockers", lambda *a: ["#9"])
    put_run(
        "p",
        {
            "id": "r1",
            "project": "p",
            "loop": "l",
            "status": "queued",
            "trigger": "on_issue:#7",
            "queued_vars": {"issue_number": 7},
            "attempt": 1,
            "retry_of": "r0",
            "trigger_key": "issue:owner/repo#7",
        },
    )
    launcher = _Launcher()
    dispatcher = dispatch.Dispatcher(launcher, poll_interval=0.01)
    assert dispatcher.run_once() == 0
    rec = stored_run("r1", "p")
    assert rec["status"] == "queued" and "error" not in rec
    chain = store.get("p", "l", "issue:owner/repo#7")
    assert chain is not None and chain.state is ChainState.PENDING and chain.claimed_run_id == "r1"
    due = now + retry_chains.BLOCKED_START_DEFER
    assert chain.next_attempt_at == due.isoformat()
    assert dispatcher.run_once() == 0
    assert stored_run("r1", "p")["status"] == "queued"
    assert store.get("p", "l", "issue:owner/repo#7").next_attempt_at == due.isoformat()
    assert len(RUN_STORE.load_records()) == 1
    assert launcher.requests == []


def test_prepare_and_abort_queued_attempt_edge_records(tmp_path, monkeypatch):
    store = retry_chains.ChainStore(path=tmp_path / "chains.json")
    monkeypatch.setattr(retry_chains, "ChainStore", lambda: store)
    monkeypatch.setattr(retry_chains, "load_projects", lambda: {"p": _retry_spec()})
    non_retry = {"id": "r1", "project": "p", "loop": "l", "trigger_key": ""}
    assert retry_attempts.prepare_queued_attempt(non_retry) == (non_retry, None)
    retry_attempts.abort_queued_attempt(non_retry, "paused")
    # A queued retry record without a chain still resolves (no chain store entry to abort).
    orphan = {
        "id": "r2",
        "project": "p",
        "loop": "l",
        "attempt": 1,
        "retry_of": "r0",
        "trigger_key": "issue:o/r#7",
    }
    retry_attempts.abort_queued_attempt(orphan, "paused")
    assert store.get("p", "l", "issue:o/r#7") is None


def test_once_trigger_helper_ignores_non_once_triggers():
    from fabrikant.engine_worker import _once_trigger_already_ran

    assert _once_trigger_already_ran("p", "l", "manual") is False
    assert _once_trigger_already_ran("p", "l", "cron") is False


def test_dispatcher_blocked_retry_releases_chain_and_clears_trigger(dispatcher_env, runs_dir, tmp_path, monkeypatch):
    from fabrikant.runstore import STORE

    STORE.loop_state_put("p", "l", "paused", None)
    store = retry_chains.ChainStore(path=tmp_path / "chains.json")
    _write_retry_chain(store, state=ChainState.PENDING, claimed_run_id="r1", trigger_key="issue:o/r#7")
    monkeypatch.setattr(retry_chains, "ChainStore", lambda: store)
    monkeypatch.setattr(retry_chains, "load_projects", lambda: {"p": _retry_spec()})
    monkeypatch.setattr(
        retry_chains, "_attempt_vars", lambda *a, **k: pytest.fail("blocked retry must not call the code host")
    )
    put_run(
        "p",
        {
            "id": "r1",
            "project": "p",
            "loop": "l",
            "status": "queued",
            "trigger": "on_issue:#7",
            "queued_vars": {"issue_number": 7},
            "attempt": 1,
            "retry_of": "r0",
            "trigger_key": "issue:o/r#7",
        },
    )
    launcher = _Launcher()
    dispatcher = dispatch.Dispatcher(launcher, poll_interval=0.01)
    assert dispatcher.run_once() == 0
    rec = stored_run("r1", "p")
    assert rec["status"] == "error" and rec["trigger"] == "" and rec["error"] == "paused"
    chain = store.get("p", "l", "issue:o/r#7")
    assert chain is not None
    assert chain.claimed_run_id == "" and chain.state is ChainState.PENDING and chain.next_attempt_at
    assert launcher.requests == []


# --- default mode / two processes ---------------------------------------------------


def test_default_inprocess_mode_still_uses_launcher(monkeypatch):
    monkeypatch.delenv(config.EXECUTION_ENV, raising=False)
    assert not config.execution_is_dispatcher()
    calls = []

    def fake_worker(*a, **k):
        calls.append(("priority", a[0], a[1]))

    monkeypatch.setattr("fabrikant.engine_worker.spawn_priority_worker", fake_worker)
    assert engine.start_priority_run("p", "l", "manual", run_id="r-default") is False
    assert calls == [("priority", "p", "l")]

    monkeypatch.setattr(engine, "_queued_triggers", {})
    monkeypatch.setattr(engine, "_inflight_triggers", {})

    class _Launcher:
        def submit(self, work):
            calls.append(("submit",))

        def submit_system(self, work):
            calls.append(("submit_system",))

    monkeypatch.setattr(engine, "_get_launcher", _Launcher)
    assert engine.start_run("p", "l", "cron", run_id="r-trigger", persist=False) is True
    assert calls[-1] == ("submit",)


def test_default_inprocess_mode_dispatcher_ignores_approved_resumes(runs_dir, monkeypatch):
    monkeypatch.delenv(config.EXECUTION_ENV, raising=False)
    put_run(
        "p",
        {
            "id": "r1",
            "project": "p",
            "loop": "l",
            "status": "needs_approval",
            "trigger": "manual",
            "approval_queued": "2026-01-01T00:00:00Z",
            "approved_by": "ann",
        },
    )
    launcher = _Launcher()
    dispatcher = dispatch.Dispatcher(launcher, poll_interval=0.01)
    assert dispatcher.run_once() == 0
    rec = stored_run("r1", "p")
    assert rec["status"] == "needs_approval" and rec["approval_queued"]
    assert launcher.requests == []


def test_two_process_server_enqueues_and_dispatcher_survives_server_exit(tmp_path):
    """Server process enqueues in dispatcher mode; dispatcher starts the run and finishes after the server is gone."""
    repo = Path(__file__).resolve().parent.parent
    env = dict(os.environ)
    env.update(
        {
            "FABRIKANT_HOME": str(config.STATE_DIR.parent),
            "FABRIKANT_DB_URL": config.db_url(),
            "FABRIKANT_EXECUTION": "dispatcher",
            "FABRIKANT_NO_ENV_FILE": "1",
            "FABRIKANT_LANG": "en",
            "PYTHONPATH": str(repo / "src"),
            "HOME": str(tmp_path),
        }
    )
    script = (
        "import time\n"
        "from fabrikant import engine\n"
        "assert engine.start_priority_run('p', 'l', 'manual', run_id='child-run', initial_vars={'k': 'v'})\n"
        "print('QUEUED', flush=True)\n"
        "time.sleep(60)\n"
    )
    server = subprocess.Popen(
        [sys.executable, "-c", script],
        cwd=repo,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert server.stdout is not None
        assert server.stdout.readline().strip() == "QUEUED"
        assert stored_run("child-run", "p")["status"] == "queued"

        gate = threading.Event()
        launcher = _Launcher(gate=gate)
        dispatcher = dispatch.Dispatcher(launcher, poll_interval=0.01)
        assert dispatcher.run_once() == 1
        assert _wait_for(lambda: bool(dispatcher._active))
        assert stored_run("child-run", "p")["status"] == "running"

        server.kill()
        server.wait(5)
        # Killing the server does not stop the dispatcher-held run.
        assert dispatcher._active
        gate.set()
        assert _wait_for(lambda: not dispatcher._active)
        dispatcher.stop()
        assert launcher.requests[0].initial_vars == {"k": "v"}
    finally:
        if server.poll() is None:
            server.kill()
            server.wait(5)


def test_dispatcher_skips_once_trigger_copy_that_already_ran(runs_dir):
    put_run(
        "p",
        {
            "id": "r0",
            "project": "p",
            "loop": "l",
            "status": "pass",
            "trigger": "on_issue:#7",
            "started": "2026-01-01T00:00:00Z",
            "finished": "2026-01-01T00:01:00Z",
        },
    )
    put_run(
        "p",
        {
            "id": "r1",
            "project": "p",
            "loop": "l",
            "status": "queued",
            "trigger": "on_issue:#7",
            "started": "2026-01-01T00:02:00Z",
            "queued_vars": {"issue_number": "7"},
        },
    )
    launcher = _Launcher()
    dispatcher = dispatch.Dispatcher(launcher, poll_interval=0.01)
    assert dispatcher.run_once() == 0
    from fabrikant.i18n import t

    rec = stored_run("r1", "p")
    assert rec["status"] == "error"
    assert rec["trigger"] == ""
    assert rec["error"] == t("engine.trigger_already_ran")
    assert launcher.requests == []


def test_dispatcher_starts_first_once_trigger_and_keeps_queued_copy_out_of_dedupe(runs_dir):
    put_run(
        "p",
        {
            "id": "r1",
            "project": "p",
            "loop": "l",
            "status": "queued",
            "trigger": "on_issue:#7",
            "started": "2026-01-01T00:00:00Z",
            "queued_vars": {"issue_number": "7"},
        },
    )
    launcher = _Launcher()
    dispatcher = dispatch.Dispatcher(launcher, poll_interval=0.01)
    try:
        assert dispatcher.run_once() == 1
        assert _wait_for(lambda: not dispatcher._active)
    finally:
        dispatcher.stop()
    assert len(launcher.requests) == 1
    assert launcher.requests[0].trigger == "on_issue:#7"


def test_policy_helper_smoke():
    assert policy_for(_retry_spec(), "l") is not None
