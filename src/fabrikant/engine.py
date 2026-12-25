"""Run engine: run_loop (gate/approval/resume), step dispatch.

Stateless per run: all runtime data in the run record (run store, ADR 0034),
no in-memory session state. This is the P2 prerequisite (stateless workers).
Intent/approval formatting lives in :mod:`fabrikant.engine_intent`, checkpoint
lifecycle glue in :mod:`fabrikant.engine_checkpoint` and the worker pool /
run starting in :mod:`fabrikant.engine_worker`; this module re-exports them.
"""

from __future__ import annotations

import contextlib
import hashlib
import secrets
import shutil
import subprocess
import threading
import time
import traceback
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from enum import Enum
from pathlib import Path
from typing import Any

from . import (
    agent_state,
    cancellation,
    checkpoint,
    config,
    connections,
    hosting,
    pause,
    pushtarget,
    retry_chains,
    run_lease,
    sandbox,
    slack,
)
from .approval import ApprovalRequest
from .backends import agent_backend_name
from .context import _cap, _substitute, tier_policy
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

# Extracted slices (see the module docstrings there); re-exported so every existing
# `fabrikant.engine` import site (server/scheduler/chat/cli/mcp/runmeta/__init__ and
# the tests' monkeypatch targets) keeps resolving unchanged.
from .engine_checkpoint import (
    _CHECKPOINT_CLEARED,
    _cleanup_scratch,
    _cleanup_worktree,
    _drop_checkpoint,
    _drop_run_checkpoint,
    _drop_source_checkpoint,
    _drop_step_artifacts,
    _end_checkpoint,
    _finish_workdir,
    _merge_agent_state,
    _produces_changes,
    _recover_checkpoint,
    _restore_pause_artifacts,
    _save_checkpoint,
    _save_pause_artifacts,
    _stale_line,
    cleanup_rejected_run,
    end_rejected_gate,
    reject_run,
)
from .engine_intent import (
    _approval_condition,
    _approval_context,
    _approval_reason,
    _as_list,
    _emit_approval,
    _format_permissions,
    _issue_intent,
    _issue_link,
    _pr_link,
    _pr_number_from_url,
    _step_intent,
    _trigger_link,
)
from .engine_worker import (
    EnqueueError,
    WorkerStartError,
    _claim_trigger_run,
    _claim_trigger_run_checked,
    _fail_queued_record,
    _finish_inflight_trigger,
    _get_launcher,
    _get_run_pool,
    _inflight_triggers,
    _inflight_waiters,
    _is_once_trigger,
    _is_trigger_origin,
    _launcher,
    _launcher_guard,
    _queued_guard,
    _queued_triggers,
    _restart_cron_claimed,
    _restart_cron_gates,
    _run_callback,
    _run_pool,
    _run_pool_guard,
    _safe_run,
    _slack_claimed_callback,
    _start_block_reason,
    _start_priority_run,
    _system_lane,
    _WorkerPool,
    _write_queued_record,
    inflight_trigger_event,
    pool_status,
    queued_trigger_snapshot,
    requeue_queued_runs,
    restart_cron_gate,
    shutdown_launcher,
    spawn_priority_worker,
    start_priority_run,
    start_run,
)
from .excerpt import cap_output, failure_excerpt
from .failures import (
    Failure,
    FailureKind,
    SetupError,
    StepFailure,
    classify_exception,
    failed,
    from_result,
    parse_kind,
    run_failure,
)
from .gitops import (
    WorktreeLease,
    _worktree_sync_check,
    cleanup_run_worktree,
    ensure_worktree,
    lease_path,
    project_github,
    run_worktree_path,
    wait_for_lease_release,
)
from .i18n import t as _t
from .issue_context import fill_manual_issue_vars
from .memory import gateway as memory_gateway
from .memory import run_proposals as memory_proposals
from .observability import Level
from .runmodel import FAILED_RUN_STATUSES, TERMINAL_RUN_STATUSES, DecisionStatus, RunStatus, StepStatus
from .runs import (
    claim_run,
    get_run,
    lane_step_defaults,
    loop_lock_key,
    loop_run_triggers,
    mark_priority_waiter,
    runs_dir_for,
    uses_worktree,
)
from .runstore import STORE, PreconditionError, RunStoreError
from .secrets import _redact, _runtime_secrets
from .sessionlog import SessionLog
from .spec_env import missing_env_message, missing_env_references, run_env_names
from .spec_snapshot import build_snapshot, restore_snapshot
from .specs import load_projects, with_default_repo
from .steprecords import (
    EXTRA_RECORDS_KEY,
    RUNNING_STEP_CTX,
    ExtraRecord,
    RunningStep,
    append_extra,
    effective_status,
)
from .steps import (
    _notify,
    _step_agent,
    _step_alert_route,
    _step_ci_run,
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
    gate_fix,
)
from .steps import registry as step_registry
from .steps.agent import _step_agent_backend
from .steps.extra_context import effective_step, render_extra_context, with_human_decision
from .steps.notify import alert_summary
from .steps.pr_merge import (
    APPROVED_HEAD_CTX,
    APPROVED_HEAD_NUMBER_CTX,
    UPDATE_BRANCH_EDGES_CTX,
    update_branch_edges,
)
from .steps.pr_review import PENDING_FIX_CTX

# Thread-local depth of the launcher runner: the public run_loop routes through the
# launcher (serialized RunRequest); the in-process runner re-enters run_loop to execute
# the core body, which this guard recognises instead of starting another request.
_launcher_runner_state = threading.local()
# Runs currently executing on this thread: an in-window wake resumes the same run from
# inside its call and reuses the claim that call holds.
_active_runs = threading.local()
# Runs executing anywhere in this process (run id -> nesting depth): the nested alert_route
# hotfix is validated on the thread that executes it, which can differ from its parent's
# thread (e.g. the policy's main thread submits the hotfix to the worker pool). Kept
# separate from the thread-local marker above: another thread must still take its own
# claim when it resumes an executing run.
_executing_runs: dict[str, int] = {}
_executing_runs_lock = threading.Lock()


@contextlib.contextmanager
def _active_run(run_id: str):
    """Mark ``run_id`` as executing on this thread and process-wide for the call's duration."""
    ids = getattr(_active_runs, "ids", None)
    if ids is None:
        _active_runs.ids = ids = []
    ids.append(run_id)
    with _executing_runs_lock:
        _executing_runs[run_id] = _executing_runs.get(run_id, 0) + 1
    try:
        yield
    finally:
        with _executing_runs_lock:
            depth = _executing_runs.get(run_id, 0) - 1
            if depth > 0:
                _executing_runs[run_id] = depth
            else:
                _executing_runs.pop(run_id, None)
        ids.pop()


def _is_active_run(run_id: str | None) -> bool:
    """Is ``run_id`` executing on this thread right now (an in-window resume)?"""
    return bool(run_id) and run_id in getattr(_active_runs, "ids", ())


def _is_executing_run(run_id: str) -> bool:
    """Is ``run_id`` executing anywhere in this process right now (nested hotfix parent)?"""
    with _executing_runs_lock:
        return run_id in _executing_runs


class RunRefusedError(RuntimeError):
    """A direct :func:`run_loop` call was refused because no run claim was available."""


def _enter_launcher_runner() -> None:
    """Mark the current thread as executing a launcher request's core run."""
    _launcher_runner_state.depth = getattr(_launcher_runner_state, "depth", 0) + 1


def _leave_launcher_runner() -> None:
    """Undo :func:`_enter_launcher_runner`."""
    _launcher_runner_state.depth = max(0, getattr(_launcher_runner_state, "depth", 0) - 1)


def _take_launcher_runner() -> bool:
    """Consume one pending runner re-entry marker of the current thread."""
    depth = getattr(_launcher_runner_state, "depth", 0)
    if depth <= 0:
        return False
    _launcher_runner_state.depth = depth - 1
    return True


__all__ = [
    "STEP_RESULT_FIELDS",
    "STEP_SKIPPED",
    "_CHECKPOINT_CLEARED",
    "_WorkerPool",
    "_abort_unwritten",
    "_approval_condition",
    "_approval_context",
    "_approval_reason",
    "_as_list",
    "_build_ctx",
    "_claim_trigger_run",
    "_claim_trigger_run_checked",
    "_cleanup_scratch",
    "_cleanup_worktree",
    "_dispatch_step",
    "_drop_checkpoint",
    "_drop_run_checkpoint",
    "_drop_source_checkpoint",
    "_drop_step_artifacts",
    "_emit_approval",
    "_end_checkpoint",
    "_execute_step",
    "_fail_queued_record",
    "_finish_inflight_trigger",
    "_finish_workdir",
    "_format_permissions",
    "_gate_request",
    "_get_launcher",
    "_get_run_pool",
    "_grant_decision",
    "_grant_earlier_rejection",
    "_grant_human_answer",
    "_inflight_triggers",
    "_inflight_waiters",
    "_init_record",
    "_is_once_trigger",
    "_is_trigger_origin",
    "_issue_intent",
    "_issue_link",
    "_launcher",
    "_launcher_guard",
    "_merge_agent_state",
    "_pause_for_approval",
    "_persist",
    "_persist_vars",
    "_pr_link",
    "_pr_number_from_url",
    "_produces_changes",
    "_queued_guard",
    "_queued_triggers",
    "_recover_checkpoint",
    "_restore_pause_artifacts",
    "_restart_cron_claimed",
    "_restart_cron_gates",
    "_run_callback",
    "_run_loop",
    "_run_pool",
    "_run_pool_guard",
    "_run_steps",
    "_safe_run",
    "_save_checkpoint",
    "_save_pause_artifacts",
    "_slack_claimed_callback",
    "_stale_line",
    "_start_block_reason",
    "_start_priority_run",
    "_step_intent",
    "_system_lane",
    "_trigger_link",
    "_write_queued_record",
    "cleanup_rejected_run",
    "EnqueueError",
    "WorkerStartError",
    "end_rejected_gate",
    "inflight_trigger_event",
    "pool_status",
    "queued_trigger_snapshot",
    "reject_run",
    "requeue_queued_runs",
    "restart_cron_gate",
    "run_loop",
    "RunRefusedError",
    "set_decision_waker",
    "shutdown_launcher",
    "spawn_priority_worker",
    "start_priority_run",
    "start_run",
    # Names other modules/tests patch or read on this module (monkeypatch targets).
    "claim_run",
    "cleanup_run_worktree",
    "ensure_worktree",
    "get_run",
    "load_projects",
    "loop_run_triggers",
    "mark_priority_waiter",
    # Submodule handles tests patch through this module (`engine.pause.…`, `engine.threading.Thread`, …).
    "pause",
    "shutil",
    "slack",
    "threading",
]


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
    emit: Callable[..., None]  # (message, level=Level.INFO): warnings/errors reach the alert tail
    ctx: dict = field(default_factory=dict)
    worktree: bool = True  # False: scratch workdir instead of run worktree (ADR 0020)
    base: Path | None = None  # workdir of the run, once created
    state_snapshot: dict = field(default_factory=dict)  # agent state snapshot at start (ADR 0028)
    aborted_by: int | None = None  # Index of the step that aborted the run (ADR 0035)
    abort_failure: Failure | None = None  # Class of a run abort outside the steps
    lease: WorktreeLease | None = None  # heartbeat of the worktree lease while the run is alive (ADR 0028)
    checkpoints: bool = False  # durable checkpoints (ADR 0082): a repo worktree run of a loop that produces changes
    checkpoint_source: checkpoint.Checkpoint | None = None  # the recovered checkpoint, until this run's replaces it
    agent_sessions: list[str] = field(default_factory=list)  # agent session ids across a pause (ADR 0075, #141)
    restored_checkpoints: dict[str, str] = field(default_factory=dict)  # checkpoint ctx vars restored on resume


# Fields of a step result that are copied into the step's run-record entry (tracing building
# blocks, e.g. LLM usage for cost exporters). The run store must accept every one of them.
STEP_RESULT_FIELDS = ("usage", "verify", "review", "verdict")
_BASE_RECORD_KEY = "_base_record"  # step result: fields of the step's own (first) sub-execution record
_CONNECTION_KEY = "_connection"  # agent step result: name of the connection the session ran on ("" = none)
_BASE_RECORD_FIELDS = ("summary", "output", "duration_s", "usage")
_EXISTING_EXTRAS_CTX = "_step_existing_extras"  # engine-internal ctx: stored extra records before this invocation


def _log_extra_record(rn: _Run, extra: ExtraRecord) -> None:
    """Emit and log one extra visible execution as its own step block in the run trace."""
    rn.emit(f"▶ {extra.name} [{extra.type}]")
    rn.log.event("step_start", step_name=extra.name, step_type=extra.type)
    rn.emit(f"{'✔' if extra.status == 'pass' else '✖'} {extra.name} ({extra.duration_s}s) {extra.summary}")
    data = {"usage": extra.usage} if extra.usage else {}
    rn.log.event(
        "step_done",
        step_name=extra.name,
        step_type=extra.type,
        status=extra.status,
        duration_s=extra.duration_s,
        **data,
    )


def _apply_extra_records(step_record: dict, res: dict) -> list[ExtraRecord]:
    """Move a step result's declared extra records into ``step_record`` (append-only).

    Generic ADR 0097 mechanism: the handler returns records in execution order under ``extra_records``;
    the engine appends them (never overwriting stored ones, e.g. after a resume). Logging is deferred
    to :func:`_log_extra_records` after the base record's trace block (or before pausing)."""
    raw = res.pop(EXTRA_RECORDS_KEY, None)
    records: list[ExtraRecord] = []
    if not isinstance(raw, list):
        return records
    for item in raw:
        if isinstance(item, Mapping):
            extra = ExtraRecord.from_dict(item)
            append_extra(step_record, extra)
            records.append(extra)
    return records


def _log_extra_records(rn: _Run, records: list[ExtraRecord]) -> None:
    for extra in records:
        _log_extra_record(rn, extra)


def _stored_base_record(step_record: dict, reused_waiting: bool) -> dict | None:
    """The own-record fields captured before a pause (None for a fresh/gate-placeholder record)."""
    if not reused_waiting or not any(key in step_record for key in _BASE_RECORD_FIELDS):
        return None
    return {key: step_record[key] for key in _BASE_RECORD_FIELDS if key in step_record}


def _apply_base_record(step_record: dict, res: dict, *, stored_base: dict | None = None) -> None:
    """Apply a handler's first-execution fields to its own record (kept as stored on resume)."""
    base = res.pop(_BASE_RECORD_KEY, None)
    if stored_base is not None:
        for key in _BASE_RECORD_FIELDS:
            step_record.pop(key, None)
        step_record.update(stored_base)
        return
    if not isinstance(base, dict):
        return
    for key in _BASE_RECORD_FIELDS:
        if key not in base:
            continue
        if key == "usage" and base[key] is None:
            step_record.pop(key, None)
        else:
            step_record[key] = base[key]


def _dispatch_step_with_extras(rn: _Run, eff: dict, step_record: dict) -> dict:
    """Dispatch a step with its stored extra record kinds visible (for numbering after a resume) and with
    :class:`RunningStep`, for a step whose output must be stored while it runs."""

    def save_output(output: str) -> None:
        step_record["output"] = output
        STORE.update_fields(rn.project, rn.run_id, {"steps": rn.record["steps"]})

    rn.ctx[_EXISTING_EXTRAS_CTX] = list(step_record.get(EXTRA_RECORDS_KEY) or [])
    rn.ctx[RUNNING_STEP_CTX] = RunningStep.last_of(rn.record["steps"], save_output)
    try:
        return _dispatch_step(rn.ctx, eff, rn.emit)
    finally:
        rn.ctx.pop(_EXISTING_EXTRAS_CTX, None)
        rn.ctx.pop(RUNNING_STEP_CTX, None)


def _step_event_result(res: dict, stored_base: dict | None, dur: float) -> tuple[dict, float]:
    """The base ``step_done`` event shows the own (first) execution's usage/duration, not later extras'."""
    base = stored_base if stored_base is not None else res.get(_BASE_RECORD_KEY)
    if not isinstance(base, dict):
        return res, dur
    event_res = dict(res)
    if "usage" in base:
        if base["usage"] is None:
            event_res.pop("usage", None)
        else:
            event_res["usage"] = base["usage"]
    if isinstance(base.get("duration_s"), (int, float)):
        dur = base["duration_s"]
    return event_res, dur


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
        rn.emit(_t("engine.gate_request_orphan_failed", id=request_id, error=e), Level.WARNING)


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
        rn.emit(_t("engine.decision_unreadable", id=request_id, error=e), Level.WARNING)
        return
    if req.is_open or req.status is DecisionStatus.APPROVED:
        return
    rn.emit(_t("engine.decided_while_pausing", id=req.id, status=req.status))
    try:
        _decision_waker(req)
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
            record = get_run(previous, rn.project)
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
    number = _pr_number_from_url(link) or _pr_number_from_url(ctx.get("pr_url"))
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
    if not _gate_leads_to_merge(rn, approval, step_index):
        return None
    head = str(approval.head_sha or "").strip()
    if not head:
        return {"unavailable": True}
    number = _gate_pr_number(rn.ctx, approval.pr)
    loop_name = str(rn.record.get("loop") or rn.ctx.get("loop") or "")
    repo = _gate_repo(rn.spec, loop_name)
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
    number = _gate_pr_number(rn.ctx, approval.pr)
    if not number.isdigit():
        message = _t("engine.approval_head_number_unresolved", pr=link or str(rn.ctx.get("pr_number") or "").strip())
        rn.emit(message, Level.ERROR)
        raise StepFailure(message, FailureKind.TRANSIENT)
    loop_name = str(rn.record.get("loop") or rn.ctx.get("loop") or "")
    repo = _gate_repo(rn.spec, loop_name)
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
        subject = _gate_subject(rn, approval, step_index=step_index, when=when)
        return step_run.reusable_approval(
            rn.project,
            subject,
            run_id=rn.run_id,
            started=str(rn.record.get("started") or ""),
            edges=_retry_update_branch_edges(rn),
        )
    except Exception as e:  # noqa: BLE001 — fail closed to today's behaviour: the gate opens a fresh request
        rn.emit(_t("engine.gate_decision_unreadable", error=e), Level.WARNING)
        return None


def _bind_approved_head(ctx: dict, subject: Mapping[str, Any]) -> None:
    """Record the PR number and head a run gate was approved for, so ``pr_merge`` merges exactly that head (#620)."""
    head = str(subject.get("head_sha") or "").strip()
    number = _gate_pr_number(ctx, subject.get("pr"))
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
    _bind_approved_head(rn.ctx, {"head_sha": head, "pr": approval.pr or req.subject.get("pr") or ""})
    rn.ctx.update(run_vars(req))
    rn.emit(_t("engine.decision_received", id=req.id, status=req.status, by=req.decided_by or "-"))
    rn.emit(_t("engine.gate_approval_reused", id=req.id, by=req.decided_by or "-"))
    rn.record["approved_by"] = req.decided_by
    if req.note:
        nonce = _gate_nonce(rn)
        rn.ctx[GATE_DECISIONS_CTX] = (*rn.ctx.get(GATE_DECISIONS_CTX, ()), HumanAnswer(req, nonce))


def _gate_request(
    rn: _Run, approval: ApprovalRequest, *, step_index: int | None, when: Mapping[str, Any] | None
) -> ApprovalRequest:
    """A run gate as a ``step_run`` decision request (ADR 0078, "Stage 2: ``step_run``"): the request holds what is
    decided, the run's approval record only the reference. Not for a run that already waits on a request (a step's
    own ``git_push``/``human_input``, a re-pause) or an escalation. A request that cannot be made fails the run (raises): a gate never opens because its request failed."""
    if approval.decision_request or approval.reason not in step_run.GATE_REASONS:
        return approval
    subject = _gate_subject(rn, approval, step_index=step_index, when=when)
    if snapshot := _gate_head_checks(rn, approval, step_index=step_index):
        subject["head_checks"] = snapshot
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
    spec_snapshot: dict | None = None,
    record_claimed: bool = False,
) -> tuple[dict, str, int]:
    """Load the record (resume) or create a new one; returns (record, run_id, start_i).

    ``record_claimed``: the dispatcher already moved the queued record to ``running`` (and
    either handed its run lease to this process via the request's lease token or marked the
    request as claimed for a remote orchestrator), so the fresh record write is expected to
    replace exactly that claimed ``running`` record.

    ``attempt``/``retry_of``/``trigger_key`` (ADR 0036) are set only on new
    records; a resume already carries the values of the original run.
    ``trigger_key`` is the canonical chain key: for retry attempts the key of
    the claiming chain (``chain_key``), otherwise computed from the trigger string
    — the run end books the chain via the record field, not via the (meanwhile
    changed) spec.
    ``replay_of`` (ADR 0061) links a replay run to the original.
    ``spec_snapshot`` (a fresh run's per-run snapshot, ADR 0075 stage 2) is written with the new
    record in the same store transaction, so the run never exists as ``running`` without it."""
    start_i = 0
    expected_status = RunStatus.NEEDS_APPROVAL
    if resume_id:
        record = get_run(resume_id, project_name)
        if not record:
            raise RuntimeError(_t("engine.resume_run_not_found", resume_id=resume_id))
        if record_claimed and record["status"] == RunStatus.RUNNING.value:
            # Dispatcher handoff: it already moved the approved resume to `running` and holds the lease.
            expected_status = RunStatus.RUNNING
        elif record["status"] != "needs_approval":
            raise RuntimeError(_t("engine.resume_run_is_not_needs", v1=record["id"], v2=record["status"]))
        run_id = record["id"]
        record.setdefault("started_by", None)
        record.setdefault("approved_by", None)
        record.setdefault("rejected_by", None)
        record["status"] = "running"
        record["resumed"] = True
        # The queued-approval marker belonged to this resume only; `approved_by` stays as audit.
        record.pop("approval_queued", None)
        start_i = _resume_point(record["steps"])
        if record.get("waiting_step") == step_run.TIER_STEP:
            start_i = len(loop["steps"])  # synthetic tier gate: skip all real steps
    else:
        run_id = run_id or config.new_run_id(loop_name)
        spec_hash = ""
        with contextlib.suppress(Exception):
            spec_hash = hashlib.sha256(Path(spec["_path"]).read_bytes()).hexdigest()[:12]
        run_sandbox = sandbox.SandboxEnvironment.for_loop_or_none(spec, loop)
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
        if run_sandbox is not None:
            record["sandbox"] = run_sandbox.to_dict()
        with contextlib.suppress(RunStoreError):
            previous = STORE.get_record(run_id, project_name)
            if previous and previous.get("cancel_requested_at"):
                record["cancel_requested_at"] = previous["cancel_requested_at"]
                if previous.get("cancel_requested_by"):
                    record["cancel_requested_by"] = previous["cancel_requested_by"]
                if previous.get("cancel_requested_note"):
                    record["cancel_requested_note"] = previous["cancel_requested_note"]
        if initial_vars:
            # The start variables are part of the record from the start (not only at the first
            # persist): a run that dies before it ends — a pod death — still carries its issue
            # number, which is what the durable checkpoint (:mod:`fabrikant.checkpoint`) matches
            # a retried run against.
            # Engine-only keys (`decision_*`, `checkpoint*`) never come from a caller (see _build_ctx).
            record["vars"] = {
                k: str(v)
                for k, v in initial_vars.items()
                if not k.startswith(DECISION_VAR_PREFIX)
                and k not in checkpoint.ENGINE_ONLY_VARS
                and k != PENDING_FIX_CTX
                and k != connections.BUILDER_CONNECTION_VAR
            }
    # New: the file may be missing or a queued placeholder (which the start overwrites);
    # resume: on-disk status must be needs_approval (compare-and-set → exactly one resume
    # wins, a concurrent reject rules it out).
    if resume_id:
        STORE.write(project_name, run_id, record, expect=expected_status)
    elif record_claimed:
        # Dispatcher handoff: it acquired the run lease and claimed the queued record
        # (`queued → running`); this process runs under that lease and completes the record.
        STORE.write(project_name, run_id, record, expect=RunStatus.RUNNING, spec_snapshot=spec_snapshot)
    else:
        STORE.write(
            project_name, run_id, record, allow_missing=True, expect=RunStatus.QUEUED, spec_snapshot=spec_snapshot
        )
    return record, run_id, start_i


def _resume_point(steps: list[dict]) -> int:
    """Index of the step a ``needs_approval`` run paused at: the one recorded ``waiting``.

    The steps before it ran (passed, or failed with ``gate: false``) and are not executed again. A record
    without a ``waiting`` step (written before the pause recorded one) resumes at its first step that did not
    pass, as before."""
    for i, s in enumerate(steps):
        if s.get("status") == StepStatus.WAITING:
            return i
    return next((i for i, s in enumerate(steps) if effective_status(s) != StepStatus.PASS), 0)


class _PauseTransitionPending(Exception):
    """A resume met an in-process pause transition still holding the worktree lease (#709)."""


def _wait_for_pause_transition(rn: _Run, worktree_path: Path, *, resume: bool) -> None:
    """Wait for an in-process pause transition to release ``worktree_path`` before a resume restores it (#709).

    The pause writes ``needs_approval`` before releasing the branch and its worktree lease; a resume in the same
    process must wait until that transition ended. The wait is bounded by ``config.WORKTREE_LEASE_TIMEOUT_S``.
    On timeout the resume is deferred: emit a warning naming the run and raise :class:`_PauseTransitionPending`,
    so the run returns to its gate with its worktree and pause artifacts kept for another try."""
    if not resume:
        return
    timeout = config.WORKTREE_LEASE_TIMEOUT_S
    if wait_for_lease_release(worktree_path, timeout=timeout):
        return
    message = _t(
        "engine.worktree_lease_wait_timeout",
        run_id=rn.run_id,
        lease=lease_path(worktree_path),
        timeout=f"{timeout:g}",
    )
    rn.emit(message, Level.WARNING)
    raise _PauseTransitionPending(message)


def _build_ctx(rn: _Run, loop_name: str, note: str, resume: bool, initial_vars: dict | None) -> dict:
    """Build the variable context (worktree, resume vars, env, trigger vars)."""
    spec = rn.spec
    recovered: checkpoint.Recovery | None = None
    if rn.worktree:
        if spec.get("repo"):
            # Lease before the worktree: a foreign cleanup never sees it without a lease (ADR 0028)
            worktree_path = run_worktree_path(rn.project, rn.run_id)
            _wait_for_pause_transition(rn, worktree_path, resume=resume)
            rn.lease = WorktreeLease(worktree_path)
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
    if resume:
        # A paused run's worktree (or scratch workdir) is restored before continuing after the gate (ADR 0075).
        _restore_pause_artifacts(rn)
    if rn.worktree and spec.get("repo"):
        rn.state_snapshot = agent_state.seed(rn.project, base)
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
            # Helper scripts shipped with this version (e.g. pr-status.py, lint.sh): specs and prompts of
            # other projects call them from their own worktree, in a checkout as well as with an installed wheel.
            "fabrikant_scripts": str(config.shipped_scripts_dir()),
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
        # recovered checkpoint): a caller must not pick the start commit. Nor may it pick the stored connection of a fix
        # round (BUILDER_CONNECTION_VAR).
        ctx.update(
            {
                k: str(v)
                for k, v in initial_vars.items()
                if not k.startswith(DECISION_VAR_PREFIX)
                and k not in checkpoint.ENGINE_ONLY_VARS
                and k != PENDING_FIX_CTX
                and k != connections.BUILDER_CONNECTION_VAR
            }
        )
    if restored_checkpoints := getattr(rn, "restored_checkpoints", None):
        # Checkpoint context variables restored from the agent-state artifact survive a pause; never persisted in the
        # record (engine-only), consumed by the next git step like a freshly recovered checkpoint.
        ctx.update(restored_checkpoints)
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
    # Engine-internal: the loop's steps, for a shell step's `fix_round.agent` name lookup (ADR 0097).
    # A list is never persisted into the record (_persist_vars keeps scalars only) and wins over any
    # same-named start variable set above.
    ctx["_loop_steps"] = (spec.get("loops") or {}).get(loop_name, {}).get("steps") or []
    return ctx


def _set_step_record(record: dict, i: int, new: dict) -> dict:
    """Set the step record at position i-1 (replace or append)."""
    if i - 1 < len(record["steps"]):
        record["steps"][i - 1] = new
    else:
        record["steps"].append(new)
    return new


def _step_pass(rn: _Run, step: dict, step_record: dict, i: int, res: dict, dur: float) -> None:
    """Record a successful step in the record/log."""
    sname = step_record["name"]
    step_record.update(status="pass", duration_s=dur, summary=res.get("summary", ""))
    # Builder tracking for review steps (cross-model check, pr_review fix rounds):
    # the last agent model + backend + its output as review target.
    if step["type"] == "agent":
        usage = res.get("usage") or {}
        if usage.get("provider"):
            # One unit: a step without a provider (legacy `cmd`, skipped) leaves the earlier builder as it is. The
            # connection is only its name, never the secret; empty variant = model default.
            rn.ctx.update(
                {
                    "last_agent_backend": usage["provider"],
                    "last_agent_model": usage.get("model") or "",
                    "last_agent_variant": str(step.get("variant") or "").strip(),
                    connections.BUILDER_CONNECTION_VAR: res.get(_CONNECTION_KEY) or "",
                }
            )
        rn.ctx["last_agent_output"] = res.get("output", "")
    extra = {"usage": res["usage"]} if "usage" in res else {}
    rn.log.event("step_done", step_name=sname, step_type=step["type"], status="pass", duration_s=dur, **extra)
    rn.log.checkpoint(i - 1, sname, "pass", duration_s=dur, **extra)


def _step_fail(rn: _Run, step: dict, step_record: dict, res: dict, dur: float) -> None:
    """Record a failed step (ok=False) in the record/log."""
    sname = step_record["name"]
    step_record.update(status="fail", duration_s=dur, summary=res.get("summary", ""), output=res.get("output", ""))
    step_record.update(from_result(res).fields())
    extra = {"usage": res["usage"]} if "usage" in res else {}  # Usage also on failure (cost/debugging)
    rn.log.event("step_done", step_name=sname, step_type=step["type"], status="fail", duration_s=dur, **extra)
    rn.emit(f"✖ {sname} failed (exit {res.get('exit_code', '?')}) — {res.get('summary', '')}", Level.WARNING)
    out = (res.get("output") or "").strip()
    if out:
        # Failure-aware excerpt into the log (markers + tail, cuts are stated): a plain tail showed only
        # package lists instead of the cause for test steps. The full output is in the record.
        rn.emit("  " + "\n  ".join(failure_excerpt(out).render().splitlines()))


def _timeout_failure_result(step: dict, sname: str, exc: subprocess.TimeoutExpired, ctx: Mapping[str, object]) -> dict:
    """Failed step result of a step that hit its ``timeout`` (ADR 0101, proposed).

    The class is the step's declared ``failure_kind`` (``unknown`` when none is declared, ADR 0035) —
    a timeout does not invent a class of its own. The output read before the kill and the executed
    command go with it, redacted like a normal shell failure's output and command: a gate-fix round
    (ADR 0097) needs both for its prompt."""
    summary = _t("engine.step_timeout", sname=sname, timeout=step.get("timeout", "?"))
    partial = _as_text(exc.output).rstrip()
    stderr = _as_text(exc.stderr).strip()
    if stderr:
        partial += ("\n" if partial else "") + "[stderr]\n" + _as_text(exc.stderr).rstrip()
    return failed(
        summary,
        parse_kind(step.get("failure_kind")),
        status="timeout",
        output=cap_output(_redact(partial)),
        command=_redact(_executed_cmd(exc, step, ctx)),
    )


def _executed_cmd(exc: subprocess.TimeoutExpired, step: dict, ctx: Mapping[str, object]) -> str:
    """The command a timed-out step actually executed (gate-fix prompt, ADR 0097).

    The host runtime runs the command as `sh -c <cmd>`, so the exception's argv carries the executed
    command (script rewrites included). Any other runtime runs a container client whose argv holds
    env values, never the shell command — there the substituted template stands in, like the command
    of a normal shell failure."""
    argv = exc.cmd
    if isinstance(argv, (list, tuple)) and len(argv) >= 3 and tuple(argv[:2]) == ("sh", "-c"):
        return str(argv[2])
    return _substitute(str(step.get("cmd") or ""), ctx)


def _as_text(value: object) -> str:
    """``TimeoutExpired`` output arrives as bytes from ``communicate``; everything else as text."""
    if isinstance(value, bytes):
        return value.decode(errors="replace")
    return str(value or "")


def _step_canceled(
    rn: _Run, sname: str, step_type: str, step_record: dict, exc: cancellation.RunCanceled, t0: float
) -> str:
    """Book a step canceled mid-execution (ADR 0098): the partial output at the cancel point
    (ADR 0081) stays in the record and the run log. Returns the ``canceled`` outcome — the run
    ends canceled, never retried."""
    partial = (exc.output or "").rstrip()
    if exc.stderr and exc.stderr.strip():
        partial += ("\n" if partial else "") + "[stderr]\n" + exc.stderr.rstrip()
    step_record.update(status="canceled", duration_s=round(time.time() - t0, 2))
    # A cancel is no failure (ADR 0098): a step canceled after a recorded failure (gate-fix round,
    # timeout) must not keep its class — the store allows `failure_kind` only on fail/timeout/error.
    step_record.pop("failure_kind", None)
    step_record.pop("retry_after", None)
    step_record.pop("retry_blocked", None)
    if partial:
        step_record["output"] = cap_output(partial)
        rn.emit("  " + "\n  ".join(partial.splitlines()[-20:]))
    rn.log.event("step_done", step_name=sname, step_type=step_type, status="canceled")
    rn.emit(_t("engine.step_canceled", sname=sname))
    return "canceled"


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
    reused_waiting = i - 1 < len(record["steps"]) and record["steps"][i - 1].get("status") == "waiting"
    if reused_waiting:
        step_record = record["steps"][i - 1]
    else:
        step_record = {}
        record["steps"].append(step_record)
    stored_base = _stored_base_record(step_record, reused_waiting)
    step_record.update(name=sname, type=step["type"], status="running")
    t0 = time.time()
    try:
        eff = with_default_repo(rn.spec, step)
        eff = effective_step(rn.spec, eff)
        res = _dispatch_step_with_extras(rn, eff, step_record)
        dur = round(time.time() - t0, 2)
        extra_records = _apply_extra_records(step_record, res)
        agent_session = res.get("agent_session")
        if agent_session and str(agent_session) not in rn.agent_sessions:
            rn.agent_sessions.append(str(agent_session))
        # Dynamic gate (ADR 0010): the step decides at runtime
        # that human approval is required (human_gate → critical).
        if res.get("needs_approval"):
            approval = _approval_context(rn.spec, rn.trigger, reason="gate", step=eff, run_ctx=rn.ctx)
            approval = approval.merged(res.get("approval"))
            approval = _resolve_gate_head(rn, approval)
            if (reused := _reused_gate_approval(rn, approval, step_index=i, when=None)) is not None:
                _apply_reused_approval(rn, reused, approval)
                res = _dispatch_step_with_extras(rn, eff, step_record)
                dur = round(time.time() - t0, 2)
                extra_records += _apply_extra_records(step_record, res)
                agent_session = res.get("agent_session")
                if agent_session and str(agent_session) not in rn.agent_sessions:
                    rn.agent_sessions.append(str(agent_session))
            if res.get("needs_approval"):
                _apply_base_record(step_record, res, stored_base=stored_base)
                _log_extra_records(rn, extra_records)
                step_record.update(status="waiting")
                _pause_for_approval(rn, sname, approval, _approve_hint(rn, sname), step_index=i)
                return "waiting"
        if (fixed := _gate_fix_rounds(rn, eff, step_record, res, dur)) is not None:
            _log_extra_records(rn, extra_records)
            return fixed
        # Structured additional data from step results into the run record.
        for extra in STEP_RESULT_FIELDS:
            if extra in res:
                step_record[extra] = res[extra]
        ok = res.get("ok", True)
        event_res, event_dur = _step_event_result(res, stored_base, dur)
        if ok:
            _step_pass(rn, step, step_record, i, event_res, event_dur)
        else:
            _step_fail(rn, step, step_record, event_res, event_dur)
        _apply_base_record(step_record, res, stored_base=stored_base)
        _log_extra_records(rn, extra_records)
        if not ok and step.get("gate", True):
            return "fail"
        rn.emit(f"✔ {sname} ({dur}s) {res.get('summary', '')}")
        if not ok:
            return "fail"
        return "done" if res.get("done") else "pass"
    except cancellation.RunCanceled as exc:
        return _step_canceled(rn, sname, step["type"], step_record, exc, t0)
    except subprocess.TimeoutExpired as exc:
        # A timed-out step keeps its declared failure_kind (ADR 0101, proposed); status stays `timeout`.
        dur = round(time.time() - t0, 2)
        res = _timeout_failure_result(step, sname, exc, rn.ctx)
        step_record.update(
            status="timeout",
            duration_s=dur,
            summary=res["summary"],
            output=res["output"],
            **Failure(parse_kind(step.get("failure_kind"))).fields(),
        )
        rn.log.event("step_done", step_name=sname, step_type=step["type"], status="timeout", duration_s=dur)
        rn.emit(res["summary"], Level.WARNING)
        # An `outcome` gate that opts into `fix_round` gets its fix rounds like any other outcome
        # failure (ADR 0097, ADR 0101 proposed); the record above stays the gate's own.
        try:
            fixed = _gate_fix_rounds(rn, eff, step_record, res, dur, recorded=True)
        except cancellation.RunCanceled as cancel_exc:
            # A cancel during the fix rounds (ADR 0098) must still end the run as `canceled`:
            # this call sits inside the timeout branch, the sibling `except` above cannot catch it.
            return _step_canceled(rn, sname, step["type"], step_record, cancel_exc, t0)
        return "timeout" if fixed is None else fixed
    except Exception as e:
        step_record.update(status="error", duration_s=round(time.time() - t0, 2), summary=str(e))
        step_record.update(classify_exception(e).fields())
        rn.log.event("step_done", step_name=sname, step_type=step["type"], status="error")
        rn.emit(_t("engine.error", sname=sname, e=e), Level.ERROR)
        # Traceback into the log: "Error: <msg>" alone does not say WHERE it hangs.
        rn.emit(traceback.format_exc(limit=5), Level.ERROR)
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
    approval = _approval_context(rn.spec, rn.trigger, reason="tier", tier=pol["tier"], run_ctx=rn.ctx)
    approval = _resolve_gate_head(rn, approval)
    if (reused := _reused_gate_approval(rn, approval, step_index=None, when=None)) is not None:
        _apply_reused_approval(rn, reused, approval)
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
        rn.emit(_t("engine.decision_unreadable", id=request_id, error=e), Level.WARNING)
        return _Grant.WAIT
    if req.is_open:
        return _Grant.WAIT
    rn.ctx.update(run_vars(req))
    rn.emit(_t("engine.decision_received", id=req.id, status=req.status, by=req.decided_by or "-"))
    if step_run.ends_run(req):
        rn.ctx[DECISION_CTX] = req  # _not_granted reports who decided
        return _Grant.END
    if req.kind == step_run.KIND:
        _bind_approved_head(rn.ctx, req.subject)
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
        rn.emit(_t("engine.gate_decision_unreadable", error=e), Level.WARNING)
        return
    if req is None:
        return
    rn.ctx[GATE_DECISIONS_CTX] = (HumanAnswer(req, _gate_nonce(rn)),)
    answer = rn.ctx.get(HUMAN_ANSWER_CTX)
    if not isinstance(answer, HumanAnswer) or (answer.request.decided_at or "") < (req.decided_at or ""):
        rn.ctx.update(run_vars(req))
    rn.emit(_t("engine.gate_rejection_received", id=req.id, by=req.decided_by or "-"))


def _gate_fix_rounds(
    rn: _Run, step: dict, step_record: dict, res: dict, dur: float, recorded: bool = False
) -> str | None:
    """Engine-driven gate-fix rounds (ADR 0097) for a failed gate that opts in; None if not applicable.

    The gate's own record keeps its original failure (output never overwritten); each fix session
    and gate re-run becomes an extra visible record (:mod:`fabrikant.steprecords`). Returns the
    step outcome: ``pass``/``done`` if a re-run went green, else ``fail``. ``recorded``: the failing
    result is already in the record (a timed-out gate, ADR 0101 proposed) — skip re-recording it."""
    if res.get("ok", True) or gate_fix.parse_fix_round(step) is None or not gate_fix.applies(res):
        return None
    for extra in STEP_RESULT_FIELDS:
        if extra in res:
            step_record[extra] = res[extra]
    if not recorded:
        _step_fail(rn, step, step_record, res, dur)

    def start(name: str, step_type: str) -> None:
        rn.emit(f"▶ {name} [{step_type}]")
        rn.log.event("step_start", step_name=name, step_type=step_type)

    def record(extra: ExtraRecord) -> None:
        append_extra(step_record, extra)
        usage = {"usage": extra.usage} if extra.usage else {}
        rn.log.event(
            "step_done",
            step_name=extra.name,
            step_type=extra.type,
            status=extra.status,
            duration_s=extra.duration_s,
            **usage,
        )
        rn.emit(f"{'✔' if extra.status == StepStatus.PASS else '✖'} {extra.name} ({extra.duration_s}s) {extra.summary}")

    def rerun(gate_step: dict) -> dict:
        try:
            return _dispatch_step(rn.ctx, gate_step, rn.emit)
        except subprocess.TimeoutExpired as exc:
            # A re-run that hangs again fails with its declared kind (ADR 0101 proposed),
            # like the gate's own timeout — the rounds continue with that result.
            return _timeout_failure_result(gate_step, str(gate_step.get("name") or ""), exc, rn.ctx)

    hooks = gate_fix.RoundHooks(
        start=start,
        run_fix=lambda agent_step, prompt: _run_fix_session(
            rn.ctx, effective_step(rn.spec, agent_step), prompt, rn.emit
        ),
        rerun=rerun,
        record=record,
    )
    final = gate_fix.run_rounds(rn.ctx, step, res, rn.emit, hooks)
    if final is None or not final.get("ok", True):
        return "fail"
    return "done" if final.get("done") else "pass"


def _run_fix_session(ctx: dict, agent_step: dict, prompt: str, emit) -> dict:
    """One gate-fix agent session (ADR 0097): the agent step resolved like any dispatched step
    (named/default connection, image context). The gate-fix prompt (gate output: untrusted data) goes
    through no placeholder substitution; the builder step's effective ``extra_context`` and the run's
    human decisions are appended."""
    agent_step, _, failure = _with_connection(agent_step)
    if failure is not None:
        return failure
    backend = agent_backend_name(agent_step)
    if not backend:
        return failed(_t("gate_fix.no_backend", agent=agent_step.get("name", "")), FailureKind.ENVIRONMENT)
    prompt = with_human_decision(prompt + render_extra_context(ctx, agent_step, emit), ctx)
    with sandbox.step_image_context(agent_step):
        return _step_agent_backend(ctx, agent_step, emit, backend, prompt)


def _copy_cancel_request_fields(project: str, run_id: str, record: dict) -> None:
    """Keep the cancel request audit fields from the stored record (ADR 0098): the running
    record in memory may not have seen the read-modify-write request of another process."""
    try:
        stored = STORE.get_record(run_id, project)
    except RunStoreError:
        return
    if not stored or not stored.get("cancel_requested_at"):
        return
    record["cancel_requested_at"] = stored["cancel_requested_at"]
    if stored.get("cancel_requested_by"):
        record["cancel_requested_by"] = stored["cancel_requested_by"]
    if stored.get("cancel_requested_note"):
        record["cancel_requested_note"] = stored["cancel_requested_note"]


def _cancel_requested(rn: _Run) -> bool:
    """Whether a human asked to cancel this run (ADR 0098): the stored record carries a
    ``cancel_requested_at`` the orchestrator has not acted on yet. Best effort — a store error
    must not fail the run, so it is treated as "no request"."""
    token = cancellation.current(rn.project, rn.run_id)
    if token is not None and token.check(force=True):
        _copy_cancel_request_fields(rn.project, rn.run_id, rn.record)
        return True
    if token is not None:
        return False
    try:
        rec = STORE.get_record(rn.run_id, rn.project)
    except RunStoreError:
        return False
    if rec and rec.get("cancel_requested_at"):
        _copy_cancel_request_fields(rn.project, rn.run_id, rn.record)
        return True
    return False


def _run_steps(rn: _Run, loop: dict, start_i: int, resuming: bool) -> dict | None:
    """Process steps from start_i. Returns the paused record or None (status set)."""
    record = rn.record
    # A resumed run keeps the failures of the gate: false steps it ran before the pause (they are not run again).
    any_failed = resuming and any(effective_status(s) in _FAILED_STEP_STATUSES for s in record["steps"][:start_i])
    for i, step in enumerate(loop["steps"], 1):
        if i <= start_i:
            continue
        # A cancel request (ADR 0098) is honoured between steps: the orchestrator books the run as
        # canceled instead of running the next step (never retried, no alert, no failure class).
        if _cancel_requested(rn):
            record["status"] = RunStatus.CANCELED.value
            _copy_cancel_request_fields(rn.project, rn.run_id, record)
            rn.emit(_t("engine.run_canceled"))
            return None
        sname = step.get("name", f"step-{i}")
        # On resume the paused step is deliberately executed again — without another gate.
        condition = None if resuming and i == start_i + 1 else _approval_condition(step, rn.ctx)
        if condition is not None:
            # Gate: run pauses until someone approves (UI/chat/CLI), unless a retry reuses the earlier approval.
            approval = _approval_context(
                rn.spec,
                rn.trigger,
                reason="step",
                step=with_default_repo(rn.spec, step),
                run_ctx=rn.ctx,
                condition=condition,
            )
            approval = _resolve_gate_head(rn, approval)
            when = step.get("approval_when") if condition else None
            if (reused := _reused_gate_approval(rn, approval, step_index=i, when=when)) is not None:
                _apply_reused_approval(rn, reused, approval)
            else:
                _set_step_record(record, i, {"name": sname, "type": step["type"], "status": "waiting"})
                return _pause_for_approval(rn, sname, approval, _approve_hint(rn, sname), step_index=i, when=when)
        grant = _grant_decision(rn, sname, resumed=resuming and i == start_i + 1)
        if grant is not _Grant.GO:
            return _not_granted(rn, sname, grant)
        try:
            outcome = _execute_step(rn, lane_step_defaults(loop, step), i)
        finally:
            rn.ctx.pop(DECISION_CTX, None)
        if outcome == "canceled":
            record["status"] = RunStatus.CANCELED.value
            _copy_cancel_request_fields(rn.project, rn.run_id, record)
            rn.emit(_t("engine.run_canceled"))
            return None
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
        if _cancel_requested(rn):
            record["status"] = RunStatus.CANCELED.value
            _copy_cancel_request_fields(rn.project, rn.run_id, record)
            rn.emit(_t("engine.run_canceled"))
            return None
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


def _file_memory_proposals(rn: _Run) -> None:
    """After the run: file its agents' memory proposals as ``memory_change`` requests (ADR 0095), as the synthetic
    step ``memory-proposals`` — deterministic, never an agent. A replay or golden eval files nothing; a failure here
    is recorded on the step and never changes the run's outcome."""
    if rn.record.get("replay_of"):
        return
    try:
        outcome = memory_proposals.file_run_proposals(rn.project, rn.run_id, rn.emit)
    except Exception as e:  # noqa: BLE001 — the run is over; its outcome stands
        rn.emit(_t("memory_runtime.filing_failed", error=e), Level.WARNING)
        summary, lines = _t("memory_runtime.filing_failed", error=e), []
    else:
        if not outcome.any:
            return
        summary = _t("memory_runtime.filing_summary", filed=len(outcome.filed), refused=len(outcome.refused))
        lines = [*outcome.filed, *outcome.refused]
    rn.record["steps"].append(
        {
            "name": memory_proposals.FILING_STEP,
            "type": memory_proposals.FILING_STEP_TYPE,
            "status": StepStatus.PASS.value,
            "summary": summary,
            "output": "\n".join(lines),
        }
    )


def _classify_run(rn: _Run) -> None:
    """Failure class of the failed run into the record (ADR 0035): abort outside the steps,
    otherwise aborting or first failed step. Successful runs get no field."""
    record = rn.record
    if record["status"] not in FAILED_RUN_STATUSES:
        return
    failure = rn.abort_failure or run_failure(record["steps"], rn.aborted_by)
    record.update(failure.fields())
    rn.emit(f"Failure class: {failure.kind.value}")


def _scope_note(project: str, loop_name: str, loop: dict, held_scope: str | None) -> list[str]:
    """Log note if the spec changed between claim and run (ADR 0020).

    The run follows the spec snapshot. If the loop switches from
    worktree-free to worktree meanwhile, it occupies no ``max_parallel`` slot —
    deliberately tolerated (short config window, at most one run over the limit)."""
    current = loop_lock_key(project, loop_name, loop)
    if held_scope is None or held_scope == current:
        return []
    return [_t("engine.config_changed_scope_run_follows", held_scope=held_scope, current=current)]


def _load_resume_snapshot(project_name: str, resume_id: str) -> dict | None:
    """Restore the stored spec snapshot of ``resume_id``, or ``None`` when none was stored."""
    stored = STORE.get_spec_snapshot(resume_id)
    if stored is None:
        return None
    dest = runs_dir_for(project_name) / f"{resume_id}.spec-snapshot"
    try:
        return restore_snapshot(stored, dest)
    except ValueError as e:
        raise SetupError(str(e)) from e


def _resolve_run_spec(project_name: str, loop_name: str, resume_id: str | None) -> tuple[dict, dict | None, bool]:
    """Load the spec for a run: the stored snapshot for a resume, else the current spec (and snapshot it)."""
    snapshot: dict | None = None
    restored_snapshot = False
    spec: dict | None = None
    if resume_id:
        spec = _load_resume_snapshot(project_name, resume_id)
        restored_snapshot = spec is not None
    if spec is None:
        spec = load_projects().get(project_name)
        if not spec:
            raise SetupError(_t("engine.unknown_project", project_name=project_name))
        if spec.get("_error"):
            raise SetupError(_t("engine.broken_spec", error=spec["_error"]))
        if not resume_id:
            try:
                # Only this loop's references must be snapshotable here: load already refused a missing
                # prompt in any loop (the _error check above), so the loop scoping covers a file that
                # disappeared between load and snapshot (the rest is snapshotted best effort).
                snapshot = build_snapshot(spec, loop_name=loop_name)
            except ValueError as e:
                raise SetupError(str(e)) from e
    return spec, snapshot, restored_snapshot


def _check_run_env(spec: dict, loop_name: str) -> None:
    """Refuse a run whose loop references env vars the in-process run env does not provide."""
    missing_env = missing_env_references(spec, run_env_names(spec=spec), loop_name=loop_name)
    if missing_env:
        raise SetupError(missing_env_message(missing_env))


def _dispatch_run_request(
    project_name: str,
    loop_name: str,
    request: dict[str, Any],
    *,
    claim_held: bool,
    resume_id: str | None,
    nested_under: str,
    held_scope: str | None,
) -> dict:
    """Dispatch one run through the launcher, self-claiming its slot unless held or nested."""
    from . import engine_worker

    if nested_under:
        request["nested_under"] = nested_under
        return engine_worker.run_request(project_name, loop_name, **request)
    if claim_held or _is_active_run(resume_id):
        request["claim_held"] = True
        return engine_worker.run_request(project_name, loop_name, **request)
    claim = claim_run(
        project_name,
        loop_name,
        request.get("initial_vars"),
        exclude_run_id=resume_id if resume_id else None,
    )
    if claim is None:
        raise RunRefusedError(_t("engine.no_free_slot"))
    try:
        request["held_scope"] = held_scope if held_scope is not None else claim.scope
        request["claim_held"] = True
        return engine_worker.run_request(project_name, loop_name, **request)
    finally:
        claim.release()


def run_loop(  # nosec B107 # empty default: no lease token, not a password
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
    lease_token: str = "",
    record_claimed: bool = False,
    claim_held: bool = False,
    nested_under: str = "",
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
    "" = no replay.
    lease_token: token of a run lease a dispatcher already acquired in this process
    (handoff: this run adopts that lease instead of releasing it itself).
    record_claimed: the dispatcher already moved the queued record to ``running`` (also
    true for a remote orchestrator that acquired its own lease).
    claim_held: the caller already holds the run slot claim (no second claim, and the
    entry point does not release it). When neither claim_held nor nested_under is set,
    the entry point takes a non-blocking claim before starting and releases it when the
    call returns; :class:`RunRefusedError` if none is available.
    nested_under: parent run id for the deliberate nested ``alert_route`` hotfix start
    (ADR 0045); marks the run as not taking a slot of its own. Refused unless that
    parent run is currently executing in this process (:func:`_is_executing_run`).

    Local runs go through the launcher as a serialized :class:`RunRequest` (ADR 0057/0075);
    the in-process runner re-enters the core body below."""
    if nested_under and not _is_executing_run(nested_under):
        raise RunRefusedError(_t("engine.nested_under_not_running", parent_id=nested_under))
    if not _take_launcher_runner():
        request: dict[str, Any] = {
            "trigger": trigger,
            "note": note,
            "resume_id": resume_id,
            "initial_vars": initial_vars,
            "run_id": run_id,
            "held_scope": held_scope,
            "actor": actor,
            "attempt": attempt,
            "retry_of": retry_of,
            "chain_key": chain_key,
            "replay_of": replay_of,
            "lease_token": lease_token,
            "record_claimed": record_claimed,
        }
        return _dispatch_run_request(
            project_name,
            loop_name,
            request,
            claim_held=claim_held,
            resume_id=resume_id,
            nested_under=nested_under,
            held_scope=held_scope,
        )
    # Spec snapshot per run (ADR 0075 stage 2): a fresh run snapshots its expanded spec + referenced
    # files into the store (with the record, in _init_record) — the orchestrator job reads it from
    # there. A resume runs the snapshot stored at start, never the meanwhile-changed spec (issue #67);
    # fetch it FIRST, before the current spec is even loaded, so a deleted, renamed or meanwhile-invalid
    # spec cannot block the resume. Only a run started before snapshots existed (none stored) falls
    # back to the current spec.
    spec, snapshot, restored_snapshot = _resolve_run_spec(project_name, loop_name, resume_id)
    loop = (spec.get("loops") or {}).get(loop_name)
    if not loop:
        raise SetupError(_t("engine.unknown_loop_available", loop_name=loop_name, v2=list(spec.get("loops") or {})))
    _check_run_env(spec, loop_name)

    # Fix the id up front: the liveness lease must exist before the record says `running`, so a
    # starting server never reaps this run while it is alive (run_lease).
    run_id = resume_id or run_id or config.new_run_id(loop_name)
    with (
        project_github(spec),  # GitHub identities
        hosting.spec_context(spec),  # hosting provider (ADR 0062)
        run_lease.held(project_name, run_id, lease_token=lease_token) as lease,
        _active_run(run_id),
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
            _scope_note(project_name, loop_name, loop, held_scope)
            + ([_t("engine.spec_snapshot_restored")] if restored_snapshot else []),
            actor,
            attempt,
            retry_of,
            chain_key,
            replay_of,
            snapshot=snapshot,
            record_claimed=lease.adopted or record_claimed,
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
    snapshot: dict | None = None,
    record_claimed: bool = False,
) -> dict:
    """Body of :func:`run_loop` with an already resolved spec snapshot (``snapshot``: the per-run spec
    snapshot stored atomically with a fresh run's record by :func:`_init_record`,
    :mod:`fabrikant.spec_snapshot`)."""
    run_dir = runs_dir_for(project_name)
    if run_id:
        with contextlib.suppress(RunStoreError):
            existing = STORE.get_record(run_id, project_name)
            if existing and existing.get("status") == RunStatus.CANCELED.value:
                return existing
            if (
                existing
                and existing.get("cancel_requested_at")
                and existing.get("status")
                in (
                    RunStatus.QUEUED.value,
                    RunStatus.RUNNING.value,
                    RunStatus.NEEDS_APPROVAL.value,
                )
            ):
                return STORE.book_canceled(project_name, run_id)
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
        spec_snapshot=snapshot,
        record_claimed=record_claimed,
    )
    if not resume_id:
        from .runs import CLAIM_KEY_VAR, dedupe_key

        record.setdefault("vars", {})[CLAIM_KEY_VAR] = dedupe_key(initial_vars)
    # One observability pipeline (ADR 0091): a run-log line becomes a `log` event, redacted once at emit, and
    # the run-log sink renders it through the run log port (ADR 0083) — byte-identical to before; at the
    # size cap the sink goes quiet and the run is never failed over its log. The session log is a sink of
    # the same stream (stage 2); so are the live sinks — Prometheus counters, alert tail, live run view (stage 3).
    from .observability import Correlation, EventPipeline, RunLogSink, log_event
    from .observability_live import live_sinks

    events = EventPipeline(live_sinks([RunLogSink(project_name, run_id)]))
    correlation = Correlation(project=project_name, run_id=run_id)
    log = SessionLog(run_id, project_name, loop_name, trigger, record.get("spec_hash", ""), pipeline=events)
    log.start()  # INSERT OR IGNORE — on resume the session already exists

    def emit(msg: str, level: Level = Level.INFO):
        events.emit(log_event(msg, correlation, level))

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
        launcher = _get_launcher()

        def _stop_launcher() -> None:
            launcher.stop(run_id)

        with (
            cancellation.active(
                project_name,
                run_id,
                on_stop=_stop_launcher,
                launcher=launcher,
            ),
            pushtarget.run_context(target),
            memory_gateway.loop_policy(loop),
        ):
            paused = _run_steps(rn, loop, start_i, bool(resume_id))
        if paused is not None:
            _finish_workdir(rn, paused=True)
            _wake_if_decided(rn, paused)
            return paused
    except _PauseTransitionPending:
        # The resume raced the pausing run's worktree lease past its timeout (#709). Return the run to its
        # gate and keep the worktree and pause artifacts — the resume can be retried once the lease is free.
        record["status"] = RunStatus.NEEDS_APPROVAL.value
        try:
            _persist(project_name, run_id, record)
        except PreconditionError as e:
            emit(_t("engine.run_record_not_written_run", e=e))
            current = get_run(run_id, project_name) or record
            log.finish(current["status"])
            emit(f"■ {str(current['status']).upper()} — {loop_name}")
            return current
        return record
    except Exception as e:
        record["status"] = "error"
        record["error"] = str(e)
        rn.abort_failure = classify_exception(e)
        emit(_t("engine.run_aborted", e=e), Level.ERROR)
        emit(traceback.format_exc(limit=3), Level.ERROR)

    _file_memory_proposals(rn)
    # Always persist variables (not only at approval gates): the record
    # is the only source for {variables} on stateless resume and for
    # forensics — also on pass/error.
    # Durable checkpoint (ADR 0082): BEFORE the workdir cleanup.
    status = str(record["status"])
    _end_checkpoint(rn, status)
    if status in TERMINAL_RUN_STATUSES:
        _drop_step_artifacts(rn.project, rn.run_id, rn.emit)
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
        "ci_run": _step_ci_run,
    }


def _with_connection(step: dict) -> tuple[dict, str, dict | None]:
    """(step with its named/default connection applied (ADR 0052), connection name, environment failure or None)."""
    try:
        applied, name = connections.resolve_step(step)
    except connections.InvalidConnection as e:
        return step, "", failed(str(e), FailureKind.ENVIRONMENT)
    return applied, name, None


def _dispatch_step(ctx: dict, step: dict, emit) -> dict:
    t = step["type"]
    step, connection, failure = _with_connection(step)
    if failure is not None:
        return failure
    builtin = _builtin_handlers().get(t)
    if builtin is not None:
        with sandbox.step_image_context(step):  # the step's `image:` name for its executions (#163)
            res = builtin(ctx, step, emit)
        return {**res, _CONNECTION_KEY: connection} if t == "agent" else res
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
            emit(f"ℹ Report written: {p}")
            return {"ok": True, "summary": f"Report: {p}"}
        emit(f"ℹ {text}")
        return {"ok": True, "summary": text}
    plugin = step_registry.get_step(t)
    if plugin is not None:
        return plugin.handler(ctx, step, emit)
    raise ValueError(_t("engine.unknown_step_type", step_type=t))


# ---------------------------------------------------------------- Worker-Pool
