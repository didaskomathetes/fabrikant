"""Runs waiting on a decision request in chat, MCP and the run-gate endpoints (ADR proposal 0078, decision 5).

The run's own approve path never resumes it: only the request's response does, given where the change is shown.
Chat answers a request id with a link; rejecting the run decides nothing either (it links the request); MCP has no
approve or reject tool; the server's waker resumes a run whose request was decided, also after a restart.
"""

from __future__ import annotations

import pytest
from helpers import put_run

from fabrikant import chat, cli, mcp_server
from fabrikant.decisions import model, store
from fabrikant.decisions.model import DecisionRequest
from fabrikant.runmodel import DecisionStatus

pytestmark = pytest.mark.usefixtures("runs_dir")
RUN_ID = "20260101T000000Z-s"


@pytest.fixture(autouse=True)
def _english(monkeypatch):
    monkeypatch.setenv("FABRIKANT_LANG", "en")


@pytest.fixture
def waiting(monkeypatch):
    """A run paused on a pending git_push request; resume workers are recorded, not started."""
    req = store.decision_store().insert(
        DecisionRequest(
            id=model.new_request_id(),
            kind="git_push",
            source=f"run:{RUN_ID}",
            subject={"patch": "x"},
            requested_by=f"run:{RUN_ID}",
            requested_at=store.utc_now(),
            project="p",
            run_id=RUN_ID,
        )
    )
    put_run(
        "p",
        {
            "id": RUN_ID,
            "project": "p",
            "loop": "s",
            "status": "needs_approval",
            "waiting_step": "push",
            "approval": {"reason": "gate", "step": "push", "decision_request": req.id},
        },
    )
    started: list[str] = []
    monkeypatch.setattr(chat, "_start_resume_worker", lambda project, run: started.append(run["id"]) or True)
    return req, started


def test_run_approve_is_refused_and_links_the_request(waiting):
    req, started = waiting
    reply, resumed = chat._chat_resume("p", RUN_ID, True, actor="ann")
    assert resumed is False and started == []
    assert f"#/requests/{req.id}" in reply


def test_a_pre_stage_two_run_gate_links_its_relative_page(monkeypatch):
    monkeypatch.setenv("FABRIKANT_URL", "http://127.0.0.1:8321")
    put_run(
        "p",
        {
            "id": "20260101T000000Z-g",
            "project": "p",
            "loop": "s",
            "status": "needs_approval",
            "approval": {"reason": "gate"},
        },
    )
    reply = chat._chat("approve 20260101T000000Z-g", project_hint="p")
    assert "#/requests/run:20260101T000000Z-g" in reply and "http://" not in reply


def test_cli_and_mcp_links_use_the_public_url_when_configured(waiting, monkeypatch):
    req, _ = waiting
    monkeypatch.setenv("FABRIKANT_PUBLIC_URL", " https://fab.example/ ")
    public = f"https://fab.example/#/requests/{req.id}"
    assert public in chat._chat(f"approve {req.id}", external_links=True)
    assert public in cli._record_decision_result("p", RUN_ID, True)[0]
    relative = chat._chat(f"approve {req.id}")
    assert f"#/requests/{req.id}" in relative and "https://fab.example" not in relative


def test_mcp_offers_no_approve_or_reject_tool():
    """ADR 0078 decision 5 (and the ADR 0064 amendment): an MCP client never decides a run gate."""
    names = {tool.name for tool in mcp_server.TOOLS}
    assert "approve_run" not in names and "reject_run" not in names


@pytest.mark.parametrize("verb", ["approve", "freigeben", "reject"])
def test_chat_never_decides_a_request_by_text(waiting, verb):
    req, started = waiting
    reply = chat._chat(f"{verb} {req.id}")
    assert f"#/requests/{req.id}" in reply and started == []
    assert store.decision_store().require(req.id).status is DecisionStatus.PENDING


def test_rejecting_the_run_decides_nothing_and_links_its_request(waiting):
    """A run that waits on a request of another kind is decided on that request's page, with its rendering; the
    run-gate endpoints answer 409 with the link (ADR 0078, "Stage 2: ``step_run``", 7)."""
    req, started = waiting
    reply, resumed = chat._chat_resume("p", RUN_ID, False, actor="ann", note="no")
    assert resumed is False and f"#/requests/{req.id}" in reply
    with pytest.raises(model.RequestConflict, match=req.id) as conflict:
        chat.decide_run_gate("p", RUN_ID, False, "no", actor=model.Actor.human("ann", "operator"))
    assert conflict.value.status == 409
    assert store.decision_store().require(req.id).status is DecisionStatus.PENDING and started == []


def test_waker_resumes_only_the_run_waiting_on_that_decided_request(waiting):
    req, started = waiting
    chat.wake_waiting_run(req)  # still pending: nothing
    assert started == []
    decided = store.decision_store().transition(req.id, DecisionStatus.REJECTED, note="no", decided_by="ann")
    chat.wake_waiting_run(decided.evolve(run_id="other"))
    assert started == []
    chat.wake_waiting_run(decided)
    assert started == [RUN_ID]


def test_restart_resumes_a_run_whose_request_was_decided(waiting):
    req, started = waiting
    assert chat.requeue_approved_runs() == []
    store.decision_store().transition(req.id, DecisionStatus.REJECTED, note="no", decided_by="ann")
    assert chat.requeue_approved_runs() == [RUN_ID]


def test_restart_leaves_an_approved_request_to_reconciliation(waiting, monkeypatch):
    """An ``approved`` request has no outcome yet: resuming into it would report a failure while the push may have
    happened. requeue skips it; recover_decisions settles it and wakes the run once."""
    req, started = waiting
    store.decision_store().transition(req.id, DecisionStatus.APPROVED, decided_by="ann", response="approve")
    assert chat.requeue_approved_runs() == []
    settled = req.evolve(status=DecisionStatus.APPLIED, blocks=True)
    monkeypatch.setattr(chat.decisions, "recover", lambda wake, **_: [chat.wake_waiting_run(settled) or settled])
    assert chat.recover_decisions() == [req.id] and started == [RUN_ID]


@pytest.mark.parametrize("status", [DecisionStatus.APPLIED, DecisionStatus.REJECTED, DecisionStatus.FAILED])
def test_approving_a_run_whose_request_is_decided_resumes_it(waiting, status):
    """The waker's resume worker was dropped (loop paused meanwhile, thread start failed): approving the run
    revives it instead of pointing at a request nobody can decide any more."""
    req, started = waiting
    if status is not DecisionStatus.REJECTED:
        store.decision_store().transition(req.id, DecisionStatus.APPROVED, decided_by="ann", response="approve")
    store.decision_store().transition(req.id, status, decided_by="ann", note="n")
    reply, resumed = chat._chat_resume("p", RUN_ID, True, actor="ann")
    assert resumed is True and started == [RUN_ID] and not reply.startswith("✖"), reply


def test_a_run_whose_request_is_still_being_applied_is_not_resumed(waiting):
    req, started = waiting
    store.decision_store().transition(req.id, DecisionStatus.APPROVED, decided_by="ann", response="approve")
    reply, resumed = chat._chat_resume("p", RUN_ID, True, actor="ann")
    assert resumed is False and started == [] and f"#/requests/{req.id}" in reply


def test_a_waker_that_starts_no_worker_logs_and_leaves_the_run_resumable(waiting, monkeypatch, logs):
    req, _started = waiting
    monkeypatch.setattr(chat, "_start_resume_worker", lambda project, run: False)
    decided = store.decision_store().transition(req.id, DecisionStatus.REJECTED, note="no", decided_by="ann")
    chat.wake_waiting_run(decided)
    assert RUN_ID in logs()
    started: list[str] = []
    monkeypatch.setattr(chat, "_start_resume_worker", lambda project, run: started.append(run["id"]) or True)
    assert chat._chat_resume("p", RUN_ID, True, actor="ann")[1] is True and started == [RUN_ID]


def test_recovery_runs_in_the_background(monkeypatch):
    """HTTP starts at once: recovery may wait on an unreachable host for a long time."""
    import threading

    gate, seen = threading.Event(), []

    def slow_recover(wake, **kw):
        gate.wait(10)
        seen.append(1)
        return []

    monkeypatch.setattr(chat.decisions, "recover", slow_recover)
    thread = chat.start_decision_recovery()
    assert thread.is_alive() and seen == []
    gate.set()
    thread.join(10)
    assert seen == [1]
