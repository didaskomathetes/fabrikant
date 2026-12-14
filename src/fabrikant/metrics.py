"""KPI metrics: minimal counter/gauge/histogram registry + Prometheus export.

Factory KPIs (docs/roadmap.md, Factory KPIs) need an export point.
Deliberately minimal (stdlib, no prometheus_client dependency): counters,
gauges and histograms with label dimensions; `render()` returns Prometheus
text format, scrapable via `GET /api/metrics` (control plane).
See `docs/metrics.md` for the metric catalogue.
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


class _Series:
    """Shared validation/labels/lock for counter, gauge and histogram."""

    def __init__(self, name: str, help: str, labels: list[str]):
        # `register()` is public: invalid names, label schemas or
        # HELP texts with newlines would make the entire text export
        # invalid. All inputs are therefore validated here (at the only
        # construction point), not only when rendering.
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
        self.name = name
        self.help = help
        self.labels = list(labels)
        self._lock = threading.Lock()

    def _key(self, labels: dict[str, str]) -> tuple[str, ...]:
        """Label combination as a stable key (missing labels → "")."""
        return tuple(str(labels.get(name, "")) for name in self.labels)

    def _label_str(self, key: tuple[str, ...], extra: tuple[str, str] | None = None) -> str:
        pairs = [f'{label}="{_escape_label_value(value)}"' for label, value in zip(self.labels, key, strict=True)]
        if extra is not None:
            pairs.append(f'{extra[0]}="{_escape_label_value(extra[1])}"')
        return "{" + ",".join(pairs) + "}" if pairs else "{}"

    def render(self) -> str:
        """This series as Prometheus text format (implemented by each subclass)."""
        raise NotImplementedError

    def _header(self, kind: str) -> list[str]:
        return [f"# HELP {self.name} {self.help.replace(chr(92), chr(92) * 2)}", f"# TYPE {self.name} {kind}"]


class Counter(_Series):
    """Monotonically increasing counter with label dimensions.

    `labels` are the allowed label names (order = output order).
    Thread-safe (one lock per counter). Unknown/missing labels are treated
    as empty strings (stable time-series keys).
    """

    def __init__(self, name: str, help: str, labels: list[str]):
        super().__init__(name, help, labels)
        self._values: dict[tuple[str, ...], float] = {}

    def inc(self, amount: float = 1.0, **labels: str) -> None:
        """Increases the counter by `amount` for the label combination.

        Prometheus counters are monotonic and finite: negative, NaN or
        infinite `amount` values are rejected with `ValueError`.
        """
        if not math.isfinite(amount) or amount < 0:
            raise ValueError(t("metrics.counter_amount_must_be_finite", v1=self.name, amount=amount))
        key = self._key(labels)
        with self._lock:
            self._values[key] = self._values.get(key, 0.0) + amount

    def value(self, **labels: str) -> float:
        """Current value of a label combination (0.0 if never incremented)."""
        key = self._key(labels)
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


class Gauge(_Series):
    """A value that goes up and down (e.g. currently active agent sessions)."""

    def __init__(self, name: str, help: str, labels: list[str]):
        super().__init__(name, help, labels)
        self._values: dict[tuple[str, ...], float] = {}

    def _checked(self, amount: float) -> float:
        if not math.isfinite(amount):
            raise ValueError(f"Gauge {self.name}: amount must be finite, got {amount!r}")
        return amount

    def set(self, value: float, **labels: str) -> None:
        """Set the gauge to `value` for the label combination."""
        value = self._checked(value)
        with self._lock:
            self._values[self._key(labels)] = value

    def inc(self, amount: float = 1.0, **labels: str) -> None:
        """Increase the gauge by `amount` (finite; may be negative)."""
        amount = self._checked(amount)
        with self._lock:
            key = self._key(labels)
            self._values[key] = self._values.get(key, 0.0) + amount

    def dec(self, amount: float = 1.0, **labels: str) -> None:
        """Decrease the gauge by `amount` (finite; may be negative)."""
        self.inc(-self._checked(amount), **labels)

    def value(self, **labels: str) -> float:
        """Current value of a label combination (0.0 if never set)."""
        with self._lock:
            return self._values.get(self._key(labels), 0.0)

    def render(self) -> str:
        """This gauge as Prometheus text format (HELP/TYPE + samples)."""
        with self._lock:
            items = sorted(self._values.items())
        return render_samples(self.name, self.help, "gauge", self.labels, items)


class Histogram(_Series):
    """Observations bucketed by upper bounds (`le`), plus `_sum`/`_count`.

    `buckets` must be non-empty, finite, positive and strictly increasing.
    """

    def __init__(self, name: str, help: str, labels: list[str], buckets: list[float] | tuple[float, ...]):
        if "le" in labels:  # would collide with the bucket upper-bound label in the export
            raise ValueError(f"Histogram {name}: label 'le' is reserved for bucket bounds")
        super().__init__(name, help, labels)
        bounds = [float(b) for b in buckets]
        if (
            not bounds
            or any(not math.isfinite(b) or b <= 0 for b in bounds)
            or any(b2 <= b1 for b1, b2 in zip(bounds, bounds[1:], strict=False))
        ):
            raise ValueError(f"Histogram {name}: buckets must be positive, finite and strictly increasing")
        self.buckets = bounds
        # key -> [per-bucket counts (len(bounds)), sum, count]
        self._values: dict[tuple[str, ...], list[float]] = {}

    def observe(self, amount: float, **labels: str) -> None:
        """Record one observation (finite, >= 0) for the label combination."""
        if not math.isfinite(amount) or amount < 0:
            raise ValueError(f"Histogram {self.name}: amount must be finite and >= 0, got {amount!r}")
        with self._lock:
            entry = self._values.setdefault(self._key(labels), [0.0] * len(self.buckets) + [0.0, 0.0])
            for i, bound in enumerate(self.buckets):
                if amount <= bound:
                    entry[i] += 1.0
                    break
            entry[-2] += amount
            entry[-1] += 1.0

    def count(self, **labels: str) -> float:
        """Number of observations for the label combination (0.0 if none)."""
        with self._lock:
            entry = self._values.get(self._key(labels))
            return entry[-1] if entry else 0.0

    def sum(self, **labels: str) -> float:
        """Sum of observed amounts for the label combination (0.0 if none)."""
        with self._lock:
            entry = self._values.get(self._key(labels))
            return entry[-2] if entry else 0.0

    def bucket_count(self, bound: float, **labels: str) -> float:
        """Cumulative count at or below `bound` (0.0 if none / unknown bound)."""
        if bound not in self.buckets:
            return 0.0
        with self._lock:
            entry = self._values.get(self._key(labels))
            return sum(entry[: self.buckets.index(bound) + 1]) if entry else 0.0

    def render(self) -> str:
        """This histogram as Prometheus text format (`_bucket{le}`/`_sum`/`_count`)."""
        with self._lock:
            items = sorted((key, list(entry)) for key, entry in self._values.items())
        lines = self._header("histogram")
        for key, entry in items:
            cumulative = 0.0
            for bound, per_bucket in zip(self.buckets, entry[:-2], strict=True):
                cumulative += per_bucket
                lines.append(f"{self.name}_bucket{self._label_str(key, ('le', repr(bound)))} {cumulative}")
            total = entry[-1]
            lines.append(f"{self.name}_bucket{self._label_str(key, ('le', '+Inf'))} {total}")
            lines.append(f"{self.name}_sum{self._label_str(key)} {entry[-2]}")
            lines.append(f"{self.name}_count{self._label_str(key)} {total}")
        return "\n".join(lines)


_counters: list[Counter] = []
_gauges: list[Gauge] = []
_histograms: list[Histogram] = []
_counters_guard = threading.Lock()


def _register(series: _Series, bucket: list) -> _Series:
    with _counters_guard:
        names = [c.name for c in _counters] + [g.name for g in _gauges] + [h.name for h in _histograms]
        if series.name in names:
            raise ValueError(t("metrics.counter_is_already_registered", v1=series.name))
        bucket.append(series)
    return series


def register(counter: Counter) -> Counter:
    """Registers a counter for the global export (`render()`).

    Duplicate registration of the same name is rejected with `ValueError`:
    it would produce duplicate HELP/TYPE blocks and samples in the export.
    """
    return _register(counter, _counters)  # type: ignore[return-value]


def register_gauge(gauge: Gauge) -> Gauge:
    """Registers a gauge for the global export (`render()`); duplicates are rejected."""
    return _register(gauge, _gauges)  # type: ignore[return-value]


def register_histogram(histogram: Histogram) -> Histogram:
    """Registers a histogram for the global export (`render()`); duplicates are rejected."""
    return _register(histogram, _histograms)  # type: ignore[return-value]


def render() -> str:
    """All registered series as Prometheus text format (one file)."""
    with _counters_guard:
        series: list[_Series] = [*_counters, *_gauges, *_histograms]
    if not series:
        return "\n"
    return "\n".join(s.render() for s in series) + "\n"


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

# Per-step, agent-backend and egress metrics (ADR 0088, docs/metrics.md).
# Label values are bounded sets (step types, outcomes, backends; egress hosts
# capped per profile in `egress.record_egress_metrics`) — no run ids, prompts
# or other unbounded data.
STEP_DURATION_BUCKETS: tuple[float, ...] = (
    0.1,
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
    900.0,
    1800.0,
    3600.0,
)
TTFT_BUCKETS: tuple[float, ...] = (0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 120.0, 300.0, 600.0, 1800.0)

FABRIKANT_STEP_DURATION_SECONDS = register_histogram(
    Histogram(
        "fabrikant_step_duration_seconds",
        "Step execution duration in seconds by step type and final status",
        ["type", "status"],
        list(STEP_DURATION_BUCKETS),
    )
)
FABRIKANT_AGENT_SESSIONS_ACTIVE = register_gauge(
    Gauge("fabrikant_agent_sessions_active", "Agent-backend sessions currently running", ["backend"])
)
FABRIKANT_AGENT_ATTEMPTS_TOTAL = register(
    Counter("fabrikant_agent_attempts_total", "Agent-backend attempts by backend and outcome", ["backend", "outcome"])
)
FABRIKANT_AGENT_TOKENS_TOTAL = register(
    Counter("fabrikant_agent_tokens_total", "Agent tokens consumed by backend and direction", ["backend", "direction"])
)
FABRIKANT_AGENT_TOOL_CALLS_TOTAL = register(
    Counter("fabrikant_agent_tool_calls_total", "Live agent tool calls by backend and tool", ["backend", "tool"])
)
FABRIKANT_AGENT_TIME_TO_FIRST_TOKEN_SECONDS = register_histogram(
    Histogram(
        "fabrikant_agent_time_to_first_token_seconds",
        "Seconds from prompt send to first text, tool call or output token, by backend",
        ["backend"],
        list(TTFT_BUCKETS),
    )
)
FABRIKANT_EGRESS_REQUESTS_TOTAL = register(
    Counter(
        "fabrikant_egress_requests_total",
        "Egress proxy requests by profile, host and outcome (allowed/denied)",
        ["profile", "host", "outcome"],
    )
)
