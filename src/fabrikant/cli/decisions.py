"""CLI commands for decisions, approvals, rejections, cancellations and requests."""

from __future__ import annotations

import contextlib
import sys
import time

from .. import approval_guard, auth, cancellation
from ..chat import _append_run_log, _approval_detail, decide_run_gate, pending_request
from ..decisions import human_input, step_run
from ..decisions import service as decision_service
from ..decisions.model import Actor, DecisionError, DecisionRequest
from ..decisions.runlink import external_request_link, waiting_on
from ..engine import RunRefusedError, end_rejected_gate, reject_run, run_loop
from ..i18n import t
from ..runmodel import DecisionStatus
from ..runs import get_run
from ..runstore import STORE, PreconditionError
from .common import (
    INCONCLUSIVE_RUN_STATUSES,
    MSG_APPROVE_RECORDED,
    MSG_CLI_ERROR,
    MSG_RUN_NOT_FOUND,
    MSG_RUN_NOT_FOUND_SHORT,
    WAIT_NOTICE_S,
    WAIT_POLL_S,
    _cli_actor,
    _print_request,
    _print_request_list,
    _print_steps,
)


def _decided_request_reply(project: str, run: dict, request_id: str, decided: DecisionRequest) -> tuple[str, bool]:
    """Reply for a run whose request is already decided: end a rejected gate, or report the deferred wake."""
    if not decided.is_open and decided.status is not DecisionStatus.APPROVED:
        # Already decided, only its wake was lost. Ending a run whose request was not approved is
        # bookkeeping only (no step runs), so do it here and say so; an approved request is left for
        # the server's sweep to resume — the CLI records nothing new and executes nothing.
        if step_run.ends_run(decided):  # rejected, stale, withdrawn or failed: the run ends there, it does not resume
            with contextlib.suppress(PreconditionError):  # ended meanwhile by another waker
                end_rejected_gate(project, run, decided, lambda msg: _append_run_log(project, run["id"], msg))
            return t("chat.gate_ended", run_id=run["id"], id=request_id, status=decided.status), False
        return t("chat.request_decided_resuming", run_id=run["id"], id=request_id), False
    return t("chat.run_waits_on_request", run_id=run["id"], link=external_request_link(request_id)), False


def _record_request_decision(project: str, run: dict) -> tuple[str, bool]:
    """Record an approve/reject decision for a run waiting on a decision request."""
    request_id = waiting_on(run)
    try:
        decided = decision_service.get(request_id)
    except DecisionError as e:
        return t(MSG_CLI_ERROR, error=e), False
    return _decided_request_reply(project, run, request_id, decided)


def _record_approval_decision(project: str, run: dict, run_id: str, approve: bool, note: str) -> tuple[str, bool]:
    """Record an approve/reject decision for a pre-stage-2 approval gate (no request of its own)."""
    detail = _approval_detail(run.get("approval") or {})
    if not approve:
        # Atomic rejection (rules out a concurrent resume, ADR 0034) incl. cleanup
        # and retry-chain booking; the note says why (decision_note).
        try:
            run = reject_run(project, run, _cli_actor(), lambda msg: _append_run_log(project, run_id, msg), note=note)
        except PreconditionError as e:
            return t("chat.cannot_reject", run_id=run["id"], error=e), False
        return t("chat.rejected", run_id=run["id"], detail=detail), True
    try:
        STORE.mark_approval_queued(project, run_id, run, _cli_actor())
    except PreconditionError as e:
        return t("chat.cannot_approve", run_id=run["id"], error=e), False
    return t(MSG_APPROVE_RECORDED, run_id=run["id"]), True


def _record_decision_result(project: str, run_id: str, approve: bool, note: str = "") -> tuple[str, bool]:
    """Like :func:`_record_decision`, also returning whether this call recorded a decision."""
    run = get_run(run_id, project)
    if not run:
        return t(MSG_RUN_NOT_FOUND, run_id=run_id), False
    if run["status"] != "needs_approval":
        return t("chat.not_needs_approval", run_id=run["id"], status=run["status"]), False
    if waiting_on(run):
        return _record_request_decision(project, run)
    return _record_approval_decision(project, run, run_id, approve, note)


def _record_decision(project: str, run_id: str, approve: bool, note: str = "") -> str:
    """Record the decision of a pre-stage-2 run gate (no request of its own) — never execute the run here.

    The CLI process may end at any moment; a long step resumed in it would be orphaned (#605). An approval is
    therefore stored as ``approval_queued`` (the marker the server's resume worker / periodic
    :func:`fabrikant.chat.requeue_approved_runs` picks up, as for a UI/API approval) and a rejection ends the run
    (bookkeeping only, no step runs). A run that waits on a request is decided there (:func:`_decide_gate`)."""
    return _record_decision_result(project, run_id, approve, note)[0]


def _cli_wake(req: DecisionRequest) -> None:
    """Waker for the CLI's decision commands (ADR 0099): ``fabrikant approve|reject`` and
    ``fabrikant requests approve|reject|answer`` end a gate that was not approved (a rejected, stale, withdrawn or
    failed ``step_run`` request) in this process through :func:`end_rejected_gate` — bookkeeping only, it runs no
    step. Every resume is deferred to the server's periodic requeue (:func:`fabrikant.chat.requeue_approved_runs`):
    a resume in this process would run the long step here and orphan it when the CLI exits (#605)."""
    if not req.run_id or not req.project or req.is_open or not step_run.ends_run(req):
        return
    project = req.project
    run = get_run(req.run_id, project)
    if not run or waiting_on(run) != req.id:
        return
    with contextlib.suppress(PreconditionError):  # ended meanwhile by another waker
        end_rejected_gate(project, run, req, lambda msg: _append_run_log(project, run["id"], msg))


def _wait_for_run(project: str, run_id: str, timeout: float | None = None) -> dict | None:
    """``approve|reject --wait``: follow the run (executed by the server) until it reaches a terminal status,
    then print its steps. Periodically says it is still waiting (a missing server is the usual reason); with
    ``timeout`` (seconds) gives up then. Returns the final record (``None`` if the run vanished or timed out)."""
    rec = get_run(run_id, project)
    started = time.monotonic()
    next_notice = WAIT_NOTICE_S
    while rec is not None and rec["status"] in INCONCLUSIVE_RUN_STATUSES:
        elapsed = time.monotonic() - started
        if timeout is not None and elapsed >= timeout:
            print(t("cli.wait_timeout", run_id=run_id, status=rec["status"], timeout=f"{timeout:g}"))
            return None
        if elapsed >= next_notice:
            print(t("cli.wait_still_waiting", run_id=run_id, status=rec["status"], seconds=int(elapsed)))
            next_notice += WAIT_NOTICE_S
        time.sleep(WAIT_POLL_S)
        rec = get_run(run_id, project)
    if rec is None:
        print(t(MSG_RUN_NOT_FOUND, run_id=run_id))
        return None
    _print_steps(rec)
    print(f"■ {rec['status'].upper()} — {rec['loop']}")
    return rec


def _wake_sync(req: DecisionRequest) -> None:
    """In-process waker for a run executing in this process (the engine waker registered in :func:`main`, for a
    gate decided while its run was still pausing, and the tests' stand-in for the server's waker): wake the run
    that waits on the decided request here — resume it, or end it ``rejected`` if its ``step_run`` request was
    not approved. The CLI's decision commands must not use it (ADR 0099): they use :func:`_cli_wake` — ending
    a rejected gate in-process, deferring resumes to the server — so a long resumed step is never orphaned by
    the CLI exiting."""
    project = req.project
    run = get_run(req.run_id, project) if req.run_id and project else None
    if not project or not run or waiting_on(run) != req.id:
        return
    if step_run.ends_run(req):
        with contextlib.suppress(PreconditionError):  # ended meanwhile by another waker
            end_rejected_gate(project, run, req, lambda msg: _append_run_log(project, run["id"], msg))
        return
    try:
        rec = run_loop(project, run["loop"], trigger="approve", resume_id=run["id"], claim=True)
        _print_steps(rec)
        print(f"■ {rec['status'].upper()} — {run['loop']}")
    except RunRefusedError:
        print(t("cli.run_limit_resume", project=project, loop=run["loop"]))


def _request_response(args) -> tuple[str | None, bool]:
    """Resolve the response value and give-up flag for ``requests approve/reject/answer``."""
    give_up = args.action == "reject"  # the explicit rejection: gives up a human_input question
    if args.action == "answer":  # a human_input request (ADR 0078 stage 2): a choice or a text
        if not (args.response or "").strip():
            print(t("cli.request_answer_required"))
            sys.exit(2)
        return args.response, give_up
    return ("approve" if args.action == "approve" else None), give_up


def _respond_to_request(args, actor: Actor) -> None:
    """Record the decision of a request and print its resulting status."""
    response, give_up = _request_response(args)
    if args.action == "approve":
        pending = decision_service.get(args.id)
        if not _confirm_approve(args, _irreversible_context({}, pending)):
            sys.exit(1)
    req = decision_service.respond(args.id, response, args.note, actor=actor, give_up=give_up, wake=_cli_wake)
    status = decision_service.status_label(req)
    print(t("cli.request_decided", id=req.id, status=status, result=req.result or ""))
    if args.action == "answer" and human_input.is_escalation(req):
        print(t("cli.request_answer_posted"))


def cmd_requests(args):
    """Decision requests (ADR proposal 0078): list / show / approve / reject / answer, as the local human operator.

    ``answer --response TEXT`` answers a ``human_input`` request; ``reject --note`` gives it up (an explicit action:
    the text "reject" given to ``answer`` is an answer). A decision records the answer and runs the request's own
    effect (e.g. a ``git_push``) here, but never resumes the waiting run in this process (ADR 0099): a rejected
    ``step_run`` gate ends here through :func:`_cli_wake`, and the wake is deferred to the server's periodic
    requeue, like ``fabrikant approve|reject``."""
    actor = Actor.human(_cli_actor(), auth.OPERATOR)
    try:
        if args.action == "list":
            _print_request_list(args)
            return
        if not args.id:
            print(t("cli.request_id_required"))
            sys.exit(2)
        if args.action == "show":
            _print_request(decision_service.detail(args.id, wake=_cli_wake))
            return
        _respond_to_request(args, actor)
    except (DecisionError, ValueError) as e:
        print(t(MSG_CLI_ERROR, error=e))
        sys.exit(1)


def _decide_pending_request_gate(run: dict, approve: bool, note: str) -> bool:
    """Decide a run whose request is still pending; return whether the decision was recorded."""
    actor = Actor.human(_cli_actor(), auth.OPERATOR)
    try:
        reply, resumed = decide_run_gate(
            run["project"],
            run["id"],
            approve,
            note or None,
            actor=actor,
            wake=_cli_wake,
            external_links=True,
        )
    except DecisionError as e:
        print(t(MSG_CLI_ERROR, error=e))
        sys.exit(1)
    print(reply)
    if approve and resumed:
        print(t(MSG_APPROVE_RECORDED, run_id=run["id"]))
    return resumed if approve else True


def _irreversible_context(run: dict, pending: DecisionRequest | None) -> dict:
    """The approval context used for the irreversible-approval confirmation."""
    if pending is not None:
        return dict(pending.subject) if pending.kind == step_run.KIND else {}
    approval = run.get("approval")
    data = dict(approval) if isinstance(approval, dict) else {}
    if not data.get("step") and run.get("waiting_step"):
        data["step"] = run["waiting_step"]
    return data


def _confirm_approve(args, data: dict) -> bool:
    """Confirm an irreversible approval on a terminal; non-interactive callers and ``--yes`` keep going."""
    if not approval_guard.is_irreversible(data):
        return True
    if getattr(args, "yes", False) or not sys.stdin.isatty():
        return True
    if approval_guard.sounds_like_rejection(getattr(args, "note", None)):
        print(t("cli.approve.note_sounds_rejection"))
    action = approval_guard.action_text(data) or str(data.get("step") or "")
    head = approval_guard.head_sha(data)
    if head:
        print(t("cli.approve.irreversible", action=action, head=head))
    else:
        print(t("cli.approve.irreversible_no_head", action=action))
    try:
        answer = input(t("cli.approve.confirm"))
    except EOFError:
        answer = ""
    if answer.strip().lower() not in ("y", "yes", "j", "ja"):
        print(t("cli.approve.aborted"))
        return False
    return True


def _decide_gate(args, approve: bool) -> None:
    """``fabrikant approve|reject <run>`` (ADR 0078, "Stage 2: ``step_run``", 7; ADR 0099): record the decision
    as the local operator and return — the run is resumed by the server's worker, never executed in this
    process; a rejected ``step_run`` gate ends the run here (bookkeeping only, no step runs). ``reject`` needs
    ``--note``. ``--wait`` only follows the run until it finishes (and is skipped when nothing was recorded).
    Approving an irreversible merge asks for confirmation on a terminal unless ``--yes`` is given."""
    run = get_run(args.run_id, args.project)
    if not run:
        print(t(MSG_RUN_NOT_FOUND_SHORT, run_id=args.run_id))
        sys.exit(1)
    note = (args.note or "").strip()
    if not approve and not note:
        print(t("cli.reject_note_required"))
        sys.exit(2)
    pending = pending_request(run)
    if (
        approve
        and run.get("status") == "needs_approval"
        and not _confirm_approve(args, _irreversible_context(run, pending))
    ):
        sys.exit(1)
    if pending is None:
        reply, recorded = _record_decision_result(run["project"], args.run_id, approve, note)
        print(reply)
    else:
        recorded = _decide_pending_request_gate(run, approve, note)
    if getattr(args, "wait", False) and recorded:
        _wait_for_run(run["project"], run["id"], timeout=getattr(args, "timeout", None))


def cmd_approve(args):
    _decide_gate(args, True)


def cmd_reject(args):
    _decide_gate(args, False)


def cmd_cancel(args):
    """``fabrikant cancel <run_id> [--note]`` (ADR 0098): record a cancel request.

    Only records the request and returns — it executes nothing in this process (#605); the
    orchestrator of the running server acts on the request between steps / while it waits."""
    run = get_run(args.run_id, args.project)
    if not run:
        print(t(MSG_RUN_NOT_FOUND_SHORT, run_id=args.run_id))
        sys.exit(1)
    try:
        cancellation.request_cancel(run["project"], run["id"], actor=_cli_actor(), note=getattr(args, "note", None))
    except PreconditionError as e:
        print(t(MSG_CLI_ERROR, error=e))
        sys.exit(1)
    print(t("cli.cancel_requested", run_id=run["id"], project=run["project"]))
