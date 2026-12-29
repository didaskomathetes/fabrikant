"""Step: agent (pluggable backend, e.g. opencode; legacy CLI via cmd).

Agent backend session execution lives in :mod:`fabrikant.steps.agent_session` and its
observability in :mod:`fabrikant.steps.agent_observability`; every moved name is re-exported
here as the identical object, and the imports below stay on this module so existing patch
targets (``create_backend``, ``identity_env``, ``OneShotCliBackend``, ``time`` …) keep working.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .. import cancellation, config, metrics, pushpolicy, sandbox
from ..backends import AgentBackend, agent_backend_name, create_backend, known_backends
from ..backends._oneshot import OneShotCliBackend
from ..billing import Billing
from ..billing import for_step as billing_for_step
from ..context import _PLACEHOLDER_RE, _cap, _substitute, step_workdir
from ..execution.port import DIAGNOSTICS_MARKER
from ..failures import (
    ConfigError,
    Failure,
    classify_agent_output,
    describe_exit,
    failed,
    from_result,
    github_auth_blocked,
    github_auth_excerpt,
    is_context_exhausted,
    is_github_auth_failure,
    is_strong_github_auth_failure,
)
from ..gitops import cleared_tokens, identity_env, subprocess_env, token_expiry_problem, token_overrides
from ..i18n import t as _t
from ..memory import gateway as memory_gateway
from ..memory import run_proposals as memory_proposals
from ..runmodel import FailureKind, StepStatus
from ..secrets import _redact
from ..spec_sources import resolve_relative
from ..tokens import TokenCounts
from ..validation import validate_branch_name
from .agent_observability import (
    _AUTH_EVIDENCE_KEYS,
    _AUTH_TAIL_KEYS,
    _ELLIPSIS,
    _FAILURE_TEXT_CHARS,
    _FAILURE_TEXT_MIN_KEPT,
    _GITHUB_COMMAND,
    _GITHUB_TOOL,
    _POD_REASON,
    _POD_TERMINATED_REASON,
    _RETRY_RECENT_PROGRESS_FRACTION,
    _SHELL_TOOL,
    _agent_usage,
    _auth_excerpt,
    _auth_text,
    _block_github_retry,
    _context_exhausted,
    _done_session_summary,
    _emit_agent_message,
    _emit_agent_prompt,
    _emit_failure_evidence,
    _emit_liveness,
    _emit_new_agent_messages,
    _exit_code_failure,
    _failure_output_fields,
    _failure_tail,
    _github_auth_blocked,
    _github_auth_evidence,
    _has_model_output,
    _liveness,
    _log_final_text,
    _lost_sandbox_failure,
    _lost_sandbox_summary,
    _may_reach_github,
    _message_tool_candidates,
    _Progress,
    _record_agent_messages,
    _record_cost,
    _record_evidence,
    _restart_reason,
    _sandbox_lost_reason,
    _session_failed,
    _session_failure,
    _tool_call_auth_evidence,
    _tool_call_completed_ok,
    _tool_name,
    _ToolCallCounter,
)
from .agent_session import (
    _ERROR_BACKOFF_MAX_S,
    _ERROR_BACKOFF_STEP_S,
    _MIN_RETRY_BUDGET_S,
    _POLL_INTERVAL_MAX_S,
    _POLL_INTERVAL_MIN_S,
    _RETRY_BACKOFF_STEP_S,
    _RUN_ID_PROMPT_NOTE,
    EARLIER_SESSION_INTERRUPTED,
    RESULT_BRANCHES_KEY,
    _abort_agent_session,
    _agent_timeout_evidence,
    _agent_timeout_kind,
    _agent_timeout_result,
    _AgentAttempt,
    _AgentPollState,
    _AgentRun,
    _apply_github_identity,
    _apply_result_anchors,
    _apply_run_id,
    _attempt_done,
    _attempt_failed,
    _attempt_timeout,
    _await_attempt,
    _cancel_and_flush_agent,
    _deadline_expired,
    _detected_billing,
    _emit_agent_retry,
    _ensure_egress,
    _finish_done_agent_session,
    _flush_agent_messages,
    _flush_agent_timeout_transcript,
    _flush_canceled_attempt,
    _handle_failed_agent_session,
    _identity_attempt_failure,
    _poll_agent_session,
    _poll_attempt,
    _previous_attempt_result,
    _refresh_identity_env,
    _refresh_stale_partial,
    _resolve_agent_stale_after,
    _retry_backoff_s,
    _run_agent_attempt,
    _salvage_or_cancel,
    _sandbox_github_token_error,
    _start_agent_attempt,
    _step_agent_backend,
    _validate_agent_backend_config,
    _wait_in_attempt,
)
from .extra_context import (
    prompt_values,
    render_extra_context,
    unresolved_issue_vars_failure,
    with_human_decision,
    with_run_note,
)
from .shell import RUN_ID_ENV, _step_shell, run_id_env

__all__ = [
    "_abort_agent_session",
    "agent_backend_name",
    "_agent_timeout_evidence",
    "_agent_timeout_kind",
    "_agent_timeout_result",
    "_agent_usage",
    "_AgentAttempt",
    "AgentBackend",
    "_AgentPollState",
    "_AgentRun",
    "annotations",
    "Any",
    "_apply_github_identity",
    "_apply_result_anchors",
    "_apply_run_id",
    "_attempt_done",
    "_attempt_failed",
    "_attempt_timeout",
    "_AUTH_EVIDENCE_KEYS",
    "_auth_excerpt",
    "_AUTH_TAIL_KEYS",
    "_auth_text",
    "_await_attempt",
    "Billing",
    "billing_for_step",
    "_block_github_retry",
    "Callable",
    "_cancel_and_flush_agent",
    "cancellation",
    "_cap",
    "classify_agent_output",
    "cleared_tokens",
    "config",
    "ConfigError",
    "_context_exhausted",
    "contextlib",
    "create_backend",
    "dataclass",
    "_deadline_expired",
    "describe_exit",
    "_detected_billing",
    "DIAGNOSTICS_MARKER",
    "_done_session_summary",
    "EARLIER_SESSION_INTERRUPTED",
    "_ELLIPSIS",
    "_emit_agent_message",
    "_emit_agent_prompt",
    "_emit_agent_retry",
    "_emit_failure_evidence",
    "_emit_liveness",
    "_emit_new_agent_messages",
    "_ensure_egress",
    "_ERROR_BACKOFF_MAX_S",
    "_ERROR_BACKOFF_STEP_S",
    "failed",
    "Failure",
    "_exit_code_failure",
    "_failure_output_fields",
    "_failure_tail",
    "_FAILURE_TEXT_CHARS",
    "_FAILURE_TEXT_MIN_KEPT",
    "FailureKind",
    "field",
    "_finish_done_agent_session",
    "_flush_agent_messages",
    "_flush_agent_timeout_transcript",
    "_flush_canceled_attempt",
    "from_result",
    "_github_auth_blocked",
    "github_auth_blocked",
    "_github_auth_evidence",
    "github_auth_excerpt",
    "_GITHUB_COMMAND",
    "identity_env",
    "_GITHUB_TOOL",
    "_handle_failed_agent_session",
    "_has_model_output",
    "_identity_attempt_failure",
    "is_context_exhausted",
    "is_github_auth_failure",
    "is_strong_github_auth_failure",
    "json",
    "known_backends",
    "_liveness",
    "_log_final_text",
    "_lost_sandbox_failure",
    "_lost_sandbox_summary",
    "_may_reach_github",
    "memory_gateway",
    "_memory_offered",
    "memory_proposals",
    "_message_tool_candidates",
    "metrics",
    "_MIN_RETRY_BUDGET_S",
    "OneShotCliBackend",
    "os",
    "Path",
    "_PLACEHOLDER_RE",
    "_poll_agent_session",
    "_poll_attempt",
    "_POLL_INTERVAL_MAX_S",
    "_POD_REASON",
    "_POD_TERMINATED_REASON",
    "_POLL_INTERVAL_MIN_S",
    "_previous_attempt_result",
    "_Progress",
    "_RETRY_RECENT_PROGRESS_FRACTION",
    "pushpolicy",
    "re",
    "_record_agent_messages",
    "_record_cost",
    "_record_evidence",
    "_redact",
    "_refresh_identity_env",
    "_refresh_stale_partial",
    "prompt_values",
    "render_extra_context",
    "_resolve_agent_stale_after",
    "resolve_relative",
    "_restart_reason",
    "RESULT_BRANCHES_KEY",
    "_retry_backoff_s",
    "_RETRY_BACKOFF_STEP_S",
    "_RETRY_RECENT_PROGRESS_FRACTION",
    "_run_agent",
    "_run_agent_attempt",
    "RUN_ID_ENV",
    "run_id_env",
    "_RUN_ID_PROMPT_NOTE",
    "_salvage_or_cancel",
    "sandbox",
    "_sandbox_github_token_error",
    "_sandbox_lost_reason",
    "_session_failed",
    "_session_failure",
    "_SHELL_TOOL",
    "_start_agent_attempt",
    "_step_agent",
    "_step_agent_backend",
    "_step_shell",
    "step_workdir",
    "StepStatus",
    "subprocess_env",
    "_substitute",
    "_t",
    "time",
    "token_expiry_problem",
    "token_overrides",
    "TokenCounts",
    "_tool_call_auth_evidence",
    "_tool_call_completed_ok",
    "_tool_name",
    "_ToolCallCounter",
    "unresolved_issue_vars_failure",
    "_validate_agent_backend_config",
    "validate_branch_name",
    "_wait_in_attempt",
    "with_human_decision",
    "with_run_note",
]


def _step_agent(ctx: dict, step: dict, emit) -> dict:
    """Agent step: pluggable backend (e.g. opencode) or legacy CLI (cmd).

    One-shot CLI backends and the legacy CLI path (a shell step) carry `FABRIKANT_RUN_ID`
    (ADR 0094) so helpers the agent calls stamp this run's id; for the shared `opencode serve`
    backend (whose env cannot be set per step) the prompt names the run id to pass via `--run`.
    Backend choice: step['backend'] > FABRIKANT_AGENT_BACKEND.
    opencode: endpoint/model from step or FABRIKANT_AGENT_ENDPOINT / FABRIKANT_AGENT_MODEL.
    Prompt: step['prompt'] (inline) or step['prompt_file'] (file, relative to the spec,
    fallback fabrikant root — ADR 0047; {vars} are substituted).

    The early workflow-permission check compares the worktree with its HEAD at step start: it assumes a
    clean worktree (the git step commits the previous step's changes); pre-existing changes count as this
    step's change. Session memory proposals are taken before that early return, so a failed check drops none.
    """
    prompt = (step.get("prompt") or "").strip()
    if not prompt and step.get("prompt_file"):
        pf = resolve_relative(step["prompt_file"], ctx.get("spec_path"))
        if not pf.is_file():
            return failed(_t("steps.agent.prompt_file_missing", pf=pf), FailureKind.ENVIRONMENT)
        prompt = pf.read_text(encoding="utf-8").strip()
    if not prompt:
        return failed(_t("steps.agent.agent_step_prompt_or_prompt"), FailureKind.ENVIRONMENT)
    if missing := unresolved_issue_vars_failure(prompt, ctx, step):
        return missing
    template = prompt
    prompt = with_human_decision(
        with_run_note(_substitute(prompt, prompt_values(ctx)) + render_extra_context(ctx, step, emit), ctx, template),
        ctx,
    )
    workdir = step_workdir(ctx, step)
    with_memory = _memory_offered(ctx, step)
    if with_memory:
        prompt += memory_proposals.prepare(workdir)
    workdir_path = Path(workdir)
    base_head = pushpolicy.worktree_head(workdir_path)
    with memory_gateway.session(str(ctx.get("run_id") or "") if with_memory else ""):
        res = _run_agent(ctx, step, emit, prompt)
    if with_memory:
        memory_proposals.take(workdir, str(ctx["run_id"]), str(step.get("name") or "agent"), emit)
    if res.get("ok", True) and (unwritable := pushpolicy.unwritable_change(workdir_path, base_head)):
        paths, permission = unwritable
        return failed(
            _t("pushpolicy.unwritable_change", paths=", ".join(paths), permission=permission),
            FailureKind.OUTCOME,
            output="\n".join(paths),
        )
    return res


def _memory_offered(ctx: dict, step: dict) -> bool:
    """Whether the session takes part in the memory exchange (ADR 0095): on unless the step says ``memory: false``;
    only in a run (reads are recorded and proposals kept per run). Reading also needs the loop's consent and a
    configured gateway (:func:`fabrikant.memory.gateway.read_allowed`)."""
    return step.get("memory", True) is not False and bool(ctx.get("run_id")) and bool(ctx.get("project"))


def _run_agent(ctx: dict, step: dict, emit, prompt: str) -> dict:
    """Run the session with the finished prompt: a backend, or the legacy agent CLI via ``cmd``."""
    backend_name = agent_backend_name(step)
    if backend_name:
        return _step_agent_backend(ctx, step, emit, backend_name, prompt)
    # Legacy: agent CLI via cmd (e.g. claude -p {prompt_file})
    cmd = (step.get("cmd") or "").strip()
    if not cmd:
        emit(_t("steps.agent.agent_step_without_cmd_backend"))
        return {"ok": True, "summary": "skipped (no agent backend)"}
    prompt_file = config.RUNS_DIR / ctx["project"] / f"{ctx['run_id']}-{step.get('name', 'agent')}.prompt.md"
    prompt_file.parent.mkdir(parents=True, exist_ok=True)
    prompt_file.write_text(prompt)
    ctx2 = dict(ctx, prompt_file=str(prompt_file))
    return _step_shell(ctx2, {**step, "cmd": _substitute(cmd, ctx2)}, emit)
