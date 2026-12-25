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

import json
import logging
import math
import os
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from .i18n import t

_logger = logging.getLogger(__name__)

#: Event kind of one shell-step progress sample.
STEP_PROGRESS_KIND = "step.progress"
#: Engine-internal ctx key: name of the step currently executing.
CURRENT_STEP_CTX = "_current_step_name"
#: Default sampling interval: disabled (existing setups keep their behaviour).
DEFAULT_INTERVAL_S = 0.0
_PROC_TICKS = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100

#: Optional structured progress report keys of a shell step (issue #674). ``report_log`` is canonical;
#: the other names are accepted aliases to keep older/newer specs portable.
REPORT_LOG_KEYS = ("report_log", "progress_report", "progress_log", "test_progress")
#: Default report file (relative to the workdir) when a step sets ``report_log: true``.
DEFAULT_REPORT_LOG_PATH = ".fabrikant-session/progress.jsonl"
#: Maximum bytes read from an untrusted progress report (the rest is ignored with a warning).
REPORT_MAX_BYTES = 4 * 1024 * 1024
#: Maximum length of one JSON-lines report entry.
REPORT_MAX_LINE_BYTES = 64 * 1024
#: Maximum nodeid length kept in an event.
REPORT_MAX_NODEID_CHARS = 512
_REPORT_MAX_WARNINGS = 5


@dataclass
class ReportLogState:
    """Aggregated structured test progress parsed from untrusted JSON lines.

    ``running`` keeps a count per nodeid so several workers (pytest-xdist) can report concurrent
    starts/ends. Only structured fields are stored; report output/prose is never retained.
    """

    started: int = 0
    finished: int = 0
    running: dict[str, int] = field(default_factory=dict)
    duration_total: float = 0.0
    last_duration: float | None = None
    malformed: int = 0

    def start(self, nodeid: str) -> None:
        """Record one started test."""
        self.started += 1
        self.running[nodeid] = self.running.get(nodeid, 0) + 1

    def end(self, nodeid: str, duration: float | None) -> None:
        """Record one finished test and its optional duration."""
        self.finished += 1
        count = self.running.get(nodeid, 0)
        if count <= 1:
            self.running.pop(nodeid, None)
        else:
            self.running[nodeid] = count - 1
        if duration is not None:
            self.last_duration = duration
            self.duration_total += duration

    def attributes(self) -> dict[str, Any]:
        """Event attributes naming counts and the currently running nodeids (sorted)."""
        running = sorted(self.running)
        attrs: dict[str, Any] = {
            "tests_started": self.started,
            "tests_finished": self.finished,
            "tests_running": len(running),
            "running_tests": running,
            "running_nodeids": list(running),
        }
        if self.last_duration is not None:
            attrs["last_test_duration_s"] = self.last_duration
            attrs["tests_duration_s"] = self.duration_total
        return attrs


class ReportLogSource:
    """Incrementally reads a JSON-lines test progress report without touching console output.

    The file is untrusted data written by the step: reads are bounded by :data:`REPORT_MAX_BYTES`,
    each line by :data:`REPORT_MAX_LINE_BYTES`, and malformed lines are ignored with a bounded
    warning. Supported records are the minimal fabrikant format (``test_start``/``test_end`` with
    ``nodeid`` and optional ``duration``) and pytest-reportlog's ``TestStart``/``TestReport``.
    """

    def __init__(
        self,
        path: str | os.PathLike[str],
        *,
        max_bytes: int = REPORT_MAX_BYTES,
        max_line_bytes: int = REPORT_MAX_LINE_BYTES,
    ):
        self.path = Path(path)
        self._max_bytes = max_bytes
        self._max_line_bytes = max_line_bytes
        self._offset = 0
        self._buffer = b""
        self._discard_line = False
        self._line_no = 0
        self._cap_warned = False
        self._state = ReportLogState()
        self._lock = threading.Lock()

    def snapshot(self) -> dict[str, Any]:
        """Poll new bytes from the report and return the current progress attributes."""
        with self._lock:
            self._poll_locked()
            return self._state.attributes()

    def _poll_locked(self) -> None:
        try:
            size = os.stat(self.path).st_size
        except OSError:
            return
        if size < self._offset:
            # Truncated or atomically replaced: treat as a fresh report.
            self._offset = 0
            self._buffer = b""
            self._discard_line = False
            self._line_no = 0
            self._state = ReportLogState()
        if self._offset >= self._max_bytes:
            self._warn_cap()
            return
        end = min(size, self._max_bytes)
        if end <= self._offset:
            return
        try:
            with self.path.open("rb") as f:
                f.seek(self._offset)
                data = f.read(end - self._offset)
        except OSError:
            return
        self._offset += len(data)
        if self._offset >= self._max_bytes and size > self._max_bytes:
            self._warn_cap()
        self._buffer += data
        self._drain_lines_locked()

    def _drain_lines_locked(self) -> None:
        while True:
            newline = self._buffer.find(b"\n")
            if newline < 0:
                if self._discard_line:
                    self._buffer = b""
                elif len(self._buffer) > self._max_line_bytes:
                    self._discard_line = True
                    self._buffer = b""
                    self._warn_malformed("line too long")
                return
            line, self._buffer = self._buffer[:newline], self._buffer[newline + 1 :]
            self._line_no += 1
            if self._discard_line:
                self._discard_line = False
                continue
            self._parse_line_locked(line)

    def _parse_line_locked(self, raw: bytes) -> None:
        if not raw.strip():
            return
        try:
            obj = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            self._warn_malformed("invalid JSON")
            return
        if not isinstance(obj, dict):
            self._warn_malformed("not a JSON object")
            return
        event = self._event_name(obj)
        if event == "ignore":
            return
        if event is None:
            self._warn_malformed("unknown event")
            return
        nodeid = obj.get("nodeid") or obj.get("test") or obj.get("test_nodeid")
        if not isinstance(nodeid, str) or not nodeid.strip():
            self._warn_malformed("missing nodeid")
            return
        nodeid = nodeid.strip()
        if len(nodeid) > REPORT_MAX_NODEID_CHARS:
            nodeid = nodeid[:REPORT_MAX_NODEID_CHARS]
        if event == "start":
            self._state.start(nodeid)
            return
        duration: float | None = None
        raw_duration = obj.get("duration")
        if raw_duration is not None:
            if (
                isinstance(raw_duration, bool)
                or not isinstance(raw_duration, int | float)
                or not math.isfinite(raw_duration)
                or raw_duration < 0
            ):
                self._warn_malformed("invalid duration")
                return
            duration = float(raw_duration)
        self._state.end(nodeid, duration)

    @staticmethod
    def _event_name(obj: dict[str, Any]) -> str | None:
        raw_type = obj.get("$report_type")
        if isinstance(raw_type, str):
            if raw_type in ("TestStart", "test_start"):
                return "start"
            if raw_type in ("TestReport", "test_end"):
                when = obj.get("when")
                if when is not None and when != "call":
                    outcome = obj.get("outcome")
                    if not (when == "setup" and outcome in ("failed", "skipped")):
                        return "ignore"
                return "end"
            return "ignore"
        raw = obj.get("event") or obj.get("type") or obj.get("kind")
        if not isinstance(raw, str):
            return None
        name = raw.strip().lower().replace("-", "_")
        if name in ("test_start", "test_started"):
            return "start"
        if name in ("test_end", "test_finished", "test_done"):
            return "end"
        return None

    def _warn_malformed(self, reason: str) -> None:
        self._state.malformed += 1
        if self._state.malformed <= _REPORT_MAX_WARNINGS:
            _logger.warning(
                "%s",
                t(
                    "step_progress.report_malformed_line",
                    path=self.path.name,
                    line=self._line_no,
                    reason=reason,
                ),
            )
        elif self._state.malformed == _REPORT_MAX_WARNINGS + 1:
            _logger.warning(
                "%s",
                t("step_progress.report_malformed_lines_suppressed", path=self.path.name),
            )

    def _warn_cap(self) -> None:
        if not self._cap_warned:
            self._cap_warned = True
            _logger.warning(
                "%s",
                t("step_progress.report_size_cap", path=self.path.name, limit=self._max_bytes),
            )


#: Compatibility aliases for the structured test-progress source.
StructuredProgressSource = ReportLogSource
PytestProgressSource = ReportLogSource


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
        report_source: ReportLogSource | None = None,
        report_log: ReportLogSource | None = None,
    ):
        if not math.isfinite(interval) or interval <= 0:
            raise ValueError("step progress interval must be a finite number > 0")
        self._emit = emit
        self.interval = interval
        self._clock = clock
        self._cpu_source = cpu_source
        self._report_source = report_source if report_source is not None else report_log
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
        attributes.update(self._report_attributes())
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
        final: dict[str, Any] = {
            "output_bytes": stdout_bytes + stderr_bytes,
            "stdout_bytes": stdout_bytes,
            "stderr_bytes": stderr_bytes,
            "last_output_age_s": self._age(now, last_output_at),
            "cpu_seconds": last_cpu,
            "cpu_rate": None,
            "cpu_known": last_cpu is not None,
            "finished": True,
        }
        final.update(self._report_attributes())
        with self._emit_lock:
            self._emit_safely(final)

    def _report_attributes(self) -> dict[str, Any]:
        """Structured report fields for this sample; a broken report source never fails the step."""
        source = self._report_source
        if source is None:
            return {}
        try:
            return source.snapshot()
        except Exception:  # noqa: BLE001 - report parsing is best effort
            _logger.warning("step progress report read failed", exc_info=True)
            return {}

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
