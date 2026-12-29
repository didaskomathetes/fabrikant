"""Sandbox runtime port: run this command on this workspace (ADR 0075 decisions 3 and 12).

An *execution* is one process that runs untrusted code against a workspace: one shell command or one
agent session. A runtime decides *where* it runs: on the host directly in the worktree (no isolation),
in a Docker container or in a Kubernetes pod. The isolated runtimes move the workspace through the
checked git exchange of ADR 0054 (:mod:`fabrikant.execution.exchange`, shared by all of them); the host
runtime works in the worktree itself and behaves exactly as fabrikant did before the port existed.

Contract (every adapter passes ``tests/test_sandbox_runtime_contract.py``):

- :meth:`SandboxRuntime.start` prepares the workspace and returns an :class:`Execution`: the argv of a
  **client process** that behaves like ``docker run -i``. Its stdin is the command's stdin; its stdout,
  stderr and exit code are the command's. Output is **forwarded while the command runs**, so what the
  command wrote before a timeout or a stop is already in the caller's pipe and is kept.
- After the client process ended, :meth:`Execution.finish` puts the command's changes into the
  workspace (isolated runtimes: through the exchange and its checks) and says whether a result came
  back. A failure of the runtime itself is a non-zero exit **without** a result; callers that need a
  result detect it by ``finish() is False``, never by the exit code alone. Without a result, the exit
  code :data:`EX_UNAVAILABLE` says the runtime was unavailable — unreachable, or the execution pod/exec
  session went away (the step is ``transient``). A lost exec session is followed by a short bounded
  wait for the pod's terminal status (e.g. ``Evicted``) before diagnostics are captured and the pod is
  deleted. When the runtime knows the command never started, its
  client records that out of band by writing :data:`NOT_STARTED_FILE` into the exchange's private
  directory (never into output the sandbox can write); an execution may expose it through the optional
  `not_started()` capability below. Callers treat its absence as "may have started" and never guess it
  from output or a generic error. Only Kubernetes proves it today; Docker's pre-start failure (exit 125)
  is ambiguous with the command's own exit code.
- :meth:`Execution.discard` (timeout, cancel, start failure) stops the execution and drops its result;
  :meth:`SandboxRuntime.stop` is idempotent and leaves nothing of the execution running.
- Optional (not part of the protocol, so existing adapters/fakes stay valid): an execution may offer
  `diagnostics()` returning best-effort evidence about the still-running sandbox (Kubernetes pod
  status, ADR 0081), or `not_started()` returning whether the runtime client proved the command never
  started (#1016). Callers capture both *before* `finish()`/`discard()` delete the sandbox/exchange;
  they never raise and a missing capability counts as unknown (started). A sandbox execution may also
  implement :class:`SalvageableExecution` (Docker, Kubernetes, issue #1077): on an agent step timeout
  it stops only the command inside the sandbox (`stop_agent`), exports the result bundle
  (`finish_sandbox`) and checks/applies it on the host (`finish_host`). All three methods belong
  together; without them a timeout discards as before.
- Secret values never appear in the argv: the client process gets them through :attr:`Execution.env`;
  the argv names only the keys.
- :meth:`SandboxRuntime.sweep` removes orphans of earlier processes (call only at server start);
  :meth:`SandboxRuntime.diagnose` says why the runtime cannot work, or ``None``.
- :meth:`SandboxRuntime.egress_allowlist_env` says where the agent egress proxy of the runtime gets its
  allowlist from, so the server's pre-flight checks read the same one value (ADR 0051, amendment 2026-12-10).
- :meth:`SandboxRuntime.has_program` answers whether a program can be started *where the command runs*,
  never on the server when the command runs elsewhere. An isolated runtime cannot look into its image
  before an execution: there a missing program ends the command with exit 127 (126: not executable), the
  shell's codes for it (:data:`fabrikant.failures.ENVIRONMENT_EXIT_CODES`).

Differences that stay adapter specific (documented in ADR 0054, not part of the contract): what the
exchange does not carry (ignored files, ``.git`` metadata, symlinks) and what it rejects.

Structural (duck typing), like :class:`fabrikant.launcher.port.RunLauncher`: adapters do not inherit.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable

from ..failures import EX_TEMPFAIL

#: Exit code of a client process that could not reach its runtime (sysexits ``EX_TEMPFAIL``).
EX_UNAVAILABLE = EX_TEMPFAIL


# Written on stderr before execution diagnostics by a runtime whose client process can only report them
# there (Kubernetes, ADR 0081); the backend splits them off again.
DIAGNOSTICS_MARKER = "fabrikant pod diagnostics:"

# Name of the marker file a runtime client writes into the execution's private exchange directory
# (never into the mountable output directory) when it proved the command never started (#1016).
# Absent means the command may have started (uncertain status counts as started: retrying a session
# with a GitHub identity could repeat pushes, comments, reviews or replies).
NOT_STARTED_FILE = ".fabrikant-not-started"


@dataclass(frozen=True)
class ExecutionRequest:
    """What to run where: the command, the workspace directory and the command's environment.

    ``env`` is the complete environment of the command. For an isolated runtime it is the scrubbed
    agent environment (ADR 0050); it is left out of ``repr`` because it carries credentials."""

    session_id: str
    cmd: tuple[str, ...]
    # The command runs there. Shell steps: the worktree root or a subdirectory of it; isolated agent
    # sessions: the worktree root (as before the port existed).
    workdir: str
    env: Mapping[str, str] = field(default_factory=dict, repr=False)
    helper_files: tuple[str, ...] = ()  # host files the command reads by path (spec helpers)
    shell_step: bool = False  # a shell step (isolated runtimes: executable /tmp), not an agent session
    extra_refs: tuple[str, ...] = ()  # `refs/remotes/...` the command needs (isolated runtimes carry them)
    # Host refs an isolated agent result may descend from instead of the base (#581, `sandbox.prepare_exchange`).
    result_refs: tuple[str, ...] = ()
    # Egress profile of an isolated execution (`sandbox.EGRESS_AGENT`/`EGRESS_CHAT`): which network and proxy.
    egress: str = "agent"


@runtime_checkable
class Execution(Protocol):
    """One prepared execution: how to start its client process, and how to end it."""

    argv: list[str]
    env: dict[str, str]
    cwd: str

    def finish(self) -> bool:
        """After the client process ended: the command's changes into the workspace.

        Returns ``False`` when no result came back (the runtime failed before or after the command).

        Raises:
            SandboxError: the result was rejected (ADR 0054 checks) or could not be applied. Only a
                ``SandboxResultRejected`` is a result rejection; a generic sandbox failure is not."""
        ...

    def discard(self) -> None:
        """Stop the execution and drop its result (idempotent, best effort, never raises)."""
        ...


@runtime_checkable
class SalvageableExecution(Protocol):
    """Optional capability of an isolated :class:`Execution`: take over a timed-out agent's work.

    On an agent step timeout the caller stops only the command inside the sandbox, lets the
    entrypoint export its result bundle, then checks and applies it on the host (issue #1077).
    All three methods belong together; an execution without them is discarded on timeout as before."""

    def stop_agent(self, timeout: float) -> None:
        """Stop only the command inside the sandbox, leaving the entrypoint to export its result.

        Raises:
            SandboxError: the runtime could not reach or stop the running sandbox."""
        ...

    def finish_sandbox(self) -> bool:
        """Stop the runtime once the result bundle is out; True when a result bundle exists.

        Does not touch the host worktree and does not drop the exchange (the caller applies or
        discards it).

        Raises:
            SandboxError: the runtime could not be stopped."""
        ...

    def finish_host(self) -> None:
        """Check and apply the result bundle on the host, then drop the exchange.

        Raises:
            SandboxError: the result was rejected (ADR 0054 checks) or could not be applied."""
        ...


@runtime_checkable
class SandboxRuntime(Protocol):
    """Where executions run. ``name`` is the registry name; ``isolated`` is False only for the host."""

    name: str
    isolated: bool

    def start(self, request: ExecutionRequest) -> Execution:
        """Prepare the workspace for ``request`` and return the execution's client process.

        Raises:
            SandboxError: the workspace could not be prepared (nothing is left behind)."""
        ...

    def stop(self, session_id: str) -> None:
        """End the execution ``session_id`` and remove what it left (idempotent, best effort, no raise)."""
        ...

    def sweep(self) -> int:
        """Remove orphaned executions of this installation; returns how many. Server start only."""
        ...

    def diagnose(self) -> str | None:
        """Why this runtime cannot run executions here, or ``None`` when nothing is known to be wrong.

        Raises:
            SandboxError: a startup-blocking condition (the Kubernetes API is unreachable at server start)."""
        ...

    def has_program(self, program: str) -> bool | None:
        """Whether an execution of this runtime finds ``program`` on its ``PATH``.

        ``None``: only an execution can tell (the program is in the execution image); a missing one then
        ends the command with exit 127."""
        ...

    def egress_allowlist_env(self) -> Mapping[str, str] | None:
        """The variables the agent egress proxy of this runtime renders its allowlist from
        (:func:`fabrikant.egress.load_allowlist` reads them), or ``None`` when that is this process's own env.

        Raises:
            SandboxError: the runtime's allowlist value cannot be read (callers fail closed, like the proxy)."""
        ...
