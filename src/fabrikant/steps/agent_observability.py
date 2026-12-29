"""Agent session observability (extracted from :mod:`fabrikant.steps.agent`).

Owns transcript emission and recording, tool-call and progress tracking, GitHub auth
evidence, failure-evidence tails and liveness formatting, and usage/billing/cost bookkeeping.
"""

from __future__ import annotations

import contextlib
import json
import re
import time
from dataclasses import dataclass

from .. import config, metrics
from ..billing import Billing
from ..context import _cap
from ..execution.port import DIAGNOSTICS_MARKER
from ..failures import (
    Failure,
    classify_agent_output,
    classify_exit_code,
    describe_exit,
    failed,
    from_result,
    github_auth_blocked,
    github_auth_excerpt,
    is_context_exhausted,
    is_github_auth_failure,
    is_strong_github_auth_failure,
)
from ..i18n import t as _t
from ..runmodel import FailureKind
from ..secrets import _redact
from ..tokens import TokenCounts

# Failure text of a failed session in the summary: cut ONCE, at the end — the backends already
# trim their `text` to the last ~300 characters (see `_FAILURE_TEXT_MAX`, opencode CLI).
_FAILURE_TEXT_CHARS = 300


# Snapping a cut failure text to the next word may drop at most this much of the budget.
_FAILURE_TEXT_MIN_KEPT = 260


_ELLIPSIS = "…"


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


_POD_REASON = re.compile(r"\breason=(\S+)(?:\s+message=(.*))?$")
# Only the execution container reports the loss of the sandbox; an init container's terminated state
# (e.g. `isolation-gate ... reason=Completed`) says nothing about why the sandbox went away.
_POD_TERMINATED_REASON = re.compile(r"^sandbox:.*\bstate\.terminated\b[^\n]*\breason=(\S+)")


def _sandbox_lost_reason(last: dict) -> str:
    """Known reason the sandbox was lost, from the runtime's pod diagnostics; ``""`` when unknown.

    The pod status summary's first line names e.g. ``phase=Failed reason=Evicted message=…``;
    a terminated container state (e.g. ``OOMKilled``) is the fallback. A stale ``Running`` status,
    missing diagnostics or an unavailable pod status yields ``""`` so the summary says unknown."""
    diagnostics = str(last.get("execution_diagnostics") or "")
    for line in diagnostics.splitlines():
        if line.startswith("phase="):
            if match := _POD_REASON.search(line):
                reason, message = match.group(1), (match.group(2) or "").strip()
                return f"{reason}: {message}" if message else reason
            break
    for line in diagnostics.splitlines():
        if match := _POD_TERMINATED_REASON.search(line):
            return match.group(1)
    return ""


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


def _session_failure(
    last: dict,
    *,
    auth_retryable: bool = False,
    auth_evidence: str = "",
    acts_on_github: bool = False,
    restart_on_lost_sandbox: bool = False,
) -> Failure:
    """Class of a `failed` session (ADR 0035): the backend's statement, otherwise `retryable` → transient,
    otherwise text fallback for the agent CLI output. A session that ended with model prose
    instead of an error (`prose_failure`, opencode CLI: exit ≠ 0 without an error event) is an
    ``outcome``: no usable verdict. The agent step still restarts such a session (the worktree
    keeps the work), see :func:`_step_agent_backend`. A GitHub auth failure with a configured identity
    is ``transient``: a fresh token can heal it (#534). A runtime that proves the command never
    started (``sandbox_not_started``, #1016) is ``transient`` even with a GitHub identity: no prior
    action on GitHub is possible. A lost sandbox (``sandbox_lost``, #1098) is never classified by the
    agent's text or a backend text classification: the loss is the cause, so classify from the exit
    code (and a retryable/transient backend signal) while blocking retries for a GitHub identity
    unless ``restart_on_lost_sandbox`` opts in. When neither statement nor text names a cause, the
    exit code decides (:func:`_exit_code_failure`)."""
    if last.get("sandbox_not_started"):
        return Failure(FailureKind.TRANSIENT)
    if last.get("sandbox_lost"):
        return _block_github_retry(
            _lost_sandbox_failure(last),
            acts_on_github=acts_on_github,
            restart_on_lost_sandbox=restart_on_lost_sandbox,
        )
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
    failure = classify_agent_output(text)
    if failure.kind is FailureKind.UNKNOWN:
        return _exit_code_failure(last, acts_on_github=acts_on_github, restart_on_lost_sandbox=restart_on_lost_sandbox)
    return failure


def _lost_sandbox_failure(last: dict) -> Failure:
    """Class of a lost sandbox's failure without reading the agent's text (#1098).

    The exit code decides (75 → ``transient``); a backend's explicit retryable/transient signal is
    kept when the exit code names no cause. A rejected sandbox result stays ``unknown``."""
    if last.get("result_rejected"):
        return Failure()
    code = last.get("exit_code")
    kind = classify_exit_code(code) if isinstance(code, int) else FailureKind.UNKNOWN
    if kind is FailureKind.UNKNOWN and (last.get("retryable") or from_result(last).kind is FailureKind.TRANSIENT):
        kind = FailureKind.TRANSIENT
    return Failure(kind)


def _block_github_retry(failure: Failure, *, acts_on_github: bool, restart_on_lost_sandbox: bool) -> Failure:
    """Block automatic retries of a ``transient`` failure when the step acts on GitHub (#595/#1016/#1098).

    Keeping the class while setting ``retry_blocked`` withholds session restarts and run retries;
    the explicit ``restart_on_lost_sandbox`` opt-in lifts the block."""
    if acts_on_github and failure.kind is FailureKind.TRANSIENT and not restart_on_lost_sandbox:
        return Failure(failure.kind, failure.retry_after, retry_blocked=True)
    return failure


def _exit_code_failure(last: dict, *, acts_on_github: bool, restart_on_lost_sandbox: bool = False) -> Failure:
    """Class of a failed session from its exit code alone, e.g. 75 (lost sandbox) → ``transient`` (#1012).

    A rejected sandbox result (``result_rejected``) stays ``unknown``: the rejection is the cause, whatever the
    exit code. A temporary failure of an agent that acts on GitHub itself (``github_identity``) keeps its
    ``transient`` class but blocks automatic retries (``retry_blocked``): it may already have pushed or replied,
    and a new session or a run retry would repeat that (#595). The agent step's explicit
    ``restart_on_lost_sandbox`` opt-in lifts that block for its session restarts (#1016)."""
    code = last.get("exit_code")
    if last.get("result_rejected") or not isinstance(code, int):
        return Failure()
    return _block_github_retry(
        Failure(classify_exit_code(code)),
        acts_on_github=acts_on_github,
        restart_on_lost_sandbox=restart_on_lost_sandbox,
    )


def _restart_reason(last: dict, failure: Failure) -> str | None:
    """Why a failed session is worth restarting: ``"prose"`` (the model ended with prose instead
    of a result), ``"transient"`` (retryable status or an error classified as transient, e.g. a
    truncated stream or a lost sandbox), or ``None``. Context exhaustion is decided by the caller — it wins over
    both reasons. A failure with ``retry_blocked`` never restarts the session."""
    if failure.retry_blocked:
        return None  # e.g. an agent with a GitHub identity may already have acted
    if failure.kind is FailureKind.AUTH:
        return None  # stale credentials never heal by restarting a session
    if last.get("prose_failure") and not last.get("sandbox_lost"):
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


def _failure_output_fields(last: dict, emit, auth_evidence: str) -> dict:
    """The record's ``output`` field from the failure evidence (or auth evidence when there is none)."""
    # Record `output`: preferred tail (or model prose) *plus* the triage evidence
    # (liveness counts, pod diagnostics) — the record, not only the log, must carry it (#466).
    tail = _emit_failure_evidence(emit, last)
    model_output = _redact(str(last.get("model_output") or ""))
    # A prose failure's extracted prose wins over the raw stdout tail (JSONL events):
    # the caller (pr_review) parses its verdict from `output`, which concatenated
    # JSONL events would defeat — the tail still reaches the run log above.
    base = model_output if last.get("prose_failure") and model_output else (tail or model_output)
    if record := _record_evidence(last, base):
        return {"output": _cap(record)}
    if auth_evidence:
        return {"output": _cap(auth_evidence)}
    return {}


def _lost_sandbox_summary(last: dict, sid: str, exit_note: str, liveness: str, text: str) -> str:
    """Failed-session summary that names the lost sandbox and its reason before the agent output."""
    reason = _sandbox_lost_reason(last)
    lost = _t("steps.agent.sandbox_lost", reason=reason) if reason else _t("steps.agent.sandbox_lost_unknown")
    agent_output = _failure_tail(text)
    if agent_output:
        lost = f"{lost} — {_t('steps.agent.sandbox_lost_agent_output', text=agent_output)}"
    return f"agent session failed{exit_note}: {lost} (session {sid}){liveness}"


def _session_failed(
    last: dict,
    sid: str,
    usage: dict,
    emit,
    *,
    auth_retryable: bool = False,
    auth_evidence: str = "",
    acts_on_github: bool = False,
    restart_on_lost_sandbox: bool = False,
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
    extra.update(_failure_output_fields(last, emit, auth_evidence))
    liveness = _emit_liveness(emit, last)
    # Classify from the backend's normalized error, not the stderr tail: CLIs echo the prompt there,
    # and a prompt that mentions "context window" must not turn e.g. an auth error into `outcome`.
    text = str(last.get("text") or "")
    sandbox_lost = bool(last.get("sandbox_lost"))
    exhausted = is_context_exhausted(text) and not sandbox_lost
    failure = (
        _context_exhausted(sid, emit)
        if exhausted
        else _session_failure(
            last,
            auth_retryable=auth_retryable,
            auth_evidence=auth_evidence,
            acts_on_github=acts_on_github,
            restart_on_lost_sandbox=restart_on_lost_sandbox,
        )
    )
    if failure.kind is FailureKind.AUTH:
        if last.get("connection_auth"):
            emit(_t("steps.agent.agent_connection_auth_failed", detail=_redact(_failure_tail(text))))
        else:
            emit(_t("steps.agent.agent_auth_failed", detail=_redact(_failure_tail(text))))
    if last.get("prose_failure") and not sandbox_lost:
        extra["prose_failure"] = True  # the verdict retry (pr_review) applies, see _session_failure
    if sandbox_lost:
        summary = _lost_sandbox_summary(last, sid, exit_note, liveness, text)
    else:
        summary = f"agent session failed{exit_note}: {_failure_tail(text)} (session {sid}){liveness}"
    return failed(summary, failure, usage=usage, **extra)


# A retry whose budget is shorter than the staleness window cannot reach the window. It keeps the
# previous transient class unless it made progress in the last fraction of its budget (still working).
_RETRY_RECENT_PROGRESS_FRACTION = 0.1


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

    def timeout_kind(
        self, now: float, window: float, observable: bool, *, prior_transient: bool = False
    ) -> FailureKind:
        """Timeout without progress in the last `window` (s) or without any progress → transient (hanging
        session); agent was still working → outcome. Without observable progress (one-shot CLI without
        transcript) → unknown. `window` is at most the runtime since start — otherwise a session that
        never delivered anything would be "still working" at `timeout < window`.

        A retry after a transient failure whose budget is at most the window cannot reach the
        window before the deadline; it keeps the transient class unless it showed progress shortly
        before the deadline (`prior_transient`)."""
        if not self.seen_any:
            if prior_transient:
                return FailureKind.TRANSIENT
            return FailureKind.TRANSIENT if observable else FailureKind.UNKNOWN
        elapsed = max(0.0, now - self.started)
        if prior_transient and elapsed <= window:
            recent = now - self.last_change < elapsed * _RETRY_RECENT_PROGRESS_FRACTION
            return FailureKind.OUTCOME if recent else FailureKind.TRANSIENT
        stalled = now - self.last_change >= min(window, elapsed)
        return FailureKind.TRANSIENT if stalled else FailureKind.OUTCOME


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
