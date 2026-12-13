"""Run engine: run_loop (gate/approval/resume), step dispatch, worker pool.

Stateless per run: all runtime data in the run record (run store, ADR 0034),
no in-memory session state. This is the P2 prerequisite (stateless workers).
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import queue
import re
import secrets
import shutil
import subprocess
import threading
import time
import traceback
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from typing import Any

from . import (
    agent_state,
    checkpoint,
    config,
    connections,
    hosting,
    pause,
    pushtarget,
    retry_chains,
    run_lease,
    runartifacts,
    sandbox,
    slack,
)
from .approval import ApprovalRequest
from .backends import agent_backend_name
from .context import _PLACEHOLDER_RE, _cap, _cond_matches, _substitute, tier_policy
from .decisions import service as decisions
from .decisions import step_run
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
from .excerpt import failure_excerpt
from .failures import Failure, FailureKind, SetupError, classify_exception, failed, from_result, run_failure
from .gitops import (
    WorktreeLease,
    _worktree_sync_check,
    cleanup_run_worktree,
    ensure_worktree,
    project_github,
    run_worktree_path,
)
from .i18n import t as _t
from .issue_context import fill_manual_issue_vars
from .launcher import LauncherStatus, RunLauncher, create_launcher
from .pushpolicy import PushPolicy
from .runmodel import FAILED_RUN_STATUSES, TERMINAL_RUN_STATUSES, DecisionStatus, RunStatus, StepStatus
from .runs import (
    RunClaim,
    claim_run,
    get_run,
    lane_step_defaults,
    list_runs,
    lock_key,
    loop_lock_key,
    loop_run_triggers,
    mark_priority_waiter,
    runs_dir_for,
    uses_system_lane,
    uses_worktree,
)
from .runstore import STORE, PreconditionError, RunStoreError
from .secrets import _redact, _runtime_secrets
from .sessionlog import SessionLog
from .specs import load_projects, with_default_repo
from .steps import (
    _notify,
    _step_agent,
    _step_alert_route,
    _step_escalation,
    _step_git,
    _step_http,
    _step_human_gate,
    _step_issue,
    _step_llm,
    _step_notify,
    _step_pr,
    _step_pr_merge,
    _step_pr_review,
    _step_review,
    _step_shell,
    _step_state,
    _step_verify,
)
from .steps import registry as step_registry
from .steps.extra_context import effective_step
from .steps.notify import alert_summary


def _trigger_link(spec: dict, trigger: str, kind: str, path: str) -> str:
    """GitHub link to the trigger object (``on_<kind>:#N``, optional ``@sha``) if the repo is known."""
    m = re.match(rf"on_{kind}:#(\d+)", trigger or "")
    repo = spec.get("github")
    if not m or not repo:
        return ""
    return f"https://github.com/{repo}/{path}/{m.group(1)}"


def _issue_link(spec: dict, trigger: str) -> str:
    """GitHub link to the trigger issue (on_issue:#N), if the repo is known.

    Only for on_issue triggers; otherwise empty (no issue context). The link gives
    the approver/debugging a direct path to the origin of the run."""
    return _trigger_link(spec, trigger, "issue", "issues")


def _pr_link(spec: dict, trigger: str, run_ctx: dict | None) -> str:
    """Link to the run's PR: `pr_url` from the run variables (on_pr scheduler,
    pr step), otherwise from the on_pr trigger + spec repo (older runs without `pr_url`)."""
    url = str((run_ctx or {}).get("pr_url") or "")
    return url or _trigger_link(spec, trigger, "pr", "pull")


def _format_permissions(perms: list[dict | str] | None) -> list[str]:
    """Permission rules (step.permissions) as a readable list, e.g. 'edit * → allow'.

    Shows the approver WHICH permissions the agent step gets (containment)."""
    out = []
    for p in perms or []:
        if isinstance(p, dict):
            out.append(f"{p.get('permission', '?')} {p.get('pattern', '*')} → {p.get('action', '?')}")
        else:
            out.append(str(p))
    return out


def _as_list(v: str | list[str] | tuple[str, ...] | None) -> list[str]:
    """Spec value as a list (``labels: x`` and ``labels: [x, y]`` are both allowed)."""
    if v in (None, ""):
        return []
    return list(v) if isinstance(v, (list, tuple)) else [v]


def _issue_intent(step: dict) -> str:
    """Issue step concretely: number + label diff, so the approver sees what changes
    (e.g. ``Issue #42: +ready for development −needs approval``)."""
    head = f"Issue #{step['number']}" if step.get("number") else f"Issue {step.get('repo', '')}"
    action = step.get("action", "")
    if action != "label":
        return f"{head}: {action}"
    diff = [f"+{lbl}" for lbl in _as_list(step.get("labels"))]
    diff += [f"−{lbl}" for lbl in _as_list(step.get("remove_labels"))]
    return f"{head}: {' '.join(diff) or 'labels unchanged'}"


def _step_intent(step: dict, run_ctx: dict | None = None) -> str:
    """Short description of what the step will do (approval context: 'what').

    Derived deterministically from the spec — no LLM, no untrusted content.
    With run_ctx, {variables} (e.g. {issue_number}, {label}) are resolved to the
    runtime values so the approver sees the actual command.
    Unknown placeholders stay unchanged (safe: no crash, no wrong value)."""
    t = step.get("type")
    if t == "shell":
        cmd = " ".join(str(step.get("cmd", "")).split())
        intent = f"Shell-Befehl: {cmd}"
    elif t == "agent":
        with contextlib.suppress(connections.InvalidConnection):
            step = connections.apply_to_step(step, with_secret=False)  # display only: no decrypting
        backend = agent_backend_name(step)
        model = (step.get("model") or os.environ.get("FABRIKANT_AGENT_MODEL", "")).strip()
        bits = [f"Agent-Backend: {backend or '(unset)'}"]
        if model:
            bits.append(f"model: {model}")
        intent = " · ".join(bits)
    elif t == "git":
        parts = []
        if step.get("fetch"):
            parts.append("fetch")
        if step.get("branch"):
            parts.append(f"branch {step['branch']}")
        if step.get("commit"):
            parts.append("commit")
        if step.get("push"):
            parts.append("push")
        intent = f"Git: {', '.join(parts) or 'no-op'}"
    elif t == "pr":
        intent = f"PR anlegen: {step.get('repo', '')} (base {step.get('base', 'main')})"
    elif t == "http":
        intent = f"HTTP {step.get('method', 'GET')} {step.get('url', '')}"
    elif t == "llm":
        intent = "LLM-Call"
    elif t == "review":
        intent = "Cross-Model-Review"
    elif t == "pr_review":
        intent = f"PR-Review (Reviewer-Identity): {step.get('repo', '')}"
    elif t == "pr_merge":
        intent = f"PR mergen ({step.get('method', 'squash')}): {step.get('repo', '')}"
    elif t == "issue":
        intent = _issue_intent(step)
    elif t == "human_gate":
        intent = _t("engine.criticality_check_human_approval_if")
    elif t == "escalation":
        intent = "Escalation to a human (ADR 0059): wait, then resume"
    elif t == "report":
        intent = f"Report: {step.get('write', '(log only)')}"
    elif t == "notify":
        intent = "Benachrichtigung"
    elif t == "state":
        intent = f"State {step.get('action', '')} {step.get('key', '')}"
    elif t == "verify":
        intent = "Verify-Checks"
    else:
        intent = f"Step-Typ: {t}"
    if run_ctx:
        intent = _substitute(intent, run_ctx)
    return intent


def _approval_context(
    spec: dict,
    trigger: str,
    *,
    reason: str,
    step: dict | None = None,
    tier: int | None = None,
    run_ctx: dict | None = None,
    condition: str = "",
) -> ApprovalRequest:
    """Approval request: what happens, why, which permissions, which issue/PR.

    Written into the run record (record['approval']) and shown in log/UI/chat
    so the approver knows WHAT is approved and WHY
    (which step, which agent permissions, which triggering issue, which PR, which tier).
    run_ctx resolves {variables} in the 'what' text (e.g. {issue_number} → 42).
    The optional step field `approval_reason` (template, e.g. "{reasoning}" from
    a previous llm step) provides the domain rationale ('why')."""
    pr = _pr_link(spec, trigger, run_ctx)
    req = ApprovalRequest(
        reason=reason,
        condition=condition,
        issue=_issue_link(spec, trigger),
        pr=pr,
        pr_title=str((run_ctx or {}).get("pr_title") or "") if pr else "",
    )
    if step is not None:
        req = replace(
            req,
            step=step.get("name", ""),
            why=_approval_reason(step, run_ctx),
            what=_step_intent(step, run_ctx),
            permissions=_format_permissions(step.get("permissions")),
        )
    if tier is not None:
        req = replace(req, tier=tier, what=_t("approval.tier_what", tier=tier))
    return req


def _approval_condition(step: dict, ctx: dict) -> str | None:
    """Whether the step pauses BEFORE its execution — and why.

    None → no gate. "" → static `approval: true`. Otherwise the satisfied
    condition from `approval_when` (ADR 0017), e.g. "label = close":
    `approval_when: {var: value | [values]}` pauses only if EVERY variable
    (AND) has one of the values (OR). Missing variable → no match."""
    if step.get("approval"):
        return ""
    cond = step.get("approval_when")
    if not cond:
        return None
    if not _cond_matches(cond, ctx):
        return None
    return ", ".join(f"{var} = {ctx[var]}" for var in cond)


def _approval_reason(step: dict, run_ctx: dict | None) -> str:
    """The step's `approval_reason` with resolved {variables}; "" if not set.

    If a referenced variable is missing in the run, the result is "" instead of a raw
    "{reasoning}" in the approval context."""
    tmpl = step.get("approval_reason")
    run_ctx = run_ctx or {}
    if not isinstance(tmpl, str) or any(v not in run_ctx for v in _PLACEHOLDER_RE.findall(tmpl)):
        return ""
    return _cap(_substitute(tmpl, run_ctx).strip())


def _emit_approval(emit, approval: ApprovalRequest) -> None:
    """Write the approval context to the run log (more context than just the step name)."""
    for line in approval.lines():
        emit(f"  {line}")


def _persist_vars(record: dict, ctx: dict) -> None:
    """Persist run variables into the record (`record['vars']`).

    Resume is stateless: after an approval pause the in-memory ctx is gone,
    the record is the ONLY source for {variables} ({issue_number}, {label},
    LLM outputs, …). Only JSON-serializable values land in the record; `log`
    (SessionLog) thereby drops out. `last_agent_output` is capped so
    the record stays small (only consumer: review step)."""
    from .runs import CLAIM_KEY_VAR

    claim_key = (record.get("vars") or {}).get(CLAIM_KEY_VAR)
    record["vars"] = {
        k: (_cap(str(v)) if k == "last_agent_output" else v)
        for k, v in ctx.items()
        # `checkpoint*` are engine-only (a recovered checkpoint): a stale value in the record
        # must not override a later git step's start point on resume.
        if isinstance(v, (str, int, float, bool)) and k not in checkpoint.ENGINE_ONLY_VARS
    }
    if claim_key is not None:
        record["vars"][CLAIM_KEY_VAR] = claim_key


@dataclass
class _Run:
    """Runtime bundle of a run_loop call (record, log, emit, paths)."""

    spec: dict
    project: str
    trigger: str
    run_id: str
    run_dir: Path
    record: dict
    log: SessionLog
    emit: Callable[[str], None]
    ctx: dict = field(default_factory=dict)
    worktree: bool = True  # False: scratch workdir instead of run worktree (ADR 0020)
    base: Path | None = None  # Workdir des Runs, sobald angelegt
    state_snapshot: dict = field(default_factory=dict)  # agent state snapshot at start (ADR 0028)
    aborted_by: int | None = None  # Index of the step that aborted the run (ADR 0035)
    abort_failure: Failure | None = None  # Class of a run abort outside the steps
    lease: WorktreeLease | None = None  # heartbeat of the worktree lease while the run is alive (ADR 0028)
    checkpoints: bool = False  # durable checkpoints (ADR 0082): a repo worktree run of a loop that produces changes
    checkpoint_source: checkpoint.Checkpoint | None = None  # the recovered checkpoint, until this run's replaces it


# Fields of a step result that are copied into the step's run-record entry (tracing building
# blocks, e.g. LLM usage for cost exporters). The run store must accept every one of them.
STEP_RESULT_FIELDS = ("usage", "verify", "review", "verdict")

# record["status"] on gate abort, per step outcome
_ABORT_STATUS = {"fail": "fail", "timeout": "fail", "error": "error"}
# Step status for steps behind a `done` step (run ended successfully early).
STEP_SKIPPED = StepStatus.SKIPPED.value
# Step results that make a run `fail` when the step had `gate: false` (skipped steps behind `done` do not).
_FAILED_STEP_STATUSES = frozenset({StepStatus.FAIL, StepStatus.TIMEOUT, StepStatus.ERROR})


def _persist(project: str, run_id: str, record: dict) -> None:
    """Write the run record of a running run via the store (checkpoint, pause, end).

    Precondition: on-disk status ``running`` (compare-and-set) and allowed transition per
    ``RUN_TRANSITIONS``. If a reaper/stale check has meanwhile ended the run, the
    store raises :class:`PreconditionError` — the engine does not overwrite its result."""
    STORE.write(project, run_id, record, expect=RunStatus.RUNNING)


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
    approval = _gate_request(rn, approval, step_index=step_index, when=when)
    record = rn.record
    record["status"] = "needs_approval"
    record["waiting_step"] = waiting_step
    record["approval"] = approval.to_dict()
    _persist_vars(record, rn.ctx)
    try:
        _persist(rn.project, rn.run_id, record)
    except Exception:
        if approval.decision_request and not shown.decision_request:
            _withdraw_orphan(rn, approval.decision_request)
        raise
    rn.log.event("approval", step_name=waiting_step)
    rn.emit(message)
    _emit_approval(rn.emit, shown)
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
        rn.emit(_t("engine.gate_request_orphan_failed", id=request_id, error=e))


#: The waker of this process (:func:`set_decision_waker`): the server's resumes in a worker, the CLI's in-process.
_decision_waker: decisions.Waker | None = None


def set_decision_waker(wake: decisions.Waker | None) -> None:
    """Register how this process wakes a run whose decision request is decided (the server:
    ``chat.wake_waiting_run``; the CLI: its synchronous waker). Used by :func:`_wake_if_decided`."""
    global _decision_waker
    _decision_waker = wake


def _wake_if_decided(rn: _Run, paused: dict) -> None:
    """After a pause is written (and the workdir lease released): the request the run now waits on may have been
    decided before the pause was on disk — its response then found no waiting run and woke nothing. Re-read it and,
    if it has its final outcome, wake the run with the registered waker. Resuming and ending are compare-and-set, so
    a run woken by the response as well is still woken once. An ``approved`` request is still being applied: whoever
    settles it wakes the run."""
    request_id = waiting_on(paused)
    if not request_id or _decision_waker is None:
        return
    try:
        req = decisions.get(request_id)
    except DecisionError as e:
        rn.emit(_t("engine.decision_unreadable", id=request_id, error=e))
        return
    if req.is_open or req.status is DecisionStatus.APPROVED:
        return
    rn.emit(_t("engine.decided_while_pausing", id=req.id, status=req.status))
    try:
        _decision_waker(req)
    except Exception as e:  # noqa: BLE001 — the run stays needs_approval; "Resume" or a restart wakes it
        rn.emit(_t("engine.wake_failed", id=req.id, error=e))


def _gate_request(
    rn: _Run, approval: ApprovalRequest, *, step_index: int | None, when: Mapping[str, Any] | None
) -> ApprovalRequest:
    """A run gate as a ``step_run`` decision request (ADR 0078, "Stage 2: ``step_run``"): the request holds what is
    decided, the run's approval record only the reference. Not for a run that already waits on a request (a step's
    own ``git_push``/``human_input``, a re-pause) or an escalation. A request that cannot be made fails the run (raises): a gate never opens because its request failed."""
    if approval.decision_request or approval.reason not in step_run.GATE_REASONS:
        return approval
    subject = step_run.subject_for(
        approval,
        run_id=rn.run_id,
        loop=str(rn.record.get("loop") or ""),
        step_index=step_index,
        trigger=rn.trigger,
        trigger_key=str(rn.record.get("trigger_key") or ""),
        when=when,
        values={var: rn.ctx.get(var, "") for var in when} if when else None,
    )
    req = step_run.create_for_gate(rn.project, subject)
    return step_run.reference(req)


def _approve_hint(rn: _Run, sname: str) -> str:
    return _t("engine.waiting_for_approval_fabrikant_approve", sname=sname, v2=rn.project, v3=rn.run_id)


def _init_record(
    spec: dict,
    project_name: str,
    loop: dict,
    loop_name: str,
    trigger: str,
    note: str,
    resume_id,
    run_id,
    run_dir,
    actor: str | None = None,
    attempt: int = 0,
    retry_of: str = "",
    chain_key: str = "",
    replay_of: str = "",
    initial_vars: dict | None = None,
) -> tuple[dict, str, int]:
    """Load the record (resume) or create a new one; returns (record, run_id, start_i).

    ``attempt``/``retry_of``/``trigger_key`` (ADR 0036) are set only on new
    records; a resume already carries the values of the original run.
    ``trigger_key`` is the canonical chain key: for retry attempts the key of
    the claiming chain (``chain_key``), otherwise computed from the trigger string
    — the run end books the chain via the record field, not via the (meanwhile
    changed) spec.
    ``replay_of`` (ADR 0061) links a replay run to the original."""
    start_i = 0
    if resume_id:
        record = get_run(resume_id, project_name)
        if not record:
            raise RuntimeError(_t("engine.resume_run_not_found", resume_id=resume_id))
        if record["status"] != "needs_approval":
            raise RuntimeError(_t("engine.resume_run_is_not_needs", v1=record["id"], v2=record["status"]))
        run_id = record["id"]
        record.setdefault("started_by", None)
        record.setdefault("approved_by", None)
        record.setdefault("rejected_by", None)
        record["status"] = "running"
        record["resumed"] = True
        start_i = _resume_point(record["steps"])
        if record.get("waiting_step") == step_run.TIER_STEP:
            start_i = len(loop["steps"])  # synthetic tier gate: skip all real steps
    else:
        run_id = run_id or f"{config.now_id()}-{loop_name}"
        spec_hash = ""
        with contextlib.suppress(Exception):
            spec_hash = hashlib.sha256(Path(spec["_path"]).read_bytes()).hexdigest()[:12]
        record = {
            "id": run_id,
            "project": project_name,
            "loop": loop_name,
            "trigger": trigger,
            "note": note,
            "spec_hash": spec_hash,
            "started": config.utcnow().isoformat(),
            "status": "running",
            "steps": [],
            "started_by": actor,
            "approved_by": None,
            "rejected_by": None,
            "attempt": attempt,
            "retry_of": retry_of,
            "replay_of": replay_of,
            "trigger_key": chain_key or retry_chains.trigger_key(spec, loop_name, trigger) or "",
        }
        if initial_vars:
            # The start variables are part of the record from the start (not only at the first
            # persist): a run that dies before it ends — a pod death — still carries its issue
            # number, which is what the durable checkpoint (:mod:`fabrikant.checkpoint`) matches
            # a retried run against.
            # Engine-only keys (`decision_*`, `checkpoint*`) never come from a caller (see _build_ctx).
            record["vars"] = {
                k: str(v)
                for k, v in initial_vars.items()
                if not k.startswith(DECISION_VAR_PREFIX) and k not in checkpoint.ENGINE_ONLY_VARS
            }
    # New: the file may be missing or a queued placeholder (which the start overwrites);
    # resume: on-disk status must be needs_approval (compare-and-set → exactly one resume
    # wins, a concurrent reject rules it out).
    if resume_id:
        STORE.write(project_name, run_id, record, expect=RunStatus.NEEDS_APPROVAL)
    else:
        STORE.write(project_name, run_id, record, allow_missing=True)
    return record, run_id, start_i


def _resume_point(steps: list[dict]) -> int:
    """Index of the step a ``needs_approval`` run paused at: the one recorded ``waiting``.

    The steps before it ran (passed, or failed with ``gate: false``) and are not executed again. A record
    without a ``waiting`` step (written before the pause recorded one) resumes at its first step that did not
    pass, as before."""
    for i, s in enumerate(steps):
        if s.get("status") == StepStatus.WAITING:
            return i
    return next((i for i, s in enumerate(steps) if s.get("status") != StepStatus.PASS), 0)


def _build_ctx(rn: _Run, loop_name: str, note: str, resume: bool, initial_vars: dict | None) -> dict:
    """Variablen-Kontext aufbauen (Worktree, Resume-Vars, Env, Trigger-Vars)."""
    spec = rn.spec
    recovered: checkpoint.Recovery | None = None
    if rn.worktree:
        if spec.get("repo"):
            # Lease before the worktree: a foreign cleanup never sees it without a lease (ADR 0028)
            rn.lease = WorktreeLease(run_worktree_path(rn.project, rn.run_id))
            rn.lease.start()
        base = ensure_worktree(spec, rn.run_id)
        rn.base = base
        if spec.get("repo"):
            rn.checkpoints = _produces_changes(spec, loop_name)
            # Durable checkpoint: a fresh run for an issue a failed run already worked on
            # starts from that run's archived worktree state, not from scratch. Never on
            # resume: the existing worktree (pre-approval work) stays untouched.
            if not resume:
                recovered = _recover_checkpoint(rn, loop_name, initial_vars)
                if recovered is not None:
                    _save_checkpoint(rn)  # this run holds the recovered work now; the source's is deleted
            rn.state_snapshot = agent_state.seed(rn.project, base)
    else:
        # ADR 0020: no worktree → empty run workdir, no project lock.
        base = config.SCRATCH_DIR / rn.run_id
        if base.exists():
            cleanup_error = _cleanup_scratch(rn.run_id, rn.emit)
            if cleanup_error:
                rn.record["scratch_cleanup_error"] = cleanup_error
                rn.log.event("warning", data={"message": cleanup_error})
        base.mkdir(parents=True, exist_ok=True)
        rn.base = base
    # Resume: run variables from the record as base (stateless — the
    # in-memory ctx from before the pause is gone). Freshly derived values
    # (base keys, env, workdir, branch, head) deliberately win over it.
    # `checkpoint*` are engine-only (a recovered checkpoint): never from the record — a stale
    # value must not override a later git step's start point.
    ctx: dict = (
        {k: str(v) for k, v in (rn.record.get("vars") or {}).items() if k not in checkpoint.ENGINE_ONLY_VARS}
        if resume
        else {}
    )
    rn.ctx = ctx  # bind early: the final record write persists ctx even on errors
    ctx.update(
        {
            "project": rn.project,
            "root": spec["root"],
            "spec_path": spec.get("_path", ""),  # Base for spec-relative paths (prompt_file, ADR 0047)
            "workdir": str(base),
            "loop": loop_name,
            "trigger": rn.trigger,
            "note": note,
            "run_id": rn.run_id,
            # Installation home. An installed wheel has no helper scripts here (see `fabrikant_scripts`).
            "fabrikant_home": str(config.FABRIKANT_HOME),
            # Packaged helper scripts (e.g. pr-status.py): specs and prompts of other projects call them
            # from their own worktree, in a checkout as well as with an installed wheel.
            "fabrikant_scripts": str(config.SCRIPTS_DIR),
            "log": rn.log,
        }
    )
    ctx.update({k: str(v) for k, v in (spec.get("env") or {}).items()})
    for v in (spec.get("env") or {}).values():  # Register spec env values for masking
        sv = str(v).strip()
        if sv and len(sv) >= 8 and sv not in _runtime_secrets:
            _runtime_secrets.append(sv)
    ctx["root"] = str(spec["root"])
    if initial_vars:
        # `decision_*` are set by the engine only, from the store (_grant_decision, _grant_human_answer): a caller's
        # start variables (manual, API, MCP, a queued run) cannot forge them. `checkpoint*` are engine-only too (a
        # recovered checkpoint): a caller must not pick the start commit.
        ctx.update(
            {
                k: str(v)
                for k, v in initial_vars.items()
                if not k.startswith(DECISION_VAR_PREFIX) and k not in checkpoint.ENGINE_ONLY_VARS
            }
        )
    if not resume:
        fill_manual_issue_vars(ctx, spec, (spec.get("loops") or {}).get(loop_name) or {}, rn.trigger, rn.emit)
    if recovered is not None:
        # Set by the engine only (the recovered checkpoint): never from start variables. The first git step that
        # starts a work branch consumes them (checkpoint.consume).
        ctx.update(recovered.ctx_vars())
    if spec.get("repo") and rn.worktree:
        info = _worktree_sync_check(base, spec["repo"]["branch"])
        ctx["branch"] = info["branch"]
        ctx["head"] = info["head"]
        rn.emit(f"worktree: {base} @ {info['branch']} ({info['head'][:10]})")
    else:
        ctx["branch"] = "-"
        rn.emit(f"workdir: {base}")
    return ctx


def _produces_changes(spec: dict, loop_name: str) -> bool:
    """Whether runs of ``loop_name`` take part in durable checkpoints (ADR 0082): the loop has a pushing step
    (:func:`fabrikant.pushtarget.pushing_steps`). A read-only loop (review, scan) has no work of its own to lose."""
    return bool(pushtarget.pushing_steps((spec.get("loops") or {}).get(loop_name) or {}))


def _recover_checkpoint(rn: _Run, loop_name: str, initial_vars: dict | None) -> checkpoint.Recovery | None:
    """The recovered worktree state of the last failed (or killed) run for this issue; ``None`` = start fresh.

    Durable checkpoint (ADR 0082, best effort): every step's worktree state goes to the run-artifact store, and the
    run record names the store and the commit — a fresh run for the same project/loop/issue resumes from the last
    one. A discarded checkpoint (protected paths, secret scan, sha mismatch, conflict, …) is logged as a warning, and
    the run starts from scratch.

    A replay / golden eval (``replay_of`` set, ADR 0061/0065/0068) never recovers: its pinned inputs re-execute from
    the original base, and a recovered checkpoint would break the replay's input determinism and the golden
    baselines."""
    if not rn.checkpoints or rn.record.get("replay_of"):
        return None  # read-only loop; replay / eval: pinned inputs start from the original base, not a checkpoint
    issue = str((initial_vars or {}).get("issue_number") or "")
    if not issue or rn.base is None:
        return None
    restore = checkpoint.restore_previous(rn.project, loop_name, issue, rn.base, PushPolicy.from_spec(rn.spec))
    source = restore.source
    if restore.recovery is not None and source is not None:
        rn.checkpoint_source = source
        rn.emit(_t("engine.checkpoint_recovered", run_id=source.run_id, sha=restore.recovery.sha[:10]))
    elif restore.discarded is not None and source is not None:
        rn.emit(_t("engine.checkpoint_discarded", run_id=source.run_id, reason=restore.discarded))
    return restore.recovery


def _save_checkpoint(rn: _Run) -> checkpoint.SaveResult | None:
    """The run's worktree state as its checkpoint in the run-artifact store (ADR 0082); ``None``: not applicable.

    After every step (and at a failed run's end, before the cleanup): a pod death bypasses the end of the run, so this
    is what a killed run leaves behind — at most the in-flight step is lost. A stored checkpoint is recorded on the
    run record at once (store + sha: what a retry reads and accepts); the first one after a recovery deletes the
    source run's checkpoint — the work is in a store at every moment. A checkpoint that cannot be stored is logged as
    a warning; best effort: it never fails the run."""
    if not rn.checkpoints or rn.base is None:
        return None
    previous = str(rn.record.get(checkpoint.STORE_FIELD) or "")
    try:
        store = runartifacts.configured_store()
        result = checkpoint.save(rn.base, rn.project, rn.run_id, store, str(rn.record.get(checkpoint.SHA_FIELD) or ""))
        if result.saved:
            fields = {checkpoint.STORE_FIELD: store.name.value, checkpoint.SHA_FIELD: result.sha}
            STORE.update_fields(rn.project, rn.run_id, fields)
            rn.record.update(fields)
    except Exception as e:  # noqa: BLE001 - best effort: the checkpoint must never fail the run
        rn.emit(_t("engine.checkpoint_failed", e=e))
        return None
    if result.saved:
        rn.emit(_t("engine.checkpoint_saved", sha=result.sha[:10], store=store.name.value))
        if previous and previous != store.name.value:  # the operator switched the store mid-run: no orphan behind
            checkpoint.drop(rn.project, rn.run_id, previous)
        _drop_source_checkpoint(rn)
    elif result.outcome.notable:
        rn.emit(_t("engine.checkpoint_not_saved", outcome=result.outcome, detail=result.detail))
    return result


#: The run-record fields of a deleted checkpoint.
_CHECKPOINT_CLEARED = {checkpoint.STORE_FIELD: "", checkpoint.SHA_FIELD: ""}


def _drop_run_checkpoint(project: str, run_id: str, store: str, emit: Callable[[str], None]) -> bool:
    """Delete run ``run_id``'s checkpoint from ``store`` and clear it on its record; whether it did (best effort;
    logged)."""
    if not store or not checkpoint.drop(project, run_id, store):
        return False
    try:
        STORE.update_fields(project, run_id, _CHECKPOINT_CLEARED)
    except RunStoreError as e:
        emit(_t("engine.checkpoint_failed", e=e))
        return False
    emit(_t("engine.checkpoint_dropped", run_id=run_id, store=store))
    return True


def _drop_checkpoint(rn: _Run, run_id: str, store: str) -> None:
    """:func:`_drop_run_checkpoint` from a running run (its own record copy follows)."""
    if _drop_run_checkpoint(rn.project, run_id, store, rn.emit) and run_id == rn.run_id:
        rn.record.update(_CHECKPOINT_CLEARED)


def _drop_source_checkpoint(rn: _Run) -> None:
    """Delete the checkpoint this run recovered from (once): this run carries the work on."""
    source, rn.checkpoint_source = rn.checkpoint_source, None
    if source is not None:
        _drop_checkpoint(rn, source.run_id, source.store)


def _end_checkpoint(rn: _Run, status: str) -> None:
    """The checkpoint side of a run's end, before the workdir cleanup (ADR 0082).

    Failed: the final checkpoint — a retried run for the same issue resumes from it. Finished otherwise (``pass``,
    ``rejected``): the run's own checkpoint and the one it recovered from are deleted — the work is on its branch, or
    a human turned it down (minimal retention; the full policy is #493)."""
    if not rn.checkpoints or rn.base is None:
        return
    if status in FAILED_RUN_STATUSES:
        _save_checkpoint(rn)
    elif status in TERMINAL_RUN_STATUSES:
        _drop_source_checkpoint(rn)
        _drop_checkpoint(rn, rn.run_id, str(rn.record.get(checkpoint.STORE_FIELD) or ""))


def _cleanup_scratch(run_id: str, emit: Callable[[str], None]) -> str | None:
    """Remove the scratch workdir and report a cleanup error as run log."""

    path = config.SCRATCH_DIR / run_id
    try:
        shutil.rmtree(path)
    except FileNotFoundError:
        return None
    except OSError as e:
        message = f"⚠ Scratch-Cleanup fehlgeschlagen: {path}: {e}"
        emit(message)
        return message
    return None


def _merge_agent_state(rn: _Run) -> str | None:
    """Merge the run's agent state into the shared state; error as message (ADR 0028)."""
    if not rn.spec.get("repo") or rn.base is None:
        return None
    try:
        agent_state.merge_back(rn.project, rn.base, rn.state_snapshot)
    except (OSError, ValueError) as e:
        message = f"⚠ Agent-State-Merge fehlgeschlagen: {e}"
        rn.emit(message)
        return message
    return None


def _cleanup_worktree(project: str, run_id: str, emit: Callable[[str], None]) -> str | None:
    """Remove the run worktree, check success; error/remainder as message (ADR 0028)."""
    try:
        removed = cleanup_run_worktree(project, run_id)
    except (OSError, subprocess.SubprocessError) as e:
        message = f"⚠ Worktree-Cleanup fehlgeschlagen: {e}"
    else:
        if removed:
            return None
        message = _t("engine.worktree_cleanup_incomplete_still_exists", v1=run_worktree_path(project, run_id))
    emit(message)
    return message


def cleanup_rejected_run(project: str, run_id: str, emit: Callable[[str], None]) -> dict[str, str]:
    """Clean up after reject and return the cleanup error for the run record."""
    errors: dict[str, str] = {}
    scratch_error = _cleanup_scratch(run_id, emit)
    if scratch_error:
        errors["scratch_cleanup_error"] = scratch_error
    worktree_error = _cleanup_worktree(project, run_id, emit)
    if worktree_error:
        errors["worktree_cleanup_error"] = worktree_error
    return errors


def reject_run(
    project: str,
    run: dict,
    actor: str | None,
    emit: Callable[[str], None],
    *,
    decision: DecisionRequest | None = None,
    note: str = "",
) -> dict:
    """Reject a run at the approval gate: atomically set ``rejected``, clean up the workdir and delete its checkpoint
    (ADR 0082), add cleanup errors and book the retry chain (rejected attempt → dismissed, ADR 0036).

    ``decision``: the rejected ``step_run`` request the run waited on (ADR 0078); ``note``: the human's reason of a
    run gate that has no request (a pre-stage-2 record). Either is stored with the run as the ``decision_*`` variables, so
    ``decision_note`` says why. :class:`PreconditionError` if the run is no longer ``needs_approval`` (e.g. already
    resumed or ended by a concurrent wake). Returns the rejected record."""
    run_id = run["id"]
    if decision is not None:
        run["vars"] = {**(run.get("vars") or {}), **run_vars(decision)}
    elif note:
        rejected = {"decision_status": RunStatus.REJECTED.value, "decision_response": "reject", "decision_note": note}
        run["vars"] = {**(run.get("vars") or {}), **rejected}
    run = STORE.reject(project, run_id, run, actor)
    if decision is not None and decision.status is DecisionStatus.STALE:
        emit(_stale_line(decision))
    elif note or decision is not None:
        reason = decision.note if decision is not None else note
        emit(_t("engine.run_rejected_note", by=actor or "-", note=reason or "-"))
    # A run rejected while paused at a gate ends outside the run loop (no _end_checkpoint): its checkpoint goes too —
    # a human turned the work down, and find_checkpoint never recovers past a rejected run (no orphan in the store).
    if _drop_run_checkpoint(project, run_id, str(run.get(checkpoint.STORE_FIELD) or ""), emit):
        run = {**run, **_CHECKPOINT_CLEARED}
    errors = cleanup_rejected_run(project, run_id, emit)
    if errors:
        run = STORE.update_fields(project, run_id, errors)
    retry_chains.record_run_end(project, run)
    return run


def _stale_line(req: DecisionRequest) -> str:
    """The run-log line of a run that ends because the request it waited on went stale (#378)."""
    return _t("engine.run_ended_stale", id=req.id, kind=req.kind, reason=req.result or "-")


def end_rejected_gate(project: str, run: dict, req: DecisionRequest, emit: Callable[[str], None]) -> dict:
    """Wake a run whose ``step_run`` request ended without an approval (:func:`step_run.ends_run`): the run ends
    ``rejected`` at once — no run slot needed — with the decider as ``rejected_by`` and the decision as its
    ``decision_*`` variables. :class:`PreconditionError` if it no longer waits (woken already)."""
    return reject_run(project, run, req.decided_by, emit, decision=req)


def _finish_workdir(rn: _Run, *, paused: bool) -> None:
    """Run end or pause: clean up the workdir (ADR 0020/0028).

    Scratch workdir: always remove. Run worktree: merge agent state (also on
    pause), remove except on `needs_approval` (resume keeps using it).
    Merge and cleanup are handled separately; errors land in the record and
    log, the run status stays untouched. On a merge error the worktree
    is kept — it contains the unmerged state. The worktree lease is always
    released last (ADR 0028)."""
    record = rn.record
    errors: dict[str, str] = {}
    try:
        if not rn.worktree:
            errors["scratch_cleanup_error"] = _cleanup_scratch(rn.run_id, rn.emit) or ""
        else:
            errors["state_merge_error"] = _merge_agent_state(rn) or ""
            if not paused and not errors["state_merge_error"] and rn.spec.get("repo"):
                errors["worktree_cleanup_error"] = _cleanup_worktree(rn.project, rn.run_id, rn.emit) or ""
    finally:
        # Release the lease only after merge and cleanup: until then the run still works in the worktree.
        # Also on pause (protected via `needs_approval`) and on exceptions — otherwise the
        # heartbeat would keep running and the worktree would be protected until process end.
        if rn.lease is not None:
            rn.lease.release()
            rn.lease = None
    failed = {k: v for k, v in errors.items() if v}
    for key, message in failed.items():
        record[key] = message
        rn.log.event("warning", data={"message": message})
    if failed and paused:
        # Read-modify-write: apply only the cleanup fields to the current on-disk state —
        # a concurrent approve (``approved_by``/``approval_queued``) is not overwritten.
        STORE.update_fields(rn.project, rn.run_id, failed)


def _set_step_record(record: dict, i: int, new: dict) -> dict:
    """Set the step record at position i-1 (replace or append)."""
    if i - 1 < len(record["steps"]):
        record["steps"][i - 1] = new
    else:
        record["steps"].append(new)
    return new


def _step_pass(rn: _Run, step: dict, step_record: dict, i: int, res: dict, dur: float) -> None:
    """Erfolgreichen Step im Record/Log festhalten."""
    sname = step_record["name"]
    step_record.update(status="pass", duration_s=dur, summary=res.get("summary", ""))
    # Builder tracking for review steps (cross-model check, pr_review fix rounds):
    # the last agent model + backend + its output as review target.
    if step["type"] == "agent":
        usage = res.get("usage") or {}
        if usage.get("model"):
            rn.ctx["last_agent_model"] = usage["model"]
        if usage.get("provider"):
            rn.ctx["last_agent_backend"] = usage["provider"]
        # Pass on the variant (reasoning effort) like model/backend; empty = model default.
        rn.ctx["last_agent_variant"] = str(step.get("variant") or "").strip()
        rn.ctx["last_agent_output"] = res.get("output", "")
    extra = {"usage": res["usage"]} if "usage" in res else {}
    rn.log.event("step_done", step_name=sname, step_type=step["type"], status="pass", duration_s=dur, **extra)
    rn.log.checkpoint(i - 1, sname, "pass", duration_s=dur, **extra)


def _step_fail(rn: _Run, step: dict, step_record: dict, res: dict, dur: float) -> None:
    """Fehlgeschlagenen Step (ok=False) im Record/Log festhalten."""
    sname = step_record["name"]
    step_record.update(status="fail", duration_s=dur, summary=res.get("summary", ""), output=res.get("output", ""))
    step_record.update(from_result(res).fields())
    extra = {"usage": res["usage"]} if "usage" in res else {}  # Usage also on failure (cost/debugging)
    rn.log.event("step_done", step_name=sname, step_type=step["type"], status="fail", duration_s=dur, **extra)
    rn.emit(f"✖ {sname} fehlgeschlagen (exit {res.get('exit_code', '?')}) — {res.get('summary', '')}")
    out = (res.get("output") or "").strip()
    if out:
        # Failure-aware excerpt into the log (markers + tail, cuts are stated): a plain tail showed only
        # package lists instead of the cause for test steps. The full output is in the record.
        rn.emit("  " + "\n  ".join(failure_excerpt(out).render().splitlines()))


def _execute_step(rn: _Run, step: dict, i: int) -> str:
    """Execute a step and update record/log/emit.

    Returns `pass|fail|timeout|error`, `waiting` if the step demanded
    approval at runtime (the run is then already paused, record persisted),
    or `done` if a successful step reports `done: True` (nothing left to
    do, e.g. `pr` without commits — the remaining steps are dropped)."""
    record = rn.record
    sname = step.get("name", f"step-{i}")
    rn.emit(f"▶ {sname} [{step['type']}]")
    rn.log.event("step_start", step_name=sname, step_type=step["type"])
    # On resume: reuse the waiting placeholder, do not duplicate. Name/type
    # from the current spec — it may have changed during the pause (PR #302).
    if i - 1 < len(record["steps"]) and record["steps"][i - 1].get("status") == "waiting":
        step_record = record["steps"][i - 1]
    else:
        step_record = {}
        record["steps"].append(step_record)
    step_record.update(name=sname, type=step["type"], status="running")
    t0 = time.time()
    try:
        eff = with_default_repo(rn.spec, step)
        res = _dispatch_step(rn.ctx, effective_step(rn.spec, eff), rn.emit)
        dur = round(time.time() - t0, 2)
        # Dynamic gate (ADR 0010): the step decides at runtime
        # that human approval is required (human_gate → critical).
        if res.get("needs_approval"):
            step_record.update(status="waiting")
            approval = _approval_context(rn.spec, rn.trigger, reason="gate", step=eff, run_ctx=rn.ctx)
            approval = approval.merged(res.get("approval"))
            _pause_for_approval(rn, sname, approval, _approve_hint(rn, sname), step_index=i)
            return "waiting"
        # Structured additional data from step results into the run record.
        for extra in STEP_RESULT_FIELDS:
            if extra in res:
                step_record[extra] = res[extra]
        ok = res.get("ok", True)
        if ok:
            _step_pass(rn, step, step_record, i, res, dur)
        else:
            _step_fail(rn, step, step_record, res, dur)
            if step.get("gate", True):
                return "fail"
        rn.emit(f"✔ {sname} ({dur}s) {res.get('summary', '')}")
        if not ok:
            return "fail"
        return "done" if res.get("done") else "pass"
    except subprocess.TimeoutExpired:
        step_record.update(status="timeout", duration_s=round(time.time() - t0, 2), **Failure().fields())
        rn.log.event("step_done", step_name=sname, step_type=step["type"], status="timeout")
        rn.emit(f"✖ {sname} timed out after {step.get('timeout', '?')}s")
        return "timeout"
    except Exception as e:
        step_record.update(status="error", duration_s=round(time.time() - t0, 2), summary=str(e))
        step_record.update(classify_exception(e).fields())
        rn.log.event("step_done", step_name=sname, step_type=step["type"], status="error")
        rn.emit(_t("engine.error", sname=sname, e=e))
        # Traceback into the log: "Error: <msg>" alone does not say WHERE it hangs.
        rn.emit(traceback.format_exc(limit=5))
        return "error"


def _tier_gate(rn: _Run, loop: dict) -> dict | None:
    """Tier gate: T2+ never ends without approval (synthetic step, resumable).

    Returns the paused record, or None if no gate is needed (or its rejection ended the run)."""
    pol = tier_policy(loop.get("tier"))
    gate_satisfied = rn.record.get("waiting_step") == step_run.TIER_STEP and rn.record.get("resumed")
    if gate_satisfied:
        grant = _grant_decision(rn, step_run.TIER_STEP, resumed=True)
        if grant is not _Grant.GO:
            return _not_granted(rn, step_run.TIER_STEP, grant)
    # Only a static `approval: true` replaces the tier gate — an
    # `approval_when` may remain unmet (ADR 0017).
    if not pol["requires_approval"] or gate_satisfied or any(s.get("approval") for s in loop["steps"]):
        return None
    rn.record["steps"].append(
        {
            "name": step_run.TIER_STEP,
            "type": "approval",
            "status": "waiting",
            "summary": _t("engine.tier_approval_required", v1=pol["tier"]),
        }
    )
    approval = _approval_context(rn.spec, rn.trigger, reason="tier", tier=pol["tier"], run_ctx=rn.ctx)
    msg = _t("engine.tier_pause_approval_required_fabrikant", v1=pol["tier"], v2=rn.run_id, v3=rn.project)
    return _pause_for_approval(rn, step_run.TIER_STEP, approval, msg)


def _skip_remaining(rn: _Run, loop: dict, done_i: int) -> None:
    """Write the steps after step done_i as `skipped` into the record (early run end)."""
    by = loop["steps"][done_i - 1].get("name", f"step-{done_i}")
    for j, step in enumerate(loop["steps"][done_i:], done_i + 1):
        name = step.get("name", f"step-{j}")
        _set_step_record(
            rn.record,
            j,
            {
                "name": name,
                "type": step["type"],
                "status": STEP_SKIPPED,
                "summary": _t("engine.skipped_ended_the_run", by=by),
            },
        )
        rn.log.event("step_done", step_name=name, step_type=step["type"], status=STEP_SKIPPED)
    if done_i < len(loop["steps"]):
        rn.emit(_t("engine.nothing_left_to_do_step", by=by, v2=len(loop["steps"]) - done_i))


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
        rn.emit(_t("engine.decision_unreadable", id=request_id, error=e))
        return _Grant.WAIT
    if req.is_open:
        return _Grant.WAIT
    rn.ctx.update(run_vars(req))
    rn.emit(_t("engine.decision_received", id=req.id, status=req.status, by=req.decided_by or "-"))
    if step_run.ends_run(req):
        rn.ctx[DECISION_CTX] = req  # _not_granted reports who decided
        return _Grant.END
    if req.kind == step_run.KIND:
        rn.record["approved_by"] = req.decided_by
        if req.note:
            nonce = _gate_nonce(rn)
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
        return _pause_for_approval(
            rn, sname, approval, _t("engine.decision_still_pending", id=approval.decision_request)
        )
    req = rn.ctx.get(DECISION_CTX)
    by = req.decided_by if isinstance(req, DecisionRequest) else None
    rn.record["status"] = RunStatus.REJECTED.value
    rn.record["rejected_by"] = by
    if isinstance(req, DecisionRequest) and req.status is DecisionStatus.STALE:
        rn.emit(_stale_line(req))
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
            rn.emit(_t("engine.human_answer_unreadable", error=e))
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
        rn.emit(_t("engine.gate_decision_unreadable", error=e))
        return
    if req is None:
        return
    rn.ctx[GATE_DECISIONS_CTX] = (HumanAnswer(req, _gate_nonce(rn)),)
    answer = rn.ctx.get(HUMAN_ANSWER_CTX)
    if not isinstance(answer, HumanAnswer) or (answer.request.decided_at or "") < (req.decided_at or ""):
        rn.ctx.update(run_vars(req))
    rn.emit(_t("engine.gate_rejection_received", id=req.id, by=req.decided_by or "-"))


def _run_steps(rn: _Run, loop: dict, start_i: int, resuming: bool) -> dict | None:
    """Process steps from start_i. Returns the paused record or None (status set)."""
    record = rn.record
    # A resumed run keeps the failures of the gate: false steps it ran before the pause (they are not run again).
    any_failed = resuming and any(s.get("status") in _FAILED_STEP_STATUSES for s in record["steps"][:start_i])
    for i, step in enumerate(loop["steps"], 1):
        if i <= start_i:
            continue
        sname = step.get("name", f"step-{i}")
        # On resume the paused step is deliberately executed again — without another gate.
        condition = None if resuming and i == start_i + 1 else _approval_condition(step, rn.ctx)
        if condition is not None:
            # Gate: run pauses until someone approves (UI/chat/CLI)
            _set_step_record(record, i, {"name": sname, "type": step["type"], "status": "waiting"})
            approval = _approval_context(
                rn.spec,
                rn.trigger,
                reason="step",
                step=with_default_repo(rn.spec, step),
                run_ctx=rn.ctx,
                condition=condition,
            )
            when = step.get("approval_when") if condition else None
            return _pause_for_approval(rn, sname, approval, _approve_hint(rn, sname), step_index=i, when=when)
        grant = _grant_decision(rn, sname, resumed=resuming and i == start_i + 1)
        if grant is not _Grant.GO:
            return _not_granted(rn, sname, grant)
        try:
            outcome = _execute_step(rn, lane_step_defaults(loop, step), i)
        finally:
            rn.ctx.pop(DECISION_CTX, None)
        if outcome in ("pass", "done", "waiting"):
            # Durable checkpoint (ADR 0082): the worktree state goes to the run-artifact store
            # after every step — a pod death loses at most the in-flight step.
            _save_checkpoint(rn)
        if outcome == "waiting":
            return record
        if outcome == "done":
            # Early, successful end; the tier gate still applies (see below).
            _skip_remaining(rn, loop, i)
            break
        if outcome != "pass":
            any_failed = True
            # gate (default true): a step error aborts the run. gate: false →
            # the error is noted, the loop continues, the run ends as fail.
            if step.get("gate", True):
                record["status"] = _ABORT_STATUS[outcome]
                rn.aborted_by = i - 1
                return None
    if any_failed:
        record["status"] = "fail"  # at least one gate:false step failed
        return None
    paused = _tier_gate(rn, loop)
    if paused is None and record["status"] != RunStatus.REJECTED.value:  # a rejected tier gate ended the run
        record["status"] = "pass"
    return paused


def _abort_unwritten(rn: _Run, cause: RunStoreError) -> None:
    """The final record could not be written: end the run as ``error`` instead of leaving it ``running``.

    Only the error fields go onto the last stored state, so whatever made the record unwritable is
    left out. Needs a human (``environment``). Best effort: if the store is unusable altogether, the
    reaper ends the run later."""
    error = _t("engine.run_record_not_written", e=cause)
    failure = Failure(FailureKind.ENVIRONMENT)
    rn.record.update(status=RunStatus.ERROR.value, error=error, **failure.fields())
    try:
        STORE.abort(rn.project, rn.run_id, error=error, failure=failure)
    except RunStoreError as e:
        rn.emit(_t("engine.run_record_not_written", e=e))


def _classify_run(rn: _Run) -> None:
    """Failure class of the failed run into the record (ADR 0035): abort outside the steps,
    otherwise aborting or first failed step. Successful runs get no field."""
    record = rn.record
    if record["status"] not in FAILED_RUN_STATUSES:
        return
    failure = rn.abort_failure or run_failure(record["steps"], rn.aborted_by)
    record.update(failure.fields())
    rn.emit(f"Fehlerklasse: {failure.kind.value}")


def _scope_note(project: str, loop_name: str, loop: dict, held_scope: str | None) -> list[str]:
    """Log note if the spec changed between claim and run (ADR 0020).

    The run follows the spec snapshot. If the loop switches from
    worktree-free to worktree meanwhile, it occupies no ``max_parallel`` slot —
    deliberately tolerated (short config window, at most one run over the limit)."""
    current = loop_lock_key(project, loop_name, loop)
    if held_scope is None or held_scope == current:
        return []
    return [_t("engine.config_changed_scope_run_follows", held_scope=held_scope, current=current)]


def run_loop(
    project_name: str,
    loop_name: str,
    trigger: str = "manual",
    note: str = "",
    resume_id: str | None = None,
    initial_vars: dict | None = None,
    run_id: str | None = None,
    held_scope: str | None = None,
    actor: str | None = None,
    attempt: int = 0,
    retry_of: str = "",
    chain_key: str = "",
    replay_of: str = "",
) -> dict:
    """Runs a loop (synchronously). Returns the run record.

    actor: triggering user → ``started_by`` in the record (audit, ADR 0030).

    resume_id: continuation of a needs_approval run (after approval).
    initial_vars: trigger variables (e.g. issue title/body — untrusted!).
    run_id: predefined run id (server: returned to the UI in the POST response
    BEFORE the worker writes the record to disk — the UI
    can follow the run by id immediately without waiting for the file).
    held_scope: scope of the claim the caller took (`RunClaim.scope`);
    if it deviates from this run's spec state, it is noted in the run log.
    attempt: 0-based retry attempt number (ADR 0036); 0 = first run.
    retry_of: run id of the previous attempt (ADR 0036); "" = no retry.
    chain_key: key of the retry chain whose claim the attempt holds; ""
    = compute from spec + trigger.
    replay_of: run id of the original if this is a replay (ADR 0061);
    "" = no replay."""
    spec = load_projects().get(project_name)
    if not spec:
        raise SetupError(_t("engine.unknown_project", project_name=project_name))
    if spec.get("_error"):
        raise SetupError(f"Spec defekt: {spec['_error']}")
    loop = spec["loops"].get(loop_name)
    if not loop:
        raise SetupError(_t("engine.unknown_loop_available", loop_name=loop_name, v2=list(spec["loops"])))

    # Fix the id up front: the liveness lease must exist before the record says `running`, so a
    # starting server never reaps this run while it is alive (run_lease).
    run_id = resume_id or run_id or f"{config.now_id()}-{loop_name}"
    with (
        project_github(spec),  # GitHub identities
        hosting.spec_context(spec),  # hosting provider (ADR 0062)
        run_lease.held(project_name, run_id),
    ):
        return _run_loop(
            spec,
            loop,
            project_name,
            loop_name,
            trigger,
            note,
            resume_id,
            initial_vars,
            run_id,
            uses_worktree(loop),
            _scope_note(project_name, loop_name, loop, held_scope),
            actor,
            attempt,
            retry_of,
            chain_key,
            replay_of,
        )


def _run_loop(
    spec: dict,
    loop: dict,
    project_name: str,
    loop_name: str,
    trigger: str,
    note: str,
    resume_id: str | None,
    initial_vars: dict | None,
    run_id: str | None,
    with_worktree: bool,
    notes: list[str],
    actor: str | None = None,
    attempt: int = 0,
    retry_of: str = "",
    chain_key: str = "",
    replay_of: str = "",
) -> dict:
    """Body of :func:`run_loop` with an already resolved spec snapshot."""
    run_dir = runs_dir_for(project_name)
    record, run_id, start_i = _init_record(
        spec,
        project_name,
        loop,
        loop_name,
        trigger,
        note,
        resume_id,
        run_id,
        run_dir,
        actor,
        attempt,
        retry_of,
        chain_key,
        replay_of,
        initial_vars,
    )
    if not resume_id:
        from .runs import CLAIM_KEY_VAR, dedupe_key

        record.setdefault("vars", {})[CLAIM_KEY_VAR] = dedupe_key(initial_vars)
    log = SessionLog(run_id, project_name, loop_name, trigger, record.get("spec_hash", ""))
    log.start()  # INSERT OR IGNORE — on resume the session already exists

    def emit(msg: str):
        line = _redact(f"[{datetime.now(UTC).strftime('%H:%M:%S')}] {msg}")
        with config._log_lock, open(run_dir / f"{run_id}.log", "a", encoding="utf-8") as f:
            f.write(line + "\n")

    # ctx is bound before the try (empty) so the final record write can
    # always persist the variables — even if the run fails before the ctx build.
    rn = _Run(spec, project_name, trigger, run_id, run_dir, record, log, emit, worktree=with_worktree)
    for line in notes:
        emit(line)
    try:
        _build_ctx(rn, loop_name, note, bool(resume_id), initial_vars)
        _grant_human_answer(rn)
        _grant_earlier_rejection(rn)
        # One push branch per run (ADR proposal 0078): bound now, from the start variables, before any step ran — never
        # on resume, whose ctx holds step/LLM/agent outputs.
        target = pushtarget.start(project_name, run_id, record, loop, rn.ctx, resuming=bool(resume_id))
        with pushtarget.run_context(target):
            paused = _run_steps(rn, loop, start_i, bool(resume_id))
        if paused is not None:
            _finish_workdir(rn, paused=True)
            _wake_if_decided(rn, paused)
            return paused
    except Exception as e:
        record["status"] = "error"
        record["error"] = str(e)
        rn.abort_failure = classify_exception(e)
        emit(_t("engine.run_aborted", e=e))
        emit(traceback.format_exc(limit=3))

    # Always persist variables (not only at approval gates): the record
    # is the only source for {variables} on stateless resume and for
    # forensics — also on pass/error.
    # Durable checkpoint (ADR 0082): BEFORE the workdir cleanup.
    _end_checkpoint(rn, str(record["status"]))
    _finish_workdir(rn, paused=False)
    _persist_vars(record, rn.ctx)
    _classify_run(rn)
    record["finished"] = config.utcnow().isoformat()
    try:
        _persist(project_name, run_id, record)
    except PreconditionError as e:
        # A reaper/stale check has meanwhile ended the run (running → error) and already
        # booked the retry chain and alerts: its record applies, the engine books nothing.
        emit(_t("engine.run_record_not_written_run", e=e))
        current = get_run(run_id, project_name) or record
        log.finish(current["status"])
        emit(f"■ {str(current['status']).upper()} — {loop_name}")
        return current
    except RunStoreError as e:
        # Unwritable record / corrupt on-disk state / I/O error: log finish, retry chain and alerts still run.
        emit(_t("engine.run_record_not_written", e=e))
        _abort_unwritten(rn, e)
    log.finish(record["status"])
    # Update the retry chain (ADR 0036): the state controls alert damping
    # (run_failed is suppressed while the chain is pending; run_exhausted
    # fires exactly once when the budget is used up). Best effort: a
    # store error (full file system) must not skip the alert.
    chain_info = retry_chains.on_run_finished_safe(spec, project_name, loop_name, record)
    sent = _notify(spec, record, retry_state=chain_info.get("state"))
    if sent:
        emit(alert_summary(sent))
    emit(f"■ {record['status'].upper()} — {loop_name}")
    return record


def _builtin_handlers() -> dict[str, Callable[[dict, dict, Callable[[str], None]], dict]]:
    """Built-in step type → handler with the uniform ``(ctx, step, emit)`` signature.

    Resolved per call from this module's globals (tests patch ``engine._step_*``). `report` is inline
    in :func:`_dispatch_step`; third-party types live in :mod:`fabrikant.steps.registry`."""
    return {
        "shell": _step_shell,
        "git": lambda ctx, step, _emit: _step_git(ctx, step),
        "pr": lambda ctx, step, _emit: _step_pr(ctx, step),
        "agent": _step_agent,
        "review": _step_review,
        "pr_review": _step_pr_review,
        "pr_merge": _step_pr_merge,
        "issue": lambda ctx, step, _emit: _step_issue(ctx, step),
        "human_gate": _step_human_gate,
        "escalation": _step_escalation,
        "http": _step_http,
        "llm": _step_llm,
        "notify": _step_notify,
        "state": _step_state,
        "verify": _step_verify,
        "alert_route": _step_alert_route,
    }


def _dispatch_step(ctx: dict, step: dict, emit) -> dict:
    t = step["type"]
    try:
        step = connections.apply_to_step(step)  # benannte/Default-Verbindung (ADR 0052)
    except connections.InvalidConnection as e:
        return failed(str(e), FailureKind.ENVIRONMENT)
    builtin = _builtin_handlers().get(t)
    if builtin is not None:
        with sandbox.step_image_context(step):  # the step's `image:` name for its executions (#163)
            return builtin(ctx, step, emit)
    if t == "report":
        text = _substitute(step.get("text", ""), ctx)
        w = step.get("write")
        if w:
            p = Path(_substitute(w, ctx))
            if not p.is_absolute():
                p = Path(ctx.get("root", ".")) / p
            p = p.resolve()
            root_res = Path(ctx.get("root", ".")).resolve()
            if root_res not in p.parents:
                return {
                    "ok": False,
                    "summary": _t("engine.blocked_report_path_is_outside", p=p, root_res=root_res),
                }
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text + "\n", encoding="utf-8")
            emit(f"ℹ Report geschrieben: {p}")
            return {"ok": True, "summary": f"Report: {p}"}
        emit(f"ℹ {text}")
        return {"ok": True, "summary": text}
    plugin = step_registry.get_step(t)
    if plugin is not None:
        return plugin.handler(ctx, step, emit)
    raise ValueError(f"Unbekannter Step-Typ: {t}")


# ---------------------------------------------------------------- Worker-Pool
class _WorkerPool:
    """Bounded pool of daemon worker threads (size = FABRIKANT_WORKERS).

    Daemon threads (not ThreadPoolExecutor): a Ctrl+C ends the process
    immediately without waiting for running runs. Locally: FABRIKANT_WORKERS=1 → all
    runs serially on a single worker.
    """

    def __init__(self, size: int):
        self._size = max(1, int(size))
        self._queue: queue.Queue = queue.Queue()
        self._busy = 0  # Workers currently executing a work item (schedule view)
        self._busy_guard = threading.Lock()
        self._threads = [
            threading.Thread(target=self._run, daemon=True, name=f"fabrikant-worker-{i}") for i in range(self._size)
        ]
        for t in self._threads:
            t.start()

    def _run(self):
        while True:
            work = self._queue.get()
            if work is None:
                break
            with self._busy_guard:
                self._busy += 1
            try:
                work()
            except Exception:
                traceback.print_exc()
            finally:
                with self._busy_guard:
                    self._busy -= 1

    def submit(self, work) -> None:
        self._queue.put(work)

    def shutdown(self) -> None:
        """Stop the workers after their running item; queued, not yet started items are dropped (server end:
        no new runs once the step processes are about to be killed; a queued trigger has claimed nothing yet
        and fires again after the restart)."""
        while True:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                break
        for _ in range(self._size):
            self._queue.put(None)

    @property
    def size(self) -> int:
        return self._size

    @property
    def busy(self) -> int:
        """Workers that are currently busy."""
        return self._busy

    @property
    def waiting(self) -> int:
        """Queued, not yet started work items (approximately, like `Queue.qsize`)."""
        return self._queue.qsize()


_run_pool: _WorkerPool | None = None
_run_pool_guard = threading.Lock()


def _get_run_pool() -> _WorkerPool:
    global _run_pool
    with _run_pool_guard:
        if _run_pool is None:
            _run_pool = _WorkerPool(config.configured_workers())
        return _run_pool


_launcher: RunLauncher | None = None
_launcher_guard = threading.Lock()


def _get_launcher() -> RunLauncher:
    """Run launcher (port) for the configured substrate (FABRIKANT_LAUNCHER).

    Singleton. In-process (default) delegates to the existing worker pool
    (:func:`_get_run_pool`) and daemon threads; the scheduling policy stays in the
    core. New substrates (k8s, ecs) attach via :mod:`fabrikant.launcher.registry`
    without changing this code."""
    global _launcher
    with _launcher_guard:
        if _launcher is None:
            # Late binding (lambda, no function reference): `pool_factory()`/
            # `pool_or_none()` resolve the pool at call time from the
            # module global — so tests that monkeypatch `engine._get_run_pool`
            # or `engine._run_pool` respect the injected pool.
            _launcher = create_launcher(
                config.configured_launcher(),
                pool_factory=lambda: _get_run_pool(),
                pool_or_none=lambda: _run_pool,
            )
        return _launcher


# Queued, not yet started triggers (project, loop, trigger) → submission time
# (schedule view: queue with real submission times). The persisted `queued`
# record mirrors this entry (written before pool submit, restart-safe); the
# in-memory map only deduplicates within this process while the pool is busy.
_queued_triggers: dict[tuple[str, str, str], float] = {}
_queued_guard = threading.Lock()

# Completion events of trigger work submitted in this process (queued or running),
# by (project, loop, trigger) → event set when the work ran or was discarded.
# A duplicate caller's `done` waits on this event instead of being set at once —
# otherwise the scheduler's on_start gate would open while the (requeued) start
# run is still in flight. `_restart_cron_gates` additionally retains the event of
# a cron run requeued at server start that actually claimed (registered from its
# `on_claimed`, kept set after it finishes): the new Scheduler finds it even when
# the run already started or finished before its first tick, and gates on it
# instead of firing a second on_start run. A requeued run discarded before its
# claim (paused/busy) never registers — the on_start fire stays due.
_inflight_triggers: dict[tuple[str, str, str], threading.Event] = {}
_inflight_waiters: dict[tuple[str, str, str], list[threading.Event]] = {}
_restart_cron_gates: dict[tuple[str, str], threading.Event] = {}

# Triggers whose string identifies a one-off event (issue, Slack message):
# if a run record with exactly this trigger already exists, a waiting copy is discarded.
_ONCE_TRIGGER_PREFIXES = ("on_issue:", "on_slack:")


def _is_once_trigger(trigger: str) -> bool:
    """Does the trigger string identify a one-off event (execution-time dedup)?

    Besides on_issue/on_slack also the on_pr reconcile keys ``on_pr:#N@<sha>``
    (`reconcile: head`, ADR 0023) and ``on_pr:#N@u<stamp>`` (`reconcile: updated`): the
    scheduler only produces an ``@`` key in these modes and checks it against all run
    records. The plain ``on_pr:#N`` stays repeatable — event mode fires again on updates."""
    return trigger.startswith(_ONCE_TRIGGER_PREFIXES) or (trigger.startswith("on_pr:#") and "@" in trigger)


def inflight_trigger_event(project: str, loop: str, trigger: str) -> threading.Event | None:
    """Completion event of queued/running trigger work in this process, else None.

    Set when the work ran or was discarded (paused/busy/duplicate/submit failure)."""
    with _queued_guard:
        return _inflight_triggers.get((project, loop, trigger))


def restart_cron_gate(project: str, loop: str) -> threading.Event | None:
    """Completion event of a cron run requeued at server start that claimed its start.

    Retained (already set) after the run finishes, so the scheduler's first tick
    skips its `on_start` fire — and gates on the event — even if the requeued run
    finished before that tick. None if no claimed requeued cron run for the loop."""
    with _queued_guard:
        return _restart_cron_gates.get((project, loop))


def _finish_inflight_trigger(qkey: tuple[str, str, str], finished: threading.Event) -> None:
    """Release the in-flight entry of a trigger submission and set its completion event
    plus the `done` events of duplicate callers linked to it."""
    with _queued_guard:
        waiters = []
        if _inflight_triggers.get(qkey) is finished:
            _inflight_triggers.pop(qkey, None)
            # Only our own waiters: a newer same-key submission may already own the
            # entry (and its waiters) — those are released by its finish, not ours.
            waiters = _inflight_waiters.pop(qkey, [])
    finished.set()
    for waiter in waiters:
        waiter.set()


def queued_trigger_snapshot() -> list[dict]:
    """Pool queue: queued trigger runs (cron/file/issue/PR), sorted by submission.

    `enqueued_at` = timestamp (epoch) of submission (also the persisted queued
    record's start time — the snapshot only refines the queue estimate)."""
    with _queued_guard:
        return [
            {"project": p, "loop": ln, "trigger": tg, "enqueued_at": ts}
            for (p, ln, tg), ts in sorted(_queued_triggers.items(), key=lambda kv: kv[1])
        ]


def pool_status() -> LauncherStatus:
    """Substrate status of the configured run launcher (ADR 0057): size,
    busy workers (`busy`) + queue length.

    Delegates to the launcher — the in-process variant reports the
    configured size (FABRIKANT_WORKERS) as long as the pool is not yet
    created (not 0 — misleading)."""
    return _get_launcher().status()


def shutdown_launcher(timeout: float = config.SYSTEM_LANE_DRAIN_S) -> None:
    """Server end: drain the launcher if one was built (drops queued work, waits up to ``timeout`` s for running
    system-lane work).

    The singletons are dropped first, so a later use (several servers in one process, tests) builds fresh ones
    instead of submitting to a drained pool. The dropped triggers leave the queue snapshot too: their key would
    otherwise keep the same trigger from being queued again in this process. Their persisted `queued`
    records stay in the store and are resumed by the next server start (`requeue_queued_runs`)."""
    global _launcher, _run_pool
    with _launcher_guard:
        launcher, _launcher = _launcher, None
        with _run_pool_guard:
            pool, _run_pool = _run_pool, None
    if pool is not None:
        pool.shutdown()  # workers stop after the queued work (the launcher no longer sees this pool)
    if launcher is not None and not launcher.shutdown(timeout):
        print(f"[fabrikant] system lane still busy after {timeout:.0f} s; stopping anyway")
    with _queued_guard:  # queued, never started: dropped above (a started run removed its own key)
        _queued_triggers.clear()
        dropped = list(_inflight_triggers.values())
        for waiters in _inflight_waiters.values():
            dropped.extend(waiters)
        _inflight_triggers.clear()
        _inflight_waiters.clear()
        dropped.extend(_restart_cron_gates.values())
        _restart_cron_gates.clear()
    for event in dropped:  # dropped work never runs: release waiters/gates instead of stranding them
        event.set()


def _system_lane(project: str, loop_name: str) -> bool:
    """Whether trigger runs of the loop use the system lane (``lane: system``); False if the spec is unreadable."""
    try:
        loop = (load_projects().get(project) or {}).get("loops", {}).get(loop_name)
    except Exception:  # noqa: BLE001 - an unreadable spec must not stop the trigger; the run reports it
        return False
    return uses_system_lane(loop if isinstance(loop, dict) else None)


# Trigger strings that originate from the scheduler (ADR 0075 stage 2): a persisted
# `queued` record with one of these triggers is requeued through the trigger path on
# restart (pool/system lane, pause blocks), not through the manual priority path.
_TRIGGER_ORIGIN_PREFIXES = ("on_file:", "on_issue:", "on_pr:", "on_slack:")


def _is_trigger_origin(trigger: str) -> bool:
    """Does this trigger string come from a scheduler trigger (cron/file/issue/PR/Slack)?"""
    return trigger == "cron" or trigger.startswith(_TRIGGER_ORIGIN_PREFIXES)


def _start_block_reason(name: str, lname: str, *, trigger_origin: bool) -> str | None:
    """Pause/disable rule of the one start use case, by origin (ADR 0019).

    Trigger runs are blocked by any non-active state (paused or disabled);
    manual/chat/API runs are blocked only when disabled (paused allows them).
    Returns the block reason, or None if the run may start."""
    if not trigger_origin:
        return pause.manual_block_reason(name, lname)
    state = pause.effective_state(name, lname)
    return None if state == pause.ACTIVE else state


def _safe_run(
    name: str,
    lname: str,
    trigger: str,
    initial_vars: dict | None = None,
    done: threading.Event | None = None,
    *,
    on_claimed: Callable[[], None] | None = None,
    on_rejected: Callable[[], None] | None = None,
):
    """Start a trigger run in the worker pool; discard instead of waiting if no slot is free.

    `done` is set as soon as the trigger is handled — ran or discarded. For an
    identical trigger that is already queued, `done` is linked to the in-flight
    run and set only when that run finishes (the scheduler thereby waits for
    `on_start` fires without releasing its gate early). Per queued call exactly
    one of the optional callbacks runs:
    `on_claimed` after a successful claim (before the run), otherwise `on_rejected`
    (pause, already ran, limit/lock, error before the claim). An identical trigger
    that is already queued is ignored (no callback)."""
    start_run(
        name,
        lname,
        trigger,
        initial_vars=initial_vars,
        done=done,
        on_claimed=on_claimed,
        on_rejected=on_rejected,
    )


def start_run(
    name: str,
    lname: str,
    trigger: str,
    *,
    run_id: str | None = None,
    note: str = "",
    initial_vars: dict | None = None,
    actor: str | None = None,
    priority: bool = False,
    persist: bool = True,
    done: threading.Event | None = None,
    on_claimed: Callable[[], None] | None = None,
    on_rejected: Callable[[], None] | None = None,
) -> bool:
    """The one start use case for every run (manual and trigger, ADR 0015/0019/0075).

    `priority=True` (manual/chat/API): never discard — if no slot is free, the run
    is persisted as `queued` and a daemon thread waits blockingly for the slot;
    only `disabled` blocks it (see :func:`_start_block_reason`).
    `priority=False` (scheduler triggers): discard instead of waiting if no slot
    is free, but persist a `queued` record *before* submitting to the pool/system
    lane — the closure in the pool queue is lost on restart, the record is not
    (`requeue_queued_runs` resumes it). A discarded placeholder is marked `error`
    with its trigger cleared, so reconcile dedup does not count a run that never
    started as done. `persist=False` skips the record write (restart requeue: the
    record already exists). Returns True if the run is queued (waiting for a slot,
    or — trigger path — submitted with a persisted queued record)."""
    if priority:
        return _start_priority_run(
            name,
            lname,
            trigger,
            run_id=run_id or f"{config.now_id()}-{lname}",
            note=note,
            initial_vars=initial_vars,
            actor=actor,
        )

    # Resolve the launcher before mutating `_queued_triggers`: an unknown
    # substrate (FABRIKANT_LAUNCHER) raises without permanently suppressing the trigger.
    launcher = _get_launcher()

    qkey = (name, lname, trigger)
    finished = threading.Event()
    with _queued_guard:
        if qkey in _queued_triggers:
            inflight = _inflight_triggers.get(qkey)
            if done is not None:
                if inflight is not None and not inflight.is_set():
                    # Same in-flight run: release the caller's `done` only when it
                    # finishes — setting it now would open the scheduler's start
                    # gate while the (e.g. requeued) on_start run is still queued.
                    _inflight_waiters.setdefault(qkey, []).append(done)
                else:
                    done.set()
            return False
        _queued_triggers[qkey] = time.time()
        _inflight_triggers[qkey] = finished

    run_id = run_id or f"{config.now_id()}-{lname}"
    if persist:
        try:
            _write_queued_record(name, lname, run_id, trigger, note, initial_vars, actor)
        except Exception:
            with _queued_guard:
                _queued_triggers.pop(qkey, None)
            _finish_inflight_trigger(qkey, finished)
            if done is not None:
                done.set()
            raise

    def work():
        try:
            _work()
        finally:
            _finish_inflight_trigger(qkey, finished)
            if done is not None:
                done.set()

    def _work():
        # From here on the claim (active run) or the record protects against duplicates.
        with _queued_guard:
            _queued_triggers.pop(qkey, None)
        claim: RunClaim | None = None
        reason: str | None = None
        try:
            claim, reason = _claim_trigger_run_checked(name, lname, trigger, initial_vars)
        except BaseException:
            # The claim check itself failed (e.g. store unreadable): fail the placeholder
            # (trigger cleared — it never started) instead of stranding it as `queued`.
            with contextlib.suppress(Exception):
                _fail_queued_record(name, run_id, "Trigger-Prüfung fehlgeschlagen", clear_trigger=True)
            _run_callback(on_rejected, name, lname)
            raise
        if claim is None:
            # Fail the placeholder before the callback: when observers are told
            # "rejected", the record already no longer counts as queued/done.
            _fail_queued_record(name, run_id, reason or "Trigger verworfen", clear_trigger=True)
            _run_callback(on_rejected, name, lname)
            return
        _run_callback(on_claimed, name, lname)
        try:
            run_loop(
                name,
                lname,
                trigger=trigger,
                note=note,
                initial_vars=initial_vars,
                run_id=run_id,
                held_scope=claim.scope,
                actor=actor,
            )
        except Exception as e:
            print(f"[fabrikant] Trigger-Run {name}/{lname} fehlgeschlagen: {e}")
            _fail_queued_record(name, run_id, str(e), classify_exception(e))
        finally:
            claim.release()

    try:
        if _system_lane(name, lname):
            launcher.submit_system(work)  # bounded system lane: never queued behind long runs in the pool
        else:
            launcher.submit(work)
    except Exception:
        # Submit failed (e.g. invalid FABRIKANT_WORKERS when building the pool):
        # do not suppress the trigger permanently — remove the entry and fail the placeholder.
        with _queued_guard:
            _queued_triggers.pop(qkey, None)
        _finish_inflight_trigger(qkey, finished)
        if done is not None:
            done.set()
        with contextlib.suppress(Exception):
            _fail_queued_record(name, run_id, "Worker-Start fehlgeschlagen", clear_trigger=True)
        raise
    return True


def _claim_trigger_run(name: str, lname: str, trigger: str, initial_vars: dict | None) -> RunClaim | None:
    """Execution-time checks of a trigger run; claim or None (= discarded)."""
    claim, _reason = _claim_trigger_run_checked(name, lname, trigger, initial_vars)
    return claim


def _claim_trigger_run_checked(
    name: str, lname: str, trigger: str, initial_vars: dict | None
) -> tuple[RunClaim | None, str | None]:
    """Claim plus discard reason (the reason fails the persisted placeholder)."""
    # Check pause/disable at execution time (ADR 0019): the work item may have
    # sat in the pool queue for a long time; the scheduler only checks when
    # queueing — otherwise all waiting triggers would still run after a pause.
    if blocked := _start_block_reason(name, lname, trigger_origin=True):
        print(f"[fabrikant] Trigger-Run {name}/{lname} ({trigger}) verworfen: {blocked}")
        return None, blocked
    # Persistent dedup at execution time (one-off events: on_issue,
    # on_slack, on_pr reconcile keys `@<sha>`/`@u<stamp>`): the work item may have sat in the
    # pool queue for a long time while an earlier run for the same event had already finished
    # and its record been written. The poll-time dedup is then not enough — otherwise
    # all queued copies run one after another (double runs, issue #226, Oct 2026).
    # Plain `on_pr:#N` stays excluded: event mode intentionally fires again on PR updates.
    # Checked while holding the claim: a copy of the same trigger has the same claim key, so an
    # earlier run is either finished (record visible) or still active (claim refused). Checking
    # before the claim would leave a gap — check, earlier run finishes and releases, claim.
    # Over the limit (max_parallel), with an active run for loop + issue/PR or
    # a waiting priority claim, the trigger is discarded; the next
    # poll/cron tick tries again.
    claim = claim_run(name, lname, initial_vars)
    if claim is None:
        return None, "kein freier Slot (Limit/Lock)"
    if not _is_once_trigger(trigger):
        return claim, None
    try:
        # `queued` placeholders do not count: our own persisted record carries this
        # trigger, and a still-queued copy has claimed nothing (the claim above and
        # the in-memory queue dedup serialize the copies). A started/finished record
        # counts as before.
        seen_statuses = tuple(s.value for s in RunStatus if s is not RunStatus.QUEUED)
        seen = trigger in loop_run_triggers(name, lname, statuses=seen_statuses)
    except BaseException:
        claim.release()
        raise
    if seen:
        claim.release()
        return None, "Trigger bereits gelaufen"
    return claim, None


def _run_callback(callback: Callable[[], None] | None, name: str, lname: str) -> None:
    """Run a trigger callback; log errors with exception type only (no abort)."""
    if callback is None:
        return
    try:
        callback()
    except Exception as e:
        print(f"[fabrikant] Trigger-Status {name}/{lname} fehlgeschlagen: {type(e).__name__}")


def _write_queued_record(
    name: str, lname: str, run_id: str, trigger: str, note: str, initial_vars: dict | None, actor: str | None = None
):
    """Placeholder record (status `queued`): the UI shows the waiting state, and a
    server restart resumes the run (requeue_queued_runs). run_loop
    overwrites it at start."""
    record: dict[str, Any] = {
        "id": run_id,
        "project": name,
        "loop": lname,
        "trigger": trigger,
        "note": note,
        "started": config.utcnow().isoformat(),
        "status": "queued",
        # Copy: the store redacts string values in place (secrets._redact_record);
        # the caller's dict must keep the real trigger payload for the run itself.
        "queued_vars": dict(initial_vars or {}),
        "steps": [],
        "started_by": actor,
        "approved_by": None,
        "rejected_by": None,
    }
    # New: file missing; requeue after restart: an existing queued placeholder is overwritten.
    STORE.write(name, run_id, record, allow_missing=True)


def start_priority_run(
    name: str,
    lname: str,
    trigger: str,
    *,
    run_id: str,
    note: str = "",
    initial_vars: dict | None = None,
    actor: str | None = None,
) -> bool:
    """Start a manual run (UI/API/chat) in a daemon thread — never discard.

    If a slot is free, it runs immediately. Otherwise (limit reached or run for
    loop + issue/PR active) it is persisted as `queued` and waits with
    priority over trigger runs (ADR 0015). Returns True if queued.
    RuntimeError if the thread does not start (claim/wait counter are then
    free again). Delegates to the one start use case (`start_run`, priority path)."""
    return start_run(
        name, lname, trigger, run_id=run_id, note=note, initial_vars=initial_vars, actor=actor, priority=True
    )


def _start_priority_run(
    name: str,
    lname: str,
    trigger: str,
    *,
    run_id: str,
    note: str = "",
    initial_vars: dict | None = None,
    actor: str | None = None,
) -> bool:
    """Priority path of `start_run`: blocking claim, queued record only when busy (ADR 0015)."""
    queued = False

    def work(held: RunClaim) -> None:
        try:
            # Disabled while waiting (ADR 0019) → do not start any more.
            if blocked := _start_block_reason(name, lname, trigger_origin=False):
                print(f"[fabrikant] Run {name}/{lname} verworfen: {blocked}")
                _fail_queued_record(name, run_id, blocked)
                return
            run_loop(
                name,
                lname,
                trigger=trigger,
                note=note,
                initial_vars=initial_vars,
                run_id=run_id,
                held_scope=held.scope,
                actor=actor,
            )
        except Exception as e:
            print(f"[fabrikant] Run {name}/{lname} fehlgeschlagen: {e}")
            _fail_queued_record(name, run_id, str(e), classify_exception(e))

    def on_start_error() -> None:
        if queued:
            _fail_queued_record(name, run_id, "Worker-Start fehlgeschlagen")

    def on_queued() -> None:
        nonlocal queued
        queued = True
        _write_queued_record(name, lname, run_id, trigger, note, initial_vars, actor)

    spawn_priority_worker(name, lname, initial_vars, work=work, on_queued=on_queued, on_start_error=on_start_error)
    return queued


def spawn_priority_worker(
    project: str,
    loop: str,
    variables: dict | None,
    *,
    claim: RunClaim | None = None,
    work: Callable[[RunClaim], None],
    on_queued: Callable[[], None] | None = None,
    on_start_error: Callable[[], None] | None = None,
    exclude_run_id: str | None = None,
) -> bool:
    """Daemon thread for a run with priority over trigger runs (ADR 0015).

    The helper first claims non-blockingly. If no slot is free,
    it synchronously registers a priority waiter and the thread waits
    blockingly for the slot. `work(held)` catches its own errors; the
    claim is released afterwards in any case. If the thread does not start,
    the claim is released or the wait counter taken back,
    `on_start_error()` is called and the RuntimeError is passed on.
    `exclude_run_id` (resume): the resumed run does not block its own
    claim (ADR 0043). Returns whether the run was queued."""
    scope = lock_key(project, loop)
    held = claim if claim is not None else claim_run(project, loop, variables, exclude_run_id=exclude_run_id)
    queued = held is None
    if queued:
        mark_priority_waiter(scope, +1)
        if on_queued:
            try:
                on_queued()
            except Exception:
                mark_priority_waiter(scope, -1)
                if on_start_error:
                    on_start_error()
                raise

    def target() -> None:
        try:
            acquired = held or claim_run(
                project, loop, variables, blocking=True, registered=True, exclude_run_id=exclude_run_id
            )
        except Exception:
            # The claim gave up (e.g. run store unreadable): fail the queued record instead of stranding it.
            if on_start_error:
                on_start_error()
            raise
        assert acquired is not None  # blocking=True always returns a claim
        try:
            work(acquired)
        finally:
            acquired.release()

    try:
        _get_launcher().submit_priority(target)
    except RuntimeError:
        if held is not None:
            held.release()
        else:
            mark_priority_waiter(scope, -1)
        if on_start_error:
            on_start_error()
        raise
    return queued


def _fail_queued_record(
    name: str, run_id: str, error: str, failure: Failure | None = None, *, clear_trigger: bool = False
) -> None:
    """A still `queued` record (run_loop failed before writing, e.g.
    loop unknown) becomes `error` — otherwise it would hang in the UI forever.

    `clear_trigger` (discarded before its claim — busy/paused/duplicate/submit
    failure): the run never started, so its trigger must not count as done for
    reconcile dedup (`loop_run_triggers`); the next poll/cron tick fires again."""
    rec = get_run(run_id, name)
    if rec and rec.get("status") == "queued":
        rec["status"] = "error"
        rec["error"] = error
        if clear_trigger:
            rec["trigger"] = ""
        rec.update((failure or Failure()).fields())
        # Compare-and-set: if run_loop has meanwhile taken over the record (running), it stays.
        with contextlib.suppress(PreconditionError):
            STORE.write(name, run_id, rec, expect=RunStatus.QUEUED)


def _slack_claimed_callback(
    project: str, loop: str, trigger: str, initial_vars: dict | None
) -> Callable[[], None] | None:
    """Rebuild the `on_claimed` callback of a persisted on_slack run after a restart.

    The scheduler's closure (mark the alert started in its state file) died with
    the process; the queued record's variables carry channel/ts/text, so the
    callback can be rebuilt here. Without it the alert would stay `pending` in
    the state file and be discarded as a duplicate on every poll."""
    if not initial_vars or not trigger.startswith(slack.TRIGGER_PREFIX):
        return None
    channel = str(initial_vars.get(slack.VAR_CHANNEL) or "")
    ts = str(initial_vars.get(slack.VAR_TS) or "")
    if not channel or not ts:
        return None
    alert = slack.Alert(text=str(initial_vars.get(slack.VAR_TEXT) or ""), channel=channel, ts=ts)
    path = slack.state_path(project, loop)

    def claimed() -> None:
        slack.mark_started(path, alert)

    return claimed


def _restart_cron_claimed(project: str, loop: str, gate: threading.Event) -> Callable[[], None]:
    """Register the start gate of a requeued cron run once it claims (see `_restart_cron_gates`)."""

    def claimed() -> None:
        with _queued_guard:
            _restart_cron_gates[(project, loop)] = gate

    return claimed


def requeue_queued_runs() -> list[str]:
    """Server start: requeue persisted `queued` runs (manual and trigger, ADR 0075 stage 2).

    Manual records go through the priority path (paused allowed, disabled blocks);
    scheduler-trigger records through the trigger path (pool/system lane, paused
    or disabled discards) — the record keeps its id and queued variables."""
    started = []
    for run in list_runs(limit=None):
        if run.get("status") != "queued":
            continue
        trigger = run.get("trigger", "manual")
        variables = run.get("queued_vars") or None
        try:
            if _is_trigger_origin(str(trigger)):
                # A requeued cron run covers the new Scheduler's on_start fire of its
                # loop: hand it a gate event (set when the run finishes) and register
                # it on claim, so the scheduler gates on the requeued run instead of
                # firing a duplicate — or releasing early via the in-memory dedup.
                gate = threading.Event() if str(trigger) == "cron" else None
                submitted = start_run(
                    run["project"],
                    run["loop"],
                    trigger,
                    run_id=run["id"],
                    note=run.get("note", ""),
                    initial_vars=variables,
                    actor=run.get("started_by"),
                    persist=False,
                    done=gate,
                    on_claimed=(
                        _restart_cron_claimed(run["project"], run["loop"], gate)
                        if gate is not None
                        else _slack_claimed_callback(run["project"], run["loop"], str(trigger), variables)
                    ),
                )
                if not submitted:
                    continue
            else:
                start_priority_run(
                    run["project"],
                    run["loop"],
                    trigger,
                    run_id=run["id"],
                    note=run.get("note", ""),
                    initial_vars=variables,
                    actor=run.get("started_by"),
                )
        except RuntimeError as e:
            print(f"[fabrikant] Requeue {run['id']} fehlgeschlagen: {e}")
            continue
        started.append(run["id"])
    return started
