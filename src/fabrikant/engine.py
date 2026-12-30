"""Run engine: run_loop (gate/approval/resume), step dispatch.

Stateless per run: all runtime data in the run record (run store, ADR 0034),
no in-memory session state. This is the P2 prerequisite (stateless workers).
Intent/approval formatting lives in :mod:`fabrikant.engine_intent`, checkpoint
lifecycle glue in :mod:`fabrikant.engine_checkpoint`, the worker pool / run
starting in :mod:`fabrikant.engine_worker`, gate/decision glue in
:mod:`fabrikant.engine_gates`, run setup/context construction in
:mod:`fabrikant.engine_setup` and step execution/step records in
:mod:`fabrikant.engine_step`; this module orchestrates them and re-exports every
existing name.
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import shutil
import subprocess
import threading
import time
import traceback
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Protocol, cast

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
from .backends import agent_backend_name
from .context import _cap, _substitute
from .decisions import service as decisions
from .decisions import step_run
from .decisions.runlink import (
    DECISION_CTX,
    DECISION_VAR_PREFIX,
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
from .engine_gates import (
    _ITEM_VARS,
    _apply_reused_approval,
    _approve_hint,
    _bind_approved_head,
    _gate_head_checks,
    _gate_leads_to_merge,
    _gate_nonce,
    _gate_pr_number,
    _gate_repo,
    _gate_request,
    _gate_subject,
    _Grant,
    _grant_decision,
    _grant_earlier_rejection,
    _grant_human_answer,
    _not_granted,
    _pause_for_approval,
    _resolve_gate_head,
    _retry_update_branch_edges,
    _reused_gate_approval,
    _tier_gate,
    _wake_if_decided,
    _withdraw_orphan,
    set_decision_waker,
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
from .engine_setup import (
    RunStart,
    _build_ctx,
    _check_run_env,
    _init_record,
    _load_resume_snapshot,
    _PauseTransitionPending,
    _persist,
    _persist_vars,
    _resolve_run_spec,
    _resume_point,
    _Run,
    _scope_note,
    _wait_for_pause_transition,
)
from .engine_step import (
    _ABORT_STATUS,
    _BASE_RECORD_FIELDS,
    _BASE_RECORD_KEY,
    _CONNECTION_KEY,
    _EXISTING_EXTRAS_CTX,
    _FAILED_STEP_STATUSES,
    STEP_RESULT_FIELDS,
    STEP_SKIPPED,
    _apply_base_record,
    _apply_extra_records,
    _as_text,
    _builtin_handlers,
    _cancel_requested,
    _copy_cancel_request_fields,
    _dispatch_step,
    _dispatch_step_with_extras,
    _execute_step,
    _executed_cmd,
    _gate_fix_rounds,
    _log_extra_record,
    _log_extra_records,
    _run_fix_session,
    _set_step_record,
    _skip_remaining,
    _step_canceled,
    _step_event_result,
    _step_fail,
    _step_pass,
    _stored_base_record,
    _timeout_failure_result,
    _with_connection,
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
from .runmodel import FAILED_RUN_STATUSES, TERMINAL_RUN_STATUSES, RunStatus, StepStatus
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
from .steps.extra_context import effective_step, render_extra_context, with_human_decision, with_run_note
from .steps.notify import alert_summary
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
    "_Grant",
    "_ITEM_VARS",
    "_WorkerPool",
    "_abort_unwritten",
    "_apply_reused_approval",
    "_approval_condition",
    "_approval_context",
    "_approval_reason",
    "_approve_hint",
    "_as_list",
    "_bind_approved_head",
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
    "_gate_head_checks",
    "_gate_leads_to_merge",
    "_gate_nonce",
    "_gate_pr_number",
    "_gate_repo",
    "_gate_request",
    "_gate_subject",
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
    "_not_granted",
    "_pause_for_approval",
    "_persist",
    "_persist_vars",
    "_pr_link",
    "_pr_number_from_url",
    "_produces_changes",
    "_queued_guard",
    "_queued_triggers",
    "_recover_checkpoint",
    "_resolve_gate_head",
    "_restore_pause_artifacts",
    "_restart_cron_claimed",
    "_restart_cron_gates",
    "_retry_update_branch_edges",
    "_reused_gate_approval",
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
    "_tier_gate",
    "_trigger_link",
    "_wake_if_decided",
    "_withdraw_orphan",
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
    "Any",
    "Callable",
    "DECISION_CTX",
    "DECISION_VAR_PREFIX",
    "EXTRA_RECORDS_KEY",
    "ExtraRecord",
    "FAILED_RUN_STATUSES",
    "Failure",
    "FailureKind",
    "Level",
    "Mapping",
    "PENDING_FIX_CTX",
    "Path",
    "PreconditionError",
    "RUNNING_STEP_CTX",
    "RunStart",
    "RunStatus",
    "RunStoreError",
    "RunningStep",
    "STORE",
    "SessionLog",
    "SetupError",
    "StepStatus",
    "TERMINAL_RUN_STATUSES",
    "WorktreeLease",
    "_ABORT_STATUS",
    "_BASE_RECORD_FIELDS",
    "_BASE_RECORD_KEY",
    "_CONNECTION_KEY",
    "_EXISTING_EXTRAS_CTX",
    "_FAILED_STEP_STATUSES",
    "_PauseTransitionPending",
    "_Run",
    "_apply_base_record",
    "_apply_extra_records",
    "_as_text",
    "_builtin_handlers",
    "_cancel_requested",
    "_cap",
    "_check_run_env",
    "_copy_cancel_request_fields",
    "_dispatch_step_with_extras",
    "_executed_cmd",
    "_gate_fix_rounds",
    "_load_resume_snapshot",
    "_log_extra_record",
    "_log_extra_records",
    "_notify",
    "_redact",
    "_resolve_run_spec",
    "_resume_point",
    "_run_fix_session",
    "_runtime_secrets",
    "_scope_note",
    "_set_step_record",
    "_skip_remaining",
    "_step_agent",
    "_step_agent_backend",
    "_step_alert_route",
    "_step_canceled",
    "_step_ci_run",
    "_step_escalation",
    "_step_event_result",
    "_step_fail",
    "_step_git",
    "_step_http",
    "_step_human_gate",
    "_step_issue",
    "_step_llm",
    "_step_notify",
    "_step_pass",
    "_step_pr",
    "_step_pr_merge",
    "_step_pr_review",
    "_step_review",
    "_step_shell",
    "_step_state",
    "_step_verify",
    "_stored_base_record",
    "_substitute",
    "_t",
    "_timeout_failure_result",
    "_wait_for_pause_transition",
    "_with_connection",
    "_worktree_sync_check",
    "agent_backend_name",
    "agent_state",
    "alert_summary",
    "append_extra",
    "build_snapshot",
    "cancellation",
    "cap_output",
    "checkpoint",
    "classify_exception",
    "config",
    "connections",
    "contextlib",
    "dataclass",
    "decisions",
    "effective_status",
    "effective_step",
    "failed",
    "failure_excerpt",
    "field",
    "fill_manual_issue_vars",
    "from_result",
    "gate_fix",
    "hashlib",
    "hosting",
    "lane_step_defaults",
    "lease_path",
    "loop_lock_key",
    "memory_gateway",
    "memory_proposals",
    "missing_env_message",
    "missing_env_references",
    "parse_kind",
    "project_github",
    "pushtarget",
    "render_extra_context",
    "restore_snapshot",
    "retry_chains",
    "run_env_names",
    "run_failure",
    "run_lease",
    "run_worktree_path",
    "runs_dir_for",
    "sandbox",
    "step_registry",
    "step_run",
    "subprocess",
    "time",
    "traceback",
    "uses_worktree",
    "wait_for_lease_release",
    "with_default_repo",
    "with_human_decision",
    "with_run_note",
]


#: The waker of this process (:func:`set_decision_waker`): the server's resumes in a worker, the CLI's in-process.
_decision_waker: decisions.Waker | None = None


class _GateResult(Enum):
    """Outcome of the gate check before a step: the step may run."""

    CONTINUE = "continue"


class _StepAction(Enum):
    """What the step loop does after a step outcome."""

    CONTINUE = "continue"
    BREAK = "break"
    PAUSED = "paused"
    STOP = "stop"


_STEP_CONTINUE = _GateResult.CONTINUE  # sentinel: a gate check completed, continue with the step
# Frames kept for a run-abort traceback: enough to reach the failing setup helper
# (for example ensure_worktree) through the setup helpers.
_SETUP_TRACEBACK_LIMIT = 5
_MSG_RUN_CANCELED = "engine.run_canceled"
_MSG_RUN_RECORD_NOT_WRITTEN = "engine.run_record_not_written"
_MSG_RUN_RECORD_NOT_WRITTEN_RUN = "engine.run_record_not_written_run"
_MSG_RUN_ABORTED = "engine.run_aborted"
_MSG_MEMORY_FILING_FAILED = "memory_runtime.filing_failed"


def _has_failed_steps(steps: list[dict]) -> bool:
    """Whether any recorded step failed/timed out/errored (a ``gate: false`` step keeps the run going)."""
    return any(effective_status(s) in _FAILED_STEP_STATUSES for s in steps)


def _mark_run_canceled(rn: _Run) -> None:
    """Book the run as canceled (ADR 0098) and copy the stored cancel request audit fields."""
    rn.record["status"] = RunStatus.CANCELED.value
    _copy_cancel_request_fields(rn.project, rn.run_id, rn.record)
    rn.emit(_t(_MSG_RUN_CANCELED))


def _gate_before_step(rn: _Run, step: dict, i: int, resuming: bool, start_i: int) -> dict | None | _GateResult:
    """Handle a step's static approval gate and decision grant; returns paused/refused record, None to stop, or
    :data:`_STEP_CONTINUE` when the step may run."""
    sname = step.get("name", f"step-{i}")
    # On resume the paused step is deliberately executed again — without another gate.
    resumed_step = resuming and i == start_i + 1
    condition = None if resumed_step else _approval_condition(step, rn.ctx)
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
            _set_step_record(
                rn.record,
                i,
                {"name": sname, "type": step["type"], "status": "waiting"},
                offset=getattr(rn, "step_offset", 0),
            )
            return _pause_for_approval(rn, sname, approval, _approve_hint(rn, sname), step_index=i, when=when)
    grant = _grant_decision(rn, sname, resumed=resumed_step)
    if grant is not _Grant.GO:
        return _not_granted(rn, sname, grant)
    return _STEP_CONTINUE


def _execute_and_apply_outcome(rn: _Run, loop: dict, step: dict, i: int) -> tuple[_StepAction, bool]:
    """Run one step, save checkpoints and book its outcome; returns ``(action, failed_with_gate_false)``."""
    record = rn.record
    try:
        outcome = _execute_step(rn, lane_step_defaults(loop, step), i)
    finally:
        rn.ctx.pop(DECISION_CTX, None)
    if outcome == "canceled":
        _mark_run_canceled(rn)
        return _StepAction.STOP, False
    if outcome in ("pass", "done", "waiting"):
        # Durable checkpoint (ADR 0082): the worktree state goes to the run-artifact store
        # after every step — a pod death loses at most the in-flight step.
        _save_checkpoint(rn)
    if outcome == "waiting":
        return _StepAction.PAUSED, False
    if outcome == "done":
        # Early, successful end; the tier gate still applies (see below).
        _skip_remaining(rn, loop, i)
        return _StepAction.BREAK, False
    if outcome == "pass":
        return _StepAction.CONTINUE, False
    # gate (default true): a step error aborts the run. gate: false →
    # the error is noted, the loop continues, the run ends as fail.
    if step.get("gate", True):
        record["status"] = _ABORT_STATUS[outcome]
        rn.aborted_by = i - 1 + getattr(rn, "step_offset", 0)
        return _StepAction.STOP, False
    return _StepAction.CONTINUE, True


def _finish_steps(rn: _Run, loop: dict, any_failed: bool) -> dict | None:
    """End the step loop: mark a failed or passing run, then check the tier gate and cancel request."""
    record = rn.record
    if any_failed:
        record["status"] = "fail"  # at least one gate:false step failed
        return None
    paused = _tier_gate(rn, loop)
    if paused is None and record["status"] != RunStatus.REJECTED.value:  # a rejected tier gate ended the run
        if _cancel_requested(rn):
            _mark_run_canceled(rn)
            return None
        record["status"] = "pass"
    return paused


def _run_steps(rn: _Run, loop: dict, start_i: int, resuming: bool) -> dict | None:
    """Process steps from start_i. Returns the paused record or None (status set)."""
    record = rn.record
    # A resumed run keeps the failures of the gate: false steps it ran before the pause (they are not run again).
    # Use all recorded steps: the paused step's current index can differ from its recorded one when a step was removed.
    any_failed = resuming and _has_failed_steps(record["steps"])
    for i, step in enumerate(loop["steps"], 1):
        if i <= start_i:
            continue
        # A cancel request (ADR 0098) is honoured between steps: the orchestrator books the run as
        # canceled instead of running the next step (never retried, no alert, no failure class).
        if _cancel_requested(rn):
            _mark_run_canceled(rn)
            return None
        gate_result = _gate_before_step(rn, step, i, resuming, start_i)
        if gate_result is not _STEP_CONTINUE:
            return gate_result
        action, gate_failed = _execute_and_apply_outcome(rn, loop, step, i)
        any_failed = any_failed or gate_failed
        if action is _StepAction.STOP:
            return None
        if action is _StepAction.PAUSED:
            return record
        if action is _StepAction.BREAK:
            break
    return _finish_steps(rn, loop, any_failed)


def _abort_unwritten(rn: _Run, cause: RunStoreError) -> None:
    """The final record could not be written: end the run as ``error`` instead of leaving it ``running``.

    Only the error fields go onto the last stored state, so whatever made the record unwritable is
    left out. Needs a human (``environment``). Best effort: if the store is unusable altogether, the
    reaper ends the run later."""
    error = _t(_MSG_RUN_RECORD_NOT_WRITTEN, e=cause)
    failure = Failure(FailureKind.ENVIRONMENT)
    rn.record.update(status=RunStatus.ERROR.value, error=error, **failure.fields())
    try:
        STORE.abort(rn.project, rn.run_id, error=error, failure=failure)
    except RunStoreError as e:
        rn.emit(_t(_MSG_RUN_RECORD_NOT_WRITTEN, e=e))


def _file_memory_proposals(rn: _Run) -> None:
    """After the run: file its agents' memory proposals as ``memory_change`` requests (ADR 0095), as the synthetic
    step ``memory-proposals`` — deterministic, never an agent. A replay or golden eval files nothing; a failure here
    is recorded on the step and never changes the run's outcome."""
    if rn.record.get("replay_of"):
        return
    try:
        outcome = memory_proposals.file_run_proposals(rn.project, rn.run_id, rn.emit)
    except Exception as e:  # noqa: BLE001 — the run is over; its outcome stands
        rn.emit(_t(_MSG_MEMORY_FILING_FAILED, error=e), Level.WARNING)
        summary, lines = _t(_MSG_MEMORY_FILING_FAILED, error=e), []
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


def _dispatch_run_request(
    project_name: str,
    loop_name: str,
    request: dict[str, Any],
    *,
    claim_held: bool,
    resume_id: str | None,
    nested_under: str,
    held_scope: str | None,
    claim: bool | None,
) -> dict:
    """Dispatch one run through the launcher; ``claim``: take its slot unless held or nested."""
    from . import engine_worker

    if nested_under:
        request["nested_under"] = nested_under
        return engine_worker.run_request(project_name, loop_name, **request)
    if claim_held or _is_active_run(resume_id):
        request["claim_held"] = True
        return engine_worker.run_request(project_name, loop_name, **request)
    if not claim:
        if claim is None:
            logging.getLogger(__name__).warning(
                _t("engine.run_loop_claim_default_changes", loop=loop_name, release=config.NEXT_DEFAULTS_RELEASE)
            )
        return engine_worker.run_request(project_name, loop_name, **request)
    slot = claim_run(
        project_name,
        loop_name,
        request.get("initial_vars"),
        exclude_run_id=resume_id if resume_id else None,
    )
    if slot is None:
        raise RunRefusedError(_t("engine.no_free_slot"))
    try:
        request["held_scope"] = held_scope if held_scope is not None else slot.scope
        request["claim_held"] = True
        return engine_worker.run_request(project_name, loop_name, **request)
    finally:
        slot.release()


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
    claim: bool | None = None,
    operator_note: str | None = None,
    note_origin: str = "",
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
    entry point does not release it).
    claim: with neither claim_held nor nested_under, True takes a non-blocking claim before
    starting and releases it when the call returns; :class:`RunRefusedError` if none is
    available. False starts the run without a slot. Unset does the same and logs a warning:
    the default becomes True in 0.6.0.
    nested_under: parent run id for the deliberate nested ``alert_route`` hotfix start
    (ADR 0045); marks the run as not taking a slot of its own. Refused unless that
    parent run is currently executing in this process (:func:`_is_executing_run`).
    operator_note: prompt/operator note when it differs from the display ``note``
    (e.g. scheduler/relay labels); ``None`` uses ``note``.
    note_origin: recorded origin of the note (``mcp`` = untrusted); empty derives it
    from the trigger/actor (resume keeps the stored origin).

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
        if operator_note is not None:
            request["operator_note"] = operator_note
        if note_origin:
            request["note_origin"] = note_origin
        return _dispatch_run_request(
            project_name,
            loop_name,
            request,
            claim_held=claim_held,
            resume_id=resume_id,
            nested_under=nested_under,
            held_scope=held_scope,
            claim=claim,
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
        start = RunStart(
            project_name=project_name,
            loop_name=loop_name,
            trigger=trigger,
            note=note,
            resume_id=resume_id,
            initial_vars=initial_vars,
            run_id=run_id,
            held_scope=held_scope,
            actor=actor,
            attempt=attempt,
            retry_of=retry_of,
            chain_key=chain_key,
            replay_of=replay_of,
            lease_token=lease_token,
            record_claimed=lease.adopted or record_claimed,
            claim_held=claim_held,
            nested_under=nested_under,
            operator_note=operator_note,
            note_origin=note_origin,
        )
        return _run_loop(
            spec,
            loop,
            start,
            uses_worktree(loop),
            _scope_note(project_name, loop_name, loop, held_scope)
            + ([_t("engine.spec_snapshot_restored")] if restored_snapshot else []),
            snapshot=snapshot,
            restored_snapshot=restored_snapshot,
        )


def _existing_run_result(project_name: str, run_id: str) -> dict | None:
    """An already-ended or cancel-requested record for ``run_id`` that this call must return as-is."""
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
    return None


class _Emit(Protocol):
    """Run log emitter: free-text messages plus structured events."""

    def __call__(self, msg: str, level: Level = ...) -> None: ...

    def event(self, kind: str, attributes: dict | None = None, step: str = "", level: Level = ...) -> None: ...


def _run_log(project_name: str, loop_name: str, trigger: str, run_id: str, record: dict) -> tuple[SessionLog, _Emit]:
    """Build the one observability pipeline / session log and its ``emit`` function (ADR 0091)."""
    from .observability import Correlation, Event, EventPipeline, RunLogSink, log_event
    from .observability_live import live_sinks

    events = EventPipeline(live_sinks([RunLogSink(project_name, run_id)]))
    correlation = Correlation(project=project_name, run_id=run_id)
    log = SessionLog(run_id, project_name, loop_name, trigger, record.get("spec_hash", ""), pipeline=events)
    log.start()  # INSERT OR IGNORE — on resume the session already exists

    def emit(msg: str, level: Level = Level.INFO):
        events.emit(log_event(msg, correlation, level))

    def emit_event(kind: str, attributes: dict | None = None, step: str = "", level: Level = Level.INFO):
        event_correlation = Correlation(project=project_name, run_id=run_id, step=step)
        events.emit(Event(kind=kind, level=level, correlation=event_correlation, attributes=dict(attributes or {})))

    emit.event = emit_event  # type: ignore[attr-defined]
    return log, cast(_Emit, emit)


def _stored_run_outcome(project_name: str, run_id: str, loop_name: str, record: dict, log: SessionLog, emit) -> dict:
    """Return the stored record's outcome when this run's final write lost a race (reaper/stale check)."""
    current = get_run(run_id, project_name) or record
    log.finish(current["status"])
    emit(f"■ {str(current['status']).upper()} — {loop_name}")
    return current


def _execute_run(
    rn: _Run,
    loop: dict,
    start: RunStart,
    start_i: int,
    record: dict,
    log: SessionLog,
    emit: _Emit,
) -> dict | None:
    """Run setup/context, cancellation context and the step loop; returns a paused/finished record or None."""
    project_name = start.project_name
    loop_name = start.loop_name
    try:
        _build_ctx(
            rn,
            loop_name,
            start.note,
            bool(start.resume_id),
            start.initial_vars,
            operator_note=start.operator_note,
        )
        _grant_human_answer(rn)
        _grant_earlier_rejection(rn)
        # One push branch per run (ADR proposal 0078): bound now, from the start variables, before any step ran — never
        # on resume, whose ctx holds step/LLM/agent outputs.
        target = pushtarget.start(project_name, rn.run_id, record, loop, rn.ctx, resuming=bool(start.resume_id))
        launcher = _get_launcher()

        def _stop_launcher() -> None:
            launcher.stop(rn.run_id)

        with (
            cancellation.active(
                project_name,
                rn.run_id,
                on_stop=_stop_launcher,
                launcher=launcher,
            ),
            pushtarget.run_context(target),
            memory_gateway.loop_policy(loop),
        ):
            paused = _run_steps(rn, loop, start_i, bool(start.resume_id))
        if paused is not None:
            _finish_workdir(rn, paused=True)
            _wake_if_decided(rn, paused)
            return paused
        return None
    except _PauseTransitionPending:
        # The resume raced the pausing run's worktree lease past its timeout (#709). Return the run to its
        # gate and keep the worktree and pause artifacts — the resume can be retried once the lease is free.
        record["status"] = RunStatus.NEEDS_APPROVAL.value
        try:
            _persist(project_name, rn.run_id, record)
        except PreconditionError as e:
            emit(_t(_MSG_RUN_RECORD_NOT_WRITTEN_RUN, e=e))
            return _stored_run_outcome(project_name, rn.run_id, loop_name, record, log, emit)
        return record
    except Exception as e:
        record["status"] = "error"
        record["error"] = str(e)
        rn.abort_failure = classify_exception(e)
        emit(_t(_MSG_RUN_ABORTED, e=e), Level.ERROR)
        emit(traceback.format_exc(limit=_SETUP_TRACEBACK_LIMIT), Level.ERROR)
        return None


def _persist_final_record(
    rn: _Run,
    project_name: str,
    run_id: str,
    loop_name: str,
    record: dict,
    log: SessionLog,
    emit,
) -> dict | None:
    """Persist the final record; returns the stored record on a precondition race, else None."""
    try:
        _persist(project_name, run_id, record)
    except PreconditionError as e:
        # A reaper/stale check has meanwhile ended the run (running → error) and already
        # booked the retry chain and alerts: its record applies, the engine books nothing.
        emit(_t(_MSG_RUN_RECORD_NOT_WRITTEN_RUN, e=e))
        return _stored_run_outcome(project_name, run_id, loop_name, record, log, emit)
    except RunStoreError as e:
        # Unwritable record / corrupt on-disk state / I/O error: log finish, retry chain and alerts still run.
        emit(_t(_MSG_RUN_RECORD_NOT_WRITTEN, e=e))
        _abort_unwritten(rn, e)
    log.finish(record["status"])
    return None


def _announce_run_end(spec: dict, project_name: str, loop_name: str, record: dict, emit) -> None:
    """Update the retry chain (ADR 0036), emit alerts and the final status line."""
    # The state controls alert damping (run_failed is suppressed while the chain is pending; run_exhausted
    # fires exactly once when the budget is used up). Best effort: a store error (full file system) must
    # not skip the alert.
    chain_info = retry_chains.on_run_finished_safe(spec, project_name, loop_name, record)
    sent = _notify(spec, record, retry_state=chain_info.get("state"))
    if sent:
        emit(alert_summary(sent))
    emit(f"■ {record['status'].upper()} — {loop_name}")


def _complete_run(
    rn: _Run,
    spec: dict,
    project_name: str,
    loop_name: str,
    record: dict,
    log: SessionLog,
    emit,
) -> dict:
    """File proposals, end checkpoints/workdir, persist/classify the record and announce the run end."""
    _file_memory_proposals(rn)
    # Always persist variables (not only at approval gates): the record
    # is the only source for {variables} on stateless resume and for
    # forensics — also on pass/error.
    # Durable checkpoint (ADR 0082): BEFORE the workdir cleanup.
    status = str(record["status"])
    _end_checkpoint(rn, status)
    if status in TERMINAL_RUN_STATUSES:
        branch = str(rn.record.get(pushtarget.PUSH_BRANCH_FIELD) or "")
        started = str(rn.record.get("started") or "")
        _drop_step_artifacts(rn.project, rn.run_id, rn.emit, branch=branch, started=started)
    _finish_workdir(rn, paused=False)
    _persist_vars(record, rn.ctx)
    _classify_run(rn)
    record["finished"] = config.utcnow().isoformat()
    current = _persist_final_record(rn, project_name, rn.run_id, loop_name, record, log, emit)
    if current is not None:
        return current
    _announce_run_end(spec, project_name, loop_name, record, emit)
    return record


def _run_loop(
    spec: dict,
    loop: dict,
    start: RunStart,
    with_worktree: bool,
    notes: list[str],
    *,
    snapshot: dict | None = None,
    restored_snapshot: bool = False,
) -> dict:
    """Body of :func:`run_loop` with an already resolved spec snapshot (``snapshot``: the per-run spec
    snapshot stored atomically with a fresh run's record by :func:`_init_record`,
    :mod:`fabrikant.spec_snapshot`; ``restored_snapshot``: the resume runs that stored snapshot)."""
    project_name = start.project_name
    loop_name = start.loop_name
    run_dir = runs_dir_for(project_name)
    if start.run_id and (existing := _existing_run_result(project_name, start.run_id)) is not None:
        return existing
    record, run_id, start_i = _init_record(
        spec, loop, start, run_dir, spec_snapshot=snapshot, restored_snapshot=restored_snapshot
    )
    if not start.resume_id:
        from .runs import CLAIM_KEY_VAR, dedupe_key

        record.setdefault("vars", {})[CLAIM_KEY_VAR] = dedupe_key(start.initial_vars)
    log, emit = _run_log(project_name, loop_name, start.trigger, run_id, record)
    # ctx is bound before the try (empty) so the final record write can
    # always persist the variables — even if the run fails before the ctx build.
    recorded_i = _resume_point(record["steps"]) if start.resume_id else start_i
    rn = _Run(
        spec,
        project_name,
        start.trigger,
        run_id,
        run_dir,
        record,
        log,
        emit,
        worktree=with_worktree,
        step_offset=recorded_i - start_i if start.resume_id else 0,
    )
    for line in notes:
        emit(line)
    paused = _execute_run(rn, loop, start, start_i, record, log, emit)
    if paused is not None:
        return paused
    return _complete_run(rn, spec, project_name, loop_name, record, log, emit)


# ---------------------------------------------------------------- Worker-Pool
