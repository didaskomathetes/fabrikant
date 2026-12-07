"""CLI LLM provider: chat completion via `claude -p` / `copilot` instead of HTTP.

A provider with ``FABRIKANT_LLM_<NAME>_CLI=claude|copilot`` (instead of ``_URL``)
calls the local CLI — auth comes from the CLI login, no API key.

Reuse: the one-shot agent adapters (`backends/`) provide the process
mechanics (Popen, pipe drain, cancel) and output parsing. The chat variants
here only override the argv: **no tools** (pure text answer, no
shell/file access from chat), no repo instructions, neutral
workdir. `temperature`/`max_tokens` are unknown to the CLIs — ignored.

With the agent sandbox on (ADR 0054) the CLI runs in the agent container like any one-shot agent. The
exchange needs a git worktree, so every call gets its own empty throwaway repository, removed afterwards;
nothing in it reaches a run worktree. The container sees neither the host's CLI login nor host files:
auth has to come from the environment, and the system prompt travels inside that repository.

The chat copilot (ADR 0078, "Chat copilot") passes :class:`McpAccess`: the CLI then gets the copilot's read-only
tools as an MCP server over HTTP and no other tool. Such a call runs only in the sandbox, on the chat network
behind the chat egress proxy. The token reaches the container as an environment variable (``docker run -e NAME``
without a value); a shell built-in writes the CLI's MCP configuration into the container's ``HOME`` (a tmpfs),
so the token is never in an argument vector or a host file.
"""

from __future__ import annotations

import contextlib
import os
import tempfile
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from . import config, sandbox
from .backends._oneshot import OneShotCliBackend
from .backends.claude_code import ClaudeCodeBackend
from .backends.copilot import CopilotBackend
from .failures import StepFailure, classify_agent_output, from_result
from .i18n import t
from .runmodel import FailureKind

_POLL_INTERVAL_S = 0.2
# Neutral workdir: the CLIs would otherwise load the checkout's CLAUDE.md/AGENTS.md (sandbox off).
_WORKDIR = config.STATE_DIR / "llm-cli"


class LlmCliError(StepFailure, RuntimeError):
    """CLI call failed, aborted or timed out; carries the failure class (ADR 0035)."""


#: Environment variable that carries the chat token into the container (never an argument).
MCP_TOKEN_ENV = "FABRIKANT_CHAT_MCP_TOKEN"
#: The MCP server's name in the CLIs' configuration (claude's tool names become ``mcp__fabrikant__<tool>``).
MCP_SERVER_NAME = "fabrikant"
#: Where the configuration is written in the container: its HOME, a tmpfs (``sandbox.SANDBOX_ENV_OVERRIDES``).
MCP_CONFIG_PATH = f"{sandbox.SANDBOX_ENV_OVERRIDES['HOME']}/.fabrikant-mcp.json"
_MCP_URL_SCHEMES = ("http", "https")
# printf formats (shell built-in: no exec, no argv): %s = the endpoint URL, then the token.
_CLAUDE_MCP_FORMAT = (
    '{"mcpServers":{"' + MCP_SERVER_NAME + '":{"type":"http","url":"%s","headers":{"Authorization":"Bearer %s"}}}}'
)
_COPILOT_MCP_FORMAT = (
    '{"mcpServers":{"'
    + MCP_SERVER_NAME
    + '":{"type":"http","url":"%s","headers":{"Authorization":"Bearer %s"},"tools":["*"]}}}'
)
# Writes the configuration (umask 077), drops the token from the environment and starts the CLI ("$@").
_MCP_WRAPPER = (
    'umask 077 && printf "$1" "$2" "$'
    + MCP_TOKEN_ENV
    + '" > "$3" && unset '
    + MCP_TOKEN_ENV
    + ' && shift 3 && exec "$@"'
)


@dataclass(frozen=True)
class McpAccess:
    """The chat copilot's MCP endpoint for one call: ``url`` as the sandbox reaches it, and the chat token."""

    url: str
    token: str = field(repr=False)

    def __post_init__(self) -> None:
        parts = urlsplit(self.url)
        if parts.scheme not in _MCP_URL_SCHEMES or not parts.hostname or any(c in self.url for c in '"%\\ \n'):
            raise LlmCliError(t("llm_cli.bad_mcp_url", url=self.url), FailureKind.ENVIRONMENT)

    def wrap(self, fmt: str, cmd: list[str]) -> list[str]:
        """``cmd`` started by the wrapper that first writes the MCP configuration (``fmt``) into the container."""
        return ["sh", "-c", _MCP_WRAPPER, "fabrikant-chat-mcp", fmt, self.url, MCP_CONFIG_PATH, *cmd]


class _ClaudeChat(ClaudeCodeBackend):
    """`claude -p` without built-in tools; system prompt via file (no ARG_MAX). With ``mcp``: the copilot's MCP
    tools, and only those (``--strict-mcp-config``, allowed by server name)."""

    def __init__(self, model: str, system_file: str, mcp: McpAccess | None = None):
        super().__init__(model=model)
        self.system_file = system_file
        self.mcp = mcp

    def _build_cmd(self) -> list[str]:
        cmd = [
            "claude",
            "-p",
            "--output-format",
            "json",
            "--model",
            self.model,
            "--tools",
            "",
            "--no-session-persistence",
            "--system-prompt-file",
            self.system_file,
        ]
        if self.mcp is None:
            return cmd
        cmd += ["--mcp-config", MCP_CONFIG_PATH, "--strict-mcp-config", "--allowedTools", f"mcp__{MCP_SERVER_NAME}"]
        return self.mcp.wrap(_CLAUDE_MCP_FORMAT, cmd)


class _CopilotChat(CopilotBackend):
    """`copilot` without tools/MCP/custom instructions (system prompt via stdin). With ``mcp``: the copilot's MCP
    server instead, its tools allowed by server name, shell and file writes denied."""

    def __init__(self, model: str = "", mcp: McpAccess | None = None):
        super().__init__(model=model)
        self.mcp = mcp

    def _build_cmd(self) -> list[str]:
        cmd = ["copilot", "--output-format", "json", "--no-ask-user"]
        if self.model:
            cmd += ["--model", self.model]
        cmd += ["--disable-builtin-mcps", "--no-custom-instructions"]
        if self.mcp is None:
            return cmd + ["--available-tools", ""]
        cmd += ["--additional-mcp-config", f"@{MCP_CONFIG_PATH}", "--allow-tool", MCP_SERVER_NAME]
        # Only the MCP server: no shell, no file reads or writes (the token file lives in HOME), no fetches.
        for kind in ("shell", "write", "read", "url", "memory"):
            cmd += ["--deny-tool", kind]
        return self.mcp.wrap(_COPILOT_MCP_FORMAT, cmd)


CLIS = ("claude", "copilot")


@contextlib.contextmanager
def _workdir(sandboxed: bool) -> Iterator[str]:
    """Directory of one call: the shared neutral one, or a throwaway repository for the sandbox."""
    if not sandboxed:
        _WORKDIR.mkdir(parents=True, exist_ok=True)
        yield str(_WORKDIR)
        return
    with tempfile.TemporaryDirectory(prefix="fabrikant-llm-") as tmp:
        sandbox.init_scratch_repo(tmp)
        yield tmp


@contextlib.contextmanager
def _system_file(system: str, workdir: str, sandboxed: bool) -> Iterator[str]:
    """The system prompt as a file; yields the path as the CLI sees it. In the sandbox the file sits in
    the call's repository (the container gets a clone of it, with the clone's root as cwd)."""
    fd, path = tempfile.mkstemp(prefix="fabrikant-sys-", suffix=".md", dir=workdir if sandboxed else None)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(system)
        yield os.path.basename(path) if sandboxed else path
    finally:
        os.unlink(path)


def _run(
    backend: OneShotCliBackend, prompt: str, workdir: str, timeout: int, cancel_event: threading.Event | None
) -> dict:
    """Prompt to the one-shot adapter, poll until the end; cancel/timeout kills the CLI."""
    sid = backend.create_task(workdir, "chat")
    backend.send_prompt(sid, prompt, workdir)
    deadline = time.monotonic() + timeout
    while True:
        res = backend.poll(sid, workdir)
        if res["status"] != "running":
            return res
        if cancel_event is not None and cancel_event.is_set():
            backend.cancel(sid, workdir)
            raise LlmCliError(t("llm_cli.cancelled"))
        if time.monotonic() > deadline:
            backend.cancel(sid, workdir)
            raise LlmCliError(f"Timeout after {timeout}s")
        time.sleep(_POLL_INTERVAL_S)


def _with_mcp(backend: OneShotCliBackend, mcp: McpAccess | None, chat: bool) -> OneShotCliBackend:
    """A chat call: the chat egress profile; with tools also the token in the session's environment."""
    if mcp is not None:
        backend.extra_env[MCP_TOKEN_ENV] = mcp.token
    if mcp is not None or chat:
        backend.egress = sandbox.EGRESS_CHAT
    return backend


def _call(
    cli: str,
    model: str,
    system: str,
    user: str,
    timeout: int,
    cancel_event: threading.Event | None,
    mcp: McpAccess | None = None,
    chat: bool = False,
) -> dict:
    """One call of a known CLI → the adapter's final poll result."""
    sandboxed = sandbox.sandbox_enabled()
    if (mcp is not None or chat) and not sandboxed:
        # The copilot's tools only ever reach a sandboxed CLI (ADR 0078, "Chat copilot", 4).
        raise LlmCliError(t("llm_cli.mcp_needs_sandbox", var=sandbox.ENABLE_VAR), FailureKind.ENVIRONMENT)
    with _workdir(sandboxed) as workdir:
        if cli == "claude":
            with _system_file(system, workdir, sandboxed) as system_file:
                return _run(
                    _with_mcp(_ClaudeChat(model, system_file, mcp), mcp, chat), user, workdir, timeout, cancel_event
                )
        prompt = f"{system}\n\n---\n\n{user}"  # copilot has no system prompt option
        return _run(_with_mcp(_CopilotChat(model=model, mcp=mcp), mcp, chat), prompt, workdir, timeout, cancel_event)


def complete(
    cli: str,
    model: str,
    system: str,
    user: str,
    timeout: int,
    cancel_event: threading.Event | None = None,
    *,
    mcp: McpAccess | None = None,
    chat: bool = False,
) -> tuple[str, dict]:
    """→ ``(text, {"input": n, "output": n})``. Wirft ``LlmCliError``. ``mcp``: see :class:`McpAccess`; ``chat``:
    a chat call without tools — also only in the sandbox, behind the chat egress proxy."""
    if cli not in CLIS:
        raise LlmCliError(f"unknown CLI '{cli}' (allowed: {', '.join(CLIS)})", FailureKind.ENVIRONMENT)
    try:
        res = _call(cli, model, system, user, timeout, cancel_event, mcp, chat)
    except (sandbox.SandboxError, OSError) as e:  # container or CLI could not be started
        raise LlmCliError(f"{cli}: {e}", FailureKind.ENVIRONMENT) from e
    if res["status"] != "done":
        text = str(res.get("text") or "")
        # The adapter's own class first (e.g. a CLI missing from the sandbox image), the text otherwise.
        failure = from_result(res)
        if failure.kind is FailureKind.UNKNOWN:
            failure = classify_agent_output(text)
        raise LlmCliError(f"{cli}: {text or 'fehlgeschlagen'}", failure.kind, failure.retry_after)
    return res.get("text") or "", res.get("tokens") or {}
