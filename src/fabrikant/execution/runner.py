"""Run one execution to its end: start, wait with a timeout, finish or discard.

The single path for commands run by shell steps, sandboxed or not. The client process runs in its own
process group (:func:`fabrikant.procs.run_group`): a timeout kills the whole group and re-raises
:class:`subprocess.TimeoutExpired` with the output read so far. When given an ``output`` sink, the
command's stdout/stderr is streamed live while it runs and the sink is flushed on end, timeout or cancel.
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable

from ..i18n import t
from .port import EX_UNAVAILABLE, ExecutionRequest, SandboxRuntime


def run(
    runtime: SandboxRuntime,
    request: ExecutionRequest,
    timeout: float,
    stdin: int | None = None,
    cancel: Callable[[], bool] | None = None,
    progress=None,
    output=None,
) -> subprocess.CompletedProcess[str]:
    """Run ``request`` on ``runtime`` and return the command's exit code and output.

    ``stdin`` is passed to the client process (``None``: inherited). A runtime failure without a result
    is a :class:`~fabrikant.sandbox.SandboxError`, never the command's outcome: the exit code alone
    cannot tell "the command failed" from "the exchange failed" (port contract).

    ``output`` (optional): a live-output sink (ADR 0075/0083) fed while the command runs and flushed
    on end, timeout or cancel; the runtime's client process streams the command's stdout/stderr live
    on every adapter (host, Docker, Kubernetes).

    Raises:
        subprocess.TimeoutExpired: the command ran longer than ``timeout``; the execution is discarded.
        SandboxUnavailable: no result came back because the runtime was unavailable (unreachable, pod gone).
        SandboxError: no result came back, or it was rejected."""
    from .. import config
    from ..procs import run_group  # local: procs registers atexit hooks
    from ..sandbox import SandboxError, SandboxUnavailable

    execution = runtime.start(request)
    try:
        options = {}
        if progress is not None:
            _bind_cpu_source(progress, runtime, request)
            options["activity"] = progress
        if output is not None:
            options["output"] = output
        proc = run_group(
            execution.argv,
            timeout=timeout,
            env=execution.env,
            cwd=execution.cwd,
            stdin=stdin,
            cancel=cancel,
            stale_grace=config.configured_step_idle_grace(),
            **options,
        )
    except BaseException:
        execution.discard()
        raise
    if output is not None:
        output.flush()
    if not execution.finish():
        detail = _client_detail(proc)
        if proc.returncode == EX_UNAVAILABLE:
            raise SandboxUnavailable(_with_detail(t("sandbox.runtime_unavailable", code=proc.returncode), detail))
        raise SandboxError(_with_detail(t("sandbox.shell_result_missing", code=proc.returncode), detail))
    return proc


def _bind_cpu_source(progress, runtime: SandboxRuntime, request: ExecutionRequest) -> None:
    """Select the runner's CPU source: cgroup for isolated runtimes that offer one, host tree otherwise."""
    from ..step_progress import ProcessTreeCpuSource

    factory = getattr(runtime, "cpu_source", None)
    if callable(factory):
        try:
            progress.set_cpu_source(factory(request.session_id))
            return
        except Exception:  # noqa: BLE001 - a runner without a usable source reports unknown CPU
            progress.set_cpu_source(None)
            return
    if not getattr(runtime, "isolated", False):
        progress.set_cpu_source(ProcessTreeCpuSource())


def _client_detail(proc: subprocess.CompletedProcess[str], max_bytes: int = 8192) -> str:
    """The client process's stderr (the runtime's own error), truncated; empty when there is none.

    The client forwards the pod's output to its stdout/stderr and writes its own failures (e.g. an
    evicted pod, a broken exec stream) to stderr. Without this, a runtime failure surfaces only as a
    bare exit code and the real cause is lost."""
    err = (proc.stderr or "").strip()
    if not err:
        return ""
    if len(err) > max_bytes:
        err = "…" + err[-max_bytes:]
    return err


def _with_detail(message: str, detail: str) -> str:
    """`message` plus the client's stderr on the following lines (when there is any)."""
    return f"{message}\n{detail}" if detail else message
