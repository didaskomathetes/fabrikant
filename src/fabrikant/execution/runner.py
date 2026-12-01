"""Run one execution to its end: start, wait with a timeout, finish or discard.

The single path for commands whose output is collected at the end (shell steps, sandboxed or not). The
client process runs in its own process group (:func:`fabrikant.procs.run_group`): a timeout kills the
whole group and re-raises :class:`subprocess.TimeoutExpired` with the output read so far.
"""

from __future__ import annotations

import subprocess

from ..i18n import t
from .port import EX_UNAVAILABLE, ExecutionRequest, SandboxRuntime


def run(
    runtime: SandboxRuntime, request: ExecutionRequest, timeout: float, stdin: int | None = None
) -> subprocess.CompletedProcess[str]:
    """Run ``request`` on ``runtime`` and return the command's exit code and output.

    ``stdin`` is passed to the client process (``None``: inherited). A runtime failure without a result
    is a :class:`~fabrikant.sandbox.SandboxError`, never the command's outcome: the exit code alone
    cannot tell "the command failed" from "the exchange failed" (port contract).

    Raises:
        subprocess.TimeoutExpired: the command ran longer than ``timeout``; the execution is discarded.
        SandboxUnavailable: no result came back because the runtime could not be reached.
        SandboxError: no result came back, or it was rejected."""
    from ..procs import run_group  # local: procs registers atexit hooks
    from ..sandbox import SandboxError, SandboxUnavailable

    execution = runtime.start(request)
    try:
        proc = run_group(execution.argv, timeout=timeout, env=execution.env, cwd=execution.cwd, stdin=stdin)
    except BaseException:
        execution.discard()
        raise
    if not execution.finish():
        if proc.returncode == EX_UNAVAILABLE:
            raise SandboxUnavailable(t("sandbox.runtime_unavailable", code=proc.returncode))
        raise SandboxError(t("sandbox.shell_result_missing", code=proc.returncode))
    return proc
