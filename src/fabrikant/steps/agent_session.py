"""Agent backend session execution (extracted from :mod:`fabrikant.steps.agent`).

Owns backend validation/health checks, GitHub identity/result-anchor/run-id setup,
billing detection, the multi-attempt session loop with polling/backoff, transient-error
restart decisions, timeout/liveness classification and cancel/orphan cleanup. Names that
tests patch on :mod:`fabrikant.steps.agent` are resolved through that facade at call time.
"""

from __future__ import annotations

import contextlib
import os
import time
from types import ModuleType
from typing import cast

from .. import cancellation, config, metrics, pushpolicy, sandbox
from ..backends import AgentBackend, known_backends
from ..backends._oneshot import OneShotCliBackend
from ..billing import Billing
from ..billing import for_step as billing_for_step
from ..context import _PLACEHOLDER_RE, _cap, _substitute, step_workdir
from ..failures import ConfigError, FailureKind, failed, is_context_exhausted
from ..gitops import cleared_tokens, subprocess_env, token_overrides
from ..i18n import t as _t
from ..runmodel import StepStatus
from ..tokens import TokenCounts
from ..validation import validate_branch_name
from .shell import RUN_ID_ENV, run_id_env

# Pause between two polls of a running agent session: short at first, so a quick session ends the step at
# once, then doubled up to the maximum, so a long one is not polled more often than needed.
_POLL_INTERVAL_MIN_S = 0.5
_POLL_INTERVAL_MAX_S = 15.0

RESULT_BRANCHES_KEY = sandbox.RESULT_BRANCHES_KEY


# Prompt note for agent backends that cannot set per-step env (the shared `opencode serve`
# process): the agent gets the run id to pass to fabrikant helpers explicitly (#623).
_RUN_ID_PROMPT_NOTE = (
    "\n\n---\n"
    "Fabrikant run id: {run_id}. This backend cannot set per-step environment variables, so "
    "`$FABRIKANT_RUN_ID` is not set. When you call a fabrikant helper (e.g. `pr-status.py "
    "post-review`), pass `--run {run_id}` (or prefix the command with `FABRIKANT_RUN_ID={run_id}`) "
    "so it uses this run's id."
)


def _a() -> ModuleType:
    """The :mod:`fabrikant.steps.agent` facade, resolved lazily (it imports this module)."""
    from . import agent

    return agent


def _apply_github_identity(be: AgentBackend, step: dict) -> str | None:
    """`github_identity: dev|reviewer` → `gh` in the agent process runs as this identity (ADR 0010).

    One-shot CLI backends only: `opencode serve` is a foreign process whose env
    the step cannot set. Without an identity, one-shot agents on the host still get the
    project settings (token file, `commit_via` for `python -m fabrikant.push`). In the
    sandbox (ADR 0054), by contrast, NO token: without `github_identity` all token variables are empty —
    otherwise every container would silently carry the project's builder token (GitHub is reachable
    via the egress proxy). With an identity a rejected sandbox result fails the step instead of
    restarting the session (#595). Returns an error message or None."""
    a = _a()
    role = str(step.get("github_identity") or "").strip()
    if not role:
        if isinstance(be, a.OneShotCliBackend) and sandbox.sandbox_enabled():
            cast(OneShotCliBackend, be).extra_env = cleared_tokens()
        elif isinstance(be, a.OneShotCliBackend):
            # Override inherited global tokens (empty = `gh` ignores them), otherwise `gh` runs as the wrong identity.
            # The push policy travels along: `python -m fabrikant.push` enforces it (ADR proposal 0078).
            cast(OneShotCliBackend, be).extra_env = {
                **token_overrides(),
                **subprocess_env(),
                **pushpolicy.subprocess_env(),
            }
        return None
    if not isinstance(be, a.OneShotCliBackend):
        return _t("steps.agent.github_identity_only_for_cli", v1=be.name)
    try:
        cast(OneShotCliBackend, be).extra_env = a.github_env(role)
    except (RuntimeError, ValueError) as e:
        return f"github_identity {role!r}: {e}"
    # With a GitHub identity the agent pushes and posts itself: a rejected result is not restarted (#595),
    # a fresh session would repeat those external effects (replies, pushes) from scratch.
    cast(OneShotCliBackend, be).retry_rejected_result = False
    return None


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
    if isinstance(be, _a().OneShotCliBackend):
        cast(OneShotCliBackend, be).extra_env.update(env)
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
    if not isinstance(be, _a().OneShotCliBackend):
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
    cast(OneShotCliBackend, be).result_refs = tuple(refs)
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
    tool_counter,
    last: dict,
) -> None:
    """Stop the backend session and flush its transcript/partial output before RunCanceled (ADR 0081/0098)."""
    a = _a()
    with contextlib.suppress(Exception):
        be.cancel(sid, workdir)
    with contextlib.suppress(Exception):
        messages = be.transcript(sid, workdir)
        a._emit_new_agent_messages(emit, messages, emitted_n, flush=True)
        if lg is not None:
            a._record_agent_messages(lg, messages, recorded_n, sname, flush=True, counter=tool_counter)
    with contextlib.suppress(Exception):
        partial = cast(OneShotCliBackend, be).partial_output(sid) if isinstance(be, a.OneShotCliBackend) else {}
        if isinstance(partial, dict) and partial:
            a._emit_failure_evidence(emit, {**last, **partial})


def _step_agent_backend(ctx: dict, step: dict, emit, backend_name: str, prompt: str) -> dict:  # noqa: C901 - pre-existing (#904)
    """Agent step via a pluggable backend (opencode, copilot, …).

    Robustness against transient backend errors (ADR 0012):
    - **Transport errors** during polling (`be.poll()`/`be.transcript()`
      raise, e.g. opencode serve down/restart) do NOT kill the run — the
      step keeps polling with backoff until the step timeout is reached. Only
      then is the persistent error reported.
    - **Status errors** (`poll()` → `failed` + `retryable`), a session that ended
      with prose instead of an error (`prose_failure`), and text-classified
      transient errors restart the session (`step.retries`, default 2 → max. 3
      attempts, backoff 5s, 15s, …).
    """
    a = _a()
    # `stale_after: 0` is the explicit staleness opt-out (ADR 0081), not "unset" —
    # only a missing step value falls back to the environment/default.
    raw = step.get("stale_after")
    raw = os.environ.get("FABRIKANT_AGENT_STALE_AFTER", 900) if raw is None else raw
    stale_after = int(str(raw))
    if backend_name not in known_backends():
        raise ConfigError(
            _t(
                "steps.agent.agent_step_unknown_backend_available",
                backend_name=backend_name,
                v2=", ".join(known_backends()),
            )
        )
    endpoint = (step.get("endpoint") or os.environ.get("FABRIKANT_AGENT_ENDPOINT", "")).strip()
    model = (step.get("model") or os.environ.get("FABRIKANT_AGENT_MODEL", "")).strip()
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
    be: AgentBackend = a.create_backend(backend_name, step, endpoint, model, stale_after)
    identity_err = a._apply_github_identity(be, step) or a._apply_result_anchors(be, ctx, step)
    prompt += a._apply_run_id(be, ctx)  # after the identity: it may replace `extra_env`
    # Billing mode: spec `billing:` takes precedence over detection from the auth (backends without detection: unknown).
    billing = billing_for_step(step, a._detected_billing(be))
    if identity_err:
        return failed(identity_err, FailureKind.ENVIRONMENT)
    if not be.health():
        # diagnose() names the cause (wrong port, 401/password, CLI not
        # in PATH) — instead of just reporting "unhealthy".
        return failed(be.diagnose() or f"{backend_name} unhealthy: {endpoint}", be.unhealthy_kind())
    workdir = step_workdir(ctx, step)
    timeout = int(step.get("timeout", 1800))
    # Transient backend errors (e.g. copilot: model call dies without final
    # answer → API outage) are restarted instead of killing the run.
    # `step.retries` = number of RESTARTS after the first attempt (default 2
    # → max. 3 attempts). Backoff between attempts: 5s, 15s, …
    max_retries = max(0, int(step.get("retries", 2)))
    lg = ctx.get("log")
    sname = step.get("name", "agent")
    sid = None
    carry: dict = {}  # consumption of discarded attempts
    c_project, c_run = ctx.get("project"), ctx.get("run_id")
    cancel_requested = (
        (lambda project=str(c_project), run=str(c_run): cancellation.requested(project, run))
        if c_project and c_run
        else None
    )

    def _wait(delay: float) -> None:
        """Cancel-aware wait (ADR 0098): raises RunCanceled when the run is cancelled meanwhile."""
        cancellation.wait(
            delay,
            project=str(c_project) if c_project else None,
            run_id=str(c_run) if c_run else None,
        )

    try:
        for attempt in range(max_retries + 1):
            if attempt > 0 and c_project and c_run:
                _wait(0)  # never start a retry session after a cancel request
            t0 = time.time()
            sid = be.create_task(workdir, f"fabrikant-{ctx['run_id']}-{sname}", step.get("permissions"))
            emit(
                f"  agent({backend_name}): session {sid} model={model or '-'} cwd={workdir}"
                + (f" [attempt {attempt + 1}/{max_retries + 1}]" if max_retries else "")
            )
            be.send_prompt(sid, prompt, workdir)
            if attempt == 0:
                a._emit_agent_prompt(emit, prompt)  # log the prompt only once
                if lg is not None:  # Full text for the transcript (UI), redacted in the SessionLog
                    lg.event("prompt", step_name=sname, step_type="agent", text=prompt)
            last: dict = {}
            emitted_n = 0
            recorded_n = 0
            fallback_tool_n = 0
            tool_counter = a._ToolCallCounter(backend_name, model)
            ttft_recorded = False  # time-to-first-token observed for this attempt?
            last_err = ""  # last backend/transport error (empty = healthy)
            err_streak = 0  # consecutive poll errors (for backoff)
            progress = a._Progress(started=t0)
            poll_interval = _POLL_INTERVAL_MIN_S

            while time.time() < t0 + timeout:
                if cancel_requested is not None and cancel_requested():
                    a._cancel_and_flush_agent(
                        be, sid, workdir, emit, lg, sname, emitted_n, recorded_n, tool_counter, last
                    )
                    raise cancellation.RunCanceled()
                try:
                    last = be.poll(sid, workdir)
                    # Stream the conversation to the run log (newly completed messages).
                    messages = be.transcript(sid, workdir)
                    progress.observe(messages, last)
                    if not ttft_recorded and a._has_model_output(last):
                        ttft_recorded = True
                        # First seen on the terminal poll, the elapsed time is the session
                        # duration, not the time to the first token: not recorded.
                        if last.get("status") not in ("done", "failed"):
                            metrics.observe_agent_time_to_first_token(backend_name, model, time.time() - t0)
                    emitted_n = a._emit_new_agent_messages(emit, messages, emitted_n)
                    if lg is not None:
                        recorded_n = a._record_agent_messages(lg, messages, recorded_n, sname, counter=tool_counter)
                        tools = last.get("tools") or []
                        # `tool_calls` (name + arguments, parallel to `tools`) where the backend has them.
                        detailed = last.get("tool_calls") or tools
                        if not messages:
                            for tool in detailed[fallback_tool_n:]:
                                lg.event("tool_call", step_name=sname, step_type="agent", tool=tool)
                                tool_counter.from_fallback(tool)
                        # Also advance if the messages already carry the tools:
                        # otherwise a later empty transcript poll logs everything again.
                        fallback_tool_n = max(fallback_tool_n, len(tools))
                except Exception as e:
                    # Transient backend/transport error (e.g. opencode serve
                    # down/restart): do NOT kill the run, keep polling within the
                    # step timeout (backoff). Only when the timeout
                    # is reached is the error reported (ADR 0012).
                    err_streak += 1
                    last_err = str(e)
                    emit(
                        _t(
                            "steps.agent.agent_backend_error_retry_error",
                            backend_name=backend_name,
                            v2=str(e)[:80],
                            err_streak=err_streak,
                        )
                    )
                    try:
                        _wait(min(30, 5 * err_streak))
                    except cancellation.RunCanceled:
                        a._cancel_and_flush_agent(
                            be, sid, workdir, emit, lg, sname, emitted_n, recorded_n, tool_counter, last
                        )
                        raise
                    continue
                err_streak = 0
                last_err = ""
                if last["status"] == "done":
                    break
                if last["status"] == "failed":
                    be.cancel(sid, workdir)
                    messages = be.transcript(sid, workdir)
                    emitted_n = a._emit_new_agent_messages(emit, messages, emitted_n, flush=True)
                    if lg is not None:
                        recorded_n = a._record_agent_messages(
                            lg, messages, recorded_n, sname, flush=True, counter=tool_counter
                        )
                    # Transient error / prose-only ending + attempts left → restart. The
                    # builder keeps its worktree, so a fresh session (like pr_review's
                    # verdict retry, #287) can continue after a session that "failed" only
                    # because the model ended with prose. Text-classified transient errors
                    # (e.g. a truncated stream) restart as well; context exhaustion does not.
                    exhausted = is_context_exhausted(str(last.get("text") or ""))
                    failure = a._session_failure(last)
                    reason = a._restart_reason(last, failure)
                    if reason and not exhausted and attempt < max_retries:
                        # Flush the evidence before restarting (#427): a stale session the
                        # retry heals must still leave its partial output in the
                        # run log — `_session_failed` (below) never runs on this path.
                        a._emit_failure_evidence(emit, last)
                        a._emit_liveness(emit, last)
                        wait = 5 * (attempt + 1)
                        # Note: the message key must be a literal inside `_t(...)` — the
                        # i18n guard test (tests/test_backend_i18n.py) statically extracts
                        # used keys only from direct calls.
                        kw = {
                            "backend_name": backend_name,
                            "v2": str(last.get("text", ""))[:80],
                            "wait": wait,
                            "v4": attempt + 2,
                            "v5": max_retries + 1,
                        }
                        if reason == "prose":
                            emit(_t("steps.agent.agent_prose_failure_retry_in", **kw))
                        else:
                            emit(_t("steps.agent.agent_transient_error_retry_in", **kw))
                        carry = a._agent_usage(last, backend_name, model, carry, billing)
                        try:
                            _wait(wait)
                        except cancellation.RunCanceled:
                            a._cancel_and_flush_agent(
                                be, sid, workdir, emit, lg, sname, emitted_n, recorded_n, tool_counter, last
                            )
                            raise
                        break  # → next for iteration (new session)
                    usage = a._agent_usage(last, backend_name, model, carry, billing)
                    a._record_cost(lg, sname, usage, last)
                    return a._session_failed(last, sid, usage, emit)
                try:
                    _wait(poll_interval)
                except cancellation.RunCanceled:
                    a._cancel_and_flush_agent(
                        be, sid, workdir, emit, lg, sname, emitted_n, recorded_n, tool_counter, last
                    )
                    raise
                poll_interval = min(_POLL_INTERVAL_MAX_S, poll_interval * 2)
            else:
                # Timeout (while condition false) — no retry: restarting a hanging
                # session would only double the wait time.
                be.cancel(sid, workdir)
                # Rest of the conversation into the log (last message was "in progress").
                # suppress: in the timeout case the backend may be gone — a
                # transcript error must not additionally crash the (already failed)
                # step.
                with contextlib.suppress(Exception):
                    messages = be.transcript(sid, workdir)
                    a._emit_new_agent_messages(emit, messages, emitted_n, flush=True)
                    if lg is not None:
                        a._record_agent_messages(lg, messages, recorded_n, sname, flush=True, counter=tool_counter)
                # Make the timeout output usable: last known text + tools,
                # so one sees WHAT the session was waiting for (instead of just
                # "timeout after 1800s"). On a persistent backend error name
                # the cause (ADR 0012).

                usage = a._agent_usage(last, backend_name, model, carry, billing)
                a._record_cost(lg, sname, usage, last)
                # Flush the partial buffer (#427): what the CLI printed before the kill
                # (stdout/stderr tails, idle time) goes into the run log *and* the record
                # (_record_evidence below) instead of being discarded with the drain
                # buffer. Declared interface: only one-shot CLI backends carry a snapshot.
                partial = cast(OneShotCliBackend, be).partial_output(sid) if isinstance(be, a.OneShotCliBackend) else {}
                if not isinstance(partial, dict):
                    partial = {}
                # Keep falsy-but-present snapshot values: `0` bytes / `0.0`s idle is the
                # silent-hang evidence, not absence of evidence.
                evidence = {
                    **last,
                    **{k: v for k, v in partial.items() if v is not None and v != "" and v != {}},
                }
                tail = a._emit_failure_evidence(emit, evidence)
                if last_err:
                    err_extra: dict = {"usage": usage}
                    if record := a._record_evidence(evidence, tail):
                        err_extra["output"] = _cap(record)
                    return failed(
                        _t("steps.agent.agent_timeout_after_s_session", timeout=timeout, sid=sid, v3=last_err[:120]),
                        FailureKind.TRANSIENT,
                        status=StepStatus.TIMEOUT.value,
                        **err_extra,
                    )
                last_txt = (last.get("text") or "").strip()
                tools = last.get("tools") or []
                extra = ""
                if last_txt:
                    extra += f" · last text: {last_txt[:160]}"
                if tools:
                    extra += f" · Tools: {', '.join(tools[:8])}"
                extra += a._emit_liveness(emit, evidence, at_timeout=True)
                # Classification per ADR 0035 decision 2, now with byte-level evidence for
                # one-shot backends (ADR 0081, #466): a session that printed nothing or
                # nothing within the staleness window hung (`transient`), one still
                # printing at the timeout was working (`outcome`); without evidence the
                # one-shot timeout stays `unknown` (no guess, ADR 0035 decision 4).
                now = time.time()
                elapsed = max(0.0, now - t0)
                # One window for both classifications: `stale_after: 0` (staleness opt-out)
                # has no window — fall back to the whole run. Passing 0 verbatim would make
                # `min(0, elapsed) == 0` and classify *every* timeout of an observable
                # backend `transient`, even one that was actively working (ADR 0035 no. 2).
                window = stale_after if stale_after > 0 else elapsed
                kind = progress.timeout_kind(now, window, observable=not isinstance(be, a.OneShotCliBackend))
                if isinstance(be, a.OneShotCliBackend) and (live := a._liveness(evidence)) is not None:
                    idle_s, nbytes = live
                    # The window `poll` applies (silent-tool floor included): a session still
                    # allowed to be silent there is not a hang here either.
                    window = cast(OneShotCliBackend, be).stale_window() or elapsed
                    kind = (
                        FailureKind.TRANSIENT if nbytes == 0 or idle_s >= min(window, elapsed) else FailureKind.OUTCOME
                    )
                result_extra: dict = {"usage": usage}
                # The record carries the triage evidence too (#466): partial tail plus
                # liveness counts and pod diagnostics, not only the run log.
                if record := a._record_evidence(evidence, tail):
                    result_extra["output"] = _cap(record)
                return failed(
                    f"agent timeout after {timeout}s (session {sid}){extra}",
                    kind,
                    status=StepStatus.TIMEOUT.value,
                    **result_extra,
                )
            if last["status"] != "done":
                continue  # Retry path (transient error) → next for iteration
            # done: flush the rest of the conversation to the log (last message was "in progress").
            messages = be.transcript(sid, workdir)
            a._emit_new_agent_messages(emit, messages, emitted_n, flush=True)
            if lg is not None:
                a._record_agent_messages(lg, messages, recorded_n, sname, flush=True, counter=tool_counter)
            # Final answer into the run log: one-shot backends (copilot/codex) have
            # no transcript — without this line a 'pass' run that did nothing
            # is not recognizable in the log (regression: review-pr 2026-10-18).
            final_txt = (last.get("text") or "").strip()
            if lg is not None and final_txt and not messages:
                lg.event("message", step_name=sname, step_type="agent", text=final_txt)
            if final_txt:
                cap = config.AGENT_LOG_TEXT_CAP
                emit(f"  agent final: {final_txt[:cap]}{'…' if len(final_txt) > cap else ''}")
            dur = round(time.time() - t0, 1)
            tools = last.get("tools") or []
            usage = a._agent_usage(last, backend_name, model, carry, billing)
            premium = last.get("premium_requests")
            cost = usage.get("cost_usd")
            calls = int(last.get("model_calls") or 0)
            summary = (
                f"{dur}s · {TokenCounts.from_usage(usage).summary()}"
                + (f" · {calls} model calls" if calls else "")
                + (f" · ${cost:.2f}" if cost else "")
                + (f" · {premium} premium requests" if premium is not None else "")
                + (f" · tools: {', '.join(tools[:5])}" if tools else "")
            )
            a._record_cost(lg, sname, usage, last)
            return {
                "ok": True,
                "summary": summary,
                "output": _cap(last.get("text", "")),
                "agent_session": sid,
                "usage": usage,
            }
        # for loop ended without return = unreachable (every path breaks off).
        raise RuntimeError(_t("steps.agent.agent_retry_loop_without_result", backend_name=backend_name, sid=sid))
    except Exception:
        if sid:  # orphan guard: an exception mid-run aborts the session (H3)
            try:
                be.cancel(sid, workdir)
                emit(_t("steps.agent.agent_session_aborted_after_exception", sid=sid))
            except Exception:  # nosec B110 # best-effort: optional failure ignored
                pass
        raise
