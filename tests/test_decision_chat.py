"""Runs waiting on a decision request in chat, MCP and the run-gate endpoints (ADR proposal 0078, decision 5).

The run's own approve path never resumes it: only the request's response does, given where the change is shown.
Chat answers a request id with a link; rejecting the run withdraws its request; the server's waker resumes a run
whose request was decided, also after a restart.
"""

from __future__ import annotations

import pytest
from helpers import put_run

from fabrikant import chat, mcp_server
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


def test_mcp_approve_run_is_refused_too(waiting):
    req, started = waiting
    with pytest.raises(mcp_server.ToolError, match=req.id):
        mcp_server.approve_run("p", RUN_ID)
    assert started == []


@pytest.mark.parametrize("verb", ["approve", "freigeben", "reject"])
def test_chat_never_decides_a_request_by_text(waiting, verb):
    req, started = waiting
    reply = chat._chat(f"{verb} {req.id}")
    assert f"#/requests/{req.id}" in reply and started == []
    assert store.decision_store().require(req.id).status is DecisionStatus.PENDING


def test_rejecting_the_run_withdraws_its_request(waiting):
    req, _started = waiting
    chat._chat_resume("p", RUN_ID, False, actor="ann")
    assert store.decision_store().require(req.id).status is DecisionStatus.WITHDRAWN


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
    monkeypatch.setattr(chat.decisions, "recover", lambda wake: [chat.wake_waiting_run(settled) or settled])
    assert chat.recover_decisions() == [req.id] and started == [RUN_ID]
