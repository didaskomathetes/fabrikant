"""Run gates as ``step_run`` requests: the races, failure paths and permissions found in review (ADR 0078, "Stage 2:
``step_run``").

Integration tests on the real engine, SQL run store and decision service (fixtures from
``test_step_run_integration``):

- a response that arrives between the gate's request and the written pause (the window) is kept, and the run is
  woken once the pause is on disk — approve, reject, and a step's own ``human_input`` request;
- a pending request keeps a resumed run waiting; an unreadable one keeps the gate closed (fail closed);
- a pause that cannot be written withdraws its request (no orphan);
- a run whose request is decided but whose wake was dropped is woken by "Resume" (``/api/approve``), when its loop
  is enabled again, and when its worker lets go of it;
- notes and answers that look like secrets are refused; only an agent or machine source withdraws by name;
- ``fabrikant approve`` on a run whose request ended without an approval says the run ended.
"""

# ruff: noqa: F811  (fixtures imported from test_step_run_integration)

from __future__ import annotations

import pytest
from test_server_api import _req
from test_step_run_integration import OPERATOR, PROJECT, REASON, S, _respond, _waiting, project  # noqa: F401

from fabrikant import chat, cli, engine, pause, runs
from fabrikant.cli import _wake_sync
from fabrikant.decisions import human_input, service, store
from fabrikant.decisions.model import Actor, RequestForbidden, RequestInvalid, RequestNotFound
from fabrikant.decisions.runlink import DECISION_CTX
from fabrikant.engine import run_loop
from fabrikant.runs import get_run
from fabrikant.runstore import RunStoreError
from fabrikant.scheduler import Scheduler

#: The server's waker; the ``project`` fixture replaces ``chat.wake_waiting_run`` with the synchronous CLI waker.
SERVER_WAKE = chat.wake_waiting_run
SECRET = "AKIA" + "ABCDEFGHIJKLMNOP"  # an AWS access key shape


@pytest.fixture(autouse=True)
def _english(monkeypatch):
    monkeypatch.setenv("FABRIKANT_LANG", "en")
    monkeypatch.delenv("FABRIKANT_URL", raising=False)


@pytest.fixture
def waker(monkeypatch):
    """The CLI's waker registered, as ``cli.main`` and the server do."""
    monkeypatch.setattr(engine, "_decision_waker", _wake_sync)


def _respond_in_window(monkeypatch, body: dict) -> list[str]:
    """Decide the gate's request after it is made but before the pause is written (``engine._persist``)."""
    real = engine._persist
    decided: list[str] = []

    def persist(project, run_id, record):
        request_id = (record.get("approval") or {}).get("decision_request")
        if record.get("status") == "needs_approval" and request_id and not decided:
            decided.append(request_id)
            _respond(request_id, body)  # the server's waker finds no waiting run: wakes nothing
        real(project, run_id, record)

    monkeypatch.setattr(engine, "_persist", persist)
    return decided


def _run_requests(run_id: str) -> list:
    return [r for r in store.decision_store().list(store.Query(kind="step_run", limit=50)).items if r.run_id == run_id]


# ── the window between the gate's request and the written pause ────────────


def test_an_approval_in_the_window_is_kept_and_resumes_the_run(project, waker, monkeypatch):
    decided = _respond_in_window(monkeypatch, {"response": "approve", "note": "go"})

    rec = run_loop(PROJECT, "gated", trigger="on_issue:#42", initial_vars={"issue_number": "42"})

    req = service.get(decided[0])
    assert req.status is S.APPLIED, req.result  # not stale: the run was writing its pause, not gone
    final = get_run(rec["id"], PROJECT)
    assert final["status"] == "pass", final
    assert final["approved_by"] == "ann" and not final.get("rejected_by")
    assert chat.requeue_approved_runs() == []  # a restart finds nothing left to do
    assert runs.slot_snapshot()["active"] == []  # the outer call kept one claim and released it at the end


def test_a_rejection_in_the_window_ends_the_run_rejected_by_its_decider(project, waker, monkeypatch):
    decided = _respond_in_window(monkeypatch, {"response": "reject", "note": REASON})

    rec = run_loop(PROJECT, "gated", trigger="on_issue:#42", initial_vars={"issue_number": "42"})

    assert service.get(decided[0]).status is S.REJECTED
    ended = get_run(rec["id"], PROJECT)
    assert ended["status"] == "rejected" and ended["rejected_by"] == "ann"
    assert ended["vars"]["decision_note"] == REASON and "last_agent_output" not in ended["vars"]


def test_a_human_input_answer_in_the_window_resumes_the_step(project, waker, monkeypatch, projects_dir):
    """The same window for a step's own request (``human_input``; ``git_push`` takes the same path)."""
    spec = projects_dir / f"{PROJECT}.fabrikant.yaml"
    spec.write_text(spec.read_text() + "  asks:\n    steps:\n      - {name: ask, type: http, url: 'http://x'}\n")
    monkeypatch.setattr(human_input, "item_closed", lambda req: False)
    answers: list[str] = []

    def ask(ctx, step, emit):
        if (req := ctx.get(DECISION_CTX)) is not None:
            answers.append(req.response)
            return {"ok": True, "summary": f"answered: {req.response}"}
        subject = {"question": "Which env?", "kind": "blocked", "item": {"type": "issue", "number": 42}, "repo": "o/r"}
        req = service.create(
            "human_input", subject, actor=Actor.agent(f"run:{ctx['run_id']}"), project=PROJECT, run_id=ctx["run_id"]
        )
        return {"ok": True, "needs_approval": True, "approval": {"reason": "gate", "decision_request": req.id}}

    monkeypatch.setattr(engine, "_step_http", ask)
    decided = _respond_in_window(monkeypatch, {"response": "staging"})

    rec = run_loop(PROJECT, "asks")

    assert service.get(decided[0]).status is S.APPLIED
    assert answers == ["staging"] and get_run(rec["id"], PROJECT)["status"] == "pass"


def test_without_a_waker_the_decided_run_waits_for_resume_or_restart(project, monkeypatch):
    """No waker registered (a library caller): nothing is lost — a restart wakes it."""
    monkeypatch.setattr(engine, "_decision_waker", None)
    decided = _respond_in_window(monkeypatch, {"response": "approve"})
    rec = run_loop(PROJECT, "gated", trigger="on_issue:#42", initial_vars={"issue_number": "42"})
    assert service.get(decided[0]).status is S.APPLIED
    assert get_run(rec["id"], PROJECT)["status"] == "needs_approval"


# ── a resumed run passes a gate only with an approval ─────────────────────


def test_a_pending_step_run_request_keeps_a_resumed_run_waiting(project):
    rec, request_id = _waiting()

    again = run_loop(PROJECT, "gated", resume_id=rec["id"])

    assert again["status"] == "needs_approval" and again["approval"]["decision_request"] == request_id
    assert service.get(request_id).status is S.PENDING
    assert "last_agent_output" not in again["vars"] and again["steps"][1]["status"] == "waiting"


def test_an_unreadable_request_keeps_the_gate_closed(project, monkeypatch):
    rec, request_id = _waiting()
    service.respond(request_id, "approve", None, actor=OPERATOR)  # decided, but the run cannot read it

    def unreadable(request_id):
        raise RequestNotFound(f"decision request {request_id} not found")

    monkeypatch.setattr(service, "get", unreadable)
    again = run_loop(PROJECT, "gated", resume_id=rec["id"])

    assert again["status"] == "needs_approval" and again["approval"]["decision_request"] == request_id
    assert "last_agent_output" not in again["vars"]  # the gated step did not run


# ── no orphan request ──────────────────────────────────────────────────────


def test_a_pause_that_cannot_be_written_withdraws_its_request(project, monkeypatch):
    real = engine._persist

    def persist(project, run_id, record):
        if record.get("status") == "needs_approval":
            raise RunStoreError("disk full")
        real(project, run_id, record)

    monkeypatch.setattr(engine, "_persist", persist)

    rec = run_loop(PROJECT, "gated", trigger="on_issue:#42", initial_vars={"issue_number": "42"})

    assert rec["status"] == "error"
    [req] = _run_requests(rec["id"])
    assert req.status is S.WITHDRAWN and req.decided_by == f"run:{rec['id']}"


# ── a decided request whose wake was dropped ───────────────────────────────


def test_resume_wakes_a_run_whose_approved_request_found_no_worker(project, monkeypatch):
    rec, request_id = _waiting()
    service.respond(request_id, "approve", None, actor=OPERATOR)  # the wake was dropped
    assert service.detail(request_id)["run_waits"] is True
    monkeypatch.setattr(chat, "_start_resume_worker", lambda project, run: _wake_sync(service.get(request_id)) or True)

    reply, resumed = chat.decide_run_gate(PROJECT, rec["id"], True, None, actor=OPERATOR)

    assert resumed and request_id in reply
    assert get_run(rec["id"], PROJECT)["status"] == "pass"
    assert service.detail(request_id)["run_waits"] is False


def test_resume_is_for_operators_only(project, live_server, monkeypatch):
    rec, request_id = _waiting()
    service.respond(request_id, "approve", None, actor=OPERATOR)
    monkeypatch.setenv("FABRIKANT_TOKEN", "machine-token-123")
    status, _, _ = _req(
        f"{live_server()}/api/approve",
        "POST",
        {"project": PROJECT, "run_id": rec["id"]},
        headers={"Authorization": "Bearer machine-token-123"},
    )
    assert status == 403 and get_run(rec["id"], PROJECT)["status"] == "needs_approval"


def test_enabling_the_loop_again_wakes_runs_whose_request_was_decided_meanwhile(project, live_server, clean_token):
    rec, request_id = _waiting()
    pause.set_state(PROJECT, "gated", pause.DISABLED, actor="test")
    service.respond(request_id, "approve", None, actor=OPERATOR)  # its worker dropped it: the loop is disabled
    url = live_server()

    status, body, _ = _req(f"{url}/api/projects/{PROJECT}/state", "POST", {"loop": "gated", "state": "paused"})

    assert status == 200, body
    assert get_run(rec["id"], PROJECT)["status"] == "pass"


def test_an_expired_disable_wakes_them_too(project, monkeypatch):
    rec, request_id = _waiting()
    service.respond(request_id, "approve", None, actor=OPERATOR)
    monkeypatch.setattr(pause, "resume_expired", lambda: [f"{PROJECT}/gated"])
    monkeypatch.setattr(Scheduler, "_check_stale_runs", lambda self: None)
    monkeypatch.setattr(Scheduler, "_fire_onetimes", lambda self, local: None)
    monkeypatch.setattr("fabrikant.scheduler.load_projects", lambda: {})

    Scheduler().tick()

    assert get_run(rec["id"], PROJECT)["status"] == "pass"


def test_the_chat_resume_command_wakes_them(project):
    rec, request_id = _waiting()
    service.respond(request_id, "approve", None, actor=OPERATOR)
    chat._chat_set_state(["resume", PROJECT, "gated"])
    assert get_run(rec["id"], PROJECT)["status"] == "pass"


def test_a_disabled_loop_is_not_woken(project):
    rec, request_id = _waiting()
    pause.set_state(PROJECT, None, pause.DISABLED, actor="test")
    service.respond(request_id, "approve", None, actor=OPERATOR)
    assert chat.wake_decided_runs(PROJECT, "gated") == []  # the project is still disabled
    assert get_run(rec["id"], PROJECT)["status"] == "needs_approval"


def test_requeue_approved_runs_does_not_respawn_a_decided_run_while_disabled(project, monkeypatch, capsys):
    """ADR 0099 periodic sweep: a decided (applied) run of a disabled loop must not get a resume worker on every
    sweep (the worker would discard it, and the decided request staying attached would re-trigger the next sweep);
    it is left for ``wake_decided_runs`` when the loop resumes."""
    rec, request_id = _waiting()
    pause.set_state(PROJECT, None, pause.DISABLED, actor="test")
    service.respond(request_id, "approve", None, actor=OPERATOR)
    started: list[str] = []
    monkeypatch.setattr(chat, "_start_resume_worker", lambda project, run: started.append(run["id"]) or True)
    capsys.readouterr()  # drain the pause announcement

    assert chat.requeue_approved_runs() == []
    assert chat.requeue_approved_runs() == []
    assert started == []
    assert "discarded" not in capsys.readouterr().out
    assert get_run(rec["id"], PROJECT)["status"] == "needs_approval"

    pause.set_state(PROJECT, None, pause.ACTIVE, actor="test")
    assert chat.wake_decided_runs(PROJECT, "gated") == [rec["id"]]
    assert get_run(rec["id"], PROJECT)["status"] == "pass"


def test_a_wake_while_the_runs_own_worker_holds_it_is_done_when_the_worker_lets_go(project):
    rec, request_id = _waiting()
    req = service.respond(request_id, "approve", None, actor=OPERATOR)
    with chat._resume_guard:
        chat._resume_workers.add(rec["id"])  # the worker that resumed the run is still returning from its pause

    SERVER_WAKE(req)
    assert get_run(rec["id"], PROJECT)["status"] == "needs_approval"

    chat._release_resume_worker(rec["id"])
    assert get_run(rec["id"], PROJECT)["status"] == "pass"
    assert rec["id"] not in chat._rewake


# ── notes, answers and withdrawals ─────────────────────────────────────────


def test_a_secret_shaped_note_is_refused_for_every_kind(project):
    rec, request_id = _waiting()
    for response in ("reject", "approve"):
        with pytest.raises(RequestInvalid, match="secret"):
            service.respond(request_id, response, f"use {SECRET}", actor=OPERATOR)
    assert service.get(request_id).status is S.PENDING


def test_a_secret_shaped_human_input_answer_is_refused(project, monkeypatch):
    monkeypatch.setattr(human_input, "item_closed", lambda req: False)
    subject = {"question": "Which env?", "kind": "blocked", "item": {"type": "issue", "number": 42}, "repo": "o/r"}
    req = service.create("human_input", subject, actor=Actor.agent("mcp:s"), project=PROJECT, blocks=False)
    with pytest.raises(RequestInvalid, match="secret"):
        service.respond(req.id, f"the key is {SECRET}", actor=OPERATOR)
    with pytest.raises(RequestInvalid, match="secret"):
        service.respond(req.id, "staging", f"note {SECRET}", actor=OPERATOR)
    assert service.get(req.id).status is S.PENDING


def test_only_the_source_agent_withdraws_by_name_not_a_user_with_that_name(project):
    rec, request_id = _waiting()
    impostor = Actor.human(f"run:{rec['id']}", "operator")
    with pytest.raises(RequestForbidden):
        service.withdraw(request_id, actor=impostor, wake=_wake_sync)
    assert service.get(request_id).status is S.PENDING
    assert service.withdraw(request_id, actor=Actor.agent(f"run:{rec['id']}")).status is S.WITHDRAWN


# ── the CLI tells the truth ────────────────────────────────────────────────


@pytest.mark.parametrize("ending", ["reject", "stale"])
def test_cli_approve_on_a_run_whose_request_ended_says_it_ended(project, capsys, monkeypatch, ending):
    rec, request_id = _waiting()
    if ending == "reject":
        service.respond(request_id, "reject", REASON, actor=OPERATOR)  # recorded, the wake was lost
    else:
        store.decision_store().transition(request_id, S.STALE, expect=[S.PENDING], result="gone")
    # Nothing was recorded by this call: --wait must not start (ADR 0099 finding 4/6).
    monkeypatch.setattr(cli, "_wait_for_run", lambda *a, **k: pytest.fail("no wait without a recorded decision"))

    cli.main(["approve", rec["id"], "--project", PROJECT, "--wait"])

    out = capsys.readouterr().out
    assert "ends rejected" in out and "resuming" not in out and "approval recorded" not in out
    assert get_run(rec["id"], PROJECT)["status"] == "rejected"


def test_cli_approve_reports_an_unreadable_request_cleanly(project, capsys, monkeypatch):
    rec, _ = _waiting()

    def unreadable(request_id):
        raise RequestNotFound(f"decision request {request_id} not found")

    monkeypatch.setattr(service, "get", unreadable)
    cli.main(["approve", rec["id"], "--project", PROJECT])
    out = capsys.readouterr().out
    assert "not found" in out and "Traceback" not in out
    assert get_run(rec["id"], PROJECT)["status"] == "needs_approval"


def test_an_approval_that_finds_the_gate_stale_says_the_run_ends(project, monkeypatch):
    rec, request_id = _waiting()
    monkeypatch.setattr("fabrikant.decisions.step_run.StepRun.stale_reason", lambda self, req: "gone")
    reply, resumed = chat.decide_run_gate(PROJECT, rec["id"], True, None, actor=OPERATOR, wake=_wake_sync)
    assert not resumed and "not approved" in reply
    assert get_run(rec["id"], PROJECT)["status"] == "rejected"


def test_cli_approve_on_a_stale_gate_does_not_print_approval_recorded_or_wait(project, monkeypatch, capsys):
    """ADR 0099 finding 6: ``cli.approve_recorded`` is printed only when the approval was actually recorded."""
    rec, request_id = _waiting()
    monkeypatch.setattr("fabrikant.decisions.step_run.StepRun.stale_reason", lambda self, req: "gone")
    monkeypatch.setattr(cli, "_wait_for_run", lambda *a, **k: pytest.fail("no wait without a recorded decision"))
    cli.main(["approve", rec["id"], "--project", PROJECT, "--wait"])
    out = capsys.readouterr().out
    assert "not approved" in out and "approval recorded" not in out
    assert get_run(rec["id"], PROJECT)["status"] == "rejected"
