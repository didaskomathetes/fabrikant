"""CLI LLM provider: chat completion via `claude -p` / `copilot` / `opencode run` instead of HTTP.

A provider with ``FABRIKANT_LLM_<NAME>_CLI=claude|copilot|opencode`` (instead of ``_URL``)
calls the local CLI — auth comes from the CLI login, no API key. A UI connection with the
built-in ``opencode`` driver (free models, ADR 0052) is such a provider as well.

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
so the token is never in an argument vector or a host file. claude gets the tools by ``--strict-mcp-config`` with
its built-in tools off, copilot by the allowlist ``--available-tools``; opencode gets none
(:data:`CLIS_WITHOUT_TOOLS`).

opencode has no "no tools" flag: :class:`_OpenCodeChat` runs its own agent whose system prompt replaces
opencode's coding prompt and whose permissions deny every action on every resource. With that rule last,
opencode drops every permission-controlled tool from the request, and Code Mode and subagents are off with
them. Its built-in `skill` tool is exempt from permissions/policies and stays offered (opencode 2.2.5, #373),
so the skill search paths are closed instead (empty HOME and config directory, Claude-code skills and project
config off). Should a model emit a call of a denied tool, opencode blocks it before execution and returns the
denial to the model as the tool's output; the run goes on and ends with exit 0. opencode still adds its own system
parts: today's date, an `<env>` block (working directory, workspace root, platform, opencode's temp directory),
a short model-identity block and a one-line worktree hint. The session (prompt and answer) is stored in
opencode's database in its data directory. On the host every call gets a fresh empty workdir, config directory
and HOME (keeping the XDG data/state/cache directories for the login), so neither a project nor the user's
global opencode config (AGENTS.md, plugins, MCP servers, skills) is loaded.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import tempfile
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urlsplit

from . import config, egress, sandbox
from .backends._oneshot import OneShotCliBackend
from .backends.claude_code import ClaudeCodeBackend
from .backends.copilot import COPILOT_NO_TOOLS, CopilotBackend
from .backends.opencode_cli import (
    CONFIG_CONTENT_VAR,
    ISOLATION_ENV,
    OPENCODE_BUILTIN_HOST,
    OPENCODE_BUILTIN_PROVIDER_IDS,
    OpenCodeCliBackend,
    opencode_model_ref,
)
from .failures import StepFailure, classify_agent_output, from_result
from .i18n import t
from .runmodel import FailureKind

_POLL_INTERVAL_S = 0.2
# Neutral workdir: the CLIs would otherwise load the checkout's CLAUDE.md/AGENTS.md (sandbox off).
_WORKDIR = config.STATE_DIR / "llm-cli"


class LlmCliError(StepFailure, RuntimeError):
    """CLI call failed, aborted or timed out; carries the failure class (ADR 0035)."""


#: Environment variable that carries the chat token into the container (never an argument).
MCP_TOKEN_ENV = "FABRIKANT_CHAT_MCP_TOKEN"  # nosec B105 # env-var name that carries the token, not a secret
#: The MCP server's name in the CLIs' configuration (claude's tool names become ``mcp__fabrikant__<tool>``).
MCP_SERVER_NAME = "fabrikant"
#: Where the configuration is written in the container: its HOME, a tmpfs (``sandbox.SANDBOX_ENV_OVERRIDES``).
MCP_CONFIG_PATH = f"{sandbox.SANDBOX_ENV_OVERRIDES['HOME']}/.fabrikant-mcp.json"
_MCP_URL_SCHEMES = ("http", "https")
_MCP_TOOL_NAME = re.compile(r"[A-Za-z0-9_]+")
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
    #: The copilot tools of this call (the scope's, already narrowed to the user's role): copilot's allowlist
    #: offers the model exactly these.
    tools: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        parts = urlsplit(self.url)
        if parts.scheme not in _MCP_URL_SCHEMES or not parts.hostname or any(c in self.url for c in '"%\\ \n'):
            raise LlmCliError(t("llm_cli.bad_mcp_url", url=self.url), FailureKind.ENVIRONMENT)
        if not all(_MCP_TOOL_NAME.fullmatch(tool) for tool in self.tools):
            raise LlmCliError(f"bad MCP tool name in {self.tools!r}", FailureKind.ENVIRONMENT)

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


def copilot_available_tools(tools: tuple[str, ...]) -> str:
    """The ``--available-tools`` value that offers the model exactly ``tools`` of the fabrikant MCP server."""
    return ",".join(f"mcp:{MCP_SERVER_NAME}-{tool}" for tool in tools) or COPILOT_NO_TOOLS


class _CopilotChat(CopilotBackend):
    """`copilot` without tools/MCP/custom instructions (system prompt via stdin). With ``mcp``: the copilot's MCP
    server instead. ``--available-tools`` is the allowlist of what the model sees: exactly the scope's MCP tools
    (``mcp:<server>-<tool>``, the filter form of copilot's runtime), or a name that matches nothing. The server is
    also allowed by name, and shell, file, URL and memory requests are denied as a second layer."""

    def __init__(self, model: str = "", mcp: McpAccess | None = None):
        super().__init__(model=model)
        self.mcp = mcp

    def _build_cmd(self) -> list[str]:
        cmd = ["copilot", "--output-format", "json", "--no-ask-user"]
        if self.model:
            cmd += ["--model", self.model]
        cmd += ["--disable-builtin-mcps", "--no-custom-instructions"]
        if self.mcp is None:
            return cmd + ["--available-tools", COPILOT_NO_TOOLS]
        cmd += ["--available-tools", copilot_available_tools(self.mcp.tools)]
        cmd += ["--additional-mcp-config", f"@{MCP_CONFIG_PATH}", "--allow-tool", MCP_SERVER_NAME]
        # Only the MCP server: no shell, no file reads or writes (the token file lives in HOME), no fetches.
        for kind in ("shell", "write", "read", "url", "memory"):
            cmd += ["--deny-tool", kind]
        return self.mcp.wrap(_COPILOT_MCP_FORMAT, cmd)


OPENCODE = "opencode"
OPENCODE_CHAT_AGENT = "fabrikant-chat"
# opencode's built-in agent that names each new session with a second model request (session/title.ts).
OPENCODE_TITLE_AGENT = "title"
OPENCODE_CONFIG_DIR_VAR = "OPENCODE_CONFIG_DIR"
# opencode 2.x permission rules (last match wins): deny every action on every resource.
OPENCODE_DENY_ALL = ({"action": "*", "resource": "*", "effect": "deny"},)
# An empty or blank system prompt would make opencode fall back to its coding prompt (an agent `system` of "" counts
# as unset, and `{file:…}` substitutes the trimmed content), so a call without one gets this.
OPENCODE_DEFAULT_SYSTEM = "You are a helpful assistant. Answer in plain text."


def opencode_chat_config(model_ref: str, system_ref: str) -> str:
    """`OPENCODE_CONFIG_CONTENT` of a chat call (opencode 2.x format).

    The system prompt is not inlined: opencode substitutes ``{file:…}`` with the file's content (escaped,
    relative paths against the cwd) and does not substitute again inside it, so a ``{env:…}``/``{file:…}``
    in the prompt stays text and the prompt has no size limit of an environment variable. The substitution
    runs on the raw text before JSON parsing, so the path is written unescaped (``ensure_ascii=False``): a
    ``\\u00fc`` escape would name a file that does not exist, and opencode substitutes a missing file with "".

    The title agent is disabled (one model request per call, not a second one for the session title), and
    sharing is off."""
    return json.dumps(
        {
            "model": model_ref,
            "default_agent": OPENCODE_CHAT_AGENT,
            "agents": {
                OPENCODE_CHAT_AGENT: {
                    "mode": "primary",
                    "system": f"{{file:{system_ref}}}",
                    "permissions": list(OPENCODE_DENY_ALL),
                },
                OPENCODE_TITLE_AGENT: {"disabled": True},
            },
            "permissions": list(OPENCODE_DENY_ALL),
            "snapshots": False,
            "share": "disabled",
            "update": "disable",
        },
        ensure_ascii=False,
    )


class _OpenCodeChat(OpenCodeCliBackend):
    """`opencode run --standalone` as a plain chat completion: own agent, every permission denied.

    ``--standalone`` starts a private server for the call, so a background opencode service of the user
    (which would ignore this call's config) is never used. Prompt via stdin like the agent backend."""

    def __init__(self, model: str, system_ref: str, config_dir: str | None = None, home_dir: str | None = None):
        super().__init__(model=opencode_model_ref(model))
        self.system_ref = system_ref
        self.config_dir = config_dir
        self.home_dir = home_dir

    def create_task(self, workdir: str, title: str, permissions: list | None = None) -> str:
        # No connection lookup (the agent backend's `<connection>/<model>`): the provider is already resolved.
        return OneShotCliBackend.create_task(self, workdir, title, permissions)

    def _egress_host(self) -> str:
        # The refused connection's host, for the egress refusal hint: the chat model's provider — the built-in
        # provider routes via opencode.ai; any other provider (an opencode login's) has no host we know, so the
        # hint then names only the setting.
        provider = self.model.partition("/")[0]
        return OPENCODE_BUILTIN_HOST if provider in OPENCODE_BUILTIN_PROVIDER_IDS else ""

    def _env(self) -> dict:
        env = {CONFIG_CONTENT_VAR: opencode_chat_config(self.model, self.system_ref), **ISOLATION_ENV}
        if self.config_dir:
            env[OPENCODE_CONFIG_DIR_VAR] = self.config_dir
        if self.home_dir:
            # opencode 2.2.5 always offers its built-in `skill` tool, even with deny-all permissions: switching the
            # permission/policies/config settings does not remove it. Close the skill search paths instead: an
            # empty HOME hides ~/.agents/skills (and ~/.claude/skills, already off by the env above), the empty
            # OPENCODE_CONFIG_DIR hides its skills/ directory. Keep the user's data/state/cache directories so
            # the stored opencode login and sessions keep working.
            base = os.environ.get("HOME", "")
            env["HOME"] = self.home_dir
            for var, suffix in (
                ("XDG_DATA_HOME", ".local/share"),
                ("XDG_STATE_HOME", ".local/state"),
                ("XDG_CACHE_HOME", ".cache"),
            ):
                if base and not os.environ.get(var, "").strip():
                    env[var] = os.path.join(base, suffix)
        return env

    def _build_cmd(self) -> list[str]:
        return [
            "opencode",
            "run",
            "--standalone",
            "--format",
            "json",
            "--model",
            self.model,
            "--agent",
            OPENCODE_CHAT_AGENT,
        ]

    def _parse(self, out: str, err: str, returncode: int) -> dict:
        res = super()._parse(out, err, returncode)
        if res["status"] == "done" and not res["text"].strip():
            # Exit 0 without a text part (e.g. only reasoning): no answer to return.
            return {**res, "status": "failed", "text": f"opencode: no answer (exit {returncode}, no text output)"}
        return res


CLIS = ("claude", "copilot", OPENCODE)
#: CLIs that get no copilot tools in the chat. opencode 2.2.5 connects MCP servers asynchronously and a one-shot
#: `opencode run` takes the tool list of its first request before the server is connected: the fabrikant tools
#: would show up from the second request at the earliest, so in practice never. Its chat runs without tools for
#: everyone (degraded, not refused) until opencode waits for its MCP servers.
CLIS_WITHOUT_TOOLS = frozenset({OPENCODE})


def offers_tools(cli: str) -> bool:
    """Whether the chat copilot's tools reach ``cli`` (see :data:`CLIS_WITHOUT_TOOLS`)."""
    return cli not in CLIS_WITHOUT_TOOLS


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


class _OpenCodeDirs(NamedTuple):
    workdir: str
    system_ref: str  # the system prompt file as opencode resolves it (relative to the workdir in the sandbox)
    config_dir: str | None  # empty opencode config directory (host only)
    home_dir: str | None  # empty HOME directory (host only)


@contextlib.contextmanager
def _opencode_dirs(system: str, sandboxed: bool) -> Iterator[_OpenCodeDirs]:
    """Directories of one opencode call. Sandbox: the throwaway repository as for the other CLIs. Host: a fresh
    temporary directory per call with an empty workdir, an empty config directory, an empty HOME and the system
    prompt beside them (outside the workdir); all removed afterwards. A blank system prompt becomes
    :data:`OPENCODE_DEFAULT_SYSTEM`."""
    if not system.strip():
        system = OPENCODE_DEFAULT_SYSTEM
    if sandboxed:
        with _workdir(True) as workdir, _system_file(system, workdir, True) as system_ref:
            yield _OpenCodeDirs(workdir, system_ref, None, None)
        return
    with tempfile.TemporaryDirectory(prefix="fabrikant-opencode-") as tmp:
        root = Path(tmp)
        workdir, config_dir, home_dir, system_file = root / "work", root / "config", root / "home", root / "system.md"
        workdir.mkdir()
        config_dir.mkdir()
        home_dir.mkdir()
        system_file.write_text(system, encoding="utf-8")
        yield _OpenCodeDirs(str(workdir), str(system_file), str(config_dir), str(home_dir))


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
            if res.get("stale"):
                backend.cancel(sid, workdir)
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
    if sandboxed:
        profile = egress.CHAT_PROFILE if (mcp is not None or chat) else egress.AGENT_PROFILE
        egress.ensure_sandbox_proxy(profile)
    if cli == OPENCODE:
        if mcp is not None:  # see offers_tools
            raise LlmCliError(t("llm_cli.mcp_unsupported", cli=cli), FailureKind.ENVIRONMENT)
        with _opencode_dirs(system, sandboxed) as dirs:
            backend = _with_mcp(_OpenCodeChat(model, dirs.system_ref, dirs.config_dir, dirs.home_dir), None, chat)
            return _run(backend, user, dirs.workdir, timeout, cancel_event)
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
    """→ ``(text, {"input": n, "output": n})``. Raises ``LlmCliError``. ``mcp``: see :class:`McpAccess`; ``chat``:
    a chat call without tools — also only in the sandbox, behind the chat egress proxy."""
    if cli not in CLIS:
        raise LlmCliError(f"unknown CLI '{cli}' (allowed: {', '.join(CLIS)})", FailureKind.ENVIRONMENT)
    try:
        res = _call(cli, model, system, user, timeout, cancel_event, mcp, chat)
    except (sandbox.SandboxError, OSError, egress.EgressProxyError) as e:  # container or CLI could not be started
        raise LlmCliError(f"{cli}: {e}", FailureKind.ENVIRONMENT) from e
    if res["status"] != "done":
        text = str(res.get("text") or "")
        # The adapter's own class first (e.g. a CLI missing from the sandbox image), the text otherwise.
        failure = from_result(res)
        if failure.kind is FailureKind.UNKNOWN:
            failure = classify_agent_output(text)
        # The egress refusal hint (if any) is already in the text: the session's poll appends it once
        # (`_oneshot._annotate_refusal`, the setting of the session's egress profile).
        raise LlmCliError(f"{cli}: {text or 'failed'}", failure.kind, failure.retry_after)
    return res.get("text") or "", res.get("tokens") or {}
