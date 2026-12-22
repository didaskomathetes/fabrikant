"""Step: agent (pluggable backend, e.g. opencode; legacy CLI via cmd).

Module layout: this module keeps the step entrypoint and prompt/context/memory handling;
backend session execution lives in :mod:`fabrikant.steps.agent_session` and session
observability (transcripts, progress, evidence, usage/cost) in
:mod:`fabrikant.steps.agent_observability`. Moved names are re-exported here as identical
objects and patchable collaborators are resolved through this facade.
"""

from __future__ import annotations

import contextlib as contextlib
import json as json
import os as os
import time as time  # patched by tests via the facade; shared module object with the split modules
from dataclasses import dataclass as dataclass
from pathlib import Path

from .. import cancellation as cancellation
from .. import config, pushpolicy
from .. import metrics as metrics
from .. import sandbox as sandbox
from ..backends import AgentBackend as AgentBackend
from ..backends import agent_backend_name
from ..backends import create_backend as create_backend
from ..backends import known_backends as known_backends
from ..backends._oneshot import OneShotCliBackend as OneShotCliBackend
from ..billing import Billing as Billing
from ..billing import for_step as billing_for_step
from ..context import _PLACEHOLDER_RE as _PLACEHOLDER_RE
from ..context import _cap as _cap
from ..context import _substitute, step_workdir
from ..execution.port import DIAGNOSTICS_MARKER as DIAGNOSTICS_MARKER
from ..failures import ConfigError as ConfigError
from ..failures import Failure as Failure
from ..failures import classify_agent_output as classify_agent_output
from ..failures import describe_exit as describe_exit
from ..failures import failed
from ..failures import from_result as from_result
from ..failures import is_context_exhausted as is_context_exhausted
from ..gitops import cleared_tokens as cleared_tokens
from ..gitops import github_env as github_env
from ..gitops import subprocess_env as subprocess_env
from ..gitops import token_overrides as token_overrides
from ..i18n import t as _t
from ..memory import gateway as memory_gateway
from ..memory import run_proposals as memory_proposals
from ..runmodel import FailureKind as FailureKind
from ..runmodel import StepStatus as StepStatus
from ..secrets import _redact as _redact
from ..spec_sources import resolve_relative
from ..tokens import TokenCounts as TokenCounts
from ..validation import validate_branch_name as validate_branch_name
from .agent_observability import (
    _ELLIPSIS,
    _FAILURE_TEXT_CHARS,
    _FAILURE_TEXT_MIN_KEPT,
    _agent_usage,
    _context_exhausted,
    _emit_agent_message,
    _emit_agent_prompt,
    _emit_failure_evidence,
    _emit_liveness,
    _emit_new_agent_messages,
    _failure_tail,
    _has_model_output,
    _liveness,
    _Progress,
    _record_agent_messages,
    _record_cost,
    _record_evidence,
    _restart_reason,
    _session_failed,
    _session_failure,
    _tool_name,
    _ToolCallCounter,
)
from .agent_session import (
    _POLL_INTERVAL_MAX_S,
    _POLL_INTERVAL_MIN_S,
    _RUN_ID_PROMPT_NOTE,
    RESULT_BRANCHES_KEY,
    _apply_github_identity,
    _apply_result_anchors,
    _apply_run_id,
    _cancel_and_flush_agent,
    _detected_billing,
    _step_agent_backend,
)
from .extra_context import render_extra_context, unresolved_issue_vars_failure, with_human_decision
from .shell import RUN_ID_ENV as RUN_ID_ENV
from .shell import _step_shell
from .shell import run_id_env as run_id_env

__all__ = [
    "billing_for_step",
    "RESULT_BRANCHES_KEY",
    "_ELLIPSIS",
    "_FAILURE_TEXT_CHARS",
    "_FAILURE_TEXT_MIN_KEPT",
    "_POLL_INTERVAL_MAX_S",
    "_POLL_INTERVAL_MIN_S",
    "_Progress",
    "_RUN_ID_PROMPT_NOTE",
    "_ToolCallCounter",
    "_agent_usage",
    "_apply_github_identity",
    "_apply_result_anchors",
    "_apply_run_id",
    "_cancel_and_flush_agent",
    "_context_exhausted",
    "_detected_billing",
    "_emit_agent_message",
    "_emit_agent_prompt",
    "_emit_failure_evidence",
    "_emit_liveness",
    "_emit_new_agent_messages",
    "_failure_tail",
    "_has_model_output",
    "_liveness",
    "_record_agent_messages",
    "_record_cost",
    "_record_evidence",
    "_restart_reason",
    "_run_agent",
    "_session_failure",
    "_session_failed",
    "_step_agent",
    "_step_agent_backend",
    "_tool_name",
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
    prompt = with_human_decision(_substitute(prompt, ctx) + render_extra_context(ctx, step, emit), ctx)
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
