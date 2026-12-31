"""Agent backend session execution (extracted from :mod:`fabrikant.steps.agent`).

Owns backend validation, GitHub identity/result-anchor/run-id setup, billing detection,
the multi-attempt session loop with polling and backoff, transient-error restart decisions,
timeout/liveness classification and cancel/orphan cleanup. Collaborators that tests patch on
:mod:`fabrikant.steps.agent` (``create_backend``, ``OneShotCliBackend``, ``identity_env``,
``_cancel_and_flush_agent``) are resolved through that facade at call time.
"""

from __future__ import annotations

import contextlib
import os
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from types import ModuleType
from typing import Any

from .. import cancellation, egress, hosting, metrics, pushpolicy, sandbox
from ..backends import AgentBackend, known_backends
from ..backends._oneshot import OneShotCliBackend
from ..billing import Billing
from ..billing import for_step as billing_for_step
from ..connections import InvalidConnection
from ..context import _PLACEHOLDER_RE, _cap, _substitute, step_workdir
from ..failures import (
    ConfigError,
    failed,
    is_context_exhausted,
    is_github_auth_failure,
)
from ..gitops import cleared_tokens, subprocess_env, token_expiry_problem, token_overrides
from ..hosting.gitlab import GITLAB_ROLE_TOKEN_ENV
from ..i18n import t as _t
from ..live_output import LiveOutput
from ..runmodel import FailureKind, StepStatus
from ..secrets import _redact
from ..validation import validate_branch_name
from .agent_observability import (
    _RETRY_RECENT_PROGRESS_FRACTION,
    _agent_usage,
    _done_session_summary,
    _emit_agent_prompt,
    _emit_failure_evidence,
    _emit_liveness,
    _emit_new_agent_messages,
    _failure_tail,
    _github_auth_blocked,
    _github_auth_evidence,
    _has_model_output,
    _liveness,
    _log_final_text,
    _Progress,
    _record_agent_messages,
    _record_cost,
    _record_evidence,
    _restart_reason,
    _session_failed,
    _session_failure,
    _ToolCallCounter,
)
from .shell import RUN_ID_ENV, run_id_env


def _a() -> ModuleType:
    """The :mod:`fabrikant.steps.agent` facade, resolved lazily (it imports this module)."""
    from . import agent

    return agent


def _oneshot() -> type[OneShotCliBackend]:
    """The one-shot CLI backend class as patched on the facade (keeps ``isinstance`` narrowing typed)."""
    return _a().OneShotCliBackend


# Pause between two polls of a running agent session: short at first, so a quick session ends the step at
# once, then doubled up to the maximum, so a long one is not polled more often than needed.
_POLL_INTERVAL_MIN_S = 0.5


_POLL_INTERVAL_MAX_S = 15.0


# Backoff after a failed poll: grows by the step per consecutive error, up to the maximum (ADR 0012).
_ERROR_BACKOFF_STEP_S = 5


_ERROR_BACKOFF_MAX_S = 30


# Backoff between attempts (grows linearly with the attempt number).
_RETRY_BACKOFF_STEP_S = 5


# A retry needs at least this much of its own budget left to be useful; otherwise the previous
# failure ends the step (and a stale session is salvaged instead of being discarded for a tiny retry).
_MIN_RETRY_BUDGET_S = 60


def _retry_backoff_s(attempt: int, max_retries: int, deadline: float) -> int | None:
    """Backoff seconds when another attempt after `attempt` still fits before `deadline`, else None."""
    if attempt >= max_retries:
        return None
    wait_s = _RETRY_BACKOFF_STEP_S * (attempt + 1)
    return wait_s if time.time() + wait_s + _MIN_RETRY_BUDGET_S <= deadline else None


def _emit_agent_retry(
    emit, backend_name: str, reason: str, wait: int, attempt: int, max_retries: int, *, prose: bool = False
) -> None:
    """Emit the retry notice for a restarted session (existing i18n keys, literal for the i18n guard)."""
    kw = {"backend_name": backend_name, "v2": str(reason)[:80], "wait": wait, "v4": attempt + 2, "v5": max_retries + 1}
    if prose:
        emit(_t("steps.agent.agent_prose_failure_retry_in", **kw))
    else:
        emit(_t("steps.agent.agent_transient_error_retry_in", **kw))


def _apply_github_identity(be: AgentBackend, step: dict) -> str | None:
    """`github_identity: dev|reviewer` → `gh`/`git` in the agent process runs as this identity (ADR 0010).

    The role selects the code-host identity on both hosts (ADR 0062 amendment decision 5): GitHub
    sets the role's token and identity marker, GitLab sets the role's token as
    ``FABRIKANT_GITLAB_TOKEN`` and clears all other code-host tokens. One-shot CLI backends only:
    `opencode serve` is a foreign process whose env the step cannot set. Without an identity,
    one-shot agents on the host still get the project settings (token file, `commit_via` for
    `python -m fabrikant.push`); on GitHub only the GitLab role tokens are cleared, on GitLab all
    code-host tokens are cleared (no mixing of hosts, ADR 0062 amendment decision 6). In the
    sandbox (ADR 0054), by contrast, NO token: without `github_identity` all token variables are
    empty — otherwise every container would silently carry the project's builder token (GitHub is
    reachable via the egress proxy). All paths name the resolved host in the env (decision 4). With
    an identity a rejected sandbox result fails the step instead of restarting the session (#595).
    Returns an error message or None."""
    role = str(step.get("github_identity") or "").strip()
    hosting_env = hosting.subprocess_env()
    if not role:
        if isinstance(be, _oneshot()) and sandbox.sandbox_enabled():
            be.extra_env = {**cleared_tokens(), **hosting_env}
        elif isinstance(be, _oneshot()):
            # Override inherited global tokens (empty = `gh` ignores them), otherwise `gh` runs as the wrong identity.
            # GitLab role tokens never reach a host agent without an identity, on any project. The push policy
            # travels along: `python -m fabrikant.push` enforces it (ADR proposal 0078). On a GitLab project no
            # token of either host is inherited (no mixing of hosts, ADR 0062 amendment decision 6).
            if hosting.resolve_kind() == "gitlab":
                be.extra_env = {**cleared_tokens(), **subprocess_env(), **hosting_env, **pushpolicy.subprocess_env()}
            else:
                be.extra_env = {
                    **token_overrides(),
                    **subprocess_env(),
                    **hosting_env,
                    **pushpolicy.subprocess_env(),
                    **dict.fromkeys(GITLAB_ROLE_TOKEN_ENV.values(), ""),
                }
        return None
    if not isinstance(be, _oneshot()):
        return _t("steps.agent.github_identity_only_for_cli", v1=be.name)
    try:
        be.extra_env = _a().identity_env(role)
    except (RuntimeError, ValueError) as e:
        return f"github_identity {role!r}: {e}"
    # With a GitHub identity the agent pushes and posts itself: a rejected result is not restarted (#595),
    # a fresh session would repeat those external effects (replies, pushes) from scratch.
    be.retry_rejected_result = False
    return None


RESULT_BRANCHES_KEY = sandbox.RESULT_BRANCHES_KEY


# Prompt note for agent backends that cannot set per-step env (the shared `opencode serve`
# process): the agent gets the run id to pass to fabrikant helpers explicitly (#623).
# Fixed English warning appended to a restarted session prompt (model prompts never depend on FABRIKANT_LANG).
EARLIER_SESSION_INTERRUPTED = (
    "\n\n---\nAn earlier session of this agent step was interrupted. It may already have pushed commits or posted "
    "comments, reviews or replies on GitHub. Before repeating any GitHub action, check the remote branches and "
    "existing comments and replies so you do not duplicate them."
)

_RUN_ID_PROMPT_NOTE = (
    "\n\n---\n"
    "Fabrikant run id: {run_id}. This backend cannot set per-step environment variables, so "
    "`$FABRIKANT_RUN_ID` is not set. When you call a fabrikant helper (e.g. `pr-status.py "
    "post-review`), pass `--run {run_id}` (or prefix the command with `FABRIKANT_RUN_ID={run_id}`) "
    "so it uses this run's id."
)


def _apply_run_id(be: AgentBackend, ctx: dict) -> str:
    """Carry this run's id into the agent step (ADR 0094).

    Helpers the agent calls (`pr-status.py post-review`) stamp their markers with it, so the shell
    `posted` check matches this run. Not a secret (config.py's env list). One-shot CLI backends get
    it in the env on the host and in the sandbox/step-pod runtimes (same `extra_env`), like shell
    steps (`run_id_env`). The shared `opencode serve` backend cannot set per-step env, so it returns
    a prompt note naming the run id to pass via `--run`; otherwise returns ""."""
    env = run_id_env(ctx)
    if not env:
        return ""
    if isinstance(be, _oneshot()):
        be.extra_env.update(env)
        return ""
    return _RUN_ID_PROMPT_NOTE.format(run_id=env[RUN_ID_ENV])


def _apply_result_anchors(be: AgentBackend, ctx: dict, step: dict) -> str | None:
    """`result_branches: [...]` → the isolated result may descend from these branches' heads (#581).

    For a step whose prompt checks out another branch in the container (e.g. the PR branch of a reply
    loop): each name is rendered with the run context and becomes the host ref `refs/remotes/origin/<name>`,
    which `sandbox.prepare_exchange` pins at exchange start (ADR 0054 amendment 2026-12-16). Names that
    stay empty or unresolved (`{var}` unknown in this run) are skipped — the base alone applies, as before.
    Only one-shot CLI backends exchange via the sandbox; for others the key has no effect. Returns an
    error message (invalid branch name) or None."""
    if not isinstance(be, _oneshot()):
        return None
    raw = step.get(RESULT_BRANCHES_KEY) or []
    refs = []
    for item in [raw] if isinstance(raw, str) else raw:
        name = _substitute(str(item), ctx).strip()
        if not name or _PLACEHOLDER_RE.search(name):
            continue
        try:
            refs.append(sandbox.origin_branch_ref(validate_branch_name(name)))
        except ValueError as e:
            return f"{RESULT_BRANCHES_KEY}: {e}"
    be.result_refs = tuple(refs)
    return None


def _detected_billing(be: AgentBackend) -> Billing:
    """Billing mode the backend derives from its auth (optional part of the port)."""
    detect = getattr(be, "billing", None)
    detected = detect() if callable(detect) else None
    return detected if isinstance(detected, Billing) else Billing.UNKNOWN


def _cancel_and_flush_agent(
    be: AgentBackend,
    sid: str,
    workdir: str,
    emit,
    lg,
    sname: str,
    emitted_n: int,
    recorded_n: int,
    tool_counter: _ToolCallCounter,
    last: dict,
) -> None:
    """Stop the backend session and flush its transcript/partial output before RunCanceled (ADR 0081/0098)."""
    with contextlib.suppress(Exception):
        be.cancel(sid, workdir)
    with contextlib.suppress(Exception):
        messages = be.transcript(sid, workdir)
        _emit_new_agent_messages(emit, messages, emitted_n, flush=True)
        if lg is not None:
            _record_agent_messages(lg, messages, recorded_n, sname, flush=True, counter=tool_counter)
    with contextlib.suppress(Exception):
        partial = be.partial_output(sid) if isinstance(be, _oneshot()) else {}
        if isinstance(partial, dict) and partial:
            _emit_failure_evidence(emit, {**last, **partial})


def _refresh_identity_env(be: AgentBackend, role: str) -> str | None:
    """Re-read the role's current token into the backend env before a retry; preserves other env (run id)."""
    if not role or not isinstance(be, _oneshot()):
        return None
    try:
        fresh = _a().identity_env(role)
    except (RuntimeError, ValueError) as e:
        return f"github_identity {role!r}: {e}"
    be.extra_env = {**be.extra_env, **fresh}
    return None


def _sandbox_github_token_error(role: str, timeout: int, emit) -> str | None:
    """Fail-fast preflight for a sandboxed identity whose token would expire during the step (#534)."""
    if not role or not sandbox.sandbox_enabled():
        return None
    problem = token_expiry_problem(role, timeout_s=timeout)
    if problem:
        emit(f"  ERROR: {problem}")
    return problem


def _identity_attempt_failure(be: AgentBackend, role: str, attempt: int, timeout: int, emit) -> dict | None:
    """The failure that stops an attempt for a GitHub identity, or None: a retry re-reads the token first,
    every attempt refuses a sandboxed token that would expire during it (#534)."""
    if attempt > 0 and (err := _refresh_identity_env(be, role)):
        return failed(err, FailureKind.ENVIRONMENT)
    if problem := _sandbox_github_token_error(role, timeout, emit):
        return failed(problem, FailureKind.TRANSIENT, reason="github-token-expiry")
    return None


def _flush_agent_messages(
    emit, lg, sname: str, messages: list[dict], state: _AgentPollState, tool_counter: _ToolCallCounter
) -> None:
    """Flush the rest of a finished session's transcript to the output and the run log."""
    state.emitted_n = _emit_new_agent_messages(emit, messages, state.emitted_n, flush=True)
    if lg is not None:
        state.recorded_n = _record_agent_messages(
            lg, messages, state.recorded_n, sname, flush=True, counter=tool_counter
        )


def _refresh_stale_partial(last: dict, be: AgentBackend, sid: str) -> dict:
    """Merge the backend's refreshed partial snapshot (tails, pod diagnostics) into a stale result."""
    partial_fn = getattr(be, "partial_output", None)
    if not callable(partial_fn):
        return last
    partial = partial_fn(sid)
    if not isinstance(partial, dict):
        return last
    return {**last, **{k: v for k, v in partial.items() if v is not None and v != "" and v != {}}}


def _handle_failed_agent_session(
    be: AgentBackend,
    sid: str,
    workdir: str,
    emit,
    lg,
    sname: str,
    state: _AgentPollState,
    tool_counter: _ToolCallCounter,
    last: dict,
    backend_name: str,
    model: str,
    carry: dict,
    billing: Billing,
    identity_role: str,
    attempt: int,
    max_retries: int,
    wait,
    deadline: float,
    restart_on_lost_sandbox: bool = False,
    cancel_requested: Callable[[], bool] | None = None,
) -> tuple[dict | None, dict]:
    """Finish a failed session: flush, restart on transient/prose errors, otherwise return its result.

    A stale session (`_stale_failure`) is left running by the backend: a restarted attempt cancels
    and discards it as before, a step that ends instead salvages a sandbox session's work (#1077)."""
    stale = bool(last.get("stale"))
    if not stale:
        be.cancel(sid, workdir)
    messages = be.transcript(sid, workdir)
    _flush_agent_messages(emit, lg, sname, messages, state, tool_counter)
    text = str(last.get("text") or "")
    auth_evidence = _github_auth_evidence(last, messages)
    acts_on_github = bool(identity_role)
    auth_retryable = acts_on_github and (is_github_auth_failure(text) or bool(auth_evidence))
    exhausted = is_context_exhausted(text) and not last.get("sandbox_lost")
    failure = _session_failure(
        last,
        auth_retryable=auth_retryable,
        auth_evidence=auth_evidence,
        acts_on_github=acts_on_github,
        restart_on_lost_sandbox=restart_on_lost_sandbox,
    )
    reason = _restart_reason(last, failure)
    wait_s = _retry_backoff_s(attempt, max_retries, deadline) if reason and not exhausted else None
    if wait_s is not None:
        if stale:
            be.cancel(sid, workdir)
            last = _refresh_stale_partial(last, be, sid)
        # Flush the evidence before restarting (#427): a stale session the retry heals must still
        # leave its partial output in the run log — `_session_failed` never runs on this path.
        _emit_failure_evidence(emit, last)
        _emit_liveness(emit, last)
        _emit_agent_retry(
            emit, backend_name, auth_evidence or text, wait_s, attempt, max_retries, prose=reason == "prose"
        )
        try:
            wait(wait_s)
        except cancellation.RunCanceled:
            _a()._cancel_and_flush_agent(
                be, sid, workdir, emit, lg, sname, state.emitted_n, state.recorded_n, tool_counter, last
            )
            raise
        return None, carry
    canceled = False
    if stale:
        canceled = _salvage_or_cancel(be, sid, workdir, emit, cancel_requested=cancel_requested)
        last = _refresh_stale_partial(last, be, sid)
    usage = _agent_usage(last, backend_name, model, carry, billing)
    _record_cost(lg, sname, usage, last)
    if canceled:
        _emit_failure_evidence(emit, last)
        _emit_liveness(emit, last)
        raise cancellation.RunCanceled()
    result = _session_failed(
        last,
        sid,
        usage,
        emit,
        auth_retryable=auth_retryable,
        auth_evidence=auth_evidence,
        acts_on_github=acts_on_github,
        restart_on_lost_sandbox=restart_on_lost_sandbox,
    )
    return result, carry


def _finish_done_agent_session(
    sid: str,
    emit,
    lg,
    sname: str,
    last: dict,
    messages: list[dict],
    t0: float,
    backend_name: str,
    model: str,
    carry: dict,
    billing: Billing,
    identity_role: str,
    attempt: int,
    max_retries: int,
    wait,
    deadline: float,
    sandbox_enabled: bool = False,
) -> tuple[dict | None, dict]:
    """Finish a `done` session: log/usage, then fail (or retry with a fresh token) when GitHub auth was blocked.

    A sandboxed session without `github_identity` only notes a GitHub login attempt: the sandbox has no
    credential on purpose and the engine pushes later, so the following steps judge the result (#1082)."""
    final_txt = str(last.get("text") or "").strip()
    _log_final_text(emit, lg, sname, final_txt, messages)
    auth_evidence = _github_auth_evidence(last, messages)
    if auth_evidence or _github_auth_blocked(final_txt):
        output_text = auth_evidence or _redact(final_txt)
        if sandbox_enabled and not identity_role:
            # A sandbox has no GitHub credential on purpose: a gh call there fails with a login
            # message however unimportant it was, and the engine pushes the changes later (#1082).
            emit(
                _t(
                    "steps.agent.agent_tried_github_without_login",
                    sid=sid,
                    text=_failure_tail(output_text),
                )
            )
        else:
            # A clean session exit is not a pass when GitHub rejected the token and the deliverable
            # (push/reply) never landed (#534).
            emit(f"  agent final reported a GitHub authentication failure (session {sid})")
            wait_s = _retry_backoff_s(attempt, max_retries, deadline) if identity_role else None
            if wait_s is not None:
                _emit_agent_retry(emit, backend_name, output_text, wait_s, attempt, max_retries)
                wait(wait_s)
                return None, carry
            usage = _agent_usage(last, backend_name, model, carry, billing)
            _record_cost(lg, sname, usage, last)
            kind = FailureKind.TRANSIENT if identity_role else FailureKind.ENVIRONMENT
            return failed(
                f"agent session reported a GitHub authentication failure: {_failure_tail(output_text)} (session {sid})",
                kind,
                usage=usage,
                output=_cap(output_text),
            ), carry
    usage = _agent_usage(last, backend_name, model, carry, billing)
    _record_cost(lg, sname, usage, last)
    return {
        "ok": True,
        "summary": _done_session_summary(last, usage, t0),
        "output": _cap(last.get("text", "")),
        "agent_session": sid,
        "usage": usage,
    }, carry


def _resolve_agent_stale_after(step: dict) -> int:
    """The backend stale window; ``0`` is the explicit opt-out (ADR 0081), a missing value uses the env/default."""
    raw = step.get("stale_after")
    raw = os.environ.get("FABRIKANT_AGENT_STALE_AFTER", 900) if raw is None else raw
    return int(str(raw))


def _validate_agent_backend_config(backend_name: str, endpoint: str, model: str) -> dict | None:
    """Validate the known backend name and its endpoint/model requirements; the failure result or None."""
    if backend_name not in known_backends():
        raise ConfigError(
            _t(
                "steps.agent.agent_step_unknown_backend_available",
                backend_name=backend_name,
                v2=", ".join(known_backends()),
            )
        )
    if backend_name == "opencode":
        # In the sandbox (ADR 0054) the config comes from the LLM connection — the endpoint
        # is ignored, only the model (<connection>/<model>) is needed.
        if not model or (not endpoint and not sandbox.sandbox_enabled()):
            return failed(
                _t("steps.agent.opencode_backend_endpoint_model_missing"),
                FailureKind.ENVIRONMENT,
            )
    elif backend_name not in ("codex", "copilot") and not model:
        # claude_code: endpoint is irrelevant (CLI backend), only model needed
        # (codex/copilot: model optional — the CLI has a default model)
        return failed(
            _t("steps.agent.backend_model_missing_step_model", backend_name=backend_name), FailureKind.ENVIRONMENT
        )
    return None


def _salvage_or_cancel(
    be: AgentBackend,
    sid: str,
    workdir: str,
    emit,
    cancel_requested: Callable[[], bool] | None = None,
) -> bool:
    """Stop a timed-out or stale session: take over a sandbox session's work if supported, else cancel.

    ``cancel_requested`` is polled during the takeover wait at the normal polling rate and checked
    fresh before the host applies a taken-over result and again after the takeover. A cancel during
    or after the apply does not undo it: the changes stay in the worktree. Returns whether a cancel
    was requested by the end of the takeover (whether or not the result was already applied): the
    caller flushes the transcript/evidence and records usage before raising ``RunCanceled``."""
    salvage = getattr(be, "salvage_timeout", None)
    if callable(salvage):
        try:
            warning = salvage(sid, workdir, cancel_requested=cancel_requested)
        except Exception as e:  # noqa: BLE001 - best effort takeover must not break the timeout result
            warning = str(e)
            with contextlib.suppress(Exception):
                be.cancel(sid, workdir)
        if warning:
            emit(f"  ⚠ {warning}")
    else:
        be.cancel(sid, workdir)
    return cancel_requested is not None and cancel_requested()


def _flush_agent_timeout_transcript(
    be: AgentBackend,
    sid: str,
    workdir: str,
    emit,
    lg,
    sname: str,
    emitted_n: int,
    recorded_n: int,
    tool_counter: _ToolCallCounter,
    cancel_requested: Callable[[], bool] | None = None,
) -> bool:
    """Cancel a timed-out session and flush its remaining transcript to the log (best effort).

    Returns whether a cancel request arrived during the takeover; the caller still records usage
    and evidence before raising ``RunCanceled``."""
    canceled = _salvage_or_cancel(be, sid, workdir, emit, cancel_requested=cancel_requested)
    # suppress: in the timeout case the backend may be gone — a transcript error must not additionally
    # crash the (already failed) step.
    with contextlib.suppress(Exception):
        messages = be.transcript(sid, workdir)
        _emit_new_agent_messages(emit, messages, emitted_n, flush=True)
        if lg is not None:
            _record_agent_messages(lg, messages, recorded_n, sname, flush=True, counter=tool_counter)
    return canceled


def _agent_timeout_evidence(be: AgentBackend, sid: str, last: dict, emit) -> tuple[dict, str]:
    """Timeout evidence from the last poll plus an optional one-shot CLI partial snapshot."""
    # Flush the partial buffer (#427): what the CLI printed before the kill
    # (stdout/stderr tails, idle time) goes into the run log *and* the record
    # (_record_evidence below) instead of being discarded with the drain
    # buffer. Declared interface: only one-shot CLI backends carry a snapshot.
    partial = be.partial_output(sid) if isinstance(be, _oneshot()) else {}
    if not isinstance(partial, dict):
        partial = {}
    # Keep falsy-but-present snapshot values: `0` bytes / `0.0`s idle is the
    # silent-hang evidence, not absence of evidence.
    evidence = {
        **last,
        **{k: v for k, v in partial.items() if v is not None and v != "" and v != {}},
    }
    tail = _emit_failure_evidence(emit, evidence)
    return evidence, tail


def _agent_timeout_kind(
    be: AgentBackend,
    evidence: dict,
    progress: _Progress,
    t0: float,
    stale_after: int,
    *,
    prior_transient: bool = False,
) -> FailureKind:
    """Classify a timeout per ADR 0035 decision 2, with byte-level evidence for one-shot backends (ADR 0081).

    A retry after a transient failure can have at most the staleness window as budget: it keeps the
    transient class unless it showed progress shortly before the deadline (`prior_transient`)."""
    now = time.time()
    elapsed = max(0.0, now - t0)
    # One window for both classifications: `stale_after: 0` (staleness opt-out)
    # has no window — fall back to the whole run. Passing 0 verbatim would make
    # `min(0, elapsed) == 0` and classify *every* timeout of an observable
    # backend `transient`, even one that was actively working (ADR 0035 no. 2).
    window = stale_after if stale_after > 0 else elapsed
    kind = progress.timeout_kind(
        now, window, observable=not isinstance(be, _oneshot()), prior_transient=prior_transient
    )
    if isinstance(be, _oneshot()) and (live := _liveness(evidence)) is not None:
        idle_s, nbytes = live
        # The window `poll` applies (silent-tool floor included): a session still
        # allowed to be silent there is not a hang here either.
        window = be.stale_window() or elapsed
        if nbytes == 0:
            kind = FailureKind.TRANSIENT
        elif prior_transient and elapsed <= window:
            recent = idle_s < elapsed * _RETRY_RECENT_PROGRESS_FRACTION
            kind = FailureKind.OUTCOME if recent else FailureKind.TRANSIENT
        else:
            kind = FailureKind.TRANSIENT if idle_s >= min(window, elapsed) else FailureKind.OUTCOME
    return kind


@dataclass
class _AgentPollState:
    """Per-attempt poll state: last payload, message/tool counters and error streak."""

    last: dict = field(default_factory=dict)
    emitted_n: int = 0
    recorded_n: int = 0
    fallback_tool_n: int = 0
    ttft_recorded: bool = False
    last_err: str = ""
    err_streak: int = 0


def _poll_agent_session(
    be: AgentBackend,
    sid: str,
    workdir: str,
    emit,
    lg,
    sname: str,
    t0: float,
    backend_name: str,
    model: str,
    state: _AgentPollState,
    tool_counter: _ToolCallCounter,
    progress: _Progress,
) -> None:
    """Poll once: update the last payload and stream newly completed messages to the log."""
    last = be.poll(sid, workdir)
    state.last = last
    messages = be.transcript(sid, workdir)
    progress.observe(messages, last)
    if not state.ttft_recorded and _has_model_output(last):
        state.ttft_recorded = True
        # First seen on the terminal poll, the elapsed time is the session
        # duration, not the time to the first token: not recorded.
        if last.get("status") not in ("done", "failed"):
            metrics.observe_agent_time_to_first_token(backend_name, model, time.time() - t0)
    state.emitted_n = _emit_new_agent_messages(emit, messages, state.emitted_n)
    if lg is not None:
        state.recorded_n = _record_agent_messages(lg, messages, state.recorded_n, sname, counter=tool_counter)
        tools = last.get("tools") or []
        # `tool_calls` (name + arguments, parallel to `tools`) where the backend has them.
        detailed = last.get("tool_calls") or tools
        if not messages:
            for tool in detailed[state.fallback_tool_n :]:
                lg.event("tool_call", step_name=sname, step_type="agent", tool=tool)
                tool_counter.from_fallback(tool)
        # Also advance if the messages already carry the tools:
        # otherwise a later empty transcript poll logs everything again.
        state.fallback_tool_n = max(state.fallback_tool_n, len(tools))


def _agent_timeout_result(
    be: AgentBackend,
    sid: str,
    workdir: str,
    timeout: int,
    t0: float,
    stale_after: int,
    emit,
    lg,
    sname: str,
    state: _AgentPollState,
    tool_counter: _ToolCallCounter,
    progress: _Progress,
    backend_name: str,
    model: str,
    carry: dict,
    billing: Billing,
    cancel_requested: Callable[[], bool] | None = None,
    prior_transient: bool = False,
) -> dict:
    """Result of a session that timed out while polling."""
    # Classify before stopping the session: the takeover may write to the pipe (e.g. pod
    # diagnostics on Kubernetes) and its duration must not count as silence. The post-salvage
    # snapshot below is kept for tails and diagnostics only.
    live = be.partial_output(sid) if isinstance(be, _oneshot()) else {}
    if not isinstance(live, dict):
        live = {}
    # Classification per ADR 0035 decision 2, with byte-level evidence for
    # one-shot backends (ADR 0081, #466): a session that printed nothing or
    # nothing within the staleness window hung (`transient`), one still
    # printing at the timeout was working (`outcome`); without evidence the
    # one-shot timeout stays `unknown` (no guess, ADR 0035 decision 4).
    kind = _agent_timeout_kind(be, {**state.last, **live}, progress, t0, stale_after, prior_transient=prior_transient)
    # Timeout (while condition false) — no retry: restarting a hanging
    # session would only double the wait time.
    canceled = _flush_agent_timeout_transcript(
        be,
        sid,
        workdir,
        emit,
        lg,
        sname,
        state.emitted_n,
        state.recorded_n,
        tool_counter,
        cancel_requested=cancel_requested,
    )
    # Make the timeout output usable: last known text + tools,
    # so one sees WHAT the session was waiting for (instead of just
    # "timeout after 1800s"). On a persistent backend error name
    # the cause (ADR 0012).
    usage = _agent_usage(state.last, backend_name, model, carry, billing)
    _record_cost(lg, sname, usage, state.last)
    evidence, tail = _agent_timeout_evidence(be, sid, state.last, emit)
    if canceled:
        raise cancellation.RunCanceled()
    if state.last_err:
        err_extra: dict = {"usage": usage}
        if record := _record_evidence(evidence, tail):
            err_extra["output"] = _cap(record)
        return failed(
            _t("steps.agent.agent_timeout_after_s_session", timeout=timeout, sid=sid, v3=state.last_err[:120]),
            FailureKind.TRANSIENT,
            status=StepStatus.TIMEOUT.value,
            **err_extra,
        )
    last = state.last
    last_txt = (last.get("text") or "").strip()
    tools = last.get("tools") or []
    extra = ""
    if last_txt:
        extra += f" · last text: {last_txt[:160]}"
    if tools:
        extra += f" · Tools: {', '.join(tools[:8])}"
    extra += _emit_liveness(emit, evidence, at_timeout=True)
    result_extra: dict = {"usage": usage}
    # The record carries the triage evidence too (#466): partial tail plus
    # liveness counts and pod diagnostics, not only the run log.
    if record := _record_evidence(evidence, tail):
        result_extra["output"] = _cap(record)
    return failed(
        f"agent timeout after {timeout}s (session {sid}){extra}",
        kind,
        status=StepStatus.TIMEOUT.value,
        **result_extra,
    )


def _abort_agent_session(be: AgentBackend, sid: str | None, workdir: str, emit) -> None:
    """Orphan guard: an exception mid-run aborts the session (H3), best effort."""
    if not sid:
        return
    try:
        be.cancel(sid, workdir)
        emit(_t("steps.agent.agent_session_aborted_after_exception", sid=sid))
    except Exception:  # nosec B110 # best-effort: optional failure ignored
        pass


@dataclass
class _AgentRun:
    """One agent step across its session attempts: fixed settings plus the current session and the carried usage."""

    be: AgentBackend
    backend_name: str
    model: str
    ctx: dict
    sname: str
    permissions: Any
    emit: Callable[[str], object]
    prompt: str
    billing: Billing
    identity_role: str
    stale_after: int
    workdir: str
    timeout: int
    max_retries: int
    deadline: float  # wall-clock deadline of the whole step, shared by every attempt
    sid: str | None = None  # latest session, aborted when an exception ends the step
    carry: dict = field(default_factory=dict)  # consumption of discarded attempts
    restart_on_lost_sandbox: bool = False  # opt-in: restart a lost-midway sandbox with a GitHub identity (#1016)
    prior_session_started: bool = False  # a previous attempt may already have acted on GitHub (#1016)
    sandbox: bool = False  # the session runs in the sandbox (no GitHub credential without an identity)
    # Latest attempt, used to report its own result when the step deadline expired before a retry starts.
    last_attempt: _AgentAttempt | None = None
    # The pending retry follows a transient failure (not a prose failure); short retry budgets keep its class.
    prior_transient: bool = False

    @property
    def lg(self):
        """The run's session log (None without one)."""
        return self.ctx.get("log")

    @property
    def cancelable(self) -> bool:
        """Whether the step belongs to a known run, the only one a cancel request can name."""
        return bool(self.ctx.get("project") and self.ctx.get("run_id"))

    def cancel_requested(self) -> bool:
        """Whether a human asked to cancel this run (polling the store at most every 0.5 s)."""
        return self.cancelable and cancellation.requested(str(self.ctx["project"]), str(self.ctx["run_id"]))

    def cancel_requested_now(self) -> bool:
        """Whether a human asked to cancel this run, reading the store without the polling throttle."""
        return self.cancelable and cancellation.requested(str(self.ctx["project"]), str(self.ctx["run_id"]), force=True)

    def wait(self, delay: float) -> None:
        """Cancel-aware wait (ADR 0098): raises RunCanceled when the run is cancelled meanwhile.

        Never waits past the step deadline, so retry backoff and poll intervals do not overrun it."""
        if delay > 0:
            delay = min(delay, max(0.0, self.deadline - time.time()))
        project, run_id = self.ctx.get("project"), self.ctx.get("run_id")
        cancellation.wait(
            delay,
            project=str(project) if project else None,
            run_id=str(run_id) if run_id else None,
        )


@dataclass
class _AgentAttempt:
    """One session of an agent step and what its poll loop has seen so far."""

    number: int  # 0-based
    sid: str
    started: float
    tool_counter: _ToolCallCounter
    progress: _Progress
    state: _AgentPollState = field(default_factory=_AgentPollState)


def _start_agent_attempt(run: _AgentRun, number: int, started: float | None = None) -> _AgentAttempt:
    """Create the session, send the prompt and log it (the prompt only on the first attempt)."""
    started = time.time() if started is None else started
    title = f"fabrikant-{run.ctx['run_id']}-{run.sname}"
    sid = run.sid = run.be.create_task(run.workdir, title, run.permissions)
    attach_sink = getattr(run.be, "set_output_sink", None)
    if callable(attach_sink):
        attach_sink(sid, LiveOutput(run.emit))
    run.emit(
        f"  agent({run.backend_name}): session {sid} model={run.model or '-'} cwd={run.workdir}"
        + (f" [attempt {number + 1}/{run.max_retries + 1}]" if run.max_retries else "")
    )
    # Optional hook: what the backend adds for its session (tools it registers). Sent and logged alike.
    full_prompt = prompt = getattr(run.be, "session_prompt", lambda text: text)(run.prompt)
    if number > 0 and run.identity_role and run.prior_session_started:
        prompt += EARLIER_SESSION_INTERRUPTED
    run.be.send_prompt(sid, prompt, run.workdir)
    if number == 0:
        _emit_agent_prompt(run.emit, full_prompt)
        if run.lg is not None:  # Full text for the transcript (UI), redacted in the SessionLog
            run.lg.event("prompt", step_name=run.sname, step_type="agent", text=full_prompt)
    return _AgentAttempt(
        number, sid, started, _ToolCallCounter(run.backend_name, run.model), _Progress(started=started)
    )


def _flush_canceled_attempt(run: _AgentRun, attempt: _AgentAttempt) -> None:
    """Stop a cancelled attempt's session and flush what it left."""
    state = attempt.state
    _a()._cancel_and_flush_agent(
        run.be,
        attempt.sid,
        run.workdir,
        run.emit,
        run.lg,
        run.sname,
        state.emitted_n,
        state.recorded_n,
        attempt.tool_counter,
        state.last,
    )


def _wait_in_attempt(run: _AgentRun, attempt: _AgentAttempt, delay: float) -> None:
    """Wait between two polls; a cancel request meanwhile flushes the session and raises RunCanceled."""
    try:
        run.wait(delay)
    except cancellation.RunCanceled:
        _flush_canceled_attempt(run, attempt)
        raise


def _poll_attempt(run: _AgentRun, attempt: _AgentAttempt) -> bool:
    """Poll the session once; False after a backend/transport error, once its backoff has passed.

    Such an error (e.g. opencode serve down/restart) does NOT kill the run: the step keeps polling
    within its timeout, and only when that is reached is the error reported (ADR 0012)."""
    state = attempt.state
    try:
        _poll_agent_session(
            run.be,
            attempt.sid,
            run.workdir,
            run.emit,
            run.lg,
            run.sname,
            attempt.started,
            run.backend_name,
            run.model,
            state,
            attempt.tool_counter,
            attempt.progress,
        )
    except Exception as e:
        state.err_streak += 1
        state.last_err = str(e)
        run.emit(
            _t(
                "steps.agent.agent_backend_error_retry_error",
                backend_name=run.backend_name,
                v2=str(e)[:80],
                err_streak=state.err_streak,
            )
        )
        _wait_in_attempt(run, attempt, min(_ERROR_BACKOFF_MAX_S, _ERROR_BACKOFF_STEP_S * state.err_streak))
        return False
    state.err_streak = 0
    state.last_err = ""
    return True


def _await_attempt(run: _AgentRun, attempt: _AgentAttempt) -> bool:
    """Poll until the session is done or failed; False when the step deadline passes first."""
    poll_interval = _POLL_INTERVAL_MIN_S
    while time.time() < run.deadline:
        if run.cancel_requested():
            _flush_canceled_attempt(run, attempt)
            raise cancellation.RunCanceled()
        if not _poll_attempt(run, attempt):
            continue
        if attempt.state.last["status"] in ("done", "failed"):
            return True
        _wait_in_attempt(run, attempt, poll_interval)
        poll_interval = min(_POLL_INTERVAL_MAX_S, poll_interval * 2)
    # After the last wait, poll once more: a session that finished at the deadline is not a timeout.
    if run.cancel_requested():
        _flush_canceled_attempt(run, attempt)
        raise cancellation.RunCanceled()
    return _poll_attempt(run, attempt) and attempt.state.last["status"] in ("done", "failed")


def _attempt_timeout(run: _AgentRun, attempt: _AgentAttempt) -> dict:
    """The step result of an attempt that hit the step timeout."""
    return _agent_timeout_result(
        run.be,
        attempt.sid,
        run.workdir,
        run.timeout,
        attempt.started,
        run.stale_after,
        run.emit,
        run.lg,
        run.sname,
        attempt.state,
        attempt.tool_counter,
        attempt.progress,
        run.backend_name,
        run.model,
        run.carry,
        run.billing,
        run.cancel_requested_now,
        prior_transient=run.prior_transient,
    )


def _attempt_failed(run: _AgentRun, attempt: _AgentAttempt) -> dict | None:
    """The step result of a `failed` session, or None (usage carried over) to start another one."""
    result, run.carry = _handle_failed_agent_session(
        run.be,
        attempt.sid,
        run.workdir,
        run.emit,
        run.lg,
        run.sname,
        attempt.state,
        attempt.tool_counter,
        attempt.state.last,
        run.backend_name,
        run.model,
        run.carry,
        run.billing,
        run.identity_role,
        attempt.number,
        run.max_retries,
        run.wait,
        restart_on_lost_sandbox=run.restart_on_lost_sandbox,
        cancel_requested=run.cancel_requested_now,
        deadline=run.deadline,
    )
    if result is None:
        if not attempt.state.last.get("sandbox_not_started"):
            run.prior_session_started = True
        # A retry is either for a transient error or for a prose failure (`_restart_reason`).
        last = attempt.state.last
        run.prior_transient = not (last.get("prose_failure") and not last.get("sandbox_lost"))
    return result


def _attempt_done(run: _AgentRun, attempt: _AgentAttempt) -> dict | None:
    """The step result of a `done` session, or None (usage carried over) to retry blocked GitHub auth."""
    # Flush the rest of the conversation to the log (last message was "in progress").
    messages = run.be.transcript(attempt.sid, run.workdir)
    _flush_agent_messages(run.emit, run.lg, run.sname, messages, attempt.state, attempt.tool_counter)
    result, run.carry = _finish_done_agent_session(
        attempt.sid,
        run.emit,
        run.lg,
        run.sname,
        attempt.state.last,
        messages,
        attempt.started,
        run.backend_name,
        run.model,
        run.carry,
        run.billing,
        run.identity_role,
        attempt.number,
        run.max_retries,
        run.wait,
        sandbox_enabled=run.sandbox,
        deadline=run.deadline,
    )
    if result is None:
        run.prior_session_started = True
        run.prior_transient = True  # a blocked GitHub auth failure with an identity is transient
    return result


def _deadline_expired(run: _AgentRun) -> bool:
    """Whether the whole step's deadline is used up."""
    return time.time() >= run.deadline


def _previous_attempt_result(run: _AgentRun) -> dict:
    """The previous attempt's own result when the deadline expired before its retry session started."""
    attempt = run.last_attempt
    if attempt is None:
        raise RuntimeError("no previous agent attempt to report")
    result = _attempt_failed(run, attempt) if attempt.state.last["status"] == "failed" else _attempt_done(run, attempt)
    if result is None:
        raise RuntimeError("previous agent attempt did not produce a result")
    return result


def _run_agent_attempt(run: _AgentRun, number: int, started: float | None = None) -> dict | None:
    """Run one session to its end: the step result, or None when another attempt should follow."""
    if number > 0 and run.cancelable:
        run.wait(0)  # never start a retry session after a cancel request
    if number > 0 and _deadline_expired(run) and run.last_attempt is not None:
        return _previous_attempt_result(run)  # never start a retry after the deadline
    # Before every session (the first one included): a retry re-reads the token, an expiring one stops.
    # A retry only has the remaining seconds of the step deadline left.
    identity_timeout = run.timeout if number == 0 else max(0, int(run.deadline - time.time()))
    failure = _identity_attempt_failure(run.be, run.identity_role, number, identity_timeout, run.emit)
    if failure is not None:
        return failure
    if number > 0 and run.last_attempt is not None:
        # A retry session actually starts: carry the previous attempt's usage into it.
        prev = run.last_attempt.state.last
        run.carry = _agent_usage(prev, run.backend_name, run.model, run.carry, run.billing)
    attempt = _start_agent_attempt(run, number, started=started)
    run.last_attempt = attempt
    if not _await_attempt(run, attempt):
        return _attempt_timeout(run, attempt)
    return _attempt_failed(run, attempt) if attempt.state.last["status"] == "failed" else _attempt_done(run, attempt)


def _ensure_egress(emit) -> dict | None:
    """Ensure the local egress proxy before a sandboxed agent session; return a step failure or None."""
    try:
        egress.ensure_sandbox_proxy(egress.AGENT_PROFILE)
    except egress.EgressProxyError as e:
        emit(f"  ERROR: {e}")
        return failed(str(e), FailureKind.ENVIRONMENT)
    return None


def _step_agent_backend(ctx: dict, step: dict, emit, backend_name: str, prompt: str) -> dict:
    """Agent step via a pluggable backend (opencode, copilot, …).

    Robustness against transient backend errors (ADR 0012):
    - **Transport errors** during polling (`be.poll()`/`be.transcript()`
      raise, e.g. opencode serve down/restart) do NOT kill the run — the
      step keeps polling with backoff until the step timeout is reached. Only
      then is the persistent error reported.
    - **Status errors** (`poll()` → `failed` + `retryable`), a session that ended
      with prose instead of an error (`prose_failure`), and errors classified as
      transient by their text or exit code restart the session (`step.retries`, default 2 → max. 3
      attempts, backoff 5s, 15s, …). A proven never-started sandbox restarts even with
      `github_identity`; a sandbox lost midway with an identity only when the step sets
      `restart_on_lost_sandbox` (#1016), and the fresh prompt warns that the earlier session
      may already have pushed or replied.
    - **One deadline for the whole step** (`run.deadline`): retries and their backoff share the
      first attempt's `timeout`; once it is used up no new session starts — a session still running
      ends as `timeout`, an already failed one keeps its own failure result. After the deadline the
      backend stops/salvages the timed-out session within its
      own bounded cleanup grace (`_oneshot.SALVAGE_TIMEOUT_S` + stop/discard timeout); the host
      result check/apply (`finish_host`) is not time-limited and is the other part that can run
      past `timeout`.
    """
    stale_after = _resolve_agent_stale_after(step)
    endpoint = (step.get("endpoint") or os.environ.get("FABRIKANT_AGENT_ENDPOINT", "")).strip()
    model = (step.get("model") or os.environ.get("FABRIKANT_AGENT_MODEL", "")).strip()
    if (config_failure := _validate_agent_backend_config(backend_name, endpoint, model)) is not None:
        return config_failure
    if (egress_failure := _ensure_egress(emit)) is not None:
        return egress_failure
    try:
        be: AgentBackend = _a().create_backend(backend_name, step, endpoint, model, stale_after)
    except InvalidConnection as e:
        # A claude_code secret that does not fit its auth_mode fails before any session starts.
        return failed(str(e), FailureKind.ENVIRONMENT)
    identity_role = str(step.get("github_identity") or "").strip()
    identity_err = _apply_github_identity(be, step) or _apply_result_anchors(be, ctx, step)
    prompt += _apply_run_id(be, ctx)  # after the identity: it may replace `extra_env`
    # Billing mode: spec `billing:` takes precedence over detection from the auth (backends without detection: unknown).
    billing = billing_for_step(step, _detected_billing(be))
    if identity_err:
        return failed(identity_err, FailureKind.ENVIRONMENT)
    if not be.health():
        # diagnose() names the cause (wrong port, 401/password, CLI not
        # in PATH) — instead of just reporting "unhealthy".
        return failed(be.diagnose() or f"{backend_name} unhealthy: {endpoint}", be.unhealthy_kind())
    timeout = int(step.get("timeout", 1800))
    start = time.time()
    run = _AgentRun(
        be=be,
        backend_name=backend_name,
        model=model,
        ctx=ctx,
        sname=step.get("name", "agent"),
        permissions=step.get("permissions"),
        emit=emit,
        prompt=prompt,
        billing=billing,
        identity_role=identity_role,
        stale_after=stale_after,
        workdir=step_workdir(ctx, step),
        timeout=timeout,
        deadline=start + timeout,
        # Transient backend errors (e.g. copilot: model call dies without final
        # answer → API outage) are restarted instead of killing the run.
        # `step.retries` = number of RESTARTS after the first attempt (default 2
        # → max. 3 attempts). Backoff between attempts: 5s, 15s, …
        max_retries=max(0, int(step.get("retries", 2))),
        restart_on_lost_sandbox=bool(step.get(sandbox.RESTART_ON_LOST_SANDBOX_KEY, False)),
        sandbox=sandbox.sandbox_enabled(),
    )
    try:
        for number in range(run.max_retries + 1):
            if (result := _run_agent_attempt(run, number, started=start if number == 0 else None)) is not None:
                return result
        # for loop ended without return = unreachable (every path breaks off).
        raise RuntimeError(_t("steps.agent.agent_retry_loop_without_result", backend_name=backend_name, sid=run.sid))
    except Exception:
        _abort_agent_session(be, run.sid, run.workdir, emit)
        raise
