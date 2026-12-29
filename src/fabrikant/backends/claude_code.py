"""claude_code adapter: Claude Code CLI (`claude -p`, headless print mode).

One-shot model (mechanics in `OneShotCliBackend`): `send_prompt` starts
the subprocess (prompt via stdin), `poll` reports running until the process
ends, then done/failed. The result is a final JSON on stdout
(`--output-format json`: `result`, `usage`, `total_cost_usd`, `subtype`,
`is_error`).

- **Model:** `--model <alias|name>` (e.g. `sonnet`, `claude-sonnet-4-5`);
  an `anthropic/` prefix (opencode convention) is stripped.
- **Permissions:** default `--permission-mode acceptEdits` +
  `--allowedTools Bash` (agent edits files, may use shell). Real
  isolation (non-root/container/VM) is a deployment prerequisite.
  Restricted per step: `tools` is the hard limit on which built-ins exist (`--tools`);
  `allowed_tools` are pre-approval rules (`--allowedTools`, e.g.
  `Edit(/.fabrikant-session/review/review.json)`) and switch the CLI to `dontAsk`,
  which denies whatever would otherwise prompt. Not an allowlist: calls that need no
  approval (reads in the workdir, read-only Bash) and calls approved by the user/
  `settings.json` still run. `tools` does not cover MCP tools.
  A restricted step also treats the working directory as untrusted (`RESTRICTED_FLAGS`):
  no project/local settings (hooks, env, `.mcp.json`), no MCP servers, no project/user hooks
  (administrator-managed hooks still run). Claude Code refuses `--strict-mcp-config` at startup
  while an enterprise `managed-mcp.json` is deployed — reported as an `environment` failure.
- **Staleness:** byte-level via the base class (ADR 0081, #466): no output byte for the
  step's `stale_after` seconds fails the session `retryable` (the agent step restarts it);
  a step that wants no staleness check sets `stale_after: 0`. The step timeout is the backstop.
  Because a legacy silent tool execution (or a slow first token) produces no byte while
  working, the effective window is floored at `SILENT_TOOL_STALE_FLOOR_S` (1800 s) — set
  `stale_after` above the longest expected silent tool to extend it further.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterator

from ..agentenv import CLAUDE_AUTH_VARS, claude_auth_env, is_claude_routing_var, passthrough
from ..billing import Billing, from_auth
from ..connections import (
    CLAUDE_CODE_DRIVER,
    AuthMode,
    InvalidConnection,
    claude_connection_subject,
    claude_step_subject,
    validate_claude_auth,
)
from ..failures import classify_agent_output
from ..i18n import t
from ..runmodel import FailureKind
from ..tokens import TokenCounts
from ._oneshot import SILENT_TOOL_STALE_FLOOR_S, OneShotCliBackend, auth_output_tail, cap_tool_arg, csv_arg


def _opt_csv(value: object) -> str | None:
    """Like `csv_arg`, but an omitted key stays None — an explicit empty value must not mean "default"."""
    return None if value is None else csv_arg(value)


# Restricted steps (`tools`/`allowed_tools`) often run on repo content someone else wrote (a PR head).
# Headless `claude -p` ignores project `permissions.allow` rules, but still applies the project's hooks,
# `env` block and `.mcp.json` servers — a PR adding `.claude/settings.json` could run commands despite
# `tools`, e.g. write the reviewer's payload itself. Only user settings (the operator's) are read; MCP
# servers and project/user hooks (the CLI flag outranks those settings files) stay off. Hooks from
# managed (administrator) settings are out of reach: only a managed `disableAllHooks` turns them off.
RESTRICTED_FLAGS = (
    "--setting-sources",
    "user",
    "--strict-mcp-config",
    "--settings",
    json.dumps({"disableAllHooks": True}),
)
# A deployed enterprise `managed-mcp.json` makes the CLI exit at startup on `--strict-mcp-config`
# ("You cannot dynamically configure MCP servers when an enterprise MCP config is present"). The
# isolation stays mandatory, so this is a host configuration error, not something a retry heals.
_MANAGED_MCP_CONFLICT = re.compile(r"enterprise MCP config", re.IGNORECASE)


def _stream_events(out: str) -> Iterator[dict]:
    """The JSON object events of a stream-json output, one per line; other lines are skipped."""
    for line in out.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            yield event


def _content_blocks(event: dict) -> list[dict]:
    """The well-formed content blocks of an event's message (empty without a content list)."""
    message = event.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    return [block for block in content if isinstance(block, dict)] if isinstance(content, list) else []


def _tool_call(block: dict) -> dict:
    """A `tool_use` block as the call `{tool, input}` with capped arguments."""
    raw_args = block.get("input")
    args: dict = raw_args if isinstance(raw_args, dict) else {}
    return {"tool": str(block["name"]), "input": {str(k): cap_tool_arg(v) for k, v in args.items()}}


def _result_text(content: object) -> object:
    """The text of a `tool_result` content list with its line breaks; any other content unchanged."""
    if not isinstance(content, list):
        return content
    return "\n".join(str(block.get("text") or "") for block in content if isinstance(block, dict))


def _add_tool_result(call: dict, block: dict) -> None:
    """Add the outcome of a `tool_result` block to its call: status, output size, GitHub auth evidence."""
    call["status"] = "error" if block.get("is_error") else "completed"
    content = block.get("content")
    call["output_chars"] = len(str(content or ""))
    if evidence := auth_output_tail(_result_text(content)):
        call["output_tail"] = evidence


def _single_result(out: str) -> dict | None:
    """The result when the whole output is one JSON object (`--output-format json`), otherwise None."""
    try:
        whole = json.loads(out)
    except ValueError:
        return None
    return whole if isinstance(whole, dict) and whole.get("type") in (None, "result") else None


def parse_stream(out: str) -> tuple[dict | None, list[dict]]:
    """`claude -p` output → (`result` object, tool calls `{tool, input, status, output_chars}`).

    stream-json: one event per line — `assistant` events carry `tool_use` blocks, `user` events the
    matching `tool_result` blocks, the last `result` event the outcome. A single JSON object (the
    older `--output-format json`) is the result itself, without tool calls."""
    if (single := _single_result(out)) is not None:
        return single, []
    result: dict | None = None
    calls: list[dict] = []
    by_id: dict[str, dict] = {}
    for event in _stream_events(out):
        if event.get("type") == "result":
            result = event
            continue
        for block in _content_blocks(event):
            if block.get("type") == "tool_use" and block.get("name"):
                call = _tool_call(block)
                calls.append(call)
                by_id[str(block.get("id"))] = call
            elif block.get("type") == "tool_result" and str(block.get("tool_use_id")) in by_id:
                _add_tool_result(by_id[str(block["tool_use_id"])], block)
    return result, calls


def _stream_text(out: str) -> str:
    """Assistant text blocks of a stream-json run so far (joined, in stream order).

    For the live view while running: a text block is a model output, so its first
    appearance marks the first token even before the `result` line (which carries
    the token totals) arrives."""
    texts = [
        block["text"]
        for event in _stream_events(out)
        for block in _content_blocks(event)
        if block.get("type") == "text" and isinstance(block.get("text"), str)
    ]
    return "\n".join(texts).strip()


class ClaudeCodeBackend(OneShotCliBackend):
    """Agent adapter: Claude Code CLI (`claude -p`, headless print mode)."""

    name = "claude_code"
    # Silent while a tool runs (and until the first token): never stale below this floor.
    _stale_after_min = SILENT_TOOL_STALE_FLOOR_S

    def __init__(
        self,
        endpoint: str = "",
        model: str = "",
        stale_after: int = 900,
        tools: str | None = None,
        allowed_tools: str | None = None,
        secret: str | None = None,
        auth_mode: str | AuthMode | None = None,
        auth_subject: str | None = None,
    ):
        # opencode uses `provider/model`; `claude --model` wants only the model.
        super().__init__(endpoint, model.removeprefix("anthropic/"), stale_after)
        # None = key omitted (backend default); "" = explicitly empty (no tools / no pre-approvals).
        self.tools = None if tools is None else tools.strip()
        self.allowed_tools = None if allowed_tools is None else allowed_tools.strip()
        # The agent connection's own Claude credential (API key or OAuth token); None = the server's auth.
        self._secret = (secret or "").strip() or None
        self._auth_subject = auth_subject or claude_step_subject(CLAUDE_CODE_DRIVER)
        # Explicit authentication mode (ADR 0052 amendment): never derived from the secret's shape.
        self._auth_mode: AuthMode | None = (
            validate_claude_auth(self._secret, auth_mode, subject=self._auth_subject, required=False)
            if self._secret
            else None
        )
        if self._auth_mode is None:
            self._secret = None  # without a mode the secret is not used: the server's auth applies

    @classmethod
    def create(cls, step: dict, endpoint: str, model: str, stale_after: int) -> ClaudeCodeBackend:
        connection = str(step.get("connection") or "").strip()
        if connection:
            auth_subject = claude_connection_subject(connection)
        else:
            step_name = str(step.get("name") or step.get("type") or CLAUDE_CODE_DRIVER).strip() or CLAUDE_CODE_DRIVER
            auth_subject = claude_step_subject(step_name)
        return cls(
            endpoint,
            model,
            stale_after=stale_after,
            tools=_opt_csv(step.get("tools")),
            allowed_tools=_opt_csv(step.get("allowed_tools")),
            secret=str(step.get("password") or ""),
            auth_mode=step.get("auth_mode"),
            auth_subject=auth_subject,
        )

    # ------------------------------------------------------------------ Hooks
    def _env(self) -> dict:
        """The Claude Code CLI's auth (ADR 0050): the connection's secret if it has one, otherwise the
        server's own auth variables passed through explicitly."""
        if self._secret:
            if self._auth_mode is None:  # __init__ rules this out; never guess the variable for a secret
                raise InvalidConnection(t("connections.claude_code_auth_mode_required", subject=self._auth_subject))
            return claude_auth_env(self._auth_mode.value, self._secret)
        return passthrough(CLAUDE_AUTH_VARS)

    def _env_drop(self) -> Callable[[str], bool] | None:
        """With a connection secret, the server-wide Claude routing (other auth variable, `ANTHROPIC_*`,
        `CLAUDE_CODE_USE_*` provider switches, Bedrock key) stays out of the step's env."""
        return is_claude_routing_var if self._secret else None

    def billing(self) -> Billing:
        """The connection's explicit mode decides: ``api_key`` → ``api``, ``subscription`` → ``subscription``.
        Without a connection secret, the server's own auth variables are detected as before (API key wins in
        ``-p`` mode)."""
        if self._secret:
            return Billing.API if self._auth_mode is AuthMode.API_KEY else Billing.SUBSCRIPTION
        return from_auth(
            self._env(), api=("ANTHROPIC_API_KEY",), subscription=("CLAUDE_CODE_OAUTH_TOKEN",), api_wins=True
        )

    def _cli(self) -> str:
        return "claude"

    def _restricted(self) -> bool:
        return self.tools is not None or self.allowed_tools is not None

    def _build_cmd(self) -> list[str]:
        # stream-json (needs --verbose): one JSON event per line, so the tool calls are visible; the
        # last line is the same `result` object that `--output-format json` returns.
        cmd = ["claude", "-p", "--output-format", "stream-json", "--verbose", "--model", self.model]
        if self._restricted():
            cmd += RESTRICTED_FLAGS
        if self.tools is not None:
            cmd += ["--tools", self.tools]  # "" = no built-in tools at all
        if self.allowed_tools is not None:
            # Restricted: whatever would prompt is denied (no prompt in a headless run).
            # Empty = no pre-approvals at all — never falls back to the Bash default.
            cmd += ["--permission-mode", "dontAsk"]
            return [*cmd, "--allowedTools", self.allowed_tools] if self.allowed_tools else cmd
        # Default containment: `acceptEdits` + `--allowedTools Bash` lets the agent
        # edit files in the workdir and run shell commands.
        return [*cmd, "--permission-mode", "acceptEdits", "--allowedTools", "Bash"]

    def _parse_partial(self, out: str, err: str) -> dict:
        """Live view: tool calls and assistant text so far; token totals only with the
        `result` line (this adapter does not aggregate per-turn usage from the stream)."""
        d, calls = parse_stream(out)
        parsed = self._parse(out, err, 0) if isinstance(d, dict) else {}
        return {
            "text": str(parsed.get("text") or "") or _stream_text(out),
            "tokens": parsed.get("tokens") or TokenCounts().as_poll(),
            "cost": float(parsed.get("cost") or 0.0),
            "tools": [c["tool"] for c in calls],
            "tool_calls": calls,
        }

    @staticmethod
    def _result_base(d: object, calls: list[dict]) -> dict:
        """Result envelope: token/cost usage from ``d`` (zeros without a result) plus tool calls."""
        usage = (d.get("usage") or {}) if isinstance(d, dict) else {}
        # Anthropic: input_tokens is only the uncached remainder — cache read/write come on top.
        cache_read = int(usage.get("cache_read_input_tokens") or 0)
        cache_write = int(usage.get("cache_creation_input_tokens") or 0)
        tokens = TokenCounts(
            input=int(usage.get("input_tokens") or 0) + cache_read + cache_write,
            output=int(usage.get("output_tokens") or 0),
            cache_read=cache_read,
            cache_write=cache_write,
        )
        return {
            "tokens": tokens.as_poll(),
            "cost": float(d.get("total_cost_usd", 0.0) or 0.0) if isinstance(d, dict) else 0.0,
            "tools": [c["tool"] for c in calls],
            "tool_calls": calls,
        }

    def _failed_result(self, base: dict, text: str, result: dict) -> dict:
        """Failed result, with an actionable ``auth`` classification for rejected credentials."""
        failure = classify_agent_output(text)
        if failure.kind is FailureKind.AUTH or result.get("api_error_status") == 401:
            detail = str(result.get("result") or text).strip()[:300]
            if self._secret:
                message = t("backends.claude_code.connection_auth_failed", detail=detail)
                return {
                    **base,
                    "status": "failed",
                    "text": message,
                    "failure_kind": FailureKind.AUTH.value,
                    "connection_auth": True,
                }
            return {
                **base,
                "status": "failed",
                "text": t("backends.claude_code.auth_failed", detail=detail),
                "failure_kind": FailureKind.AUTH.value,
            }
        return {**base, "status": "failed", "text": text[:300]}

    def _non_json_result(self, out: str, err: str, base: dict) -> dict:
        """Failed result when the stream carries no JSON result object."""
        if self._restricted() and _MANAGED_MCP_CONFLICT.search(f"{err}\n{out}"):
            text = t("backends.claude_code.managed_mcp_conflict", detail=(err or out).strip()[:200])
            return {**base, "status": "failed", "text": text, "failure_kind": FailureKind.ENVIRONMENT.value}
        return {**base, "status": "failed", "text": (err or out)[:300]}

    def _result_failure(self, d: dict, err: str, out: str, returncode: int, base: dict) -> dict | None:
        """Failed result for a non-zero exit or an auth-rejected result; ``None`` for a normal result."""
        if returncode != 0:
            # JSON result despite exit ≠ 0 (e.g. usage limit): `result` is the actual
            # message — the raw JSON beginning (duration_api_ms, …) says nothing (ADR 0035).
            return self._failed_result(base, str(d.get("result") or err or out), d)
        result_text = str(d.get("result") or "")
        if d.get("is_error") and (
            d.get("api_error_status") == 401 or classify_agent_output(result_text).kind is FailureKind.AUTH
        ):
            return self._failed_result(base, result_text, d)
        return None

    def _parse(self, out: str, err: str, returncode: int) -> dict:
        d, calls = parse_stream(out)
        base = self._result_base(d, calls)
        if not isinstance(d, dict):
            return self._non_json_result(out, err, base)
        failure = self._result_failure(d, err, out, returncode, base)
        if failure is not None:
            return failure
        return {
            **base,
            "status": "done" if (d.get("subtype") == "success" and not d.get("is_error")) else "failed",
            "text": d.get("result", ""),
        }
