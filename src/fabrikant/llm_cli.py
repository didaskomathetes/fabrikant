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
"""

from __future__ import annotations

import contextlib
import os
import tempfile
import threading
import time
from collections.abc import Iterator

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


class _ClaudeChat(ClaudeCodeBackend):
    """`claude -p` without tools; system prompt via file (no ARG_MAX)."""

    def __init__(self, model: str, system_file: str):
        super().__init__(model=model)
        self.system_file = system_file

    def _build_cmd(self) -> list[str]:
        return [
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


class _CopilotChat(CopilotBackend):
    """`copilot` without tools/MCP/custom instructions (system prompt via stdin)."""

    def _build_cmd(self) -> list[str]:
        cmd = ["copilot", "--output-format", "json", "--no-ask-user"]
        if self.model:
            cmd += ["--model", self.model]
        return cmd + ["--available-tools", "", "--disable-builtin-mcps", "--no-custom-instructions"]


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


def _call(cli: str, model: str, system: str, user: str, timeout: int, cancel_event: threading.Event | None) -> dict:
    """One call of a known CLI → the adapter's final poll result."""
    sandboxed = sandbox.sandbox_enabled()
    with _workdir(sandboxed) as workdir:
        if cli == "claude":
            with _system_file(system, workdir, sandboxed) as system_file:
                return _run(_ClaudeChat(model, system_file), user, workdir, timeout, cancel_event)
        prompt = f"{system}\n\n---\n\n{user}"  # copilot has no system prompt option
        return _run(_CopilotChat(model=model), prompt, workdir, timeout, cancel_event)


def complete(
    cli: str, model: str, system: str, user: str, timeout: int, cancel_event: threading.Event | None = None
) -> tuple[str, dict]:
    """→ ``(text, {"input": n, "output": n})``. Wirft ``LlmCliError``."""
    if cli not in CLIS:
        raise LlmCliError(f"unknown CLI '{cli}' (allowed: {', '.join(CLIS)})", FailureKind.ENVIRONMENT)
    try:
        res = _call(cli, model, system, user, timeout, cancel_event)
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
