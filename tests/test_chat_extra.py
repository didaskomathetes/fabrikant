"""Chat: _chat (commands), _chat_resume, _chat_alert_test, _llm_chat, _approval_detail."""

from __future__ import annotations

import json
import threading
import time

import pytest
from helpers import not_none, put_run, stored_run

from fabrikant import chat, config, engine, llm, runs
from fabrikant.i18n import t
from fabrikant.steps.notify import ChannelResult, alert_summary

# The run store matters here: the SQL store on SQLite, in CI also on PostgreSQL (see conftest).


@pytest.fixture
def clean_llm(monkeypatch, tmp_path):
    import os

    for k in list(os.environ):
        if k.startswith("FABRIKANT_LLM"):
            monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(llm, "_ACTIVE_FILE", tmp_path / "active_llm")
    monkeypatch.setenv("FABRIKANT_LLM_PROVIDERS", "dummy")
    monkeypatch.setenv("FABRIKANT_LLM_DUMMY_URL", "http://127.0.0.1:1/v1/chat/completions")
    monkeypatch.setenv("FABRIKANT_LLM_DUMMY_MODEL", "test-model")
    llm.reset_cache()
    llm.set_active("dummy")
    yield
    llm.reset_cache()


@pytest.fixture(autouse=True)
def _drain_resume_workers():
    """Wait for resume workers from earlier tests so `_resume_workers` (module state)
    does not leak into the next test."""
    yield
    deadline = time.time() + 5
    while chat._resume_workers and time.time() < deadline:
        time.sleep(0.02)


def _write_spec(projects_dir, name="p", root=None):
    root = root or projects_dir.parent / "proj"
    root.mkdir(parents=True, exist_ok=True)
    (projects_dir / f"{name}.fabrikant.yaml").write_text(
        f'name: {name}\nroot: {root}\nloops:\n  l:\n    steps:\n      - {{type: shell, cmd: "true"}}\n'
    )


# ---------------------------------------------------------------- _approval_detail
def test_approval_detail_empty():
    assert chat._approval_detail({}) == ""


def test_approval_detail_full():
    d = chat._approval_detail({"what": "task", "permissions": ["p1"], "issue": "http://x", "tier": 2})
    assert "was: task" in d
    assert "rechte: p1" in d
    assert "issue: http://x" in d
    assert "tier: 2" in d


# ---------------------------------------------------------------- _chat commands
def test_chat_help(projects_dir):
    assert "Befehle" in chat._chat("help")


def test_chat_list(projects_dir, tmp_path):
    _write_spec(projects_dir, "p", root=tmp_path / "proj")
    out = chat._chat("list")
    assert "p" in out


def test_chat_list_empty(projects_dir):
    assert "(keine Projekte)" in chat._chat("list")


def test_chat_show(projects_dir, tmp_path):
    _write_spec(projects_dir, "p", root=tmp_path / "proj")
    assert "name: p" in chat._chat("show p")


def test_chat_show_missing(projects_dir):
    assert "Kein Projekt" in chat._chat("show none")


def test_chat_lauf_format(projects_dir):
    assert "Format" in chat._chat("lauf p")


def test_chat_lauf_unknown_project(projects_dir, tmp_path):
    _write_spec(projects_dir, "p", root=tmp_path / "proj")
    assert "Projekt unbekannt" in chat._chat("lauf q l")


def test_chat_lauf_unknown_loop(projects_dir, tmp_path):
    _write_spec(projects_dir, "p", root=tmp_path / "proj")
    assert "Loop unbekannt" in chat._chat("lauf p q")


def test_chat_lauf_starts(projects_dir, tmp_path, monkeypatch):
    _write_spec(projects_dir, "p", root=tmp_path / "proj")
    from fabrikant import engine

    done = threading.Event()
    monkeypatch.setattr(engine, "run_loop", lambda *a, **k: done.set())
    out = chat._chat("lauf p l")
    assert "gestartet" in out
    # The worker must finish and release the slot — otherwise it leaks into follow-up tests.
    assert done.wait(5)
    claim = _held_lock(monkeypatch)  # polls until the slot is free
    claim.release()


def test_chat_runs(projects_dir, runs_dir):
    put_run("p", {"id": "r1", "project": "p", "loop": "l", "status": "pass"})
    assert "r1" in chat._chat("runs p")


def test_chat_runs_empty(projects_dir, runs_dir):
    assert "(keine Runs)" in chat._chat("runs")


def test_chat_log(projects_dir, runs_dir):
    d = runs_dir / "p"
    d.mkdir(parents=True, exist_ok=True)
    (d / "r1.log").write_text("a\nb\n")
    assert "b" in chat._chat("log r1")


def test_chat_log_missing(projects_dir, runs_dir):
    assert "nicht gefunden" in chat._chat("log none")


# ---------------------------------------------------------------- _chat_resume
def test_chat_resume_not_found(runs_dir):
    reply, resumed = chat._chat_resume("p", "nope", True)
    assert "nicht gefunden" in reply
    assert resumed is False


def test_chat_resume_wrong_status(runs_dir):
    put_run("p", {"id": "r1", "project": "p", "loop": "l", "status": "pass"})
    reply, resumed = chat._chat_resume("p", "r1", True)
    assert "nicht needs_approval" in reply
    assert resumed is False


def test_chat_resume_reject(runs_dir, monkeypatch, tmp_path):
    put_run("p", {"id": "r1", "project": "p", "loop": "l", "status": "needs_approval"})
    scratch = tmp_path / "scratch" / "r1"
    scratch.mkdir(parents=True)
    monkeypatch.setattr(config, "SCRATCH_DIR", scratch.parent)
    out, resumed = chat._chat_resume("p", "r1", False, note="not now")
    assert "abgelehnt" in out
    assert resumed is False
    assert stored_run("r1", "p")["status"] == "rejected"
    assert not scratch.exists()


def test_chat_resume_reject_updates_retry_chain(runs_dir, monkeypatch):
    """Rejected attempt → chain is updated (dismissed, claim free)."""
    put_run("p", {"id": "r1", "project": "p", "loop": "l", "status": "needs_approval"})
    ended = []
    monkeypatch.setattr(
        engine.retry_chains, "record_run_end", lambda project, run: ended.append((project, run["status"]))
    )
    chat._chat_resume("p", "r1", False, note="not now")
    assert ended == [("p", "rejected")]


def test_chat_resume_reject_logs_scratch_cleanup_failure(runs_dir, monkeypatch):
    put_run("p", {"id": "r1", "project": "p", "loop": "l", "status": "needs_approval"})

    monkeypatch.setattr(engine, "_cleanup_scratch", lambda _run_id, emit: emit("Scratch cleanup failed"))
    out, resumed = chat._chat_resume("p", "r1", False, note="not now")

    assert "abgelehnt" in out
    assert resumed is False
    assert "Scratch cleanup failed" in (runs_dir / "p" / "r1.log").read_text()


def test_chat_resume_approve(runs_dir, monkeypatch):
    put_run("p", {"id": "r1", "project": "p", "loop": "l", "status": "needs_approval"})
    monkeypatch.setattr(chat, "run_loop", lambda *a, **k: None)
    out, resumed = chat._chat_resume("p", "r1", True)
    assert "setzt fort" in out
    assert resumed is True


def _needs_approval_run(rid="r1"):
    put_run("p", {"id": rid, "project": "p", "loop": "l", "status": "needs_approval", "started": "2026"})


def _held_lock(monkeypatch):
    """Occupied single run slot of project "p" (simulates a running run)."""
    monkeypatch.setattr(runs, "max_parallel_for", lambda _name: 1)
    # Resume workers from previous tests release their slot asynchronously → poll briefly.
    deadline = time.monotonic() + 5
    while (claim := runs.claim_run("p", "busy")) is None and time.monotonic() < deadline:
        time.sleep(0.01)
    assert claim is not None
    return claim


def test_chat_resume_lock_busy_queues_and_resumes_after_release(runs_dir, monkeypatch):
    """Project at its limit → approval is queued and resumed after the slot is released (ADR 0015)."""
    _needs_approval_run()
    lock = _held_lock(monkeypatch)
    resumed_ids = []
    done = threading.Event()

    def fake_run_loop(project, loop, **k):
        resumed_ids.append(k["resume_id"])
        done.set()

    monkeypatch.setattr(chat, "run_loop", fake_run_loop)
    out, resumed = chat._chat_resume("p", "r1", True)
    assert "gespeichert" in out
    assert resumed is True
    rec = stored_run("r1", "p")
    assert rec["status"] == "needs_approval"
    assert rec["approval_queued"]
    assert not done.wait(0.2), "must not run while the other run holds the slot"

    lock.release()
    assert done.wait(5)
    assert resumed_ids == ["r1"]


def test_chat_resume_disabled_while_queued_is_dropped(runs_dir, monkeypatch):
    """Disabled while waiting (ADR 0019) → no resume, the run stays
    needs_approval and can be approved again after resuming."""
    _needs_approval_run()
    lock = _held_lock(monkeypatch)
    resumed_ids = []
    monkeypatch.setattr(chat, "run_loop", lambda *a, **k: resumed_ids.append(k["resume_id"]))
    out, resumed = chat._chat_resume("p", "r1", True)
    assert resumed is True
    monkeypatch.setattr(chat.pause, "manual_block_reason", lambda _p, _l: "p/l is disabled")
    lock.release()
    deadline = time.monotonic() + 5
    while "r1" in chat._resume_workers and time.monotonic() < deadline:
        time.sleep(0.01)
    assert "r1" not in chat._resume_workers, "resume worker did not finish"
    assert resumed_ids == [], "resume started despite disable"
    assert stored_run("r1", "p")["status"] == "needs_approval"


def test_chat_resume_queued_records_approved_by(runs_dir, monkeypatch):
    """A queued approval (no slot) still records the approver in the audit."""
    _needs_approval_run()
    lock = _held_lock(monkeypatch)
    monkeypatch.setattr(chat, "run_loop", lambda *a, **k: None)
    chat._chat_resume("p", "r1", True, actor="anna")
    rec = stored_run("r1", "p")
    assert rec["approval_queued"]
    assert rec["approved_by"] == "anna"
    lock.release()


def test_queued_resume_wins_against_new_run_after_release(runs_dir, monkeypatch):
    """Regression: after the lock is released, no new trigger run may overtake the waiting
    approval (without priority, the approval starved)."""
    _needs_approval_run()
    lock = _held_lock(monkeypatch)  # running run
    release_resume = threading.Event()
    started = threading.Event()

    def fake_run_loop(*a, **k):
        started.set()
        release_resume.wait(5)

    monkeypatch.setattr(chat, "run_loop", fake_run_loop)
    chat._chat_resume("p", "r1", True)
    assert runs.has_priority_waiter("p")
    assert runs.claim_run("p", "trigger") is None

    lock.release()  # running run ends → slot briefly free
    assert runs.claim_run("p", "trigger") is None, "a new run must yield to the approval"
    assert started.wait(5), "the approval must resume"
    assert not runs.has_priority_waiter("p")
    release_resume.set()


def test_chat_resume_queued_twice_starts_one_worker(runs_dir, monkeypatch):
    _needs_approval_run()
    lock = _held_lock(monkeypatch)
    calls = []
    done = threading.Event()
    monkeypatch.setattr(chat, "run_loop", lambda *a, **k: (calls.append(1), done.set()))
    chat._chat_resume("p", "r1", True)
    out, resumed = chat._chat_resume("p", "r1", True)
    assert "bereits freigegeben" in out
    assert resumed is True
    lock.release()
    assert done.wait(5)
    time.sleep(0.1)
    assert calls == [1]


def test_chat_resume_queued_then_rejected_does_not_resume(runs_dir, monkeypatch):
    """A reject while waiting wins: the worker checks the status after acquiring the slot."""
    _needs_approval_run()
    lock = _held_lock(monkeypatch)
    calls = []
    monkeypatch.setattr(chat, "run_loop", lambda *a, **k: calls.append(1))
    chat._chat_resume("p", "r1", True)
    chat._chat_resume("p", "r1", False, note="not now")
    lock.release()
    deadline = time.time() + 5
    while "r1" in chat._resume_workers and time.time() < deadline:
        time.sleep(0.02)
    assert calls == []
    assert stored_run("r1", "p")["status"] == "rejected"


def test_chat_resume_queued_approval_with_actor_can_be_rejected(runs_dir, monkeypatch):
    """A waiting approval with an audit record (approved_by set) stays rejectable."""
    _needs_approval_run()
    lock = _held_lock(monkeypatch)
    calls = []
    monkeypatch.setattr(chat, "run_loop", lambda *a, **k: calls.append(1))
    chat._chat_resume("p", "r1", True, actor="ann")
    assert stored_run("r1", "p")["approved_by"] == "ann"
    out, _ = chat._chat_resume("p", "r1", False, actor="bob", note="not now")
    assert "abgelehnt" in out
    lock.release()
    deadline = time.time() + 5
    while "r1" in chat._resume_workers and time.time() < deadline:
        time.sleep(0.02)
    assert calls == []
    rec = stored_run("r1", "p")
    assert rec["status"] == "rejected" and rec["rejected_by"] == "bob" and "approval_queued" not in rec


def test_chat_resume_blocked_worker_revokes_approval(runs_dir, monkeypatch):
    """Loop disabled while waiting: approval revoked, run decidable again."""
    _needs_approval_run()
    lock = _held_lock(monkeypatch)
    monkeypatch.setattr(chat, "run_loop", lambda *a, **k: pytest.fail("must not resume"))
    monkeypatch.setattr(chat.pause, "manual_block_reason", lambda *a: "disabled")
    chat._chat_resume("p", "r1", True, actor="ann")
    lock.release()
    deadline = time.time() + 5
    while "r1" in chat._resume_workers and time.time() < deadline:
        time.sleep(0.02)
    rec = stored_run("r1", "p")
    assert rec["status"] == "needs_approval" and rec["approved_by"] is None and "approval_queued" not in rec
    assert chat.requeue_approved_runs() == []
    out, _ = chat._chat_resume("p", "r1", False, actor="bob", note="not now")
    assert "abgelehnt" in out


def test_start_resume_worker_existing_worker_claims_nothing(monkeypatch):
    """Race: worker already exists → no second worker, no slot occupied."""
    # In the real set instead of via monkeypatch: its undo would only run after
    # _drain_resume_workers, which would otherwise wait 5 s for the fake worker.
    chat._resume_workers.add("r1")
    monkeypatch.setattr(chat, "spawn_priority_worker", lambda *a, **k: pytest.fail("no second worker"))
    try:
        assert chat._start_resume_worker("p", {"id": "r1", "loop": "l"}) is False
        free = runs.claim_run("p", "other")
        assert free is not None, "slot must be free"
        free.release()
    finally:
        chat._resume_workers.discard("r1")


def test_requeue_approved_runs(runs_dir, monkeypatch):
    """After a restart: queued approvals get a worker again, others do not."""
    _needs_approval_run("r1")
    put_run("p", {**stored_run("r1", "p"), "approval_queued": "2026-10-19T00:00:00"})
    _needs_approval_run("r2")  # not approved
    lock = _held_lock(monkeypatch)
    done = threading.Event()
    monkeypatch.setattr(chat, "run_loop", lambda *a, **k: done.set())
    assert chat.requeue_approved_runs() == ["r1"]
    lock.release()
    assert done.wait(5)


def test_requeue_approved_runs_revokes_a_queued_approval_while_disabled(runs_dir, monkeypatch, logs):
    """ADR 0099 periodic sweep + ADR 0019: a pre-stage-2 ``approval_queued`` run of a disabled loop is revoked by
    the sweep itself (once) instead of spawning a worker to discard it; later sweeps find nothing to do."""
    _needs_approval_run("r1")
    put_run("p", {**stored_run("r1", "p"), "approval_queued": "2026-10-19T00:00:00", "approved_by": "ann"})
    started: list[str] = []
    monkeypatch.setattr(chat, "_start_resume_worker", lambda project, run: started.append(run["id"]) or True)
    monkeypatch.setattr(chat.pause, "manual_block_reason", lambda *a: "p/l ist deaktiviert")

    assert chat.requeue_approved_runs() == []
    assert chat.requeue_approved_runs() == []
    assert started == []
    assert logs().count("discarded") == 1
    rec = stored_run("r1", "p")
    assert rec["status"] == "needs_approval" and rec["approved_by"] is None and "approval_queued" not in rec


def test_a_failed_resume_revokes_the_approval_logs_and_is_not_respawned(runs_dir, monkeypatch, logs):
    """ADR 0099 finding 3: a resume that raises revokes the approval, writes the failure to run and process
    logs, and the periodic requeue does not spawn it again."""
    _needs_approval_run("r1")
    put_run("p", {**stored_run("r1", "p"), "approval_queued": "2026-10-19T00:00:00", "approved_by": "ann"})
    attempts: list[int] = []

    def broken(*a, **k):
        attempts.append(1)
        raise RuntimeError("broken spec")

    monkeypatch.setattr(chat, "run_loop", broken)
    try:
        assert chat.requeue_approved_runs() == ["r1"]
        deadline = time.time() + 5
        while "r1" in chat._resume_workers and time.time() < deadline:
            time.sleep(0.02)
        assert attempts == [1]
        rec = stored_run("r1", "p")
        assert rec["status"] == "needs_approval"
        assert rec["approved_by"] is None and "approval_queued" not in rec
        assert "broken spec" in (runs_dir / "p" / "r1.log").read_text()
        assert "broken spec" in logs()
        assert chat.requeue_approved_runs() == []
        assert attempts == [1]
    finally:
        chat._clear_resume_failed("r1")


def test_resume_key_distinguishes_request_and_approval_resumes():
    request_run = {"status": "needs_approval", "approval": {"decision_request": "req1"}}
    approval_run = {"status": "needs_approval", "approval_queued": "2026-10-19T00:00:00", "approved_by": "ann"}
    assert chat._resume_key(request_run) == ("request", "req1", "")
    assert chat._resume_key(approval_run) == ("approval", "2026-10-19T00:00:00", "ann")


def test_chat_resume_thread_start_fails(runs_dir, monkeypatch):
    """Thread-start failure → resumed=False, slot is released (robust start).

    t.start() can (very rarely) raise RuntimeError. The worker then does not
    exist — the slot would otherwise be held forever. The run stays
    needs_approval; the client can approve again.
    """
    put_run("p", {"id": "r1", "project": "p", "loop": "l", "status": "needs_approval"})

    monkeypatch.setattr(runs, "max_parallel_for", lambda _name: 1)

    class _FailingThread:
        def __init__(self, *a, **k):
            pass

        def start(self):
            raise RuntimeError("threads can only be started once")

    monkeypatch.setattr(chat.threading, "Thread", _FailingThread)
    out, resumed = chat._chat_resume("p", "r1", True)
    assert resumed is False
    assert "Thread-Start" in out
    free = runs.claim_run("p", "other")
    assert free is not None, "slot must be released on a thread-start failure"
    free.release()
    # Run stays needs_approval (is not resumed)
    assert stored_run("r1", "p")["status"] == "needs_approval"


@pytest.mark.parametrize("max_parallel", [1, 0])  # slot free or busy (queued)
def test_chat_resume_thread_start_fails_reverts_audit(runs_dir, monkeypatch, max_parallel):
    """Thread-start failure → leave no approved_by/approval_queued in the record."""
    put_run("p", {"id": "r1", "project": "p", "loop": "l", "status": "needs_approval"})
    monkeypatch.setattr(runs, "max_parallel_for", lambda _name: max_parallel)
    if max_parallel == 0:
        monkeypatch.setattr(engine, "claim_run", lambda *a, **k: None)

    class _FailingThread:
        def __init__(self, *a, **k):
            pass

        def start(self):
            raise RuntimeError("boom")

    monkeypatch.setattr(chat.threading, "Thread", _FailingThread)
    _, resumed = chat._chat_resume("p", "r1", True, actor="anna")
    assert resumed is False
    rec = stored_run("r1", "p")
    assert rec["status"] == "needs_approval"
    assert rec.get("approved_by") is None
    assert "approval_queued" not in rec


# ---------------------------------------------------------------- _chat_alert_test
def test_queued_resume_thread_start_fails_clears_pending(runs_dir, monkeypatch):
    """Thread-start failure on a QUEUED resume → reset the priority counter,
    otherwise new runs of the project would stay locked forever."""
    held = _held_lock(monkeypatch)

    class _FailingThread:
        def __init__(self, *a, **k):
            pass

        def start(self):
            raise RuntimeError("boom")

    monkeypatch.setattr(chat.threading, "Thread", _FailingThread)
    try:
        assert chat._start_resume_worker("p", {"id": "r1", "loop": "l"}) is False
        assert not runs.has_priority_waiter("p")
    finally:
        held.release()


def test_chat_alert_test_no_notify(projects_dir, tmp_path):
    _write_spec(projects_dir, "p", root=tmp_path / "proj")
    assert "Kein Projekt" in chat._chat_alert_test(None)


def test_chat_alert_test_sends(projects_dir, tmp_path, monkeypatch):
    root = tmp_path / "proj"
    root.mkdir(parents=True, exist_ok=True)
    (projects_dir / "p.fabrikant.yaml").write_text(
        f'name: p\nroot: {root}\nnotify:\n  slack: https://x\nloops:\n  l:\n    steps:\n      - {{type: shell, cmd: "true"}}\n'
    )
    monkeypatch.setattr(chat, "_notify", lambda spec, rec: [ChannelResult("slack:200", ok=True)])
    out = chat._chat_alert_test(None)
    assert out == t("steps.notify.alerts_delivered", channels="p:slack:200")


def test_chat_alert_test_reports_failed_delivery(projects_dir, tmp_path, monkeypatch):
    (projects_dir / "p.fabrikant.yaml").write_text(
        f'name: p\nroot: {tmp_path}\nnotify:\n  slack: https://x\nloops:\n  l:\n    steps:\n      - {{type: shell, cmd: "true"}}\n'
    )
    monkeypatch.setattr(chat, "_notify", lambda spec, rec: [ChannelResult("slack:500", ok=False)])
    assert chat._chat_alert_test(None) == alert_summary([ChannelResult("p:slack:500", ok=False)])


def test_chat_alert_test_filter_project(projects_dir, tmp_path, monkeypatch):
    root = tmp_path / "proj"
    root.mkdir(parents=True, exist_ok=True)
    (projects_dir / "p.fabrikant.yaml").write_text(
        f'name: p\nroot: {root}\nnotify:\n  slack: https://x\nloops:\n  l:\n    steps:\n      - {{type: shell, cmd: "true"}}\n'
    )
    monkeypatch.setattr(chat, "_notify", lambda spec, rec: [ChannelResult("slack:200", ok=True)])
    # a different project is filtered out → no send
    assert "Kein Projekt" in chat._chat_alert_test("other")


# ---------------------------------------------------------------- _llm_chat
class _FakeResp:
    def __init__(self, body):
        self._body = body.encode()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return self._body


def test_llm_chat_no_provider(monkeypatch, projects_dir):
    import os

    for k in list(os.environ):
        if k.startswith("FABRIKANT_LLM"):
            monkeypatch.delenv(k, raising=False)
    llm.reset_cache()
    assert chat._llm_chat("hi") is None
    llm.reset_cache()


def test_llm_chat_response(clean_llm, monkeypatch, projects_dir):
    monkeypatch.setattr(
        llm.urllib.request,
        "urlopen",
        lambda req, timeout=None: _FakeResp(json.dumps({"choices": [{"message": {"content": "hello"}}]})),
    )
    assert chat._llm_chat("hi").startswith("hello")  # without a login: plus the note that tools need one


def test_llm_chat_empty_content(clean_llm, monkeypatch, projects_dir):
    monkeypatch.setattr(
        llm.urllib.request,
        "urlopen",
        lambda req, timeout=None: _FakeResp(
            json.dumps({"choices": [{"message": {"content": ""}, "finish_reason": "stop"}]})
        ),
    )
    assert "leere Antwort" in not_none(chat._llm_chat("hi"))


def test_llm_chat_error(clean_llm, monkeypatch, projects_dir):
    def _boom(req, timeout=None):
        raise RuntimeError("conn")

    monkeypatch.setattr(llm.urllib.request, "urlopen", _boom)
    assert "fehlgeschlagen" in not_none(chat._llm_chat("hi"))


def test_llm_chat_cancelled(clean_llm, monkeypatch, projects_dir, tmp_path):
    ev = threading.Event()
    ev.set()
    assert chat._llm_chat("hi", ev) == "⊘ abgebrochen"


# ---------------------------------------------------------------- _chat → LLM fallback
def test_chat_llm_fallback_no_config(monkeypatch, projects_dir):
    import os

    for k in list(os.environ):
        if k.startswith("FABRIKANT_LLM"):
            monkeypatch.delenv(k, raising=False)
    llm.reset_cache()
    out = chat._chat("what is fabrikant?")
    assert "Kein LLM konfiguriert" in out
    llm.reset_cache()
