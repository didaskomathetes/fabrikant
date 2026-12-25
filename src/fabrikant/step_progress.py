"""Progress samples of a running shell step (issue #673, hang detection slice 1).

While a shell step runs, :class:`StepProgressSampler` samples at a fixed, configured interval: the
byte counts and timestamp of the last stdout/stderr output, and the CPU seconds of the execution
(process tree on the host, cgroup ``cpu.stat`` in Docker/Kubernetes). Each tick emits one
``step.progress`` event through the observability pipeline (ADR 0091); the live series derive from
those events (ADR 0088). No decision is taken from the samples here, and no output text is stored —
only counts and timestamps.

A CPU value a runtime cannot provide is ``None`` (unknown), never zero.
"""

from __future__ import annotations

import logging
import math
import os
import subprocess
import threading
import time
from collections.abc import Callable
from typing import Any, Protocol

_logger = logging.getLogger(__name__)

#: Event kind of one shell-step progress sample.
STEP_PROGRESS_KIND = "step.progress"
#: Engine-internal ctx key: name of the step currently executing.
CURRENT_STEP_CTX = "_current_step_name"
#: Default sampling interval: disabled (existing setups keep their behaviour).
DEFAULT_INTERVAL_S = 0.0
_PROC_TICKS = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100


class CpuSource(Protocol):
    """Source of CPU seconds consumed by a running execution; ``None`` means unknown."""

    def cpu_seconds(self) -> float | None:
        """CPU seconds so far, or ``None`` when this source cannot tell."""
        ...


class ProcessTreeCpuSource:
    """CPU seconds of a host process group, summed from ``/proc/<pid>/stat`` (all group members).

    Includes the reaped-children fields ``cutime``/``cstime`` so short-lived compiler or test workers
    do not disappear from the total once they exit. The group id is the pid of the session leader
    started by :func:`fabrikant.procs.run_group`. A missing/unreadable ``/proc`` entry means the
    source cannot tell and returns ``None``.
    """

    def __init__(self, pid: int | None = None, *, proc_root: str = "/proc", ticks: int = _PROC_TICKS):
        self.pid = pid
        self._proc_root = proc_root
        self._ticks = ticks

    def set_pid(self, pid: int) -> None:
        """Bind the process group once the client process has started."""
        self.pid = pid

    def cpu_seconds(self) -> float | None:
        """Summed user+system CPU seconds of the process group, or ``None`` when unavailable."""
        if not self.pid:
            return None
        total = 0
        found = False
        for entry in self._proc_entries():
            value = self._entry_group_ticks(entry, self.pid)
            if value is not None:
                total += value
                found = True
        if not found or self._ticks <= 0:
            return None
        return total / self._ticks

    def _proc_entries(self) -> list[str]:
        try:
            return os.listdir(self._proc_root)
        except OSError:
            return []

    def _entry_group_ticks(self, entry: str, pgid: int) -> int | None:
        """CPU ticks of ``/proc/<entry>/stat`` when it belongs to ``pgid``; ``None`` otherwise."""
        if not entry.isdigit():
            return None
        try:
            with open(os.path.join(self._proc_root, entry, "stat"), encoding="ascii", errors="replace") as f:
                raw = f.read()
        except OSError:
            return None
        # /proc/<pid>/stat: pid (comm) state ppid pgrp ... utime stime cutime cstime ...
        # comm may contain spaces/parentheses, so split after the last ')'.
        _, sep, rest = raw.rpartition(")")
        if not sep:
            return None
        fields = rest.split()
        if len(fields) < 15:
            return None
        try:
            if int(fields[2]) != pgid:
                return None
            return sum(int(value) for value in fields[11:15])
        except ValueError:
            return None


def parse_cpu_stat(text: str | None) -> float | None:
    """CPU seconds from cgroup v2 ``cpu.stat`` (``usage_usec``), or ``None`` when absent/invalid."""
    if not text:
        return None
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 2 or parts[0] != "usage_usec":
            continue
        try:
            value = float(parts[1]) / 1_000_000.0
        except ValueError:
            return None
        return value if math.isfinite(value) and value >= 0 else None
    return None


class CgroupCpuSource:
    """CPU seconds from a cgroup ``cpu.stat`` text reader (Docker/Kubernetes containers)."""

    def __init__(self, read: Callable[[], str | None]):
        self._read = read

    def cpu_seconds(self) -> float | None:
        """Read and parse ``cpu.stat``; any failure means unknown (``None``)."""
        try:
            return parse_cpu_stat(self._read())
        except Exception:  # noqa: BLE001 - sampling is best effort, unknown is a valid value
            return None


class CommandCgroupCpuSource:
    """Read ``/sys/fs/cgroup/cpu.stat`` inside a container through a bounded command."""

    def __init__(self, argv: list[str], *, timeout: float = 2.0):
        self._argv = argv
        self._timeout = timeout

    def cpu_seconds(self) -> float | None:
        try:
            p = subprocess.run(self._argv, capture_output=True, text=True, timeout=self._timeout, check=False)
        except (OSError, subprocess.SubprocessError):
            return None
        if p.returncode != 0:
            return None
        return parse_cpu_stat(p.stdout)


class StepProgressSampler:
    """Samples output activity and CPU use while a shell step runs and emits ``step.progress`` events.

    ``clock`` and ``cpu_source`` are injectable for deterministic tests. :meth:`record_output` is
    called by the process runner as output arrives; :meth:`started` binds the client pid for the host
    CPU source. :meth:`stop` ends the background sampler; no sample is emitted after it.
    """

    def __init__(
        self,
        emit: Callable[[dict[str, Any]], None],
        *,
        interval: float,
        clock: Callable[[], float] = time.monotonic,
        cpu_source: CpuSource | None = None,
    ):
        if not math.isfinite(interval) or interval <= 0:
            raise ValueError("step progress interval must be a finite number > 0")
        self._emit = emit
        self.interval = interval
        self._clock = clock
        self._cpu_source = cpu_source
        self._lock = threading.Lock()
        self._emit_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._finished = False
        self._stdout_bytes = 0
        self._stderr_bytes = 0
        self._last_output_at: float | None = None
        self._last_cpu: float | None = None
        self._last_cpu_at: float | None = None

    def set_cpu_source(self, source: CpuSource | None) -> None:
        """Use ``source`` for CPU samples (the runner selects host process tree or cgroup)."""
        self._cpu_source = source

    @property
    def output_bytes(self) -> int:
        """Total stdout+stderr bytes observed so far."""
        with self._lock:
            return self._stdout_bytes + self._stderr_bytes

    def started(self, pid: int) -> None:
        """Bind the started client process (host process tree CPU source)."""
        source = self._cpu_source
        setter = getattr(source, "set_pid", None)
        if callable(setter):
            setter(pid)

    def record_output(self, stream: str, nbytes: int) -> None:
        """Count output bytes of ``stream`` (``stdout``/``stderr``) without retaining any text."""
        if nbytes <= 0:
            return
        now = self._clock()
        with self._lock:
            if stream == "stderr":
                self._stderr_bytes += nbytes
            else:
                self._stdout_bytes += nbytes
            self._last_output_at = now

    def _snapshot(self) -> tuple[int, int, float | None, float | None, float | None]:
        with self._lock:
            return (
                self._stdout_bytes,
                self._stderr_bytes,
                self._last_output_at,
                self._last_cpu,
                self._last_cpu_at,
            )

    @staticmethod
    def _age(now: float, last_output_at: float | None) -> float | None:
        return None if last_output_at is None else max(0.0, now - last_output_at)

    def sample(self) -> dict[str, Any]:
        """Take one sample, emit it and return its attributes."""
        now = self._clock()
        stdout_bytes, stderr_bytes, last_output_at, last_cpu, last_cpu_at = self._snapshot()
        cpu = self._cpu_snapshot()
        cpu_rate: float | None = None
        if cpu is not None:
            if last_cpu is not None and last_cpu_at is not None and now > last_cpu_at:
                delta_cpu = cpu - last_cpu
                if delta_cpu >= 0:
                    cpu_rate = delta_cpu / (now - last_cpu_at)
            with self._lock:
                self._last_cpu = cpu
                self._last_cpu_at = now
        attributes: dict[str, Any] = {
            "output_bytes": stdout_bytes + stderr_bytes,
            "stdout_bytes": stdout_bytes,
            "stderr_bytes": stderr_bytes,
            "last_output_age_s": self._age(now, last_output_at),
            "cpu_seconds": cpu,
            "cpu_rate": cpu_rate,
            "cpu_known": cpu is not None,
        }
        # Check and emit under the lock shared with stop(): a sample whose CPU read outlived
        # stop()'s join must not emit after the step has ended.
        with self._emit_lock:
            if self._stop.is_set():
                return attributes
            self._emit_safely(attributes)
        return attributes

    def _emit_safely(self, attributes: dict[str, Any]) -> None:
        try:
            self._emit(attributes)
        except Exception:  # noqa: BLE001 - a broken sink must never fail the step
            _logger.warning("step progress emit failed", exc_info=True)

    def finish(self) -> None:
        """Emit the final ``step.progress`` marker (``finished: true``) after :meth:`stop`."""
        with self._lock:
            if self._finished:
                return
            self._finished = True
        now = self._clock()
        stdout_bytes, stderr_bytes, last_output_at, last_cpu, _ = self._snapshot()
        with self._emit_lock:
            self._emit_safely(
                {
                    "output_bytes": stdout_bytes + stderr_bytes,
                    "stdout_bytes": stdout_bytes,
                    "stderr_bytes": stderr_bytes,
                    "last_output_age_s": self._age(now, last_output_at),
                    "cpu_seconds": last_cpu,
                    "cpu_rate": None,
                    "cpu_known": last_cpu is not None,
                    "finished": True,
                }
            )

    def _cpu_snapshot(self) -> float | None:
        if self._cpu_source is None:
            return None
        try:
            value = self._cpu_source.cpu_seconds()
        except Exception:  # noqa: BLE001 - unknown CPU is a valid sample, never zero
            return None
        if value is None or not math.isfinite(value) or value < 0:
            return None
        return value

    def start(self) -> None:
        """Start background sampling every :attr:`interval` seconds."""
        if self._thread is not None and self._thread.is_alive():
            return
        with self._emit_lock:
            self._stop.clear()
            self._finished = False
        self._thread = threading.Thread(target=self._run, name="step-progress", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.wait(self.interval):
            self.sample()

    def stop(self) -> None:
        """Stop sampling and wait for the sampler thread; no event is emitted afterwards."""
        with self._emit_lock:
            self._stop.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=self.interval + 1.0)
        self._thread = None

    def __enter__(self) -> StepProgressSampler:
        self.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.stop()
