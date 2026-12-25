"""KPI metrics: minimal counter registry + Prometheus text export.

Factory KPIs (docs/roadmap.md, Factory KPIs) need an export point.
Deliberately minimal (stdlib, no prometheus_client dependency): counters with
label dimensions; `render()` returns Prometheus text format, scrapable via
`GET /api/metrics` (control plane).
"""

from __future__ import annotations

import math
import re
import threading
from collections.abc import Iterable

from .i18n import t

# Prometheus metric name: [a-zA-Z_:][a-zA-Z0-9_:]* (OpenMetrics exposition).
# Invalid names would make the entire text export invalid.
# `\Z` (not `$`): in Python `$` also matches before a trailing
# newline — "valid\n" would otherwise pass the check.
_METRIC_NAME_RE = re.compile(r"[a-zA-Z_:][a-zA-Z0-9_:]*\Z")

# Prometheus label name: [a-zA-Z_][a-zA-Z0-9_]* (no ':' unlike the metric name).
# Invalid or duplicate label names produce invalid or ambiguous
# samples in the export.
_LABEL_NAME_RE = re.compile(r"[a-zA-Z_][a-zA-Z0-9_]*\Z")


def _validate_metric(name: str, help: str, labels: list[str]) -> None:
    """Reject metric definitions that would invalidate the whole text export.

    Shared by :class:`Counter` and :class:`Histogram`: invalid names, label
    schemas or HELP texts with newlines make the entire export invalid, so
    they are rejected at construction (the only construction point).
    """
    if not _METRIC_NAME_RE.match(name):
        raise ValueError(t("metrics.counter_name_is_not_a", name=name))
    if "\n" in help:
        raise ValueError(t("metrics.help_text_of_must_not", name=name))
    seen: set[str] = set()
    for label in labels:
        if not _LABEL_NAME_RE.match(label):
            raise ValueError(t("metrics.counter_label_name_is_not", name=name, label=label))
        if label in seen:
            raise ValueError(t("metrics.counter_label_name_is_duplicated", name=name, label=label))
        seen.add(label)


def _escape_label_value(value: str) -> str:
    """Escape a label value for the Prometheus text format.

    The exposition format allows only backslash,
    quotes and newlines in label values in escaped form; anything else
    produces invalid samples.
    Order matters: first backslash, then quotes,
    then newline.
    """
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def render_samples(
    name: str, help: str, kind: str, label_names: list[str], items: Iterable[tuple[tuple[str, ...], float]]
) -> str:
    """One metric family (HELP/TYPE + samples) in Prometheus text format.

    HELP is escaped per the exposition format (backslash → ``\\\\``); raw backslashes would corrupt the
    line syntactically. Label values are escaped as well."""
    help_text = help.replace("\\", "\\\\")
    lines = [f"# HELP {name} {help_text}", f"# TYPE {name} {kind}"]
    for key, val in items:
        label_str = ",".join(
            f'{label}="{_escape_label_value(value)}"' for label, value in zip(label_names, key, strict=True)
        )
        lines.append(f"{name}{{{label_str}}} {val}")
    return "\n".join(lines)


class Counter:
    """Monotonically increasing counter with label dimensions.

    `labels` are the allowed label names (order = output order).
    Thread-safe (one lock per counter). Unknown/missing labels are treated
    as empty strings (stable time-series keys).
    """

    def __init__(self, name: str, help: str, labels: list[str]):
        _validate_metric(name, help, labels)
        self.name = name
        self.help = help
        self.labels = list(labels)
        self._lock = threading.Lock()
        self._values: dict[tuple[str, ...], float] = {}

    def inc(self, amount: float = 1.0, **labels: str) -> None:
        """Increases the counter by `amount` for the label combination.

        Prometheus counters are monotonic and finite: negative, NaN or
        infinite `amount` values are rejected with `ValueError`.
        """
        if not math.isfinite(amount) or amount < 0:
            raise ValueError(t("metrics.counter_amount_must_be_finite", v1=self.name, amount=amount))
        key = tuple(str(labels.get(name, "")) for name in self.labels)
        with self._lock:
            self._values[key] = self._values.get(key, 0.0) + amount

    def value(self, **labels: str) -> float:
        """Current value of a label combination (0.0 if never incremented)."""
        key = tuple(str(labels.get(name, "")) for name in self.labels)
        with self._lock:
            return self._values.get(key, 0.0)

    def render(self) -> str:
        """This counter as Prometheus text format (HELP/TYPE + samples).

        The HELP text is escaped per the exposition format (backslash →
        `\\`); raw backslashes would otherwise syntactically
        damage the line.
        """
        with self._lock:
            items = sorted(self._values.items())
        return render_samples(self.name, self.help, "counter", self.labels, items)


#: Default histogram buckets (seconds): fine-grained below a minute, coarse
#: above — step durations range from sub-second shell calls to 30-minute agent steps.
DEFAULT_HISTOGRAM_BUCKETS: tuple[float, ...] = (
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.5,
    5.0,
    10.0,
    30.0,
    60.0,
    120.0,
    300.0,
    600.0,
    1800.0,
)


class Histogram:
    """Histogram with label dimensions (Prometheus ``_bucket``/``_sum``/``_count``).

    `buckets` are the upper bounds (seconds) in strictly increasing order;
    an implicit ``+Inf`` bucket always exists. Thread-safe (one lock per
    histogram). Unknown/missing labels are treated as empty strings, like
    :class:`Counter`.
    """

    def __init__(self, name: str, help: str, labels: list[str], buckets: tuple[float, ...] = DEFAULT_HISTOGRAM_BUCKETS):
        _validate_metric(name, help, labels)
        if not buckets or any(not math.isfinite(b) or b <= 0 for b in buckets) or list(buckets) != sorted(set(buckets)):
            raise ValueError(t("metrics.histogram_buckets_must_be_positive", name=name))
        self.name = name
        self.help = help
        self.labels = list(labels)
        self.buckets = tuple(buckets)
        self._lock = threading.Lock()
        # key -> [per-bucket counts (non-cumulative), sum, count]
        self._values: dict[tuple[str, ...], tuple[list[int], float, int]] = {}

    def observe(self, value: float, **labels: str) -> None:
        """Records one observation of `value` for the label combination.

        Negative, NaN or infinite values are rejected with `ValueError`:
        they would corrupt the exported ``_sum``/bucket counts.
        """
        if not math.isfinite(value) or value < 0:
            raise ValueError(t("metrics.histogram_value_must_be_finite", name=self.name, value=value))
        key = tuple(str(labels.get(name, "")) for name in self.labels)
        with self._lock:
            entry = self._values.get(key)
            if entry is None:
                entry = ([0] * len(self.buckets), 0.0, 0)
                self._values[key] = entry
            counts, total, count = entry
            for i, bound in enumerate(self.buckets):
                if value <= bound:
                    counts[i] += 1
                    break
            self._values[key] = (counts, total + value, count + 1)

    def merge(self, other: Histogram) -> None:
        """Adds `other`'s bucket counts, sums and counts into this histogram (per label combination).

        Both must describe the same family (name, help, labels, buckets), else `ValueError`.
        `other` is snapshotted under its own lock before this one is taken, so merging two
        histograms concurrently in opposite directions (or a histogram into itself) cannot deadlock.
        """
        if (other.name, other.help, other.labels, other.buckets) != (self.name, self.help, self.labels, self.buckets):
            raise ValueError(t("metrics.histogram_merge_mismatch", name=self.name, other=other.name))
        with other._lock:
            snapshot = [(key, list(counts), total, count) for key, (counts, total, count) in other._values.items()]
        with self._lock:
            for key, counts, total, count in snapshot:
                mine, my_total, my_count = self._values.get(key, ([0] * len(self.buckets), 0.0, 0))
                merged = [a + b for a, b in zip(mine, counts, strict=True)]
                self._values[key] = (merged, my_total + total, my_count + count)

    def render(self) -> str:
        """This histogram as Prometheus text format (HELP/TYPE + bucket/sum/count samples)."""
        with self._lock:
            # Copy the per-bucket lists: `observe` mutates them in place, so sharing them
            # would let a concurrent observation skew buckets against `_count` in this render.
            items = sorted((key, (list(counts), total, count)) for key, (counts, total, count) in self._values.items())
        help_text = self.help.replace("\\", "\\\\")
        lines = [f"# HELP {self.name} {help_text}", f"# TYPE {self.name} histogram"]
        for key, (counts, total, count) in items:
            base = ",".join(
                f'{label}="{_escape_label_value(value)}"' for label, value in zip(self.labels, key, strict=True)
            )
            prefix = f"{base}," if base else ""
            cumulative = 0
            for bound, n in zip(self.buckets, counts, strict=True):
                cumulative += n
                lines.append(f'{self.name}_bucket{{{prefix}le="{bound}"}} {cumulative}')
            lines.append(f'{self.name}_bucket{{{prefix}le="+Inf"}} {count}')
            lines.append(f"{self.name}_sum{{{base}}} {total}")
            lines.append(f"{self.name}_count{{{base}}} {count}")
        return "\n".join(lines)


class Gauge:
    """Gauge with label dimensions (Prometheus ``gauge``); latest value per label combination.

    Thread-safe like :class:`Counter`. Invalid (non-finite) values are rejected with ``ValueError``.
    """

    def __init__(self, name: str, help: str, labels: list[str]):
        _validate_metric(name, help, labels)
        self.name = name
        self.help = help
        self.labels = list(labels)
        self._lock = threading.Lock()
        self._values: dict[tuple[str, ...], float] = {}

    def set(self, value: float, **labels: str) -> None:
        """Set the gauge for the label combination; non-finite values are rejected."""
        if not math.isfinite(value):
            raise ValueError(t("metrics.counter_amount_must_be_finite", v1=self.name, amount=value))
        key = tuple(str(labels.get(name, "")) for name in self.labels)
        with self._lock:
            self._values[key] = value

    def value(self, **labels: str) -> float | None:
        """Current value of a label combination, or ``None`` when never set."""
        key = tuple(str(labels.get(name, "")) for name in self.labels)
        with self._lock:
            return self._values.get(key)

    def remove(self, **labels: str) -> None:
        """Remove a label combination's series (for example when a step finishes)."""
        key = tuple(str(labels.get(name, "")) for name in self.labels)
        with self._lock:
            self._values.pop(key, None)

    def render(self) -> str:
        """This gauge as Prometheus text format (HELP/TYPE + samples)."""
        with self._lock:
            items = sorted(self._values.items())
        return render_samples(self.name, self.help, "gauge", self.labels, items)


_counters: list[Counter] = []
_histograms: list[Histogram] = []
_gauges: list[Gauge] = []
_counters_guard = threading.Lock()
_DUPLICATE_METRIC_KEY = "metrics.counter_is_already_registered"


def register(counter: Counter) -> Counter:
    """Registers a counter for the global export (`render()`).

    Duplicate registration of the same name is rejected with `ValueError`:
    it would produce duplicate HELP/TYPE blocks and samples in the export.
    """
    with _counters_guard:
        if any(c.name == counter.name for c in _counters) or any(h.name == counter.name for h in _histograms):
            raise ValueError(t(_DUPLICATE_METRIC_KEY, v1=counter.name))
        _counters.append(counter)
    return counter


def register_gauge(gauge: Gauge) -> Gauge:
    """Registers a gauge for the global export (`render()`); duplicate names are rejected like counters."""
    with _counters_guard:
        if (
            any(g.name == gauge.name for g in _gauges)
            or any(c.name == gauge.name for c in _counters)
            or any(h.name == gauge.name for h in _histograms)
        ):
            raise ValueError(t(_DUPLICATE_METRIC_KEY, v1=gauge.name))
        _gauges.append(gauge)
    return gauge


def register_histogram(histogram: Histogram) -> Histogram:
    """Registers a histogram for the global export (`render()`); duplicate names are rejected like counters."""
    with _counters_guard:
        if (
            any(h.name == histogram.name for h in _histograms)
            or any(c.name == histogram.name for c in _counters)
            or any(g.name == histogram.name for g in _gauges)
        ):
            raise ValueError(t(_DUPLICATE_METRIC_KEY, v1=histogram.name))
        _histograms.append(histogram)
    return histogram


def render() -> str:
    """All registered counters and histograms as Prometheus text format (one file)."""
    with _counters_guard:
        cs = list(_counters)
        hs = list(_histograms)
        gs = list(_gauges)
    return "\n".join([c.render() for c in cs] + [h.render() for h in hs] + [g.render() for g in gs]) + "\n"


# KPIs (docs/roadmap.md, Factory KPIs). Each counter is registered where the
# feature lives and incremented at the actual event — the export is
# thereby never empty and reflects the production state.
#
# Reaped runs: the scheduler dead-man's switch (scheduler._check_stale_runs)
# marks overdue 'running' runs as error. This is the current
# production reaping; the full reaper KPI `fabrikant_reaped_jobs_total`
# (labels: tier, reason) follows with the reaper implementation (issue 21).
FABRIKANT_REAPED_RUNS_TOTAL = register(
    Counter(
        "fabrikant_reaped_runs_total", "Runs reaped by the Dead-Man's-Switch (stale runs marked as error)", ["reason"]
    )
)

# Live agent-backend metrics (profile what is slow/flaky per backend+model).
# Unlike the store-derived KPI gauges in `kpis.py` these are process counters:
# they start at zero on restart and count only what this process observed.
# Tool-call and time-to-first-token data are not persisted on the run record,
# so they cannot be derived from the run store after the fact.
AGENT_TOOL_CALLS_TOTAL = register(
    Counter(
        "fabrikant_agent_tool_calls_total", "Agent tool calls by backend, model and tool", ["backend", "model", "tool"]
    )
)
AGENT_TIME_TO_FIRST_TOKEN_SECONDS = register_histogram(
    Histogram(
        "fabrikant_agent_time_to_first_token_seconds",
        "Seconds from agent session start until first model output (text or tool call)",
        ["backend", "model"],
        buckets=(0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 120.0, 300.0),
    )
)


# Observability events by kind and level (ADR 0091 stage 3): a live counter derived from the event
# stream by `observability_live.MetricsSink`, not incremented by hand.
FABRIKANT_EVENTS_TOTAL = register(
    Counter("fabrikant_events_total", "Observability events emitted, by kind and level", ["kind", "level"])
)


# Live step-progress series (ADR 0088, issue #673): updated from `step.progress` events through the
# observability pipeline, never by hand. Unknown CPU is not exported (no sample for that label set).
STEP_LAST_OUTPUT_AGE_SECONDS = register_gauge(
    Gauge(
        "fabrikant_step_last_output_age_seconds",
        "Seconds since the last stdout/stderr output of a running shell step",
        ["project", "run_id", "step"],
    )
)
STEP_CPU_RATE = register_gauge(
    Gauge(
        "fabrikant_step_cpu_rate",
        "CPU seconds per wall second of a running shell step (unknown CPU is absent)",
        ["project", "run_id", "step"],
    )
)


def record_agent_tool_call(backend: str, model: str, tool: str) -> None:
    """Count one agent tool call; metrics must never fail the step that emits them."""
    AGENT_TOOL_CALLS_TOTAL.inc(backend=backend, model=model, tool=tool or "tool")


def observe_agent_time_to_first_token(backend: str, model: str, seconds: float) -> None:
    """Observe one time-to-first-token sample; invalid values (clock jumps) are dropped, never raised."""
    if math.isfinite(seconds) and seconds >= 0:
        AGENT_TIME_TO_FIRST_TOKEN_SECONDS.observe(seconds, backend=backend, model=model)
