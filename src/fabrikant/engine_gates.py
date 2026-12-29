"""Gate and decision glue for the run engine (extracted from ``engine``).

Pausing for approvals, gate subject/request/reuse handling, the tier gate and
granting decisions/human answers. The decision waker state stays on
:mod:`fabrikant.engine`; every function and state access resolves through the
engine module lazily so existing ``engine.*`` callers and monkeypatches keep
working.
"""

from __future__ import annotations

import secrets
from collections.abc import Mapping
from dataclasses import replace
from enum import Enum
from typing import TYPE_CHECKING, Any

from . import cancellation, hosting, retry_chains
from .approval import ApprovalRequest
from .context import tier_policy
from .decisions import gate_checks, step_run
from .decisions import service as decisions
from .decisions.model import Actor, DecisionError, DecisionRequest
from .decisions.runlink import (
    DECISION_CTX,
    DECISION_VAR_PREFIX,
    GATE_DECISIONS_CTX,
    HUMAN_ANSWER_CTX,
    HumanAnswer,
    run_vars,
    waiting_on,
)
from .failures import FailureKind, StepFailure
from .i18n import t as _t
from .observability import Level
from .runmodel import DecisionStatus, RunStatus
from .specs import with_default_repo
from .steps.pr_merge import (
    APPROVED_HEAD_CTX,
    APPROVED_HEAD_NUMBER_CTX,
    UPDATE_BRANCH_EDGES_CTX,
    update_branch_edges,
)

if TYPE_CHECKING:
    from .engine import _Run

_MSG_DECISION_RECEIVED = "engine.decision_received"
_MSG_DECISION_UNREADABLE = "engine.decision_unreadable"
_MSG_GATE_DECISION_UNREADABLE = "engine.gate_decision_unreadable"


def _eng() -> Any:
    """The engine module, resolved lazily (it imports this module; tests patch ``engine.*``)."""
    from . import engine

    return engine


def _pause_for_approval(
    rn: _Run,
    waiting_step: str,
    approval: ApprovalRequest,
    message: str,
    *,
    step_index: int | None = None,
    when: Mapping[str, Any] | None = None,
) -> dict:
    """Park the run in `needs_approval` (shared path for step/gate/tier approval).

    A run gate becomes a ``step_run`` decision request first (:func:`_gate_request`); the run then waits on it."""
    shown = approval  # the whole gate context goes to the run log; the record keeps the reference to the request
    approval = _eng()._gate_request(rn, approval, step_index=step_index, when=when)
    record = rn.record
    record["status"] = "needs_approval"
    record["waiting_step"] = waiting_step
    record["approval"] = approval.to_dict()
    _eng()._persist_vars(record, rn.ctx)
    try:
        _eng()._persist(rn.project, rn.run_id, record)
    except Exception:
        if approval.decision_request and not shown.decision_request:
            _eng()._withdraw_orphan(rn, approval.decision_request)
        raise
    rn.log.event("approval", step_name=waiting_step)
    rn.emit(message)
    _eng()._emit_approval(rn.emit, shown)
    if approval.decision_request and not shown.decision_request:
        rn.emit(f"  {approval.lines()[-1]}")
    return record


def _withdraw_orphan(rn: _Run, request_id: str) -> None:
    """The pause that would wait on the new gate request ``request_id`` was not written: no run will ever wait on it,
    so the run withdraws it as its source (an approval of it would decide nothing). Best effort."""
    try:
        req = decisions.get(request_id)
        decisions.withdraw(req.id, actor=Actor.agent(req.source), reason=_t("engine.gate_request_orphaned"))
    except DecisionError as e:
        rn.emit(_t("engine.gate_request_orphan_failed", id=request_id, error=e), Level.WARNING)


def set_decision_waker(wake: decisions.Waker | None) -> None:
    """Register how this process wakes a run whose decision request is decided (the server:
    ``chat.wake_waiting_run``; the CLI: its synchronous waker). Used by :func:`_wake_if_decided`."""
    _eng()._decision_waker = wake


def _wake_if_decided(rn: _Run, paused: dict) -> None:
    """After a pause is written (and the workdir lease released): the request the run now waits on may have been
    decided before the pause was on disk — its response then found no waiting run and woke nothing. Re-read it and,
    if it has its final outcome, wake the run with the registered waker. Resuming and ending are compare-and-set, so
    a run woken by the response as well is still woken once. An ``approved`` request is still being applied: whoever
    settles it wakes the run."""
    request_id = waiting_on(paused)
    if not request_id or _eng()._decision_waker is None:
        return
    try:
        req = decisions.get(request_id)
    except DecisionError as e:
        rn.emit(_t(_MSG_DECISION_UNREADABLE, id=request_id, error=e), Level.WARNING)
        return
    if req.is_open or req.status is DecisionStatus.APPROVED:
        return
    rn.emit(_t("engine.decided_while_pausing", id=req.id, status=req.status))
    try:
        _eng()._decision_waker(req)
    except Exception as e:  # noqa: BLE001 — the run stays needs_approval; "Resume" or a restart wakes it
        rn.emit(_t("engine.wake_failed", id=req.id, error=e), Level.WARNING)


def _gate_subject(
    rn: _Run, approval: ApprovalRequest, *, step_index: int | None, when: Mapping[str, Any] | None
) -> dict[str, Any]:
    """The subject of a run gate the engine is about to pause at (:func:`step_run.subject_for`)."""
    return step_run.subject_for(
        approval,
        run_id=rn.run_id,
        loop=str(rn.record.get("loop") or ""),
        step_index=step_index,
        trigger=rn.trigger,
        trigger_key=str(rn.record.get("trigger_key") or ""),
        when=when,
        values={var: rn.ctx.get(var, "") for var in when} if when else None,
    )


def _retry_update_branch_edges(rn: _Run) -> list[tuple[str, str]]:
    """The update-branch edges of this retry chain (the current run and every attempt it retries)."""
    edges = update_branch_edges(rn.ctx.get(UPDATE_BRANCH_EDGES_CTX))
    seen: set[str] = set()
    previous = str(rn.record.get("retry_of") or "")
    while previous and previous not in seen and len(seen) < 64:
        seen.add(previous)
        try:
            record = _eng().get_run(previous, rn.project)
        except Exception:  # noqa: BLE001 — best effort: without the record the gate opens a fresh request
            break
        if not record:
            break
        edges.extend(update_branch_edges((record.get("vars") or {}).get(UPDATE_BRANCH_EDGES_CTX)))
        previous = str(record.get("retry_of") or "")
    return edges


def _gate_pr_number(ctx: Mapping[str, Any], link: object = "") -> str:
    """PR number of a run gate, preferring the gate's own ``link`` over the mutable ``pr_number`` variable.

    Resolution order: the gate's own PR link, then ``pr_url`` from the context, then ``pr_number`` from the context."""
    number = _eng()._pr_number_from_url(link) or _eng()._pr_number_from_url(ctx.get("pr_url"))
    if number:
        return number
    raw = str(ctx.get("pr_number") or "").strip()
    return raw if raw.isdigit() else ""


def _gate_leads_to_merge(rn: _Run, approval: ApprovalRequest, step_index: int | None) -> bool:
    """Whether a run gate is the gate before a merge: its waiting step or next loop step is ``pr_merge``."""
    loop_name = str(rn.record.get("loop") or rn.ctx.get("loop") or "")
    return gate_checks.gate_leads_to_merge(rn.spec, loop_name, approval.step, step_index)


def _gate_repo(spec: dict, loop_name: str) -> str:
    """Repository a loop's PR gate belongs to (see :func:`~fabrikant.decisions.gate_checks.gate_repo`)."""
    return gate_checks.gate_repo(spec, loop_name)


def _gate_head_checks(rn: _Run, approval: ApprovalRequest, *, step_index: int | None) -> dict[str, Any] | None:
    """The check snapshot of a merge gate, captured once when the request opens (``None`` for another gate).

    The snapshot is bound to the reviewed head. A host that cannot report checks, or a failed read, never blocks
    the gate: the snapshot is recorded as ``unavailable`` instead (no state is fabricated). Captured before the
    gate's request is stored, so a later change on the host cannot rewrite it."""
    if not _eng()._gate_leads_to_merge(rn, approval, step_index):
        return None
    head = str(approval.head_sha or "").strip()
    if not head:
        return {"unavailable": True}
    number = _eng()._gate_pr_number(rn.ctx, approval.pr)
    loop_name = str(rn.record.get("loop") or rn.ctx.get("loop") or "")
    repo = _eng()._gate_repo(rn.spec, loop_name)
    if not repo or not number.isdigit():
        return {"head_sha": head, "unavailable": True}
    try:
        provider = hosting.get_provider(repo, spec=rn.spec)
        read = getattr(provider, "required_checks", None)
        if read is None:
            raise hosting.HostingNotSupported(f"{repo}: required_checks")
        checks = read(repo, int(number))
        if checks is None or (checks.head_sha and checks.head_sha != head):
            return {"head_sha": head, "unavailable": True}
        return step_run.checks_snapshot(checks, head)
    except cancellation.RunCanceled:
        raise
    except hosting.HostingNotSupported:
        return {"head_sha": head, "unavailable": True}
    except Exception as e:  # noqa: BLE001 — a failed check read must not block opening the gate
        rn.emit(_t("engine.gate_checks_read_failed", repo=repo, number=number, error=e), Level.WARNING)
        return {"head_sha": head, "unavailable": True}


def _gate_merge_base(rn: _Run, merge: Mapping[str, Any], number: str) -> str:
    """The PR's base branch for the merge-action text, read from the host when the gate opens; ``""`` when unknown.

    ``pr_merge`` merges in the step's own ``repo`` (a trigger may watch another one) and into the PR's own base,
    whatever ``base`` the step or the run context names: naming the wrong branch in a confirmation is worse than
    naming none."""
    loop_name = str(rn.record.get("loop") or rn.ctx.get("loop") or "")
    own = str(with_default_repo(dict(rn.spec), dict(merge)).get("repo") or "").strip()
    repo = own or _eng()._gate_repo(rn.spec, loop_name)
    if not repo or not number:
        return ""
    try:
        return str(hosting.get_provider(repo, spec=rn.spec).get_pr(repo, int(number)).base_ref or "").strip()
    except cancellation.RunCanceled:
        raise
    except hosting.HostingNotSupported:
        return ""
    except Exception as e:  # noqa: BLE001 — a failed base read must not block opening the gate
        rn.emit(_t("engine.gate_merge_base_read_failed", repo=repo, number=number, error=e), Level.WARNING)
        return ""


def _gate_merge_action(rn: _Run, approval: ApprovalRequest, merge: Mapping[str, Any]) -> str:
    """The merge a gate releases, in words: the PR the merge step itself resolves, its base and the method."""
    from .steps import registry

    gate_number = _eng()._gate_pr_number(rn.ctx, approval.pr)
    number = registry._resolved_pr_number(dict(merge), rn.ctx)
    if not number and not merge.get("pr"):
        number = gate_number
    method = str(merge.get("method") or "squash").strip().lower() or "squash"
    if not number:
        action = _t("approval.merge_action_no_number", method=method)
    elif base := _gate_merge_base(rn, merge, number):
        action = _t("approval.merge_action", number=number, base=base, method=method)
    else:
        action = _t("approval.merge_action_no_base", number=number, method=method)
    if gate_number and gate_number != number:  # the gate is bound to the head of another PR
        action = _t("approval.merge_action_other_head", action=action, number=gate_number)
    return action


def _gate_merge_fields(rn: _Run, approval: ApprovalRequest, *, step_index: int | None) -> dict[str, Any]:
    """Subject fields of a gate before ``pr_merge``: marked irreversible and naming the merge action."""
    loop_name = str(rn.record.get("loop") or rn.ctx.get("loop") or "")
    merge = gate_checks.merge_step(rn.spec, loop_name, approval.step, step_index)
    if merge is None:
        return {}
    return {"irreversible": True, "merge_action": _gate_merge_action(rn, approval, merge)}


def _resolve_gate_head(rn: _Run, approval: ApprovalRequest) -> ApprovalRequest:
    """Bind a PR gate's head, reading the PR's current head when the run context has none (#620).

    A manual run started with only ``pr_number`` or ``pr_url`` has no ``pr_head_sha`` in its context. Reading the
    head when the gate opens keeps the approval bound to the head the approver saw. A PR gate fails closed (a
    retryable run failure) when its PR number or repository cannot be resolved or its head cannot be read: it never
    opens unbound, so a push during the approval wait cannot be merged under the old approval. A gate not tied to a
    PR (no PR link, ``pr_url`` or ``pr_number``) stays unbound; a bare ``pr_number`` on a spec with no repository
    configuration also stays unbound (there is no PR link the gate could bind to)."""
    if approval.head_sha or approval.decision_request or approval.reason not in step_run.GATE_REASONS:
        return approval
    link = str(approval.pr or rn.ctx.get("pr_url") or "").strip()
    has_pr = bool(link or str(rn.ctx.get("pr_number") or "").strip())
    if not has_pr:
        return approval
    number = _eng()._gate_pr_number(rn.ctx, approval.pr)
    if not number.isdigit():
        message = _t("engine.approval_head_number_unresolved", pr=link or str(rn.ctx.get("pr_number") or "").strip())
        rn.emit(message, Level.ERROR)
        raise StepFailure(message, FailureKind.TRANSIENT)
    loop_name = str(rn.record.get("loop") or rn.ctx.get("loop") or "")
    repo = _eng()._gate_repo(rn.spec, loop_name)
    if not repo:
        if not link:
            return approval
        message = _t("engine.approval_head_repo_unresolved", number=number)
        rn.emit(message, Level.ERROR)
        raise StepFailure(message, FailureKind.TRANSIENT)
    try:
        head = str(hosting.get_provider(repo, spec=rn.spec).get_pr(repo, int(number)).head_sha or "").strip()
    except cancellation.RunCanceled:
        raise
    except Exception as e:  # noqa: BLE001 — any host read error fails closed, like a gate whose request failed
        message = _t("engine.approval_head_lookup_failed", repo=repo, number=number, error=e)
        rn.emit(message, Level.ERROR)
        raise StepFailure(message, FailureKind.TRANSIENT) from e
    if not head:
        message = _t("engine.approval_head_lookup_missing", repo=repo, number=number)
        rn.emit(message, Level.ERROR)
        raise StepFailure(message, FailureKind.TRANSIENT)
    return replace(approval, head_sha=head)


def _reused_gate_approval(
    rn: _Run, approval: ApprovalRequest, *, step_index: int | None, when: Mapping[str, Any] | None
) -> DecisionRequest | None:
    """The earlier approved gate decision a retry of the same PR and unchanged head may reuse (#745)."""
    if not rn.record.get("retry_of") or approval.decision_request or approval.reason not in step_run.GATE_REASONS:
        return None
    try:
        subject = _eng()._gate_subject(rn, approval, step_index=step_index, when=when)
        return step_run.reusable_approval(
            rn.project,
            subject,
            run_id=rn.run_id,
            started=str(rn.record.get("started") or ""),
            edges=_eng()._retry_update_branch_edges(rn),
        )
    except Exception as e:  # noqa: BLE001 — fail closed to today's behaviour: the gate opens a fresh request
        rn.emit(_t(_MSG_GATE_DECISION_UNREADABLE, error=e), Level.WARNING)
        return None


def _bind_approved_head(ctx: dict, subject: Mapping[str, Any]) -> None:
    """Record the PR number and head a run gate was approved for, so ``pr_merge`` merges exactly that head (#620)."""
    head = str(subject.get("head_sha") or "").strip()
    number = _eng()._gate_pr_number(ctx, subject.get("pr"))
    if head and number.isdigit():
        ctx[APPROVED_HEAD_CTX] = head
        ctx[APPROVED_HEAD_NUMBER_CTX] = number
    else:
        ctx.pop(APPROVED_HEAD_CTX, None)
        ctx.pop(APPROVED_HEAD_NUMBER_CTX, None)


def _apply_reused_approval(rn: _Run, req: DecisionRequest, approval: ApprovalRequest) -> None:
    """Pass a gate on a retry with its earlier approval (no pause and no new decision request, #745).

    The head bound is the current gate's head (reached through the run's update-branch edges, ADR 0104/0105),
    not the earlier request's pre-update head."""
    head = approval.head_sha or str(req.subject.get("head_sha") or "")
    _eng()._bind_approved_head(rn.ctx, {"head_sha": head, "pr": approval.pr or req.subject.get("pr") or ""})
    rn.ctx.update(run_vars(req))
    rn.emit(_t(_MSG_DECISION_RECEIVED, id=req.id, status=req.status, by=req.decided_by or "-"))
    rn.emit(_t("engine.gate_approval_reused", id=req.id, by=req.decided_by or "-"))
    rn.record["approved_by"] = req.decided_by
    if req.note:
        nonce = _eng()._gate_nonce(rn)
        rn.ctx[GATE_DECISIONS_CTX] = (*rn.ctx.get(GATE_DECISIONS_CTX, ()), HumanAnswer(req, nonce))


def _gate_request(
    rn: _Run, approval: ApprovalRequest, *, step_index: int | None, when: Mapping[str, Any] | None
) -> ApprovalRequest:
    """A run gate as a ``step_run`` decision request (ADR 0078, "Stage 2: ``step_run``"): the request holds what is
    decided, the run's approval record only the reference. Not for a run that already waits on a request (a step's
    own ``git_push``/``human_input``, a re-pause) or an escalation. A request that cannot be made fails the run (raises): a gate never opens because its request failed."""
    if approval.decision_request or approval.reason not in step_run.GATE_REASONS:
        return approval
    subject = _eng()._gate_subject(rn, approval, step_index=step_index, when=when)
    subject.update(_gate_merge_fields(rn, approval, step_index=step_index))
    if snapshot := _eng()._gate_head_checks(rn, approval, step_index=step_index):
        subject["head_checks"] = snapshot
    req = step_run.create_for_gate(rn.project, subject)
    return step_run.reference(req)


def _approve_hint(rn: _Run, sname: str) -> str:
    return _t("engine.waiting_for_approval_fabrikant_approve", sname=sname, v2=rn.project, v3=rn.run_id)


def _tier_gate(rn: _Run, loop: dict) -> dict | None:
    """Tier gate: T2+ never ends without approval (synthetic step, resumable).

    Returns the paused record, or None if no gate is needed (or its rejection ended the run)."""
    pol = tier_policy(loop.get("tier"))
    gate_satisfied = rn.record.get("waiting_step") == step_run.TIER_STEP and rn.record.get("resumed")
    if gate_satisfied:
        grant = _eng()._grant_decision(rn, step_run.TIER_STEP, resumed=True)
        if grant is not _Grant.GO:
            return _eng()._not_granted(rn, step_run.TIER_STEP, grant)
    # Only a static `approval: true` replaces the tier gate — an
    # `approval_when` may remain unmet (ADR 0017).
    if not pol["requires_approval"] or gate_satisfied or any(s.get("approval") for s in loop["steps"]):
        return None
    approval = _eng()._approval_context(rn.spec, rn.trigger, reason="tier", tier=pol["tier"], run_ctx=rn.ctx)
    approval = _eng()._resolve_gate_head(rn, approval)
    if (reused := _eng()._reused_gate_approval(rn, approval, step_index=None, when=None)) is not None:
        _eng()._apply_reused_approval(rn, reused, approval)
        return None
    rn.record["steps"].append(
        {
            "name": step_run.TIER_STEP,
            "type": "approval",
            "status": "waiting",
            "summary": _t("engine.tier_approval_required", v1=pol["tier"]),
        }
    )
    msg = _t("engine.tier_pause_approval_required_fabrikant", v1=pol["tier"], v2=rn.run_id, v3=rn.project)
    return _eng()._pause_for_approval(rn, step_run.TIER_STEP, approval, msg)


class _Grant(Enum):
    """What the decision a resumed run waited on lets it do at the gate: go on, keep waiting (the request is still
    pending: only the response wakes it), or end (its ``step_run`` request was not approved)."""

    GO = "go"
    WAIT = "wait"
    END = "end"


def _grant_decision(rn: _Run, sname: str, *, resumed: bool) -> _Grant:
    """Hand the resumed step the decision request its run waited on (ADR proposal 0078, decision 6).

    Only the engine sets it, from the run record, and only for the step the run waited at: the step gets its own
    decided request (``git_push``, ``human_input``) under ``DECISION_CTX`` (an object: run variables cannot forge
    it), and the run variables
    ``decision_*`` carry the response and the human's note to later steps and prompts. A ``step_run`` gate that was
    approved records the decider as ``approved_by`` and hands its note to the prompts (``GATE_DECISIONS_CTX``); one
    that was not ends the run (:data:`_Grant.END`). A ``step_run`` request is the engine's gate, not the step's
    request: an approved one opens the gate and the step runs as if it had never paused, without ``DECISION_CTX``
    (a ``git`` step that found one would take it as its own ``git_push`` outcome and skip its work)."""
    rn.ctx.pop(DECISION_CTX, None)
    if not resumed or rn.record.get("waiting_step") != sname:
        return _Grant.GO
    request_id = ApprovalRequest.from_dict(rn.record.get("approval")).decision_request
    if not request_id:
        return _Grant.GO
    try:
        req = decisions.get(request_id)
    except DecisionError as e:
        # Fail closed: an unreadable decision never opens the gate; the run waits again (and is woken again).
        rn.emit(_t(_MSG_DECISION_UNREADABLE, id=request_id, error=e), Level.WARNING)
        return _Grant.WAIT
    if req.is_open:
        return _Grant.WAIT
    rn.ctx.update(run_vars(req))
    rn.emit(_t(_MSG_DECISION_RECEIVED, id=req.id, status=req.status, by=req.decided_by or "-"))
    if step_run.ends_run(req):
        rn.ctx[DECISION_CTX] = req  # _not_granted reports who decided
        return _Grant.END
    if req.kind == step_run.KIND:
        _eng()._bind_approved_head(rn.ctx, req.subject)
        rn.record["approved_by"] = req.decided_by
        if req.note:
            nonce = _eng()._gate_nonce(rn)
            rn.ctx[GATE_DECISIONS_CTX] = (*rn.ctx.get(GATE_DECISIONS_CTX, ()), HumanAnswer(req, nonce))
        return _Grant.GO
    rn.ctx[DECISION_CTX] = req
    return _Grant.GO


def _not_granted(rn: _Run, sname: str, grant: _Grant) -> dict | None:
    """The resumed run may not pass the gate ``sname``: it waits again (the request is still pending), or it ends
    ``rejected`` (its ``step_run`` request was rejected, withdrawn or went stale). Returns the paused record, or
    ``None`` with the final status set (like :func:`_run_steps`)."""
    approval = ApprovalRequest.from_dict(rn.record.get("approval"))
    if grant is _Grant.WAIT:
        return _eng()._pause_for_approval(
            rn, sname, approval, _t("engine.decision_still_pending", id=approval.decision_request)
        )
    req = rn.ctx.get(DECISION_CTX)
    by = req.decided_by if isinstance(req, DecisionRequest) else None
    rn.record["status"] = RunStatus.REJECTED.value
    rn.record["rejected_by"] = by
    if isinstance(req, DecisionRequest) and req.status is DecisionStatus.STALE:
        rn.emit(_eng()._stale_line(req))
    else:
        rn.emit(_t("engine.gate_rejected", step=sname, id=approval.decision_request, by=by or "-"))
    return None


def _gate_nonce(rn: _Run) -> str:
    """The run's nonce of this start or resume (shared by every trusted block it gets): the human answer's, if any."""
    answer = rn.ctx.get(HUMAN_ANSWER_CTX)
    if isinstance(answer, HumanAnswer):
        return answer.nonce
    given = rn.ctx.get(GATE_DECISIONS_CTX) or ()
    return given[0].nonce if given else secrets.token_hex(8)


#: Trigger variables that name the item a run works on, with the item type of a ``human_input`` request and the
#: trigger type whose ``repo`` the item belongs to.
_ITEM_VARS = (("pr_number", "pr", "on_pr"), ("issue_number", "issue", "on_issue"))


def _grant_human_answer(rn: _Run) -> None:
    """Hand a run on an item the human's latest answer about it (ADR 0078, "Stage 2: ``human_input``").

    A run is on an item when its trigger names it (``pr_number``, ``issue_number``); the item's repository is its
    trigger's (the loop's ``on_pr``/``on_issue`` ``repo``, else the project's ``github``). If the item's newest
    ``human_input`` request was answered, the run gets it as a trusted value: the request object under
    ``HUMAN_ANSWER_CTX`` with a fresh nonce (agent and LLM prompts render it as a ``<human_decision>`` block) and the ``decision_*`` run
    variables (stage-1 aliases; a decision the run waits on later replaces them). Read from the store on every start
    and resume; best effort — if the lookup fails, the run goes on without it. Every
    ``decision_*`` variable is cleared first: on a resume the record's values may be stale (the answer was replaced
    meanwhile), and the step a run waited at gets its own decision again from ``_grant_decision``."""
    from .decisions import human_input

    rn.ctx.pop(HUMAN_ANSWER_CTX, None)
    for name in [k for k in rn.ctx if k.startswith(DECISION_VAR_PREFIX)]:  # stale ones from the record (resume)
        del rn.ctx[name]
    for var, item_type, trigger_type in _ITEM_VARS:
        number = str(rn.ctx.get(var) or "").strip()
        repo = retry_chains.trigger_repo(rn.spec, str(rn.ctx.get("loop") or ""), trigger_type)
        if not number.isdigit() or not repo:
            continue
        try:
            req = human_input.latest_answer(rn.project, repo, item_type, int(number))
        except Exception as e:  # noqa: BLE001 — the answer is context: a failed lookup does not fail the run
            rn.emit(_t("engine.human_answer_unreadable", error=e), Level.WARNING)
            return
        if req is not None:
            rn.ctx[HUMAN_ANSWER_CTX] = HumanAnswer(req, secrets.token_hex(8))
            rn.ctx.update(run_vars(req))
            rn.emit(_t("engine.human_answer_received", id=req.id, by=req.decided_by or "-"))
            return


def _grant_earlier_rejection(rn: _Run) -> None:
    """Hand the run the rejection of an earlier attempt at the same work (ADR 0078, "Stage 2: ``step_run``", 4): the
    newest ``step_run`` decision of its loop and trigger key from before it started, if it was a rejection. The run
    gets it under ``GATE_DECISIONS_CTX`` (prompts render it as a ``<human_decision>`` block) and, unless the run's
    ``human_input`` answer is newer, as the ``decision_*`` run variables. Read from the store on every start and
    resume (the cut-off is the run's start, so it stays the same); best effort, like :func:`_grant_human_answer`."""
    rn.ctx.pop(GATE_DECISIONS_CTX, None)
    key, started = str(rn.record.get("trigger_key") or ""), str(rn.record.get("started") or "")
    if not key:
        return
    try:
        req = step_run.earlier_rejection(
            rn.project, str(rn.record.get("loop") or ""), key, started=started, run_id=rn.run_id
        )
    except Exception as e:  # noqa: BLE001 — the decision is context: a failed lookup does not fail the run
        rn.emit(_t(_MSG_GATE_DECISION_UNREADABLE, error=e), Level.WARNING)
        return
    if req is None:
        return
    rn.ctx[GATE_DECISIONS_CTX] = (HumanAnswer(req, _eng()._gate_nonce(rn)),)
    answer = rn.ctx.get(HUMAN_ANSWER_CTX)
    if not isinstance(answer, HumanAnswer) or (answer.request.decided_at or "") < (req.decided_at or ""):
        rn.ctx.update(run_vars(req))
    rn.emit(_t("engine.gate_rejection_received", id=req.id, by=req.decided_by or "-"))
