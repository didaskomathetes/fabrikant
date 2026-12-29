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

import hashlib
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

#: Key of a shell step's structured progress report (issue #674).
REPORT_LOG_KEY = "report_log"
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
    starts/ends. Only structured fields are stored; report output/prose is never retained. Once the
    report exceeds the size cap, ``truncated`` marks the running set as unknown (empty) instead of
    freezing stale entries forever.
    """

    started: int = 0
    finished: int = 0
    running: dict[str, int] = field(default_factory=dict)
    duration_total: float = 0.0
    last_duration: float | None = None
    malformed: int = 0
    truncated: bool = False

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
        if self.truncated:
            attrs["report_truncated"] = True
        return attrs


@dataclass
class _ReportBaseline:
    """Identity and prefix digest of a report file that existed before the step started."""

    dev: int
    ino: int
    size: int
    mtime_ns: int
    prefix_len: int
    digest: bytes
    ends_with_newline: bool

    def identity(self) -> tuple[int, int, int, int]:
        """Stat identity tuple used to detect any change of the pre-existing file."""
        return (self.dev, self.ino, self.size, self.mtime_ns)


class ReportLogSource:
    """Incrementally reads a JSON-lines test progress report without touching console output.

    The file is untrusted data written by the step: reads are bounded by :data:`REPORT_MAX_BYTES`,
    each line by :data:`REPORT_MAX_LINE_BYTES`, and malformed lines are ignored with a bounded
    warning. Supported records are the minimal fabrikant format (``test_start``/``test_end`` with
    ``nodeid`` and optional ``duration``) and pytest-reportlog's ``TestReport`` records (a passed
    ``setup`` starts a test, ``call`` ends it; failed/skipped ``setup`` starts and ends it at once).

    A report file that already exists when the source is created is treated as stale: it is ignored
    until it is rewritten or appended to. Appends are accepted only when the old prefix is unchanged;
    a rewritten or replaced file restarts parsing from its new content. Exceeding the size cap marks
    the report as truncated and clears the running nodeids (their state is unknown), while keeping
    the last counts and durations.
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
        self._hasher = hashlib.sha256()
        self._last_stat: tuple[int, int, int, int] | None = None
        self._baseline = self._capture_baseline()

    def snapshot(self) -> dict[str, Any]:
        """Poll new bytes from the report and return the current progress attributes."""
        with self._lock:
            self._poll_locked()
            return self._state.attributes()

    def _capture_baseline(self) -> _ReportBaseline | None:
        """Snapshot a pre-existing report file so stale entries are never reported as current."""
        try:
            st = os.stat(self.path)
            prefix_len = min(st.st_size, self._max_bytes)
            hasher = self._hash_prefix(prefix_len)
            if hasher is None:
                return None
            if st.st_size == 0:
                ends_with_newline = True
            else:
                with self.path.open("rb") as f:
                    f.seek(st.st_size - 1)
                    ends_with_newline = f.read(1) == b"\n"
        except OSError:
            return None
        return _ReportBaseline(
            dev=st.st_dev,
            ino=st.st_ino,
            size=st.st_size,
            mtime_ns=st.st_mtime_ns,
            prefix_len=prefix_len,
            digest=hasher.digest(),
            ends_with_newline=ends_with_newline,
        )

    def _hash_prefix(self, length: int) -> Any:
        """SHA-256 hasher over the first ``length`` bytes, or ``None`` if unreadable."""
        hasher = hashlib.sha256()
        remaining = length
        try:
            with self.path.open("rb") as f:
                while remaining > 0:
                    chunk = f.read(min(65536, remaining))
                    if not chunk:
                        return None
                    hasher.update(chunk)
                    remaining -= len(chunk)
        except OSError:
            return None
        return hasher

    def _prefix_matches(self, length: int, expected: bytes) -> bool:
        """Whether the file's first ``length`` bytes hash to ``expected``; updates the running hasher."""
        hasher = self._hash_prefix(length)
        if hasher is None or hasher.digest() != expected:
            return False
        self._hasher = hasher
        return True

    def _reset_locked(self) -> None:
        """Forget all state and read a newly rewritten/replaced report from byte zero."""
        self._offset = 0
        self._buffer = b""
        self._discard_line = False
        self._line_no = 0
        self._cap_warned = False
        self._state = ReportLogState()
        self._hasher = hashlib.sha256()
        self._last_stat = None
        self._baseline = None

    def _adopt_baseline_change_locked(self, baseline: _ReportBaseline, st: os.stat_result) -> bool:
        """Accept an append to the pre-existing stale file, ignoring its old prefix; otherwise reset."""
        if (st.st_dev, st.st_ino) != (baseline.dev, baseline.ino) or st.st_size <= baseline.size:
            return False
        if not self._prefix_matches(baseline.prefix_len, baseline.digest):
            return False
        if baseline.size <= self._max_bytes:
            self._offset = baseline.size
            self._discard_line = not baseline.ends_with_newline
        else:
            self._offset = self._max_bytes
            self._discard_line = True
        return True

    def _poll_locked(self) -> None:
        try:
            st = os.stat(self.path)
        except OSError:
            return
        identity = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
        if self._baseline is not None:
            baseline = self._baseline
            if identity == baseline.identity():
                return
            self._baseline = None
            if not self._adopt_baseline_change_locked(baseline, st):
                self._reset_locked()
        else:
            if self._last_stat == identity:
                return
            if self._offset and not self._prefix_unchanged_locked(st):
                self._reset_locked()
        if self._state.truncated:
            self._last_stat = identity
            return
        end = min(st.st_size, self._max_bytes)
        if end > self._offset:
            try:
                with self.path.open("rb") as f:
                    f.seek(self._offset)
                    data = f.read(end - self._offset)
            except OSError:
                self._last_stat = None
                return
            self._offset += len(data)
            self._hasher.update(data)
            self._buffer += data
            self._drain_lines_locked()
        if st.st_size > self._max_bytes:
            self._mark_truncated_locked()
        self._last_stat = identity

    def _prefix_unchanged_locked(self, st: os.stat_result) -> bool:
        """Check the consumed prefix of an already-read report still matches (not rewound or rewritten)."""
        if st.st_size < self._offset:
            return False
        if self._last_stat is not None and (st.st_dev, st.st_ino) != (self._last_stat[0], self._last_stat[1]):
            return False
        return self._prefix_matches(self._offset, self._hasher.digest())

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
        duration: float | None = None
        if event != "start":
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
        if event in ("start", "start_end"):
            self._state.start(nodeid)
        if event in ("end", "start_end"):
            self._state.end(nodeid, duration)

    @staticmethod
    def _event_name(obj: dict[str, Any]) -> str | None:
        if "$report_type" in obj:
            return ReportLogSource._reportlog_event(obj)
        return ReportLogSource._alias_event(obj)

    @staticmethod
    def _reportlog_event(obj: dict[str, Any]) -> str:
        """Map pytest-reportlog records: setup-passed starts, call ends, failed/skipped setup does both."""
        if obj.get("$report_type") not in ("TestReport", "test_start", "test_end"):
            return "ignore"
        if obj.get("$report_type") == "test_start":
            return "start"
        if obj.get("$report_type") == "test_end":
            return "end"
        when = obj.get("when")
        if when == "call":
            return "end"
        if when != "setup":
            return "ignore"
        outcome = obj.get("outcome")
        if outcome == "passed":
            return "start"
        if outcome in ("failed", "skipped"):
            return "start_end"
        return "ignore"

    @staticmethod
    def _alias_event(obj: dict[str, Any]) -> str | None:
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

    def _mark_truncated_locked(self) -> None:
        """Mark progress as partially unknown: drop stale running nodeids and warn once."""
        self._state.truncated = True
        self._state.running.clear()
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
    """CPU seconds of a host process session, summed from ``/proc/<pid>/stat`` (all session members).

    Includes the reaped-children fields ``cutime``/``cstime`` so short-lived compiler or test workers
    do not disappear from the total once they exit. The session id is the pid of the session leader
    started by :func:`fabrikant.procs.run_group`; matching the session (not just the process group)
    also counts children that move to their own process group, such as GNU ``timeout`` or shells with
    job control. Note that ``killpg`` only reaches the leader's process group, not such a child.
    A missing/unreadable ``/proc`` entry means the source cannot tell and returns ``None``.
    """

    def __init__(self, pid: int | None = None, *, proc_root: str = "/proc", ticks: int = _PROC_TICKS):
        self.pid = pid
        self._proc_root = proc_root
        self._ticks = ticks

    def set_pid(self, pid: int) -> None:
        """Bind the session once the client process has started."""
        self.pid = pid

    def cpu_seconds(self) -> float | None:
        """Summed user+system CPU seconds of the process session, or ``None`` when unavailable."""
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

    def _entry_group_ticks(self, entry: str, session_id: int) -> int | None:
        """CPU ticks of ``/proc/<entry>/stat`` when it belongs to ``session_id``; ``None`` otherwise."""
        if not entry.isdigit():
            return None
        try:
            with open(os.path.join(self._proc_root, entry, "stat"), encoding="ascii", errors="replace") as f:
                raw = f.read()
        except OSError:
            return None
        # /proc/<pid>/stat: pid (comm) state ppid pgrp session ... utime stime cutime cstime ...
        # comm may contain spaces/parentheses, so split after the last ')'.
        _, sep, rest = raw.rpartition(")")
        if not sep:
            return None
        fields = rest.split()
        if len(fields) < 15:
            return None
        try:
            if int(fields[3]) != session_id:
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
        stale_after: float | None = None,
        idle_cpu_threshold: float = 0.0,
        on_cpu_unknown: Callable[[], None] | None = None,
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
        self._stale_after = stale_after
        self._idle_cpu_threshold = idle_cpu_threshold
        self._on_cpu_unknown = on_cpu_unknown
        self._cpu_unknown_reported = False
        self._last_active_at = self._clock()
        self._last_sample: dict[str, Any] | None = None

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
            self._last_active_at = now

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
        self._update_idle_state(now, attributes)
        # Check and emit under the lock shared with stop(): a sample whose CPU read outlived
        # stop()'s join must not emit after the step has ended.
        with self._emit_lock:
            self._last_sample = dict(attributes)
            if self._stop.is_set():
                return attributes
            self._emit_safely(attributes)
        return attributes

    def _update_idle_state(self, now: float, attributes: dict[str, Any]) -> None:
        """Track the idle window: silent output and CPU rate at/below threshold continuously.

        Unmeasured time (CPU unknown or no rate yet) never counts as idle, so the window
        resets until a measured idle rate is available."""
        if self._stale_after is None:
            return
        cpu_known = bool(attributes.get("cpu_known"))
        if not cpu_known:
            report = False
            with self._lock:
                self._last_active_at = now
                if not self._cpu_unknown_reported:
                    self._cpu_unknown_reported = True
                    report = True
            if report and self._on_cpu_unknown is not None:
                self._on_cpu_unknown()
            return
        rate = attributes.get("cpu_rate")
        if rate is None or rate > self._idle_cpu_threshold:
            with self._lock:
                self._last_active_at = now

    def stale_due(self, now: float | None = None) -> bool:
        """Whether the step has been output-silent and CPU-idle for at least ``stale_after`` seconds."""
        if self._stale_after is None:
            return False
        current = self._clock() if now is None else now
        with self._lock:
            sample = self._last_sample
            if sample is None or not sample.get("cpu_known"):
                return False
            age = sample.get("last_output_age_s")
            if age is not None and age < self._stale_after:
                return False
            return current - self._last_active_at >= self._stale_after

    def last_sample(self) -> dict[str, Any] | None:
        """The most recent progress sample (including running test nodeids), if any."""
        with self._emit_lock:
            return dict(self._last_sample) if self._last_sample is not None else None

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
            self._last_sample = dict(final)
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
