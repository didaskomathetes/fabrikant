"""Host adapter of the sandbox runtime port: the command runs as a plain process in the worktree.

No isolation and no exchange: the command sees the host and changes the worktree directly. This is
what fabrikant always did without ``FABRIKANT_SANDBOX`` (and for steps without ``sandboxed: true``);
routing it through the port gives the engine one path for every runtime (ADR 0075 decision 12). The
caller owns the process: a timeout or cancel kills its process group, so :meth:`HostRuntime.stop` has
nothing left to do.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .port import ExecutionRequest


@dataclass
class HostExecution:
    """The command itself, in the worktree, with exactly the environment the caller built."""

    argv: list[str]
    env: dict[str, str] = field(repr=False)
    cwd: str

    def finish(self) -> bool:
        return True  # the command worked in the worktree itself: its changes are already there

    def discard(self) -> None:
        """Nothing to drop: the caller has killed the process group."""


class HostRuntime:
    """Executions as host processes (no isolation)."""

    name = "host"
    isolated = False

    def start(self, request: ExecutionRequest) -> HostExecution:
        return HostExecution(argv=list(request.cmd), env=dict(request.env), cwd=request.workdir)

    def stop(self, session_id: str) -> None:
        """Nothing to stop beyond the caller's process group."""

    def sweep(self) -> int:
        return 0

    def diagnose(self) -> str | None:
        return None
