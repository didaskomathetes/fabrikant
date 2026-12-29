"""CPU and memory usage of the sandbox sessions of a step (issues #513, #681).

The engine opens a :class:`StepUsage` around a step (:func:`collect_usage`); a runtime that can measure its sessions
runs a :class:`ResourceSampler` per session and adds the result there. A missing or invalid sample is unknown
(``None``), never zero. Sources are the ``pods.metrics.k8s.io`` instant sample and the cgroup v2
``cpu.stat``/``memory.peak`` cumulative sample.
"""

from __future__ import annotations

import logging
import math
import re
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from typing import Any, Protocol

from .step_progress import parse_cpu_stat

_logger = logging.getLogger(__name__)

#: Default sampling interval of a running sandbox session in seconds.
DEFAULT_SAMPLE_INTERVAL_S = 15.0
#: A sample after a gap (metrics outage) stands for at most this many seconds of CPU time.
MAX_SAMPLE_GAP_S = 60.0
#: How long the end of a session waits for a sample that is still being read.
STOP_JOIN_S = 1.0


@dataclass(frozen=True, slots=True)
class ResourceSample:
    """One sample: CPU cores/memory bytes (instantaneous) or cgroup cumulative CPU/peak memory.

    Every field is optional: a missing value is unknown, never zero. A cgroup source reports the
    cumulative CPU seconds of ``cpu.stat`` and the high-water mark of ``memory.peak`` instead of an
    instantaneous reading."""

    cpu_cores: float | None = None
    memory_bytes: int | None = None
    cpu_seconds: float | None = None
    memory_peak_bytes: int | None = None


def _measure(value: object) -> float | None:
    """A finite number >= 0, else ``None`` (unknown)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) and value >= 0 else None


def _known(*values: float | None) -> list[float]:
    return [v for v in values if v is not None]


@dataclass(frozen=True, slots=True)
class StepResources:
    """CPU/memory usage of one or more sandbox sessions; ``None`` means unknown, never zero."""

    cpu_seconds: float | None = None  # exact from a cumulative cgroup sample, else estimated (samples x time)
    cpu_peak_cores: float | None = None  # highest sampled CPU usage in cores
    memory_avg_bytes: float | None = None  # average memory in bytes
    memory_peak_bytes: int | None = None  # peak memory in bytes
    memory_samples: int | None = None  # number of samples behind the average: its weight in a merge

    @classmethod
    def from_dict(cls, data: object) -> StepResources | None:
        """The stored form; invalid values are unknown, ``None`` when nothing is known."""
        if not isinstance(data, Mapping):
            return None
        peak, samples = _measure(data.get("memory_peak_bytes")), _measure(data.get("memory_samples"))
        out = cls(
            cpu_seconds=_measure(data.get("cpu_seconds")),
            cpu_peak_cores=_measure(data.get("cpu_peak_cores")),
            memory_avg_bytes=_measure(data.get("memory_avg_bytes")),
            memory_peak_bytes=None if peak is None else int(peak),
            memory_samples=None if samples is None else int(samples),
        )
        return out if out.to_dict() else None

    def to_dict(self) -> dict[str, float | int]:
        """The known values only."""
        return {k: v for k, v in asdict(self).items() if v is not None}

    def merge(self, other: StepResources) -> StepResources:
        """Usage of both: CPU time adds up, peaks keep the maximum, the average is weighted by samples."""
        cpu = _known(self.cpu_seconds, other.cpu_seconds)
        cores = _known(self.cpu_peak_cores, other.cpu_peak_cores)
        peaks = [v for v in (self.memory_peak_bytes, other.memory_peak_bytes) if v is not None]
        averages = [
            (r.memory_avg_bytes, r.memory_samples or 1) for r in (self, other) if r.memory_avg_bytes is not None
        ]
        weight = sum(n for _, n in averages)
        return StepResources(
            cpu_seconds=sum(cpu) if cpu else None,
            cpu_peak_cores=max(cores) if cores else None,
            memory_avg_bytes=sum(v * n for v, n in averages) / weight if weight else None,
            memory_peak_bytes=max(peaks) if peaks else None,
            memory_samples=weight or None,
        )


class StepUsage:
    """Collects the usage of all sessions of one step (first run, fix rounds, after a pause)."""

    def __init__(self, step_name: str, earlier: StepResources | None = None) -> None:
        self.step_name = step_name
        self._total = earlier or StepResources()
        self._lock = threading.Lock()

    def add(self, resources: StepResources) -> None:
        """Add the usage of one finished session."""
        with self._lock:
            self._total = self._total.merge(resources)

    def total(self) -> StepResources:
        """The usage so far."""
        with self._lock:
            return self._total


_current: ContextVar[StepUsage | None] = ContextVar("fabrikant_step_usage", default=None)


@contextmanager
def collect_usage(step_name: str, earlier: StepResources | None = None) -> Iterator[StepUsage]:
    """Collect the usage of the sessions started inside the block; ``earlier``: values from before a pause."""
    usage = StepUsage(step_name, earlier)
    token = _current.set(usage)
    try:
        yield usage
    finally:
        _current.reset(token)


def current_usage() -> StepUsage | None:
    """The collector of the running step; ``None`` outside a step."""
    return _current.get()


class MetricsSource(Protocol):
    """Source of pod usage samples (``pods.metrics.k8s.io``, or a fake)."""

    def sample(self, pod_name: str) -> ResourceSample | None:
        """One sample of ``pod_name``; ``None`` when unavailable."""
        ...


class ResourceSampler:
    """Polls a :class:`MetricsSource` while a sandbox session runs and aggregates its samples.

    Taking a sample never raises: unavailable metrics degrade to unknown values so the step itself is unaffected.
    ``clock`` is injectable for deterministic tests.
    """

    def __init__(
        self,
        source: MetricsSource,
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
        self._last_at: float | None = None
        self._total = StepResources()
        self._cumulative_cpu: float | None = None
        self._cumulative_peak_cores: float | None = None
        self._last_cumulative_cpu: float | None = None
        self._last_cumulative_at: float | None = None
        self._peak_memory: int | None = None

    def sample(self) -> ResourceSample | None:
        """Take one sample, fold it into the aggregates, and return it."""
        now = self._clock()
        try:
            value = self._source.sample(self._pod_name)
        except Exception:  # noqa: BLE001 - usage sampling is best effort
            _logger.debug("pod metrics sample failed", exc_info=True)
            return None
        if value is None:
            return None
        cores, memory = _measure(value.cpu_cores), _measure(value.memory_bytes)
        total_cpu, peak_memory = _measure(value.cpu_seconds), _measure(value.memory_peak_bytes)
        with self._lock:
            if cores is not None or memory is not None:
                # The first sample stands for one interval at most: when the pod really started is not known here.
                gap = self._interval if self._last_at is None else min(max(0.0, now - self._last_at), MAX_SAMPLE_GAP_S)
                self._last_at = now
                self._total = self._total.merge(
                    StepResources(
                        cpu_seconds=None if cores is None else cores * gap,
                        cpu_peak_cores=cores,
                        memory_avg_bytes=memory,
                        memory_peak_bytes=None if memory is None else int(memory),
                        memory_samples=None if memory is None else 1,
                    )
                )
            if total_cpu is not None:
                if (
                    self._last_cumulative_cpu is not None
                    and self._last_cumulative_at is not None
                    and total_cpu >= self._last_cumulative_cpu
                    and now > self._last_cumulative_at
                ):
                    rate = (total_cpu - self._last_cumulative_cpu) / (now - self._last_cumulative_at)
                    self._cumulative_peak_cores = (
                        rate if self._cumulative_peak_cores is None else max(self._cumulative_peak_cores, rate)
                    )
                self._last_cumulative_cpu = total_cpu
                self._last_cumulative_at = now
                self._cumulative_cpu = (
                    total_cpu if self._cumulative_cpu is None else max(self._cumulative_cpu, total_cpu)
                )
            if peak_memory is not None:
                peak = int(peak_memory)
                self._peak_memory = peak if self._peak_memory is None else max(self._peak_memory, peak)
        return value

    def result(self) -> StepResources:
        """Aggregated usage of the session so far (unknown fields stay ``None``)."""
        with self._lock:
            total = self._total
            cpu_seconds = self._cumulative_cpu if self._cumulative_cpu is not None else total.cpu_seconds
            peaks = _known(total.cpu_peak_cores, self._cumulative_peak_cores)
            memory_peaks = [v for v in (total.memory_peak_bytes, self._peak_memory) if v is not None]
            return StepResources(
                cpu_seconds=cpu_seconds,
                cpu_peak_cores=max(peaks) if peaks else None,
                memory_avg_bytes=total.memory_avg_bytes,
                memory_peak_bytes=max(memory_peaks) if memory_peaks else None,
                memory_samples=total.memory_samples,
            )

    def start(self) -> None:
        """Start background sampling.

        Raises:
            RuntimeError: no thread can be started."""
        self._thread = threading.Thread(target=self._run, name="step-resources", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.wait(self._interval):
            self.sample()

    def signal_stop(self) -> None:
        """Take no further samples; does not wait."""
        self._stop.set()

    def stop(self) -> StepResources:
        """Stop sampling and return the aggregated resources."""
        self.signal_stop()
        if self._thread is not None:
            self._thread.join(timeout=STOP_JOIN_S)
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


class PodMetricsReader(Protocol):
    """What :class:`KubernetesPodMetricsSource` needs of the cluster port."""

    def pod_metrics(self, name: str) -> dict[str, Any] | None:
        """The ``PodMetrics`` object of pod ``name``; ``None`` when unavailable."""
        ...


class KubernetesPodMetricsSource:
    """Usage of the container ``container`` of a pod from ``pods.metrics.k8s.io``."""

    def __init__(self, reader: PodMetricsReader, container: str) -> None:
        self._reader = reader
        self._container = container

    def sample(self, pod_name: str) -> ResourceSample | None:
        """One sample; ``None`` when the API has none for this pod and container."""
        data = self._reader.pod_metrics(pod_name) or {}
        for container in data.get("containers") or []:
            if container.get("name") == self._container:
                usage = container.get("usage") or {}
                return ResourceSample(parse_cpu_cores(usage.get("cpu")), parse_memory_bytes(usage.get("memory")))
        return None


def parse_memory_peak(text: str | None) -> int | None:
    """Peak memory in bytes from a cgroup v2 ``memory.peak`` text, or ``None`` when absent/invalid."""
    if not text:
        return None
    value = text.strip()
    if not value or "\n" in value:
        return None
    try:
        number = int(value)
    except ValueError:
        return None
    return number if number >= 0 else None


class PodCgroupReader(Protocol):
    """What :class:`CgroupMetricsSource` needs of the cluster port."""

    def pod_cgroup(self, name: str) -> Mapping[str, str] | None:
        """Raw ``cpu.stat`` and ``memory.peak`` texts of pod ``name`` (unreadable ones omitted)."""
        ...


class CgroupMetricsSource:
    """CPU seconds and peak memory of a pod from its cgroup v2 ``cpu.stat`` and ``memory.peak`` files.

    ``cpu.stat``'s ``usage_usec`` is cumulative since the container started and ``memory.peak`` is its
    high-water mark, so a short spike before an OOM kill is retained even when no sample lands inside it."""

    def __init__(self, reader: PodCgroupReader) -> None:
        self._reader = reader

    def sample(self, pod_name: str) -> ResourceSample | None:
        """One cgroup sample; ``None`` when neither file is available or valid."""
        data = self._reader.pod_cgroup(pod_name) or {}
        cpu = parse_cpu_stat(data.get("cpu.stat"))
        peak = parse_memory_peak(data.get("memory.peak"))
        if cpu is None and peak is None:
            return None
        return ResourceSample(cpu_seconds=cpu, memory_peak_bytes=peak)


class CompositeMetricsSource:
    """Merges the known fields of several sources of the same pod; a failing source is ignored."""

    def __init__(self, *sources: MetricsSource) -> None:
        self._sources = sources

    def sample(self, pod_name: str) -> ResourceSample | None:
        """One merged sample, or ``None`` when no source had a valid value."""
        merged: dict[str, Any] = {}
        for source in self._sources:
            try:
                sample = source.sample(pod_name)
            except Exception:  # noqa: BLE001 - one source failing must not lose the other's sample
                _logger.debug("pod resource source failed", exc_info=True)
                continue
            if sample is None:
                continue
            for key in ("cpu_cores", "memory_bytes", "cpu_seconds", "memory_peak_bytes"):
                value = getattr(sample, key)
                if value is not None and key not in merged:
                    merged[key] = value
        return ResourceSample(**merged) if merged else None
