"""copilot adapter: GitHub Copilot CLI (`copilot -p`, one-shot per prompt).

One-shot model (mechanics in `OneShotCliBackend`): prompt via STDIN
(`echo … | copilot` — no ARG limits, no shell interpolation; `-p`
would hit `MAX_ARG_STRLEN`). Output: `--output-format json` → JSONL
(one JSON line per event); the final result is extracted defensively
(schema not fully documented), fallback is the raw stdout.

Permissions: default `--allow-all-tools` (agent edits files + shell).
REAL isolation (non-root user, container, VM) is a DEPLOYMENT
prerequisite, not a config option. Override: `step.tools` /
`FABRIKANT_COPILOT_TOOLS` (e.g. `shell,write`) → `--allow-tool=<list>`.
Hard limit: `step.available_tools` (tool names, e.g. `view,glob,grep`) →
`--available-tools=<list>` — only those tools exist for the model. Such a
restricted run never gets `--allow-all-tools`: approvals are `step.tools`
or `read` (not the env default), and the built-in MCP servers (e.g. the
GitHub one) are off. In `-p` mode the CLI loads no repository hooks and no
workspace MCP servers (`.mcp.json`, `.github/mcp.json`, `.copilot/mcp-config.json`)
of an untrusted folder; the switches that would (`COPILOT_ALLOW_ALL`, `GITHUB_COPILOT_PROMPT_MODE_*`)
are not on the agent env allowlist (ADR 0050).

Auth: `COPILOT_GITHUB_TOKEN` > `GH_TOKEN` > `GITHUB_TOKEN` (fine-grained
PAT with "Copilot Requests") — deployment environment, not spec.
`COPILOT_AUTO_UPDATE=false` is set per process.

Usage: Copilot accounts in premium requests, not tokens. The `result` event
carries `usage.premiumRequests`; the adapter reports it as `premium_requests` in the
poll result (step summary + `cost` event in the session log). Tokens and USD costs
are not provided by the CLI — they stay 0 (documented gap, no pricing table).

Tool calls (trace): each `tool.execution_start` (`toolCallId`, `toolName`, `arguments`,
`timestamp`) is paired with its `tool.execution_complete` (`success`, `result.content`,
`shellExecution.exitCode`) — :func:`parse_tool_calls`.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass

from ..agentenv import COPILOT_AUTH_VARS, passthrough
from ..billing import Billing
from ..failures import classify_agent_error
from ..i18n import t as _t
from ..tokens import TokenCounts
from ._oneshot import OneShotCliBackend, auth_output_tail, cap_tool_arg, csv_arg

# JSONL event types of the Copilot CLI schema (read defensively — the schema is
# not fully documented; new/older variants are ignored).
_EVENT_SESSION_START = "session.start"
_EVENT_TURN_START = "assistant.turn_start"
_EVENT_RESULT = "result"
_EVENT_ASSISTANT_MESSAGE = "assistant.message"
_EVENT_ASSISTANT_DELTA = "assistant.message_delta"
_EVENT_MESSAGE = "message"
_EVENT_ASSISTANT = "assistant"
_EVENT_SESSION_ERROR = "session.error"
_EVENT_TOOL_START = "tool.execution_start"
_EVENT_TOOL_COMPLETE = "tool.execution_complete"
# Trace status of a finished call, like the other backends' (`completed`/`failed`).
_STATUS_COMPLETED = "completed"
_STATUS_FAILED = "failed"
# Key for a tool's free-text (non-object) arguments, e.g. `apply_patch`'s patch.
_RAW_ARGS_KEY = "input"
#: copilot's ``--available-tools`` is an allowlist of what the model sees. "No tools" is a name that matches none:
#: an empty value means that only in newer versions (checked with 1.0.129), while 1.0.108 then offers every tool.
COPILOT_NO_TOOLS = "builtin:fabrikant-no-tools"
# Restricted run (`available_tools`): approve reads only unless the step names approvals itself.
RESTRICTED_DEFAULT_APPROVALS = "read"
# Restricted run: no built-in MCP servers (e.g. the GitHub one) next to the hard tool limit.
RESTRICTED_FLAGS = ("--disable-builtin-mcps",)


def _jsonl_events(out: str):
    """JSON objects of a JSONL stream; non-JSON lines and non-objects are skipped."""
    for ln in out.splitlines():
        try:
            d = json.loads(ln)
        except ValueError:
            continue
        if isinstance(d, dict):
            yield d


@dataclass(frozen=True, slots=True)
class _SessionError:
    """Structured fields of the Copilot ``session.error`` event (1.0.129 schema, read defensively)."""

    error_type: str = ""
    error_code: str = ""
    status_code: int | None = None
    message: str = ""

    @classmethod
    def from_data(cls, data: dict) -> _SessionError:
        """Parse the event data; legacy ``type``/``code`` names stay readable for older CLI versions."""
        status = data.get("statusCode")
        if isinstance(status, bool):
            status = None
        elif isinstance(status, str) and status.strip().isdigit():
            status = int(status.strip())
        elif not isinstance(status, int):
            status = None
        return cls(
            error_type=str(data.get("errorType") or data.get("type") or "").strip(),
            error_code=str(data.get("errorCode") or data.get("code") or "").strip(),
            status_code=status,
            message=str(data.get("message") or data.get("error") or data.get("reason") or "").strip(),
        )

    def reason(self) -> str:
        """Readable ``session.error`` reason for the step output (kind plus message)."""
        label = self.error_type or self.error_code
        if label and self.message:
            return f"session.error: {label} — {self.message}"
        if label or self.message:
            return f"session.error: {label or self.message}"
        return "session.error"


def _tool_input(args: object) -> dict:
    """Tool arguments for the trace: an object's values capped, free text under ``input``."""
    if isinstance(args, dict):
        return {str(k): cap_tool_arg(v) for k, v in args.items()}
    if isinstance(args, str) and args:
        return {_RAW_ARGS_KEY: cap_tool_arg(args)}
    return {}


def _complete_call(call: dict, data: dict) -> None:
    """Add the outcome of `tool.execution_complete` to a started call."""
    if isinstance(data.get("success"), bool):
        call["status"] = _STATUS_COMPLETED if data["success"] else _STATUS_FAILED
    result = data.get("result")
    content = result.get("content") if isinstance(result, dict) else None
    if isinstance(content, str):
        call["output_chars"] = len(content)
        evidence = auth_output_tail(content)
        if evidence:
            call["output_tail"] = evidence
    shell = data.get("shellExecution")
    exit_code = shell.get("exitCode") if isinstance(shell, dict) else None
    if isinstance(exit_code, int) and not isinstance(exit_code, bool):
        call["exit_code"] = exit_code


def parse_tool_calls(out: str) -> list[dict]:
    """JSONL stdout → trace tool calls ``{tool, input, status?, output_chars?, exit_code?, ts?}`` in start order.

    Same shape as the other backends: arguments capped (:func:`cap_tool_arg`), the result
    only as its size. A call without a completion event (session cut off) keeps no status."""
    calls: dict[str, dict] = {}
    for ev in _jsonl_events(out):
        raw = ev.get("data")
        data = raw if isinstance(raw, dict) else {}
        call_id = str(data.get("toolCallId") or "")
        if not call_id:
            continue
        if ev.get("type") == _EVENT_TOOL_START and data.get("toolName"):
            call: dict = {"tool": str(data["toolName"]), "input": _tool_input(data.get("arguments"))}
            if isinstance(ev.get("timestamp"), str):
                call["ts"] = ev["timestamp"]
            calls[call_id] = call
        elif ev.get("type") == _EVENT_TOOL_COMPLETE and call_id in calls:
            _complete_call(calls[call_id], data)
    return list(calls.values())


class CopilotBackend(OneShotCliBackend):
    """Agent-Adapter: GitHub Copilot CLI (`copilot -p`, One-Shot)."""

    name = "copilot"

    def __init__(
        self,
        endpoint: str = "",
        model: str = "",
        stale_after: int = 900,
        tools: str | None = None,
        available_tools: str | None = None,
    ):
        # opencode uses `provider/model`; `copilot --model` wants only the model.
        super().__init__(endpoint, model.removeprefix("anthropic/").strip(), stale_after)
        # None = no hard limit (all tools exist); a value = only these tools exist (restricted run).
        self.available_tools = None if available_tools is None else available_tools.strip()
        if self.available_tools is not None:
            # Restricted: never the env's builder approvals — only what the step names, else reads.
            self.tools = (tools or "").strip() or RESTRICTED_DEFAULT_APPROVALS
        else:
            self.tools = (tools or os.environ.get("FABRIKANT_COPILOT_TOOLS", "")).strip()

    @classmethod
    def create(cls, step: dict, endpoint: str, model: str, stale_after: int) -> CopilotBackend:
        available = step.get("available_tools")
        if available is not None:
            return cls(
                endpoint,
                model,
                stale_after=stale_after,
                tools=csv_arg(step.get("tools")) or None,
                available_tools=csv_arg(available),
            )
        tools = (csv_arg(step.get("tools")) or os.environ.get("FABRIKANT_COPILOT_TOOLS", "")).strip()
        return cls(endpoint, model, stale_after=stale_after, tools=tools or None)

    # ------------------------------------------------------------------ Hooks
    def _cli(self) -> str:
        return "copilot"

    def _build_cmd(self) -> list[str]:
        cmd = ["copilot", "--output-format", "json", "--no-ask-user"]
        if self.model:
            cmd += ["--model", self.model]
        if self.available_tools is not None:
            # Restricted: a hard limit on the tools that exist, approvals only for those named — never
            # `--allow-all-tools`. An empty list means "no tools at all": older copilot versions read an
            # empty value as no filter, so it gets a name that matches no tool.
            return [
                *cmd,
                f"--available-tools={self.available_tools or COPILOT_NO_TOOLS}",
                f"--allow-tool={self.tools}",
                *RESTRICTED_FLAGS,
            ]
        if self.tools:
            cmd += [f"--allow-tool={self.tools}"]
        else:
            cmd += ["--allow-all-tools"]
        return cmd

    def billing(self) -> Billing:
        """Copilot bills premium requests of the GitHub plan — never per token."""
        return Billing.SUBSCRIPTION

    def _env(self) -> dict:
        """Adapter addition on the agent env allowlist (ADR 0050) — no `os.environ` clone.

        Only `COPILOT_GITHUB_TOKEN` (fine-grained PAT, "Copilot Requests") is passed through —
        the CLI's own working identity. `GITHUB_TOKEN`/`GH_TOKEN` are fabrikant's
        API token and stay out; a step only gets them via `github_identity:`."""
        return {"COPILOT_AUTO_UPDATE": "false", **passthrough(COPILOT_AUTH_VARS)}

    def _parse_partial(self, out: str, err: str) -> dict:
        """Live view: started tool calls and assistant text/deltas so far (tokens stay
        0 — copilot reports none; `premium_requests` only with the `result` event)."""
        calls = parse_tool_calls(out)
        parsed: dict = {
            "tokens": TokenCounts().as_poll(),
            "cost": 0.0,
            "tools": [c["tool"] for c in calls],
            "tool_calls": calls,
            "text": self._partial_text(out),
        }
        if (premium := self._premium_requests(out)) is not None:
            parsed["premium_requests"] = premium
        return parsed

    def _parse(self, out: str, err: str, returncode: int) -> dict:
        calls = parse_tool_calls(out)
        base = {
            "tokens": TokenCounts().as_poll(),
            "cost": 0.0,
            "tools": [c["tool"] for c in calls],
            "tool_calls": calls,
        }
        premium = self._premium_requests(out)
        if premium is not None:
            base["premium_requests"] = premium
        if returncode == 0:
            text, found = self._extract_result(out)
            if not found:
                # Silent failure: CLI exit 0, but the stream contains no
                # final answer — either the model call dies (e.g. after
                # model.call_start) or the JSONL stream is cut off at shutdown
                # (stdout dispose timeout; then the terminating result event
                # is missing and only an intermediate-turn text such as a plan
                # remains). Without this check the run would end as
                # "pass" although the agent did nothing
                # (regression: review-pr 2026-10-18).
                # `retryable`: typically a transient API outage → the
                # agent step may restart the session (instead of killing the run).
                return {
                    **base,
                    "status": "failed",
                    "retryable": True,
                    "text": _t("backends.copilot.copilot_session_ended_without_a"),
                }
            return {**base, "status": "done", "text": text}
        # Exit ≠ 0: the actual reason is often in the `session.error` event of the
        # JSONL stream (e.g. quota/HTTP 402), not in stderr — put it first,
        # so the error message shows the cause instead of just the first stdout line.
        detail = (err.strip() or out.strip() or _t("backends.copilot.copilot_no_output"))[:300]
        session_error = self._session_error(out)
        reason = session_error.reason() if session_error else ""
        text = f"copilot: {reason}\n{detail}" if reason else detail
        failure = classify_agent_error(
            session_error.error_type if session_error else None,
            session_error.error_code if session_error else None,
            session_error.status_code if session_error else None,
            text=text,
        )
        return {**base, "status": "failed", "text": text, **failure.fields()}

    @staticmethod
    def _premium_requests(out: str) -> int | None:
        """``usage.premiumRequests`` of the last ``result`` event; None if not present."""
        found = None
        for d in _jsonl_events(out):
            usage = d.get("usage") if d.get("type") == _EVENT_RESULT else None
            n = usage.get("premiumRequests") if isinstance(usage, dict) else None
            if isinstance(n, (int, float)) and not isinstance(n, bool) and n >= 0:
                found = int(n)
        return found

    @staticmethod
    def _content_text(v) -> str:
        """Assistant content → text: a string directly, a list of text blocks
        `[{"type":"text","text":…}]` is concatenated."""
        if isinstance(v, str):
            return v
        if isinstance(v, list):
            return "".join(b.get("text", "") for b in v if isinstance(b, dict) and b.get("type") == "text")
        return ""

    @staticmethod
    def _session_error(out: str) -> _SessionError | None:
        """First `session.error` event of the JSONL stream (structured fields), or None.

        Malformed/non-JSON lines and non-object payloads are skipped."""
        for d in _jsonl_events(out):
            if d.get("type") != _EVENT_SESSION_ERROR:
                continue
            raw = d.get("data")
            data = raw if isinstance(raw, dict) else {}
            return _SessionError.from_data(data)
        return None

    @staticmethod
    def _session_error_reason(out: str) -> str:
        """Reason from the `session.error` event of the JSONL stream (e.g. quota/HTTP 402).

        Defensive: reads the schema fields (`errorType`/`errorCode`/`statusCode`) and legacy
        `type`/`code`, plus `message`/`error`/`reason` for the description. Returns "" without a
        `session.error` event in the stream."""
        error = CopilotBackend._session_error(out)
        return error.reason() if error else ""

    @staticmethod
    def _scan_result(out: str) -> tuple[str | None, str, str, bool, bool, bool]:
        """Scan JSONL stdout for answer text: `(result field, last assistant content,
        accumulated deltas, parsed_json, saw_session_event, saw_result_event)`."""
        lines = [ln for ln in out.splitlines() if ln.strip()]
        result_val: str | None = None
        last_content = ""
        last_delta = ""
        parsed_json = False
        saw_session = False
        saw_result_event = False
        for ln in lines:
            try:
                d = json.loads(ln)
            except (json.JSONDecodeError, ValueError):
                continue
            parsed_json = True
            if not isinstance(d, dict):
                continue
            t = d.get("type")
            if t in (_EVENT_SESSION_START, _EVENT_TURN_START):
                saw_session = True
            if t == _EVENT_RESULT:
                saw_result_event = True
            raw_data = d.get("data")
            data = raw_data if isinstance(raw_data, dict) else {}
            if t == _EVENT_ASSISTANT_MESSAGE:
                c = CopilotBackend._content_text(data.get("content"))
                if c.strip():
                    last_content = c
            elif t == _EVENT_ASSISTANT_DELTA:
                dc = data.get("deltaContent")
                if isinstance(dc, str):
                    last_delta += dc
            if isinstance(d.get("result"), str):
                result_val = d["result"]
            role = d.get("role")
            if role == "assistant" or (role is None and t in (_EVENT_MESSAGE, _EVENT_ASSISTANT)):
                for k in ("content", "text", "message"):
                    v = CopilotBackend._content_text(d.get(k))
                    if v.strip():
                        last_content = v
        return result_val, last_content, last_delta, parsed_json, saw_session, saw_result_event

    @staticmethod
    def _partial_text(out: str) -> str:
        """Assistant text of a still-running stream so far.

        Unlike `_extract_result` there is no truncation gate: an intermediate
        message/delta is exactly the live progress (and the first token)."""
        result_val, last_content, last_delta, parsed_json, _saw_session, _saw_result = CopilotBackend._scan_result(out)
        for val in (result_val, last_content, last_delta):
            if val and val.strip():
                return val.strip()
        return out.strip() if not parsed_json else ""

    @staticmethod
    def _extract_result(out: str) -> tuple[str, bool]:
        """Extract the final answer from JSONL stdout (defensive).

        Returns `(text, found)`. `found=False`: the stream contains JSONL lines
        but NO final answer (no result/assistant.message/delta with
        content) — the session ended without a result (silent failure,
        e.g. model call abort). If there is NO JSON at all, the raw
        stdout is the answer (schema fallback, `found=True`).

        Real Copilot CLI schema (verified 1.0.98): the final answer is in
        `assistant.message` → `data.content`; streaming deltas in
        `assistant.message_delta` → `data.deltaContent`. The `result` line has
        ONLY `exitCode`/`usage` — no text. Priority:
        1. explicit `result` field (older/other schemas),
        2. final `assistant.message` (data.content),
        3. accumulated deltas (data.deltaContent),
        4. generic assistant text (role=assistant / type=message),
        5. raw stdout (fallback, e.g. if JSON fails).

        Truncated stream: session events (session.start/turn_start) are
        present, but the terminating `result` event is missing (CLI stdout
        dispose timeout at shutdown) → the "final" text comes from an
        intermediate turn (e.g. a plan), not from the real answer →
        `found=False` (silent failure, retryable).
        """
        result_val, last_content, last_delta, parsed_json, saw_session, saw_result_event = CopilotBackend._scan_result(
            out
        )
        for val in (result_val, last_content, last_delta):
            if val and val.strip():
                # Truncated: the session ran, but no terminating
                # `result` event (and no result field of older schemas) →
                # the text is an intermediate state, not a final answer.
                if saw_session and not saw_result_event and result_val is None:
                    return "", False
                return val.strip(), True
        if not parsed_json:
            return out.strip(), bool(out.strip())
        return "", False
