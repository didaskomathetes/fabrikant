"""codex adapter: OpenAI Codex CLI (`codex exec`, one-shot per prompt).

One-shot model (mechanics in `OneShotCliBackend`): prompt via STDIN
(no ARG limits, no shell interpolation). Sandbox: default
`workspace-write` (Codex sandbox, bubblewrap-based); `step.sandbox` /
`FABRIKANT_CODEX_SANDBOX` as override — in gateway/service contexts without
bubblewrap `danger-full-access` is often necessary (containment then via
user/VM, not via the sandbox).

Usage: `codex exec --json` streams JSONL; `turn.completed.usage`
(`input_tokens`, `cached_input_tokens`, `cache_write_input_tokens`, `output_tokens`) is the
**cumulative** total of the thread — the last event counts, not the sum (`input_tokens`
already includes the cached share). Credits/limits (`rate_limits`) are not in the
`--json` stream, only in the rollout file under `$CODEX_HOME/sessions`. The final
answer is the last `item.completed`/`agent_message`; the tool items (`command_execution`,
`file_change`, `mcp_tool_call`, `web_search`, see `codex-rs/exec/src/exec_events.rs`) become the
trace's tool calls (:func:`tool_call_from_item`); errors are in
`turn.failed`/`error`. No cost in USD — the CLI provides none (`cost`
stays 0.0). Without JSON in stdout (older CLI) the raw stdout counts as the answer.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable
from dataclasses import dataclass, field

from ..agentenv import CODEX_AUTH_VARS, passthrough
from ..billing import Billing, from_auth
from ..i18n import t
from ..tokens import TokenCounts, as_count
from ._oneshot import OneShotCliBackend, auth_output_tail, cap_tool_arg

# ChatGPT login as env (base64 of auth.json); without it the CLI reads ~/.codex/auth.json — billing mode unknown.
_CHATGPT_LOGIN_VAR = "CODEX_AUTH_JSON_B64"
_FAILURE_TEXT_MAX = 300
# `codex exec` writes banners, warnings and the prompt to stderr before the actual error;
# the cause is in `ERROR: …` lines (e.g. spend cap, auth) — only those count.
_ERROR_LINE = re.compile(r"^ERROR:[ \t]*+([^\n]+)$", re.MULTILINE)
_EVENT_TURN_COMPLETED = "turn.completed"
_EVENT_TURN_FAILED = "turn.failed"
_EVENT_ERROR = "error"
_EVENT_ITEM_COMPLETED = "item.completed"
_ITEM_AGENT_MESSAGE = "agent_message"


def _command_call(item: dict) -> dict:
    call: dict = {"tool": "command_execution", "input": {"command": cap_tool_arg(str(item.get("command") or ""))}}
    output = item.get("aggregated_output")
    if isinstance(output, str):
        call["output_chars"] = len(output)
        evidence = auth_output_tail(output)
        if evidence:
            call["output_tail"] = evidence
    if isinstance(item.get("exit_code"), int):
        call["exit_code"] = item["exit_code"]
    return call


def _file_change_call(item: dict) -> dict:
    raw = item.get("changes")
    changes = raw if isinstance(raw, list) else []
    listed = [f"{c.get('kind', '')} {c.get('path', '')}".strip() for c in changes if isinstance(c, dict)]
    # One string, not a list: the UI's trace label shows the first string argument (`traceToolLabel`).
    return {"tool": "file_change", "input": {"changes": cap_tool_arg(", ".join(listed))}}


def _mcp_call(item: dict) -> dict:
    raw = item.get("arguments")
    args = raw if isinstance(raw, dict) else {}
    # Same naming as Claude Code's MCP tools, so the trace reads alike across backends.
    name = f"mcp__{item.get('server') or ''}__{item.get('tool') or ''}"
    return {"tool": name, "input": {str(k): cap_tool_arg(v) for k, v in args.items()}}


def _web_search_call(item: dict) -> dict:
    return {"tool": "web_search", "input": {"query": cap_tool_arg(str(item.get("query") or ""))}}


# Codex item type → trace entry builder; other items (messages, reasoning, todo lists) are no tool calls.
_TOOL_ITEMS: dict[str, Callable[[dict], dict]] = {
    "command_execution": _command_call,
    "file_change": _file_change_call,
    "mcp_tool_call": _mcp_call,
    "web_search": _web_search_call,
}


def tool_call_from_item(item: dict) -> dict | None:
    """A completed Codex tool item → trace entry ``{tool, input, status, output_chars?, exit_code?}``.

    Same shape as the other backends' tool calls: arguments capped (:func:`cap_tool_arg`), a
    command's output only as its size. None for items that are not tool calls."""
    build = _TOOL_ITEMS.get(str(item.get("type") or ""))
    if build is None:
        return None
    call = build(item)
    if item.get("status"):
        call["status"] = str(item["status"])
    return call


@dataclass
class _Events:
    """What a `codex exec --json` stream says: final text, token total, error, tool calls."""

    text: str = ""
    tokens: TokenCounts = field(default_factory=TokenCounts)
    error: str = ""
    tool_calls: list[dict] = field(default_factory=list)


def _failure_text(out: str, err: str) -> str:
    """Error text of a failed `codex exec` session: the `ERROR:` lines (deduplicated), otherwise
    stderr/stdout as delivered — truncated, so the run log and the classification (ADR 0035) see the
    cause instead of the banner."""
    errors = list(dict.fromkeys(m.strip() for m in _ERROR_LINE.findall(err)))
    text = "\n".join(errors) or err.strip() or out.strip() or t("backends.codex.codex_no_output")
    return text[:_FAILURE_TEXT_MAX]


class CodexBackend(OneShotCliBackend):
    """Agent-Adapter: OpenAI Codex CLI (`codex exec`)."""

    name = "codex"

    def __init__(self, endpoint: str = "", model: str = "", stale_after: int = 900, sandbox: str | None = None):
        super().__init__(endpoint, model.strip(), stale_after)
        self.sandbox = (sandbox or os.environ.get("FABRIKANT_CODEX_SANDBOX", "workspace-write")).strip()

    @classmethod
    def create(cls, step: dict, endpoint: str, model: str, stale_after: int) -> CodexBackend:
        sandbox = (step.get("sandbox") or os.environ.get("FABRIKANT_CODEX_SANDBOX", "")).strip()
        return cls(endpoint, model, stale_after=stale_after, sandbox=sandbox or None)

    # ------------------------------------------------------------------ Hooks
    def _env(self) -> dict:
        """Explicitly pass through the Codex CLI's own auth (ADR 0050)."""
        return passthrough(CODEX_AUTH_VARS)

    def _cli(self) -> str:
        return "codex"

    def billing(self) -> Billing:
        """ChatGPT-Login (``CODEX_AUTH_JSON_B64``) → ``subscription``, ``OPENAI_API_KEY`` → ``api``."""
        return from_auth(
            passthrough((*CODEX_AUTH_VARS, _CHATGPT_LOGIN_VAR)),
            api=("OPENAI_API_KEY",),
            subscription=(_CHATGPT_LOGIN_VAR,),
        )

    def _build_cmd(self) -> list[str]:
        # Unattended runs must never pause for approval; from 0.174.0 `codex exec` applies the
        # configured/default (on-request) policy unless it is set explicitly.
        cmd = ["codex", "exec", "--json", "-c", 'approval_policy="never"', "--sandbox", self.sandbox]
        if self.model:
            cmd += ["--model", self.model]
        return cmd

    def _parse_partial(self, out: str, err: str) -> dict:
        """Live view: completed items and the latest cumulative `turn.completed` usage so far."""
        ev = self._read_events(out)
        return {
            "text": ev.text.strip(),
            "tokens": ev.tokens.as_poll(),
            "cost": 0.0,
            "tools": [c["tool"] for c in ev.tool_calls],
            "tool_calls": ev.tool_calls,
        }

    def _parse(self, out: str, err: str, returncode: int) -> dict:
        ev = self._read_events(out)
        base = {
            "tokens": ev.tokens.as_poll(),
            "cost": 0.0,
            "tools": [c["tool"] for c in ev.tool_calls],
            "tool_calls": ev.tool_calls,
        }
        if returncode == 0:
            return {**base, "status": "done", "text": ev.text.strip()}
        if ev.error:
            return {**base, "status": "failed", "text": ev.error[:_FAILURE_TEXT_MAX]}
        return {**base, "status": "failed", "text": _failure_text(out, err)}

    @staticmethod
    def _read_events(out: str) -> _Events:
        """JSONL stdout → final agent text, token total, error message and tool calls.

        Defensive: non-JSON lines and unknown events are ignored; if there is no JSON
        at all, the raw stdout is the text (schema fallback)."""
        text, error = "", ""
        tokens = TokenCounts()
        calls: list[dict] = []
        parsed_json = False
        for line in out.splitlines():
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if not isinstance(ev, dict):
                continue
            parsed_json = True
            kind = ev.get("type")
            if kind == _EVENT_TURN_COMPLETED and isinstance(ev.get("usage"), dict):
                usage = ev["usage"]
                # Cumulative per thread (codex exec): the last event replaces, do not add.

                tokens = TokenCounts(
                    input=as_count(usage.get("input_tokens")),
                    output=as_count(usage.get("output_tokens")),
                    cache_read=as_count(usage.get("cached_input_tokens")),
                    cache_write=as_count(usage.get("cache_write_input_tokens")),
                )
            elif kind == _EVENT_ITEM_COMPLETED and isinstance(ev.get("item"), dict):
                item = ev["item"]
                if item.get("type") == _ITEM_AGENT_MESSAGE and isinstance(item.get("text"), str):
                    text = item["text"]
                elif (call := tool_call_from_item(item)) is not None:
                    calls.append(call)
            elif kind in (_EVENT_TURN_FAILED, _EVENT_ERROR):
                err = ev.get("error") if kind == _EVENT_TURN_FAILED else ev
                msg = err.get("message") if isinstance(err, dict) else None
                error = str(msg or error)
        return _Events(text if parsed_json else out, tokens, error, calls)
