"""The ADR 0054 exchange around an isolated execution, shared by every isolated runtime adapter.

An isolated adapter (Docker, Kubernetes) only says how its client process is started and stopped (a
:class:`Transport`); preparing the bundle, wrapping the command for a subdirectory, checking and applying
the result and cleaning up are done here, by the functions of :mod:`fabrikant.sandbox`, for all of them.
The adapters never validate a result themselves.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Protocol

from .. import sandbox
from .port import ExecutionRequest

# `sh -c` in the isolated execution: change into the command's subdirectory of the clone, then run it.
_IN_SUBDIR = f'cd "$1" || exit {sandbox.EX_EXCHANGE}; shift; exec "$@"'


class Transport(Protocol):
    """How an isolated adapter runs the sandbox entrypoint (:func:`fabrikant.sandbox.entrypoint_script`)."""

    def command(
        self,
        cfg: sandbox.SandboxConfig,
        session_id: str,
        cmd: list[str],
        exchange: sandbox.Exchange,
        env: Mapping[str, str],
        shell: sandbox.ShellOptions | None = None,
    ) -> list[str]:
        """Argv of the client process that runs ``cmd`` in a clone of ``exchange``; only env *keys* in it."""
        ...

    def process_env(self, env: Mapping[str, str]) -> dict[str, str]:
        """Environment of the client process: ``env`` (as the client reads it) plus what the client itself
        needs (never more)."""
        ...

    def stop(self, session_id: str) -> None:
        """End the execution (idempotent, best effort)."""
        ...


@dataclass
class ExchangeExecution:
    """An execution whose workspace travels through the checked git exchange (ADR 0054)."""

    exchange: sandbox.Exchange
    top: str  # worktree root the exchange belongs to
    transport: Transport = field(repr=False)
    argv: list[str] = field(repr=False)
    env: dict[str, str] = field(repr=False)
    cwd: str

    def finish(self) -> bool:
        # Checked before finish_exchange removes the exchange: the client has returned, the execution is done.
        has_result = os.path.lexists(self.exchange.result_bundle)
        if error := sandbox.finish_exchange(self.exchange, self.top, self.transport.stop):
            raise error
        return has_result

    def discard(self) -> None:
        self.transport.stop(self.exchange.session_id)
        sandbox.discard_exchange(self.exchange, self.top)

    def diagnostics(self) -> dict:
        """Best-effort failure diagnostics of the still-running execution (pod log/status, #427).

        Delegated to the transport when it can look inside its execution (Kubernetes);
        other transports (Docker) have nothing beyond the client process's own output,
        which the caller already drains. Empty on any failure — must be read *before*
        `finish()`/`discard()` stops the execution."""
        fn = getattr(self.transport, "diagnostics", None)
        if not callable(fn):
            return {}
        try:
            diag = fn(self.exchange.session_id)
        except Exception:  # noqa: BLE001 — diagnostics are best effort
            return {}
        return diag if isinstance(diag, dict) else {}


def start(transport: Transport, request: ExecutionRequest) -> ExchangeExecution:
    """Prepare the exchange for ``request`` and render the transport's client command.

    A shell step may run in a subdirectory of the worktree (the command changes into it in the clone); an
    agent session must start in the worktree root.

    Raises:
        SandboxError: the worktree state could not be bundled, or an agent session does not start in the
            worktree root (nothing is left behind).
        RuntimeError: invalid sandbox configuration (read before the exchange, so nothing is left behind)."""
    # Before `worktree_root` resolves the path: a link in `request.workdir` must not lead the exchange
    # out of its worktree (the resolved root would be the other repository's).
    sandbox.reject_escaping_symlinks(request.workdir)
    cfg = sandbox.SandboxConfig.for_run().for_egress(request.egress)
    cmd = list(request.cmd)
    if request.shell_step:
        top = sandbox.worktree_root(request.workdir)
        rel = os.path.relpath(os.path.realpath(request.workdir), os.path.realpath(top))
        cmd = ["sh", "-c", _IN_SUBDIR, "fabrikant-cd", rel, *cmd]
    else:
        # An agent session works in the worktree root: `prepare_exchange` refuses any other directory.
        top = request.workdir
    ex = sandbox.prepare_exchange(request.session_id, top, request.extra_refs)
    try:
        options = sandbox.ShellOptions(helper_files=tuple(dict.fromkeys(request.helper_files)))
        argv = transport.command(cfg, request.session_id, cmd, ex, request.env, options if request.shell_step else None)
        env = transport.process_env(request.env)
    except BaseException:
        sandbox.discard_exchange(ex, top)
        raise
    return ExchangeExecution(exchange=ex, top=top, transport=transport, argv=argv, env=env, cwd=request.workdir)
