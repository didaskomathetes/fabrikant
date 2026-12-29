"""CPU/memory usage samples of sandbox sessions (issue #681, preview for 0.4.0).

A :class:`MetricsSource` yields the current CPU (cores) and memory (bytes) of a step pod from the
Kubernetes ``pods.metrics.k8s.io`` API (or a fake in tests). :class:`ResourceSampler` polls it in the
background while the pod runs and keeps the peak and average usage. A missing or invalid sample is
unknown (``None``), never zero.
"""

from __future__ import annotations

import logging
import math
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

_logger = logging.getLogger(__name__)

#: Default sampling interval of a running sandbox session in seconds.
DEFAULT_SAMPLE_INTERVAL_S = 15.0
#: One sample stands for at most this many seconds: pod startup or a metrics outage is not counted as CPU time.
MAX_SAMPLE_GAP_S = 60.0
#: How long the end of a session waits for a sample that is still being read.
STOP_JOIN_S = 1.0


@dataclass(frozen=True, slots=True)
class ResourceSample:
    """One instantaneous sample: CPU usage in cores and memory in bytes (either may be unknown)."""

    cpu_cores: float | None = None
    memory_bytes: int | None = None


@dataclass(frozen=True, slots=True)
class StepResources:
    """CPU/memory usage kept for one sandbox session; ``None`` means unknown, never zero."""

    cpu_seconds: float | None = None  # estimated CPU time over the session (samples x time)
    cpu_peak_cores: float | None = None  # highest sampled CPU usage in cores
    memory_avg_bytes: float | None = None  # average memory in bytes
    memory_peak_bytes: int | None = None  # peak memory in bytes


class MetricsSource:
    """Source of pod usage samples (``pods.metrics.k8s.io``, or a fake)."""

    def sample(self, pod_name: str) -> ResourceSample | None:
        """One sample of ``pod_name``; ``None`` when unavailable."""
        raise NotImplementedError


class ResourceSampler:
    """Polls a :class:`MetricsSource` while a sandbox session runs and aggregates its samples.

    ``clock`` and ``source`` are injectable for deterministic tests. Taking a sample never raises:
    unavailable metrics degrade to unknown values so the step itself is unaffected.
    """

    def __init__(
        self,
        source: MetricsSource | Callable[[str], ResourceSample | None] | None,
        pod_name: str,
        *,
        interval: float = DEFAULT_SAMPLE_INTERVAL_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._source = source
        self._pod_name = pod_name
        self._interval = interval
        self._clock = clock
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._started_at: float | None = None
        self._last_at: float | None = None
        self._cpu_seconds = 0.0
        self._cpu_peak: float | None = None
        self._memory_values: list[float] = []
        self._memory_peak: int | None = None
        self._cpu_known = False

    def _read(self) -> ResourceSample | None:
        source = self._source
        if source is None:
            return None
        try:
            value = source(self._pod_name) if callable(source) else source.sample(self._pod_name)
        except Exception:  # noqa: BLE001 - usage sampling is best effort
            _logger.debug("pod metrics sample failed", exc_info=True)
            return None
        return value if isinstance(value, ResourceSample) else None

    def sample(self) -> ResourceSample | None:
        """Take one sample, fold it into the aggregates, and return it."""
        now = self._clock()
        value = self._read()
        if value is None:
            return None
        with self._lock:
            if self._started_at is None:
                self._started_at = now
            previous = self._last_at if self._last_at is not None else self._started_at
            dt = min(max(0.0, now - previous), MAX_SAMPLE_GAP_S)
            self._last_at = now
            cpu = value.cpu_cores
            if cpu is not None and math.isfinite(cpu) and cpu >= 0:
                self._cpu_known = True
                self._cpu_seconds += cpu * dt
                self._cpu_peak = cpu if self._cpu_peak is None else max(self._cpu_peak, cpu)
            mem = value.memory_bytes
            if mem is not None and mem >= 0:
                self._memory_values.append(float(mem))
                self._memory_peak = mem if self._memory_peak is None else max(self._memory_peak, mem)
        return value

    @property
    def memory_samples(self) -> int:
        """Number of memory samples behind the average (its weight when sessions are merged)."""
        with self._lock:
            return len(self._memory_values)

    def result(self) -> StepResources:
        """Aggregated usage of the session so far (unknown fields stay ``None``)."""
        with self._lock:
            cpu_seconds = self._cpu_seconds if self._cpu_known else None
            memory_avg = sum(self._memory_values) / len(self._memory_values) if self._memory_values else None
            return StepResources(
                cpu_seconds=cpu_seconds,
                cpu_peak_cores=self._cpu_peak,
                memory_avg_bytes=memory_avg,
                memory_peak_bytes=self._memory_peak,
            )

    def start(self) -> None:
        """Start background sampling."""
        if self._source is None or (self._thread is not None and self._thread.is_alive()):
            return
        now = self._clock()
        with self._lock:
            self._started_at = now
            self._last_at = now
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="step-resources", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.wait(self._interval):
            self.sample()

    def stop(self) -> StepResources:
        """Stop sampling and return the aggregated resources."""
        self._stop.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=STOP_JOIN_S)
        self._thread = None
        return self.result()


_QUANTITY_RE = re.compile(r"^([0-9]+(?:\.[0-9]+)?)([a-zA-Z]*)$")
_CPU_UNITS = {"": 1.0, "n": 1e-9, "u": 1e-6, "m": 1e-3, "k": 1e3}
_MEMORY_UNITS = {
    "": 1,
    "Ki": 1024,
    "Mi": 1024**2,
    "Gi": 1024**3,
    "Ti": 1024**4,
    "k": 1000,
    "M": 1000**2,
    "G": 1000**3,
    "T": 1000**4,
}


def parse_cpu_cores(value: object) -> float | None:
    """Kubernetes CPU quantity (e.g. ``250000000n``) → cores; malformed → ``None``."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    m = _QUANTITY_RE.match(str(value or "").strip())
    if not m or m[2] not in _CPU_UNITS:
        return None
    return float(m[1]) * _CPU_UNITS[m[2]]


def parse_memory_bytes(value: object) -> int | None:
    """Kubernetes memory quantity (e.g. ``128Mi``) → bytes; malformed → ``None``."""
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    m = _QUANTITY_RE.match(str(value or "").strip())
    if not m or m[2] not in _MEMORY_UNITS:
        return None
    return int(float(m[1]) * _MEMORY_UNITS[m[2]])


class KubernetesPodMetricsSource(MetricsSource):
    """Reads one pod's usage from ``pods.metrics.k8s.io`` via the cluster port (fails open to unknown)."""

    def __init__(self, cluster_: object) -> None:
        self._cluster = cluster_

    def sample(self, pod_name: str) -> ResourceSample | None:
        read = getattr(self._cluster, "pod_metrics", None)
        if not callable(read):
            return None
        try:
            data = read(pod_name)
        except Exception:  # noqa: BLE001 - missing grant or API outage = unknown
            return None
        if not isinstance(data, dict):
            return None
        containers = data.get("containers") or []
        if not isinstance(containers, list) or not containers:
            return None
        usage = containers[0].get("usage") if isinstance(containers[0], dict) else None
        if not isinstance(usage, dict):
            return None
        return ResourceSample(parse_cpu_cores(usage.get("cpu")), parse_memory_bytes(usage.get("memory")))


_PENDING_LOCK = threading.Lock()
_PENDING: dict[tuple[str, str], tuple[StepResources, int]] = {}


def _merge_resources(left: StepResources, left_n: int, right: StepResources, right_n: int) -> StepResources:
    """Usage of two sessions of one step: CPU time adds up, peaks keep the maximum, the average is weighted."""

    def known(a: float | None, b: float | None) -> list[float]:
        return [v for v in (a, b) if v is not None]

    cpu = known(left.cpu_seconds, right.cpu_seconds)
    peak_cpu = known(left.cpu_peak_cores, right.cpu_peak_cores)
    peaks = [v for v in (left.memory_peak_bytes, right.memory_peak_bytes) if v is not None]
    averages = [
        (v, n) for v, n in ((left.memory_avg_bytes, left_n), (right.memory_avg_bytes, right_n)) if v is not None
    ]
    weight = sum(n for _, n in averages)
    return StepResources(
        cpu_seconds=sum(cpu) if cpu else None,
        cpu_peak_cores=max(peak_cpu) if peak_cpu else None,
        memory_avg_bytes=sum(v * n for v, n in averages) / weight if weight else None,
        memory_peak_bytes=max(peaks) if peaks else None,
    )


def record_resources(run_id: str, step_name: str, resources: StepResources, memory_samples: int = 1) -> None:
    """Remember a finished session's usage for the step record that collects it."""
    if not run_id or not step_name:
        return
    key = (run_id, step_name)
    with _PENDING_LOCK:
        if (earlier := _PENDING.get(key)) is not None:
            resources = _merge_resources(*earlier, resources, memory_samples)
            memory_samples += earlier[1]
        _PENDING[key] = (resources, memory_samples)


def peek_resources(run_id: str, step_name: str) -> StepResources | None:
    """The pending usage of one step without clearing it."""
    with _PENDING_LOCK:
        entry = _PENDING.get((run_id, step_name))
        return entry[0] if entry else None


def take_resources(run_id: str, step_name: str) -> StepResources | None:
    """Take and clear the pending usage of one step (``None`` when nothing was sampled)."""
    with _PENDING_LOCK:
        entry = _PENDING.pop((run_id, step_name), None)
        return entry[0] if entry else None


def reset_pending_resources() -> None:
    """Clear pending samples (tests)."""
    with _PENDING_LOCK:
        _PENDING.clear()
