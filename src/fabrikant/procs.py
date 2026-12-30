"""Child processes in their own process group — timeout and server end terminate the whole tree.

`subprocess.run(..., timeout=…)` kills only the direct child (`sh`) on expiry; what the
command started (Python CLI, `git push`, test runs) keeps running orphaned. Here
every command starts with `start_new_session=True` and is terminated as a group via `killpg`.

Own session also means: a Ctrl+C in the terminal no longer reaches the group. Therefore
the module remembers running groups and `kill_all()` terminates them at process end
(`atexit`; `fabrikant serve` translates SIGTERM/SIGHUP into a regular end).

Side effect of the import: `atexit.register(kill_all)` runs on `import fabrikant.procs` —
every process (also CLI commands, tests) thereby gets the safety-net handler. It is
idempotent and a no-op as long as no group is registered; `fabrikant serve` calls `kill_all()`
additionally and explicitly in `finally`.
"""

from __future__ import annotations

import atexit
import contextlib
import os
import select
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Sequence
from typing import Literal, cast, overload

from .cancellation import RunCanceled

_live: set[subprocess.Popen] = set()
_lock = threading.Lock()


def track(proc: subprocess.Popen) -> None:
    """Register the group of `proc` (started with `start_new_session=True`) for `kill_all`."""
    with _lock:
        _live.add(proc)


def untrack(proc: subprocess.Popen) -> None:
    with _lock:
        _live.discard(proc)


def kill_group(proc: subprocess.Popen) -> None:
    """SIGKILL to the process group of `proc`; no-op if it is already gone.

    The group id is the leader's pid (`start_new_session=True`), so a reaped leader no longer
    prevents signalling its remaining children. Deliberately SIGKILL (not SIGTERM): the groups
    are test runs, `git` and agent CLIs — an orderly shutdown gains nothing, and an ignoring
    child would otherwise block the end of the server/step."""
    with contextlib.suppress(OSError):  # ProcessLookupError: group already gone
        os.killpg(proc.pid, signal.SIGKILL)


def kill_all() -> int:
    """Terminate all registered, still running groups. Returns the count."""
    with _lock:
        procs = [p for p in _live if p.poll() is None]
        _live.clear()
    for proc in procs:
        kill_group(proc)
    return len(procs)


_CANCEL_POLL_S = 0.2


class IdleTimeoutExpired(subprocess.TimeoutExpired):
    """A shell execution ended by its ``stale_after`` idle rule (issue #675)."""

    timeout_reason = "idle"
    progress_sample: dict[str, object] | None = None


def _timeout_expired(argv, timeout, reason: str, *, output=None, stderr=None) -> subprocess.TimeoutExpired:
    exc = subprocess.TimeoutExpired(argv, timeout, output=output, stderr=stderr)
    exc.timeout_reason = reason  # type: ignore[attr-defined]
    return exc


def terminate_group(proc: subprocess.Popen, grace: float) -> None:
    """SIGTERM the process group, wait up to ``grace`` seconds, then SIGKILL it."""
    pgid = proc.pid  # start_new_session=True: the child is its process group's leader
    with contextlib.suppress(OSError):
        os.killpg(pgid, signal.SIGTERM)
    deadline = time.monotonic() + max(0.0, grace)
    while time.monotonic() < deadline:
        proc.poll()  # reap the leader so only live children keep the group alive
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            break
        time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))
    with contextlib.suppress(OSError):
        os.killpg(pgid, signal.SIGKILL)


@overload
def run_group(
    argv: Sequence[str],
    *,
    timeout: float,
    cancel: Callable[[], bool] | None = None,
    text: Literal[True] = True,
    stale_grace: float = 5.0,
    **kwargs,
) -> subprocess.CompletedProcess[str]: ...


@overload
def run_group(
    argv: Sequence[str],
    *,
    timeout: float,
    cancel: Callable[[], bool] | None = None,
    text: Literal[False],
    stale_grace: float = 5.0,
    **kwargs,
) -> subprocess.CompletedProcess[bytes]: ...


def run_group(
    argv: Sequence[str],
    *,
    timeout: float,
    cancel: Callable[[], bool] | None = None,
    text: bool = True,
    activity=None,
    output=None,
    stale_grace: float = 5.0,
    **kwargs,
) -> subprocess.CompletedProcess[str] | subprocess.CompletedProcess[bytes]:
    """Like `subprocess.run(argv, capture_output=True, text=text, timeout=timeout)`, but in
    its own process group: on timeout (or abort) the whole group dies, afterwards
    `subprocess.TimeoutExpired` (with the output read so far) is re-raised.

    ``text=False`` returns bytes stdout/stderr like `subprocess.run`; the default keeps text.

    ``cancel`` (ADR 0098): checked while waiting; when it returns True the process group is
    killed and :class:`~fabrikant.cancellation.RunCanceled` is raised.

    ``activity`` (optional): a step-progress sampler notified with ``started(pid)`` and
    ``record_output(stream, bytes)`` as output arrives. ``output`` (optional): a live-output sink
    (ADR 0075/0083) whose ``feed(stream, bytes)`` receives each chunk as it arrives and whose
    ``flush()`` is called when the execution ends, times out or is cancelled. When either is given
    the pipes are read incrementally."""
    deadline = None if timeout is None else time.monotonic() + timeout
    with subprocess.Popen(
        argv,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=text,
        start_new_session=True,
        **kwargs,
    ) as proc:
        track(proc)
        try:
            if activity is not None or output is not None:
                if activity is not None:
                    activity.started(proc.pid)
                out, err = _run_with_activity(
                    proc, argv, timeout, deadline, cancel, activity, text, stale_grace, output=output
                )
            else:
                out, err = _run_with_communicate(proc, deadline, cancel)
        except BaseException as exc:
            # Timeout, cancel, KeyboardInterrupt: leave no orphans behind. A cancel carries the
            # partial output read so far (ADR 0081) — kill the group, then collect what the pipes held.
            if activity is None and output is None:
                _collect_failed(proc, exc)
            raise
        finally:
            untrack(proc)
    return cast(
        subprocess.CompletedProcess[str] | subprocess.CompletedProcess[bytes],
        subprocess.CompletedProcess(list(argv), proc.returncode, out, err),
    )


def _run_with_communicate(proc: subprocess.Popen, deadline: float | None, cancel: Callable[[], bool] | None):
    """Wait through ``communicate`` with deadline and cancel checks (no activity sampler)."""
    while True:
        remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
        step = _CANCEL_POLL_S if remaining is None else min(_CANCEL_POLL_S, remaining)
        try:
            return proc.communicate(timeout=step)
        except subprocess.TimeoutExpired as exc:
            if cancel is not None and cancel():
                raise RunCanceled() from exc
            if deadline is not None and time.monotonic() >= deadline:
                raise _timeout_expired(proc.args, None, "deadline", output=exc.output, stderr=exc.stderr) from exc


def _collect_failed(proc: subprocess.Popen, exc: BaseException) -> None:
    """Kill the process group after a failure; a cancel carries the partial output read so far."""
    kill_group(proc)
    if isinstance(exc, RunCanceled):
        try:
            out, err = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            out, err = proc.communicate()
        exc.output = out if isinstance(out, str) else (out or b"").decode(errors="replace")
        exc.stderr = err if isinstance(err, str) else (err or b"").decode(errors="replace")
    else:
        proc.wait()


_PUMP_POLL_S = 0.05
_READER_JOIN_S = 0.5


def _run_with_activity(proc, argv, timeout, deadline, cancel, activity, text, stale_grace=5.0, output=None):
    """Stream the pipes while the process runs, feeding ``activity``/``output`` and preserving partial output."""
    chunks: dict[str, list[bytes]] = {"stdout": [], "stderr": []}
    stop_readers = threading.Event()
    readers = [
        threading.Thread(
            target=_pump_stream, args=(proc.stdout, "stdout", chunks, activity, output, stop_readers), daemon=True
        ),
        threading.Thread(
            target=_pump_stream, args=(proc.stderr, "stderr", chunks, activity, output, stop_readers), daemon=True
        ),
    ]
    for reader in readers:
        reader.start()
    try:
        # Wait for the pipes to reach EOF first: the group id is the leader's pid, so
        # kill_group can still reach it on a timeout or cancel. EOF also waits for
        # background children that inherited the pipes, like communicate().
        while any(reader.is_alive() for reader in readers):
            _check_cancel_or_deadline(argv, timeout, deadline, cancel)
            _check_stale(proc, argv, timeout, activity, stale_grace)
            for reader in readers:
                reader.join(timeout=_PUMP_POLL_S)
        while proc.poll() is None:
            _check_cancel_or_deadline(argv, timeout, deadline, cancel)
            _check_stale(proc, argv, timeout, activity, stale_grace)
            time.sleep(_PUMP_POLL_S)
    except BaseException as exc:
        kill_group(proc)
        _stop_readers(readers, stop_readers)
        if output is not None:
            output.flush()
        # Without an activity sampler the result keeps subprocess.communicate()'s bytes on a
        # TimeoutExpired; a streaming activity caller expects decoded text as before.
        if isinstance(exc, subprocess.TimeoutExpired) and activity is None and text:
            _attach_partial_output(exc, *_collect(chunks, False))
        else:
            _attach_partial_output(exc, *_collect(chunks, text))
        raise
    _stop_readers(readers, stop_readers)
    if output is not None:
        output.flush()
    return _collect(chunks, text)


def _check_cancel_or_deadline(argv, timeout, deadline: float | None, cancel) -> None:
    if cancel is not None and cancel():
        raise RunCanceled()
    if deadline is not None and time.monotonic() >= deadline:
        raise _timeout_expired(argv, timeout, "deadline")


def _check_stale(proc, argv, timeout, activity, stale_grace: float) -> None:
    """End the process group when the activity sampler reports an idle timeout (issue #675)."""
    due = getattr(activity, "stale_due", None)
    if not callable(due) or not due():
        return
    sample = getattr(activity, "last_sample", None)
    sample = sample() if callable(sample) else None
    terminate_group(proc, stale_grace)
    exc = IdleTimeoutExpired(argv, timeout)
    exc.progress_sample = cast("dict[str, object] | None", sample)
    raise exc


def _pump_stream(
    stream, key: str, chunks: dict[str, list[bytes]], activity, output, stop_readers: threading.Event
) -> None:
    """Read raw bytes from ``stream`` until EOF or ``stop_readers``; decode happens once in ``_collect``."""
    fd = stream.fileno()
    poller = select.poll()
    try:
        poller.register(fd, select.POLLIN | select.POLLHUP)
    except (OSError, ValueError):
        return
    while not stop_readers.is_set():
        try:
            if not poller.poll(_PUMP_POLL_S * 1000):
                continue
        except OSError:
            break
        try:
            data = os.read(fd, 4096)
        except OSError:
            break
        if not data:
            break
        chunks[key].append(data)
        if activity is not None:
            activity.record_output(key, len(data))
        if output is not None:
            output.feed(key, data)


def _stop_readers(readers: list[threading.Thread], stop_readers: threading.Event) -> None:
    """Give the readers a moment to drain EOF after a kill, then stop and join them before the fds close."""
    for reader in readers:
        reader.join(timeout=_READER_JOIN_S)
    stop_readers.set()
    for reader in readers:
        reader.join(timeout=_READER_JOIN_S)


def _decode_text(data: bytes) -> str:
    return data.decode(errors="replace").replace("\r\n", "\n").replace("\r", "\n")


def _collect(chunks: dict[str, list[bytes]], text: bool):
    out = b"".join(chunks["stdout"])
    err = b"".join(chunks["stderr"])
    if text:
        return _decode_text(out), _decode_text(err)
    return out, err


def _attach_partial_output(exc: BaseException, out, err) -> None:
    if isinstance(exc, RunCanceled):
        exc.output = out if isinstance(out, str) else (out or b"").decode(errors="replace")
        exc.stderr = err if isinstance(err, str) else (err or b"").decode(errors="replace")
    elif isinstance(exc, subprocess.TimeoutExpired):
        exc.output, exc.stderr = out, err


atexit.register(kill_all)
