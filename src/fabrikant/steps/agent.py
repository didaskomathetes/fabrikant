"""Step: agent (pluggable backend, e.g. opencode; legacy CLI via cmd)."""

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
from ..gitops import cleared_tokens, github_env, subprocess_env, token_expiry_problem, token_overrides
from ..i18n import t as _t
from ..memory import gateway as memory_gateway
from ..memory import run_proposals as memory_proposals
from ..runmodel import FailureKind, StepStatus
from ..secrets import _redact
from ..spec_sources import resolve_relative
from ..tokens import TokenCounts
from ..validation import validate_branch_name
from .extra_context import render_extra_context, unresolved_issue_vars_failure, with_human_decision
from .shell import RUN_ID_ENV, _step_shell, run_id_env

# Failure text of a failed session in the summary: cut ONCE, at the end — the backends already
# trim their `text` to the last ~300 characters (see `_FAILURE_TEXT_MAX`, opencode CLI).
_FAILURE_TEXT_CHARS = 300
# Snapping a cut failure text to the next word may drop at most this much of the budget.
_FAILURE_TEXT_MIN_KEPT = 260
_ELLIPSIS = "…"
# Pause between two polls of a running agent session: short at first, so a quick session ends the step at
# once, then doubled up to the maximum, so a long one is not polled more often than needed.
_POLL_INTERVAL_MIN_S = 0.5
_POLL_INTERVAL_MAX_S = 15.0
# Backoff after a failed poll: grows by the step per consecutive error, up to the maximum (ADR 0012).
_ERROR_BACKOFF_STEP_S = 5
_ERROR_BACKOFF_MAX_S = 30


def _failure_tail(text: str, budget: int = _FAILURE_TEXT_CHARS) -> str:
    """The end of ``text`` in at most ``budget`` characters.

    A cut text starts at a word boundary (unless that would keep fewer than ``_FAILURE_TEXT_MIN_KEPT``
    characters) and is marked with a leading ellipsis, which counts against the budget."""
    if len(text) <= budget:
        return text
    tail = text[-(budget - len(_ELLIPSIS)) :]
    space = tail.find(" ")
    if 0 <= space < len(tail) - _FAILURE_TEXT_MIN_KEPT:
        tail = tail[space + 1 :]
    return _ELLIPSIS + tail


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


def _emit_agent_prompt(emit, prompt: str) -> None:
    """Agent prompt (input) into the run log — capped so large prompts do not
    blow up the log (full text stays in the session / prompt file)."""
    p = prompt.strip()
    if not p:
        return
    cap = config.AGENT_LOG_PROMPT_CAP
    truncated = len(p) > cap
    emit(f"  agent prompt ({len(p)} characters):")
    for line in p[:cap].splitlines():
        emit(f"    {line}")
    if truncated:
        emit(f"    … (truncated, {len(p) - cap} more characters)")


def _emit_agent_message(emit, m: dict) -> None:
    """Emit an assistant message to the run log: text (truncated) + tool calls."""
    for part in m.get("parts", []):
        t = part.get("type")
        if t == "text":
            txt = (part.get("text") or "").strip()
            if txt:
                cap = config.AGENT_LOG_TEXT_CAP
                emit(_t("steps.agent.agent_says", text=f"{txt[:cap]}{'…' if len(txt) > cap else ''}"))
        elif t == "tool":
            name = "tool"
            with contextlib.suppress(Exception):
                name = json.loads(part.get("text", "{}")).get("name", "tool")
            status = (part.get("state") or {}).get("status", "?")
            emit(f"  agent tool: {name} [{status}]")


def _emit_new_agent_messages(emit, msgs: list[dict], emitted_n: int, flush: bool = False) -> int:
    """Emit new, COMPLETED assistant messages into the run log.

    The last message is held as "in progress" (finish=None/
    "tool-calls") until a follow-up message arrives OR `flush=True`
    (session end) — otherwise a still-growing tool part would be only half
    emitted. Returns the new count of emitted messages.
    """
    complete_n = len(msgs)
    if not flush and msgs:
        fin = (msgs[-1].get("info") or {}).get("finish")
        if fin is None or fin == "tool-calls":
            complete_n = len(msgs) - 1
    for m in msgs[emitted_n:complete_n]:
        _emit_agent_message(emit, m)
    return complete_n


def _tool_name(tool: object) -> str:
    """Name of a tool call for metrics: the bare name, a ``{"tool": …}``/``{"name": …}`` dict, or a
    transcript payload whose parsed ``call`` carries the name; ``"tool"`` when none is readable."""
    if isinstance(tool, str):
        return tool or "tool"
    if isinstance(tool, dict):
        raw_call = tool.get("call")
        call: dict = raw_call if isinstance(raw_call, dict) else {}
        for source in (call, tool):
            for key in ("tool", "name"):
                name = source.get(key)
                if isinstance(name, str) and name:
                    return name
    return "tool"


def _has_model_output(last: dict) -> bool:
    """True once a poll shows model output: text, a tool call or output tokens."""
    return bool(
        str(last.get("text") or "").strip() or last.get("tools") or TokenCounts.from_poll(last.get("tokens")).output > 0
    )


@dataclass
class _ToolCallCounter:
    """Counts the tool calls of one agent attempt for metrics, each call once.

    A call can be seen via the poll's tool list (fallback, backends without a transcript)
    and later again as a transcript tool part; calls the fallback already counted are not
    counted again when the transcript shows them (the n-th transcript part is the n-th call)."""

    backend: str
    model: str
    fallback_counted: int = 0
    transcript_seen: int = 0

    def from_transcript(self, tool: object) -> None:
        self.transcript_seen += 1
        if self.transcript_seen > self.fallback_counted:
            metrics.record_agent_tool_call(self.backend, self.model, _tool_name(tool))

    def from_fallback(self, tool: object) -> None:
        metrics.record_agent_tool_call(self.backend, self.model, _tool_name(tool))
        self.fallback_counted += 1


def _record_agent_messages(
    lg, msgs: list[dict], recorded_n: int, step_name: str, flush: bool = False, counter: _ToolCallCounter | None = None
) -> int:
    """Persist every completed backend message, including full tool payloads (and count its tool calls)."""
    complete_n = len(msgs)
    if not flush and msgs:
        fin = (msgs[-1].get("info") or {}).get("finish")
        if fin is None or fin == "tool-calls":
            complete_n -= 1
    for message in msgs[recorded_n:complete_n]:
        for part in message.get("parts", []):
            kind = part.get("type")
            if kind == "text":
                text = part.get("text") or ""
                if text:
                    lg.event("message", step_name=step_name, step_type="agent", text=text)
            elif kind == "tool":
                payload = dict(part)
                raw = payload.get("text")
                if isinstance(raw, str):
                    with contextlib.suppress(ValueError, TypeError):
                        payload["call"] = json.loads(raw)
                lg.event("tool_call", step_name=step_name, step_type="agent", tool=payload)
                if counter is not None:
                    counter.from_transcript(payload)
    return complete_n


def _github_auth_blocked(final_txt: str) -> str | None:
    """Blocked/failure marker when the final answer reports blocked GitHub auth (#534).

    Normal prose mentioning an auth word or 401 (e.g. a fixed handler, a test name) names no failed push or reply
    in the same sentence and returns ``None``."""
    return github_auth_blocked(final_txt)


def _auth_text(value: object) -> str:
    """Text form of tool evidence (strings direct, structured values as JSON/str)."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (dict, list, tuple)):
        with contextlib.suppress(Exception):
            return json.dumps(value)
    return str(value)


def _tool_call_completed_ok(call: dict) -> bool:
    """Whether a tool call itself reports success (status completed/success or exit code 0)."""
    exit_code = call.get("exit_code")
    if isinstance(exit_code, int) and not isinstance(exit_code, bool):
        if exit_code != 0:
            return False
        if not str(call.get("status") or "").strip():
            return True
    return str(call.get("status") or "").strip().lower() in ("completed", "success", "ok")


# Excerpts a backend keeps because they show an auth failure, and the raw result fields of a call.
_AUTH_TAIL_KEYS = ("output_tail", "stderr_tail", "stdout_tail")
_AUTH_EVIDENCE_KEYS = (*_AUTH_TAIL_KEYS, "output", "error", "aggregated_output", "result")
# Commands that talk to the code host; the output of any other command (grep, a test run) proves nothing about it.
_GITHUB_COMMAND = re.compile(
    r"\bgit\b[^\n|;&]*\b(?:push|fetch|pull|clone|ls-remote)\b|\bgh\s+[a-z]|\bapi\.github\.com\b|\bfabrikant\.push\b"
)
_SHELL_TOOL = re.compile(r"bash|shell|command_execution|terminal", re.IGNORECASE)
_GITHUB_TOOL = re.compile(r"(?:^|[^a-z])(?:github|gh)(?:[^a-z]|$)", re.IGNORECASE)  # e.g. mcp__github__add_comment


def _may_reach_github(call: dict) -> bool:
    """Whether a tool call can have talked to GitHub: a git/gh command or a GitHub tool, not a read, search or edit.

    A call without a tool name, and a shell call whose command is missing or cut by the trace, stay candidates."""
    args = call.get("input")
    command = _auth_text(args.get("command")) if isinstance(args, dict) else ""
    if command:
        return command.endswith(_ELLIPSIS) or _GITHUB_COMMAND.search(command) is not None
    name = str(call.get("tool") or "")
    return not name or _SHELL_TOOL.search(name) is not None or _GITHUB_TOOL.search(name) is not None


def _tool_call_auth_evidence(call: object) -> str:
    """GitHub auth failure evidence carried by one tool call that can have reached GitHub, else ``""``.

    A call that reports success (e.g. a pipeline that swallowed the exit code) only counts with an error line in the
    excerpt its backend kept; its raw output is ordinary data."""
    if not isinstance(call, dict):
        return ""
    state = call.get("state")
    if isinstance(state, dict):
        call = {**call, **state}
    if not _may_reach_github(call):
        return ""
    completed = _tool_call_completed_ok(call)
    reports_failure = is_strong_github_auth_failure if completed else is_github_auth_failure
    for key in _AUTH_TAIL_KEYS if completed else _AUTH_EVIDENCE_KEYS:
        text = _auth_text(call.get(key))
        if reports_failure(text):
            return text
    return ""


def _message_tool_candidates(message: object) -> list[object]:
    """Tool calls carried by one transcript message: `tool_calls`, tool `parts`, or the message itself."""
    if not isinstance(message, dict):
        return []
    found: list[object] = []
    message_calls = message.get("tool_calls")
    if isinstance(message_calls, list):
        found.extend(message_calls)
    parts = message.get("parts")
    if isinstance(parts, list):
        found.extend(part for part in parts if isinstance(part, dict) and part.get("type") == "tool")
    elif "tool" in message:
        found.append(message)
    return found


def _github_auth_evidence(last: dict, messages: list[dict]) -> str:
    """Redacted GitHub auth evidence from tool calls, transcript tool parts or stderr — never final prose."""
    raw_calls = last.get("tool_calls")
    candidates: list[object] = list(raw_calls) if isinstance(raw_calls, list) else []
    for message in messages or []:
        candidates.extend(_message_tool_candidates(message))
    for call in candidates:
        text = _tool_call_auth_evidence(call)
        if text:
            return _auth_excerpt(text)
    for key in _AUTH_TAIL_KEYS:
        text = _auth_text(last.get(key))
        if is_strong_github_auth_failure(text):  # CLIs echo the prompt on stderr: a bare phrase proves nothing
            return _auth_excerpt(text)
    return ""


def _auth_excerpt(text: str) -> str:
    """The auth failure in ``text``, redacted and short enough for a summary."""
    return github_auth_excerpt(_redact(text), _FAILURE_TEXT_CHARS)


def _emit_agent_retry(
    emit, backend_name: str, reason: str, wait: int, attempt: int, max_retries: int, *, prose: bool = False
) -> None:
    """Emit the retry notice for a restarted session (existing i18n keys, literal for the i18n guard)."""
    kw = {"backend_name": backend_name, "v2": str(reason)[:80], "wait": wait, "v4": attempt + 2, "v5": max_retries + 1}
    if prose:
        emit(_t("steps.agent.agent_prose_failure_retry_in", **kw))
    else:
        emit(_t("steps.agent.agent_transient_error_retry_in", **kw))


def _session_failure(last: dict, *, auth_retryable: bool = False, auth_evidence: str = "") -> Failure:
    """Class of a `failed` session (ADR 0035): the backend's statement, otherwise `retryable` → transient,
    otherwise text fallback for the agent CLI output. A session that ended with model prose
    instead of an error (`prose_failure`, opencode CLI: exit ≠ 0 without an error event) is an
    ``outcome``: no usable verdict. The agent step still restarts such a session (the worktree
    keeps the work), see :func:`_step_agent_backend`. A GitHub auth failure with a configured identity
    is ``transient``: a fresh token can heal it (#534)."""
    text = str(last.get("text") or "")
    if auth_retryable and (is_github_auth_failure(text) or auth_evidence):
        return Failure(FailureKind.TRANSIENT)
    reported = from_result(last)
    if reported.kind is not FailureKind.UNKNOWN:
        return reported
    if last.get("retryable"):
        return Failure(FailureKind.TRANSIENT)
    if last.get("prose_failure"):
        return Failure(FailureKind.OUTCOME)
    if auth_evidence and not is_github_auth_failure(text):
        return Failure(FailureKind.ENVIRONMENT)
    return classify_agent_output(text)


def _restart_reason(last: dict, failure: Failure) -> str | None:
    """Why a failed session is worth restarting: ``"prose"`` (the model ended with prose instead
    of a result), ``"transient"`` (retryable status or text-classified transient error, e.g. a
    truncated stream), or ``None``. Context exhaustion is decided by the caller — it wins over
    both reasons."""
    if failure.kind is FailureKind.AUTH:
        return None  # stale credentials never heal by restarting a session
    if last.get("prose_failure"):
        return "prose"
    if last.get("retryable") or failure.kind is FailureKind.TRANSIENT:
        return "transient"
    return None


def _context_exhausted(sid: str, emit) -> Failure:
    """Context window full: warn loudly in the run log. A retry of the same prompt fails again →
    ``outcome``, no automatic restart."""
    emit(_t("steps.agent.context_exhausted", sid=sid))
    return Failure(FailureKind.OUTCOME)


def _liveness(evidence: dict) -> tuple[float, int] | None:
    """Byte-level liveness of a snapshot `(idle_s, output_bytes)`, or None without one.

    A snapshot exists when the evidence carries either key — even at `0` bytes: for a
    CLI that was silent the whole time that absence is itself the evidence (#427)."""
    if "idle_s" not in evidence and "output_bytes" not in evidence:
        return None
    try:
        return float(evidence.get("idle_s") or 0), int(evidence.get("output_bytes") or 0)
    except (TypeError, ValueError):
        return None


def _emit_liveness(emit, evidence: dict, *, at_timeout: bool = False) -> str:
    """Emit the partial-output liveness line when a snapshot exists; return its summary suffix."""
    live = _liveness(evidence)
    if live is None:
        return ""
    idle_s, nbytes = live
    emit(f"  agent partial output: {nbytes} bytes, idle {idle_s:.0f}s" + (" at timeout" if at_timeout else ""))
    return f" · partial output {nbytes} bytes (idle {idle_s:.0f}s)"


def _emit_failure_evidence(emit, evidence: dict) -> str:
    """Partial CLI output into the run log (#427); returns the preferred tail for `output`.

    Emits stdout/stderr tails (redacted, ADR 0026 pattern-based). The returned
    text prefers stderr (the crash cause usually sits there), then stdout — at most one
    of them becomes the step's `output`, both always reach the log. When the pod
    diagnostics were captured separately into `execution_diagnostics`, the (possibly
    truncated) copy embedded at the end of stderr is dropped from the stderr section —
    the diagnostics section below carries the full text, so nothing is lost and the
    OOM/restart summary is not cut off by the stderr tail bound."""
    stdout_tail = _redact(str(evidence.get("stdout_tail") or ""))
    stderr_tail = _redact(str(evidence.get("stderr_tail") or ""))
    diagnostics = _redact(str(evidence.get("execution_diagnostics") or ""))
    if diagnostics and DIAGNOSTICS_MARKER in stderr_tail:
        stderr_tail = stderr_tail.rsplit(DIAGNOSTICS_MARKER, 1)[0].rstrip()
    if stdout_tail:
        emit("  agent stdout (end):")
        for line in stdout_tail.splitlines():
            emit(f"    {line}")
    if stderr_tail:
        emit("  agent stderr (end):")
        for line in stderr_tail.splitlines():
            emit(f"    {line}")
    # Pod/execution diagnostics captured before the discard (ADR 0081): whether the sandbox
    # was OOMKilled/restarted — gone once the pod is deleted.
    if diagnostics:
        emit("  agent execution diagnostics:")
        for line in diagnostics.splitlines():
            emit(f"    {line}")
    return stderr_tail or stdout_tail


def _record_evidence(evidence: dict, base: str = "") -> str:
    """Triage evidence for the step *record* (#466): `base` tail plus liveness counts
    and the capped pod/execution diagnostics, redacted.

    The run record must answer "partial CLI output? pod OOMKilled/restarted? session
    alive or stalled?" without consulting the run log, so failure/timeout results carry
    this text in `output` (the typed `execution_diagnostics` field stays with #472).
    Empty when there is no evidence at all — the old result shape is preserved then."""
    blocks = [base] if base else []
    if live := _liveness(evidence):
        idle_s, nbytes = live
        blocks.append(f"partial output: {nbytes} bytes, idle {idle_s:.0f}s")
    if diagnostics := _redact(str(evidence.get("execution_diagnostics") or "")).strip():
        blocks.append(f"execution_diagnostics:\n{diagnostics}")
    return "\n".join(blocks)


def _session_failed(
    last: dict, sid: str, usage: dict, emit, *, auth_retryable: bool = False, auth_evidence: str = ""
) -> dict:
    """Step result of a failed session. Exit code (with signal name) into the summary, the end
    of stderr (one-shot CLIs: `stderr_tail`) redacted into the run log and as `output` into the record
    (with the liveness/pod-diagnostics evidence appended, see :func:`_record_evidence`) —
    on a crash the cause is there, not in the truncated `text`. Exhausted context window (judged from
    `text`, the backend's error): a warning and class ``outcome`` (:func:`_context_exhausted`).

    The failure text is cut ONCE, at the end: the backends already trim their `text`
    (last ``_FAILURE_TEXT_CHARS``, see `_FAILURE_TEXT_MAX` in the opencode CLI) — a second
    cut at the front showed a fragment starting mid-word. For a prose failure, the extracted
    model prose (`model_output`) goes into `output` ahead of the raw tails — the caller
    (pr_review) can still try to parse a verdict from it."""
    code = last.get("exit_code")
    exit_note = f" ({describe_exit(code)})" if isinstance(code, int) else ""
    extra: dict = {"exit_code": code} if isinstance(code, int) else {}
    # Record `output`: preferred tail (or model prose) *plus* the triage evidence
    # (liveness counts, pod diagnostics) — the record, not only the log, must carry it (#466).
    tail = _emit_failure_evidence(emit, last)
    model_output = _redact(str(last.get("model_output") or ""))
    # A prose failure's extracted prose wins over the raw stdout tail (JSONL events):
    # the caller (pr_review) parses its verdict from `output`, which concatenated
    # JSONL events would defeat — the tail still reaches the run log above.
    base = model_output if last.get("prose_failure") and model_output else (tail or model_output)
    if record := _record_evidence(last, base):
        extra["output"] = _cap(record)
    elif auth_evidence:
        extra["output"] = _cap(auth_evidence)
    liveness = _emit_liveness(emit, last)
    # Classify from the backend's normalized error, not the stderr tail: CLIs echo the prompt there,
    # and a prompt that mentions "context window" must not turn e.g. an auth error into `outcome`.
    text = str(last.get("text") or "")
    exhausted = is_context_exhausted(text)
    failure = (
        _context_exhausted(sid, emit)
        if exhausted
        else _session_failure(last, auth_retryable=auth_retryable, auth_evidence=auth_evidence)
    )
    if failure.kind is FailureKind.AUTH:
        emit(_t("steps.agent.agent_auth_failed", detail=_redact(_failure_tail(text))))
    if last.get("prose_failure"):
        extra["prose_failure"] = True  # the verdict retry (pr_review) applies, see _session_failure
    return failed(
        f"agent session failed{exit_note}: {_failure_tail(text)} (session {sid}){liveness}",
        failure,
        usage=usage,
        **extra,
    )


class _Progress:
    """Progress of a session (new messages/tools/text) for the timeout class (ADR 0035 no. 2)."""

    def __init__(self, started: float):
        self.started = started
        self.last_change = started
        self.seen_any = False
        self._sig: tuple | None = None

    def observe(self, messages: list[dict], last: dict) -> None:
        sig = (len(messages), len(last.get("tools") or []), last.get("text") or "")
        if sig == self._sig:
            return
        # First state: the transcript already contains the sent prompt — progress only if the agent
        # has already delivered tools/text; otherwise a session without any answer would be "working".
        progressed = self._sig is not None or any(sig[1:])
        self._sig = sig
        if progressed:
            self.last_change = time.time()
            self.seen_any = True

    def timeout_kind(self, now: float, window: float, observable: bool) -> FailureKind:
        """Timeout without progress in the last `window` (s) or without any progress → transient (hanging
        session); agent was still working → outcome. Without observable progress (one-shot CLI without
        transcript) → unknown. `window` is at most the runtime since start — otherwise a session that
        never delivered anything would be "still working" at `timeout < window`."""
        if not self.seen_any:
            return FailureKind.TRANSIENT if observable else FailureKind.UNKNOWN
        stalled = now - self.last_change >= min(window, now - self.started)
        return FailureKind.TRANSIENT if stalled else FailureKind.OUTCOME


def _apply_github_identity(be: AgentBackend, step: dict) -> str | None:
    """`github_identity: dev|reviewer` → `gh` in the agent process runs as this identity (ADR 0010).

    One-shot CLI backends only: `opencode serve` is a foreign process whose env
    the step cannot set. Without an identity, one-shot agents on the host still get the
    project settings (token file, `commit_via` for `python -m fabrikant.push`). In the
    sandbox (ADR 0054), by contrast, NO token: without `github_identity` all token variables are empty —
    otherwise every container would silently carry the project's builder token (GitHub is reachable
    via the egress proxy). With an identity a rejected sandbox result fails the step instead of
    restarting the session (#595). Returns an error message or None."""
    role = str(step.get("github_identity") or "").strip()
    if not role:
        if isinstance(be, OneShotCliBackend) and sandbox.sandbox_enabled():
            be.extra_env = cleared_tokens()
        elif isinstance(be, OneShotCliBackend):
            # Override inherited global tokens (empty = `gh` ignores them), otherwise `gh` runs as the wrong identity.
            # The push policy travels along: `python -m fabrikant.push` enforces it (ADR proposal 0078).
            be.extra_env = {**token_overrides(), **subprocess_env(), **pushpolicy.subprocess_env()}
        return None
    if not isinstance(be, OneShotCliBackend):
        return _t("steps.agent.github_identity_only_for_cli", v1=be.name)
    try:
        be.extra_env = github_env(role)
    except (RuntimeError, ValueError) as e:
        return f"github_identity {role!r}: {e}"
    # With a GitHub identity the agent pushes and posts itself: a rejected result is not restarted (#595),
    # a fresh session would repeat those external effects (replies, pushes) from scratch.
    be.retry_rejected_result = False
    return None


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
    if isinstance(be, OneShotCliBackend):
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
    if not isinstance(be, OneShotCliBackend):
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


def _agent_usage(
    last: dict, backend_name: str, model: str, carry: dict | None = None, billing: Billing = Billing.UNKNOWN
) -> dict:
    """Usage dict (tokens, costs) from the last poll result.

    ``carry`` = consumption of earlier, restarted attempts — failed
    and aborted sessions also cost tokens and belong in the sums. Tokens are always recorded;
    ``cost_usd`` only when the backend reports a real cost — a reported ``0`` means "no cost
    known" (e.g. opencode for a model it has no price for) and stays unknown, never a fake ``0``."""
    carry = carry or {}
    tokens = TokenCounts.from_poll(last.get("tokens")) + TokenCounts.from_usage(carry)
    usage: dict = {
        "model": model or "-",
        "provider": backend_name,
        **tokens.usage_fields(),
        "billing": billing.value,
    }
    cost = float(last.get("cost") or 0) + float(carry.get("cost_usd", 0.0))
    if cost:
        usage["cost_usd"] = cost
    return usage


def _record_cost(lg, step_name: str, usage: dict, last: dict | None = None) -> None:
    """``cost`` event into the session log (telemetry, not a summand — see sessionlog).

    ``last``: poll result; a ``premium_requests`` counter (copilot) goes into the event too."""
    if lg is not None:
        extra = {}
        if (premium := (last or {}).get("premium_requests")) is not None:
            extra["premium_requests"] = premium
        lg.event(
            "cost",
            step_name=step_name,
            step_type="agent",
            tokens_in=usage["prompt_tokens"],
            tokens_out=usage["completion_tokens"],
            cost_usd=usage.get("cost_usd", 0.0),
            **extra,
        )
        # Per model call (opencode): context size of each call — the summed prompt tokens
        # double-count the cache (every call re-reads the context), the per-call view doesn't.
        for i, finish in enumerate(((last or {}).get("step_finishes")) or [], 1):
            if isinstance(finish, dict):
                lg.event(
                    "step_finish",
                    step_name=step_name,
                    step_type="agent",
                    call=i,
                    tokens=finish.get("tokens") or {},
                )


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
        partial = be.partial_output(sid) if isinstance(be, OneShotCliBackend) else {}
        if isinstance(partial, dict) and partial:
            _emit_failure_evidence(emit, {**last, **partial})


def _refresh_identity_env(be: AgentBackend, role: str) -> str | None:
    """Re-read the role's current token into the backend env before a retry; preserves other env (run id)."""
    if not role or not isinstance(be, OneShotCliBackend):
        return None
    try:
        fresh = github_env(role)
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
) -> tuple[dict | None, dict]:
    """Finish a failed session: flush, restart on transient/prose errors, otherwise return its result."""
    be.cancel(sid, workdir)
    messages = be.transcript(sid, workdir)
    _flush_agent_messages(emit, lg, sname, messages, state, tool_counter)
    text = str(last.get("text") or "")
    auth_evidence = _github_auth_evidence(last, messages)
    auth_retryable = bool(identity_role) and (is_github_auth_failure(text) or bool(auth_evidence))
    exhausted = is_context_exhausted(text)
    failure = _session_failure(last, auth_retryable=auth_retryable, auth_evidence=auth_evidence)
    reason = _restart_reason(last, failure)
    if reason and not exhausted and attempt < max_retries:
        # Flush the evidence before restarting (#427): a stale session the retry heals must still
        # leave its partial output in the run log — `_session_failed` never runs on this path.
        _emit_failure_evidence(emit, last)
        _emit_liveness(emit, last)
        wait_s = 5 * (attempt + 1)
        _emit_agent_retry(
            emit, backend_name, auth_evidence or text, wait_s, attempt, max_retries, prose=reason == "prose"
        )
        new_carry = _agent_usage(last, backend_name, model, carry, billing)
        try:
            wait(wait_s)
        except cancellation.RunCanceled:
            _cancel_and_flush_agent(
                be, sid, workdir, emit, lg, sname, state.emitted_n, state.recorded_n, tool_counter, last
            )
            raise
        return None, new_carry
    usage = _agent_usage(last, backend_name, model, carry, billing)
    _record_cost(lg, sname, usage, last)
    return _session_failed(last, sid, usage, emit, auth_retryable=auth_retryable, auth_evidence=auth_evidence), carry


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
) -> tuple[dict | None, dict]:
    """Finish a `done` session: log/usage, then fail (or retry with a fresh token) when GitHub auth was blocked."""
    final_txt = str(last.get("text") or "").strip()
    _log_final_text(emit, lg, sname, final_txt, messages)
    usage = _agent_usage(last, backend_name, model, carry, billing)
    auth_evidence = _github_auth_evidence(last, messages)
    if auth_evidence or _github_auth_blocked(final_txt):
        # A clean session exit is not a pass when GitHub rejected the token and the deliverable
        # (push/reply) never landed (#534).
        emit(f"  agent final reported a GitHub authentication failure (session {sid})")
        output_text = auth_evidence or _redact(final_txt)
        if identity_role and attempt < max_retries:
            wait_s = 5 * (attempt + 1)
            _emit_agent_retry(emit, backend_name, output_text, wait_s, attempt, max_retries)
            wait(wait_s)
            return None, usage
        _record_cost(lg, sname, usage, last)
        kind = FailureKind.TRANSIENT if identity_role else FailureKind.ENVIRONMENT
        return failed(
            f"agent session reported a GitHub authentication failure: {_failure_tail(output_text)} (session {sid})",
            kind,
            usage=usage,
            output=_cap(output_text),
        ), carry
    _record_cost(lg, sname, usage, last)
    return {
        "ok": True,
        "summary": _done_session_summary(last, usage, t0),
        "output": _cap(last.get("text", "")),
        "agent_session": sid,
        "usage": usage,
    }, carry


def _log_final_text(emit, lg, sname: str, final_txt: str, messages: list[dict]) -> None:
    """Log the session's final text (as a message event when the transcript has none) and echo it capped."""
    if not final_txt:
        return
    if lg is not None and not messages:
        lg.event("message", step_name=sname, step_type="agent", text=final_txt)
    cap = config.AGENT_LOG_TEXT_CAP
    emit(f"  agent final: {final_txt[:cap]}{'…' if len(final_txt) > cap else ''}")


def _done_session_summary(last: dict, usage: dict, t0: float) -> str:
    """One-line summary of a finished session: duration, tokens, model calls, cost, premium requests, tools."""
    tools = last.get("tools") or []
    premium = last.get("premium_requests")
    cost = usage.get("cost_usd")
    calls = int(last.get("model_calls") or 0)
    parts = [f"{round(time.time() - t0, 1)}s", TokenCounts.from_usage(usage).summary()]
    if calls:
        parts.append(f"{calls} model calls")
    if cost:
        parts.append(f"${cost:.2f}")
    if premium is not None:
        parts.append(f"{premium} premium requests")
    if tools:
        parts.append(f"tools: {', '.join(tools[:5])}")
    return " · ".join(parts)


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
) -> None:
    """Cancel a timed-out session and flush its remaining transcript to the log (best effort)."""
    be.cancel(sid, workdir)
    # suppress: in the timeout case the backend may be gone — a transcript error must not additionally
    # crash the (already failed) step.
    with contextlib.suppress(Exception):
        messages = be.transcript(sid, workdir)
        _emit_new_agent_messages(emit, messages, emitted_n, flush=True)
        if lg is not None:
            _record_agent_messages(lg, messages, recorded_n, sname, flush=True, counter=tool_counter)


def _agent_timeout_evidence(be: AgentBackend, sid: str, last: dict, emit) -> tuple[dict, str]:
    """Timeout evidence from the last poll plus an optional one-shot CLI partial snapshot."""
    # Flush the partial buffer (#427): what the CLI printed before the kill
    # (stdout/stderr tails, idle time) goes into the run log *and* the record
    # (_record_evidence below) instead of being discarded with the drain
    # buffer. Declared interface: only one-shot CLI backends carry a snapshot.
    partial = be.partial_output(sid) if isinstance(be, OneShotCliBackend) else {}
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
    be: AgentBackend, evidence: dict, progress: _Progress, t0: float, stale_after: int
) -> FailureKind:
    """Classify a timeout per ADR 0035 decision 2, with byte-level evidence for one-shot backends (ADR 0081)."""
    now = time.time()
    elapsed = max(0.0, now - t0)
    # One window for both classifications: `stale_after: 0` (staleness opt-out)
    # has no window — fall back to the whole run. Passing 0 verbatim would make
    # `min(0, elapsed) == 0` and classify *every* timeout of an observable
    # backend `transient`, even one that was actively working (ADR 0035 no. 2).
    window = stale_after if stale_after > 0 else elapsed
    kind = progress.timeout_kind(now, window, observable=not isinstance(be, OneShotCliBackend))
    if isinstance(be, OneShotCliBackend) and (live := _liveness(evidence)) is not None:
        idle_s, nbytes = live
        # The window `poll` applies (silent-tool floor included): a session still
        # allowed to be silent there is not a hang here either.
        window = be.stale_window() or elapsed
        kind = FailureKind.TRANSIENT if nbytes == 0 or idle_s >= min(window, elapsed) else FailureKind.OUTCOME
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
) -> dict:
    """Result of a session that timed out while polling."""
    # Timeout (while condition false) — no retry: restarting a hanging
    # session would only double the wait time.
    _flush_agent_timeout_transcript(be, sid, workdir, emit, lg, sname, state.emitted_n, state.recorded_n, tool_counter)
    # Make the timeout output usable: last known text + tools,
    # so one sees WHAT the session was waiting for (instead of just
    # "timeout after 1800s"). On a persistent backend error name
    # the cause (ADR 0012).
    usage = _agent_usage(state.last, backend_name, model, carry, billing)
    _record_cost(lg, sname, usage, state.last)
    evidence, tail = _agent_timeout_evidence(be, sid, state.last, emit)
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
    # Classification per ADR 0035 decision 2, now with byte-level evidence for
    # one-shot backends (ADR 0081, #466): a session that printed nothing or
    # nothing within the staleness window hung (`transient`), one still
    # printing at the timeout was working (`outcome`); without evidence the
    # one-shot timeout stays `unknown` (no guess, ADR 0035 decision 4).
    kind = _agent_timeout_kind(be, evidence, progress, t0, stale_after)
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
    sid: str | None = None  # latest session, aborted when an exception ends the step
    carry: dict = field(default_factory=dict)  # consumption of discarded attempts

    @property
    def lg(self):
        """The run's session log (None without one)."""
        return self.ctx.get("log")

    @property
    def cancelable(self) -> bool:
        """Whether the step belongs to a known run, the only one a cancel request can name."""
        return bool(self.ctx.get("project") and self.ctx.get("run_id"))

    def cancel_requested(self) -> bool:
        """Whether a human asked to cancel this run."""
        return self.cancelable and cancellation.requested(str(self.ctx["project"]), str(self.ctx["run_id"]))

    def wait(self, delay: float) -> None:
        """Cancel-aware wait (ADR 0098): raises RunCanceled when the run is cancelled meanwhile."""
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


def _start_agent_attempt(run: _AgentRun, number: int) -> _AgentAttempt:
    """Create the session, send the prompt and log it (the prompt only on the first attempt)."""
    started = time.time()
    title = f"fabrikant-{run.ctx['run_id']}-{run.sname}"
    sid = run.sid = run.be.create_task(run.workdir, title, run.permissions)
    run.emit(
        f"  agent({run.backend_name}): session {sid} model={run.model or '-'} cwd={run.workdir}"
        + (f" [attempt {number + 1}/{run.max_retries + 1}]" if run.max_retries else "")
    )
    run.be.send_prompt(sid, run.prompt, run.workdir)
    if number == 0:
        _emit_agent_prompt(run.emit, run.prompt)
        if run.lg is not None:  # Full text for the transcript (UI), redacted in the SessionLog
            run.lg.event("prompt", step_name=run.sname, step_type="agent", text=run.prompt)
    return _AgentAttempt(
        number, sid, started, _ToolCallCounter(run.backend_name, run.model), _Progress(started=started)
    )


def _flush_canceled_attempt(run: _AgentRun, attempt: _AgentAttempt) -> None:
    """Stop a cancelled attempt's session and flush what it left."""
    state = attempt.state
    _cancel_and_flush_agent(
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
    """Poll until the session is done or failed; False when the step timeout passes first."""
    poll_interval = _POLL_INTERVAL_MIN_S
    while time.time() < attempt.started + run.timeout:
        if run.cancel_requested():
            _flush_canceled_attempt(run, attempt)
            raise cancellation.RunCanceled()
        if not _poll_attempt(run, attempt):
            continue
        if attempt.state.last["status"] in ("done", "failed"):
            return True
        _wait_in_attempt(run, attempt, poll_interval)
        poll_interval = min(_POLL_INTERVAL_MAX_S, poll_interval * 2)
    return False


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
    )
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
    )
    return result


def _run_agent_attempt(run: _AgentRun, number: int) -> dict | None:
    """Run one session to its end: the step result, or None when another attempt should follow."""
    if number > 0 and run.cancelable:
        run.wait(0)  # never start a retry session after a cancel request
    # Before every session (the first one included): a retry re-reads the token, an expiring one stops.
    failure = _identity_attempt_failure(run.be, run.identity_role, number, run.timeout, run.emit)
    if failure is not None:
        return failure
    attempt = _start_agent_attempt(run, number)
    if not _await_attempt(run, attempt):
        return _attempt_timeout(run, attempt)
    if attempt.state.last["status"] == "failed":
        return _attempt_failed(run, attempt)
    return _attempt_done(run, attempt)


def _step_agent_backend(ctx: dict, step: dict, emit, backend_name: str, prompt: str) -> dict:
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
    stale_after = _resolve_agent_stale_after(step)
    endpoint = (step.get("endpoint") or os.environ.get("FABRIKANT_AGENT_ENDPOINT", "")).strip()
    model = (step.get("model") or os.environ.get("FABRIKANT_AGENT_MODEL", "")).strip()
    if (config_failure := _validate_agent_backend_config(backend_name, endpoint, model)) is not None:
        return config_failure
    be: AgentBackend = create_backend(backend_name, step, endpoint, model, stale_after)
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
        timeout=int(step.get("timeout", 1800)),
        # Transient backend errors (e.g. copilot: model call dies without final
        # answer → API outage) are restarted instead of killing the run.
        # `step.retries` = number of RESTARTS after the first attempt (default 2
        # → max. 3 attempts). Backoff between attempts: 5s, 15s, …
        max_retries=max(0, int(step.get("retries", 2))),
    )
    try:
        for number in range(run.max_retries + 1):
            if (result := _run_agent_attempt(run, number)) is not None:
                return result
        # for loop ended without return = unreachable (every path breaks off).
        raise RuntimeError(_t("steps.agent.agent_retry_loop_without_result", backend_name=backend_name, sid=run.sid))
    except Exception:
        _abort_agent_session(be, run.sid, run.workdir, emit)
        raise
