"""Live side of the observability pipeline (ADR 0091 stage 3): sinks and consumers of the event stream.

- :class:`MetricsSink` — Prometheus live counters derived from the stream (``fabrikant_events_total``
  by kind and level; the per-step metric families of #540/#284 render from the same stream there).
- :class:`AlertTailSink` — bounded tail of the warning/error events (newest last).
- :class:`LiveRunView` — bounded per-run tail of recent events for the live run view.
- :class:`KillSwitch` — the orchestrator kill-switch (decision 5): trusted signals only, a missing
  sample counts as a breach, hysteresis on trip and re-arm, a defined consequence, every decision
  audited. :class:`OrchestratorKillSwitch` wires it into the scheduler (``FABRIKANT_KILL_SWITCH``):
  each tick it samples the error rate of the alert tail as the trusted ``scheduler`` source and the
  scheduler holds back new runs while it is tripped.

All of them only ever see redacted events (they are pipeline sinks), so they need no redaction of
their own. :func:`live_sinks` returns the process-wide instances to register on a run's pipeline;
:data:`PROCESS_PIPELINE` feeds warning/error process-log records into the same sinks
(:mod:`fabrikant.logsetup`). The control plane reads them at ``/api/observability/*``.

Kill-switch samples travel on a shared, dedicated pipeline (:data:`KILL_SWITCH_PIPELINE`) separate
from the alert/metrics stream: :class:`OrchestratorKillSwitch` and other trusted signal sources emit
``killswitch.sample`` events through :func:`emit_kill_switch_sample`, and every consuming switch is a
sink of that pipeline. :data:`KILL_SWITCH_TRUSTED_SOURCES` holds the default trusted set and
:func:`register_kill_switch_source` adds another trusted source process-wide. Keeping sample traffic
off the run/process stream prevents the sample events from feeding the alert tail and error counter
that the switch samples (a producer/consumer feedback loop).
"""

from __future__ import annotations

import logging
import math
import threading
from collections import OrderedDict, deque
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from .config import KILL_SWITCH_ENV
from .metrics import (
    FABRIKANT_EVENTS_TOTAL,
    STEP_CPU_RATE,
    STEP_LAST_OUTPUT_AGE_SECONDS,
    Counter,
    Gauge,
)
from .observability import Event, EventPipeline, EventSink, Level
from .secrets import redact_cached
from .step_progress import STEP_PROGRESS_KIND

_logger = logging.getLogger(__name__)

#: Event levels that enter the alert tail.
ALERT_LEVELS = frozenset({Level.WARNING, Level.ERROR})
#: Default bound of the alert tail (events).
ALERT_TAIL_SIZE = 200
#: Default bound of the live run view: events per run, and runs kept.
LIVE_EVENTS_PER_RUN = 100
LIVE_RUNS = 50
#: Event kind of one kill-switch signal sample (attributes: ``signal``, ``source``, ``healthy``).
KILL_SWITCH_SAMPLE_KIND = "killswitch.sample"
#: The orchestrator's own (trusted) kill-switch signal: error events in the alert tail per tick.
SCHEDULER_SOURCE = "scheduler"
ERROR_RATE_SIGNAL = "error_events"
#: A scheduler tick with more error events than this is an unhealthy sample.
KILL_SWITCH_MAX_ERRORS = 10
#: Hysteresis of the orchestrator kill-switch, in scheduler ticks (~2 s each).
KILL_SWITCH_TRIP_TICKS = 3
KILL_SWITCH_REARM_TICKS = 30
#: ``FABRIKANT_KILL_SWITCH`` value that disables the orchestrator kill-switch (the default).
KILL_SWITCH_OFF = "off"
#: Bound of the kill-switch audit trail (decisions kept, oldest dropped first).
KILL_SWITCH_AUDIT_SIZE = 200
#: Default trusted sources of the shared kill-switch sample pipeline. Other components trust themselves
#: with :func:`register_kill_switch_source`.
KILL_SWITCH_TRUSTED_SOURCES: frozenset[str] = frozenset({SCHEDULER_SOURCE})
_registered_kill_switch_sources: set[str] = set()


def kill_switch_trusted_sources() -> frozenset[str]:
    """All sources currently trusted by the shared kill-switch sample pipeline."""
    return frozenset(KILL_SWITCH_TRUSTED_SOURCES | _registered_kill_switch_sources)


class MetricsSink:
    """Counts every event by kind and level on a Prometheus counter (process-lifetime, live)."""

    def __init__(self, counter: Counter = FABRIKANT_EVENTS_TOTAL):
        self._counter = counter

    def handle(self, event: Event) -> None:
        """Increment the counter for the event's kind and level."""
        self._counter.inc(kind=event.kind, level=event.level.value)


class StepProgressSink:
    """Live step-progress series derived from ``step.progress`` events (ADR 0088, issue #673).

    Updates the per-step last-output-age and CPU-rate gauges; other event kinds are ignored. An unknown
    value (e.g. a runner without a CPU source) removes that series, never recorded as zero. A final
    event with ``finished: true`` removes both series of the step.
    """

    def __init__(
        self,
        output_age: Gauge = STEP_LAST_OUTPUT_AGE_SECONDS,
        cpu_rate: Gauge = STEP_CPU_RATE,
    ):
        self._output_age = output_age
        self._cpu_rate = cpu_rate

    def handle(self, event: Event) -> None:
        """Apply one ``step.progress`` sample to the live gauges."""
        if event.kind != STEP_PROGRESS_KIND:
            return
        labels = {
            "project": event.correlation.project,
            "run_id": event.correlation.run_id,
            "step": event.correlation.step,
        }
        if event.attributes.get("finished"):
            self._output_age.remove(**labels)
            self._cpu_rate.remove(**labels)
            return
        self._apply(self._output_age, event.attributes.get("last_output_age_s"), labels)
        self._apply(self._cpu_rate, event.attributes.get("cpu_rate"), labels)

    @staticmethod
    def _apply(gauge: Gauge, raw: Any, labels: dict[str, str]) -> None:
        value = (
            float(raw)
            if isinstance(raw, int | float) and not isinstance(raw, bool) and math.isfinite(raw) and raw >= 0
            else None
        )
        if value is None:
            gauge.remove(**labels)
        else:
            gauge.set(value, **labels)


class AlertTailSink:
    """Keeps the newest warning/error events (bounded); :meth:`tail` reads them as JSON dicts."""

    def __init__(self, size: int = ALERT_TAIL_SIZE):
        self._events: deque[Event] = deque(maxlen=size)
        self._lock = threading.Lock()
        #: Error events seen since start (monotonic; not bounded by the tail size).
        self.errors_seen = 0

    def handle(self, event: Event) -> None:
        """Append warning/error events; other levels are not alerts."""
        if event.level in ALERT_LEVELS:
            with self._lock:
                self._events.append(event)
                if event.level is Level.ERROR:
                    self.errors_seen += 1

    def tail(self, limit: int | None = None) -> list[dict[str, Any]]:
        """The newest ``limit`` alerts (all if None), oldest first."""
        with self._lock:
            events = list(self._events)
        if limit is not None:
            events = events[-limit:] if limit > 0 else []
        return [e.to_dict() for e in events]


class LiveRunView:
    """Per-run tail of recent events (bounded per run and in the number of runs, LRU)."""

    def __init__(self, per_run: int = LIVE_EVENTS_PER_RUN, runs: int = LIVE_RUNS):
        self._per_run = per_run
        self._runs_cap = runs
        self._runs: OrderedDict[str, deque[Event]] = OrderedDict()
        self._lock = threading.Lock()

    def handle(self, event: Event) -> None:
        """Record an event of a run; events without a run id are not part of any run view."""
        run_id = event.correlation.run_id
        if not run_id:
            return
        with self._lock:
            events = self._runs.pop(run_id, None)
            if events is None:
                events = deque(maxlen=self._per_run)
            events.append(event)
            self._runs[run_id] = events
            while len(self._runs) > self._runs_cap:
                self._runs.popitem(last=False)

    def events(self, run_id: str) -> list[dict[str, Any]]:
        """The recent events of ``run_id`` (oldest first); empty for an unknown run."""
        with self._lock:
            events = list(self._runs.get(run_id, ()))
        return [e.to_dict() for e in events]


class Consequence(StrEnum):
    """What a tripped kill-switch does to the orchestrator."""

    PAUSE = "pause"
    STOP = "stop"


@dataclass(frozen=True)
class KillSwitchDecision:
    """One audited kill-switch decision (trip, re-arm, or an ignored untrusted sample)."""

    action: str
    reason: str
    signal: str = ""
    source: str = ""
    timestamp: datetime = field(default_factory=lambda: datetime.now(UTC))


@dataclass(frozen=True)
class KillSwitchPolicy:
    """Kill-switch configuration: ``trusted_sources`` is the allow-list of signal sources; the switch
    trips after ``trip_after`` consecutive breaches (unhealthy or missing intervals) and re-arms after
    ``reset_after`` consecutive healthy intervals."""

    trusted_sources: frozenset[str]
    trip_after: int = KILL_SWITCH_TRIP_TICKS
    reset_after: int = KILL_SWITCH_REARM_TICKS
    consequence: Consequence = Consequence.PAUSE

    def __post_init__(self) -> None:
        if self.trip_after < 1 or self.reset_after < 1:
            raise ValueError("kill-switch thresholds must be >= 1")


class KillSwitch:
    """Orchestrator kill-switch consuming ``killswitch.sample`` events (ADR 0091 decision 5).

    Only samples from a trusted source count (others are audited as ignored). Samples are aggregated
    per sampling interval: :meth:`tick` closes the interval with one observation, healthy only when every
    trusted source sampled and all its samples were healthy. A missing sample from any trusted source
    counts as a breach, so neither a silent signal nor a working producer can hide a failing one.
    ``on_trip`` receives the consequence when the switch trips.
    """

    def __init__(
        self,
        policy: KillSwitchPolicy,
        on_trip: Callable[[Consequence], None] | None = None,
        audit_size: int | None = None,
    ):
        self.policy = policy
        self._on_trip = on_trip
        self.tripped = False
        self.audit: deque[KillSwitchDecision] = deque(
            maxlen=KILL_SWITCH_AUDIT_SIZE if audit_size is None else audit_size
        )
        self._breaches = 0
        self._healthy = 0
        self._interval: dict[tuple[str, str], bool] = {}
        self._lock = threading.Lock()

    def trust_source(self, source: str) -> None:
        """Add ``source`` to the policy's trusted sources (used by process-wide source registration)."""
        with self._lock:
            if source not in self.policy.trusted_sources:
                self.policy = replace(self.policy, trusted_sources=self.policy.trusted_sources | {source})

    def handle(self, event: Event) -> None:
        """Record one sample event for the current interval; other kinds are ignored."""
        if event.kind != KILL_SWITCH_SAMPLE_KIND:
            return
        signal = str(event.attributes.get("signal", ""))
        source = str(event.attributes.get("source", ""))
        decision: KillSwitchDecision | None = None
        with self._lock:
            if source not in self.policy.trusted_sources:
                decision = self._record("ignored", "untrusted source", signal, source)
            else:
                key = (source, signal)
                healthy = event.attributes.get("healthy") is True
                self._interval[key] = self._interval.get(key, True) and healthy
        self._after(decision, None)

    def tick(self) -> None:
        """Close a sampling interval: aggregate its samples and check every trusted source sampled."""
        decision: KillSwitchDecision | None = None
        consequence: Consequence | None = None
        with self._lock:
            interval, self._interval = self._interval, {}
            decision, consequence = self._close_interval(interval)
        self._after(decision, consequence)

    def _close_interval(
        self, interval: dict[tuple[str, str], bool]
    ) -> tuple[KillSwitchDecision | None, Consequence | None]:
        missing = sorted(self.policy.trusted_sources - {source for source, _ in interval})
        if missing:
            return self._observe(False, "", missing[0], reason="missing sample")
        if not interval:
            return self._observe(False, "", "", reason="missing sample")
        unhealthy = sorted(key for key, healthy in interval.items() if not healthy)
        if unhealthy:
            source, signal = unhealthy[0]
            return self._observe(False, signal, source, reason="unhealthy sample")
        source, signal = sorted(interval)[0]
        return self._observe(True, signal, source)

    def _observe(
        self, healthy: bool, signal: str, source: str, reason: str = "unhealthy sample"
    ) -> tuple[KillSwitchDecision | None, Consequence | None]:
        if healthy:
            self._breaches = 0
            self._healthy += 1
            if self.tripped and self._healthy >= self.policy.reset_after:
                self.tripped = False
                return self._record("rearm", f"{self._healthy} healthy samples", signal, source), None
            return None, None
        self._healthy = 0
        self._breaches += 1
        if not self.tripped and self._breaches >= self.policy.trip_after:
            self.tripped = True
            decision = self._record(
                self.policy.consequence.value, f"{reason} ({self._breaches} breaches)", signal, source
            )
            return decision, self.policy.consequence
        return None, None

    def _record(self, action: str, reason: str, signal: str, source: str) -> KillSwitchDecision:
        decision = KillSwitchDecision(action=action, reason=reason, signal=signal, source=source)
        self.audit.append(decision)
        return decision

    def _after(self, decision: KillSwitchDecision | None, consequence: Consequence | None) -> None:
        """Log the decision and run the trip callback outside the lock (callbacks may call back in)."""
        if decision is not None:
            # Ignored untrusted samples stay out of the alert tail: the process-log bridge forwards
            # warning/error records, so log them below WARNING.
            level = logging.DEBUG if decision.action == "ignored" else logging.WARNING
            _logger.log(
                level,
                "kill-switch %s: %s (signal=%s, source=%s)",
                decision.action,
                decision.reason,
                decision.signal,
                decision.source,
            )
        if consequence is not None and self._on_trip is not None:
            self._on_trip(consequence)

    def decisions(self) -> list[dict[str, str]]:
        """The audit trail as JSON dicts (oldest first)."""
        with self._lock:
            audit = list(self.audit)
        return [
            {
                "action": d.action,
                "reason": d.reason,
                "signal": d.signal,
                "source": d.source,
                "timestamp": d.timestamp.isoformat(),
            }
            for d in audit
        ]


#: Process-wide live sinks (one stream feeds them all; read by the control plane).
METRICS_SINK = MetricsSink()
ALERT_TAIL = AlertTailSink()
LIVE_RUN_VIEW = LiveRunView()
STEP_PROGRESS_SERIES = StepProgressSink()
#: Pipeline of the process-log bridge (stdlib warning/error records): store-free redaction, since a
#: store may log while it opens or migrates (ADR 0091 decision 6).
PROCESS_PIPELINE = EventPipeline([METRICS_SINK, ALERT_TAIL], redact=redact_cached)
#: Shared kill-switch sample pipeline: trusted sources emit ``killswitch.sample`` events here and
#: consuming :class:`KillSwitch` instances are its sinks. Deliberately separate from the run/process
#: stream so sample events never reach the alert tail or error counter (ADR 0091 decision 5).
KILL_SWITCH_PIPELINE = EventPipeline(redact=redact_cached)


def emit_kill_switch_sample(
    signal: str,
    source: str,
    healthy: bool,
    value: Any = None,
    *,
    pipeline: EventPipeline | None = None,
) -> Event:
    """Emit one trusted ``killswitch.sample`` event on the shared sample pipeline (or ``pipeline``).

    ``value`` (an optional measurement, e.g. the error count) is carried as an attribute when given.
    Returns the redacted event.
    """
    attributes: dict[str, Any] = {"signal": signal, "source": source, "healthy": healthy}
    if value is not None:
        attributes["value"] = value
    target = KILL_SWITCH_PIPELINE if pipeline is None else pipeline
    return target.emit(Event(kind=KILL_SWITCH_SAMPLE_KIND, attributes=attributes))


class OrchestratorKillSwitch:
    """The scheduler's kill-switch: producer, tick driver and consequence around a :class:`KillSwitch`.

    :meth:`tick` (once per scheduler tick) samples the error events the alert tail saw since the
    previous tick as the trusted ``scheduler`` source and closes the interval. Other trusted sources
    emit through :func:`emit_kill_switch_sample`; every trusted source must sample in each interval.
    A failing producer leaves the interval without a sample, which counts as a breach. :attr:`blocked`
    is the consequence: while true the scheduler starts no new runs — ``pause`` lifts once the switch
    re-arms, ``stop`` holds until the process restarts. Every decision is in :meth:`decisions`.
    """

    def __init__(
        self,
        consequence: Consequence,
        tail: AlertTailSink = ALERT_TAIL,
        max_errors: int = KILL_SWITCH_MAX_ERRORS,
        *,
        pipeline: EventPipeline | None = None,
        trusted_sources: Iterable[str] | None = None,
    ):
        sources = (
            kill_switch_trusted_sources()
            if trusted_sources is None
            else frozenset({SCHEDULER_SOURCE, *trusted_sources})
        )
        policy = KillSwitchPolicy(
            trusted_sources=sources | {SCHEDULER_SOURCE},
            trip_after=KILL_SWITCH_TRIP_TICKS,
            reset_after=KILL_SWITCH_REARM_TICKS,
            consequence=consequence,
        )
        self.switch = KillSwitch(policy, on_trip=self._on_trip)
        # Shared sample path: dedicated to kill-switch samples, separate from the alert/metrics stream.
        self._pipeline = KILL_SWITCH_PIPELINE if pipeline is None else pipeline
        self._pipeline.add_sink(self.switch)
        self._tail = tail
        self._max_errors = max_errors
        self._last_errors = tail.errors_seen
        self.stopped = False

    def close(self) -> None:
        """Detach this switch from its sample pipeline (idempotent)."""
        self._pipeline.remove_sink(self.switch)

    def _on_trip(self, consequence: Consequence) -> None:
        if consequence is Consequence.STOP:
            self.stopped = True
        _logger.error("kill-switch tripped: scheduler holds back new runs (%s)", consequence.value)

    @property
    def blocked(self) -> bool:
        """True while the scheduler must not start new runs."""
        return self.stopped or self.switch.tripped

    def _sample(self) -> None:
        errors = self._tail.errors_seen
        delta, self._last_errors = errors - self._last_errors, errors
        emit_kill_switch_sample(
            ERROR_RATE_SIGNAL,
            SCHEDULER_SOURCE,
            delta <= self._max_errors,
            delta,
            pipeline=self._pipeline,
        )

    def tick(self) -> None:
        """Sample once and close the interval (a failing producer is a missing sample)."""
        try:
            self._sample()
        except Exception:  # noqa: BLE001 - the missing sample is the signal; the tick below counts it
            _logger.warning("kill-switch sample failed", exc_info=True)
        self.switch.tick()

    def status(self) -> dict[str, Any]:
        """State and audit trail for the control plane."""
        return {
            "enabled": True,
            "consequence": self.switch.policy.consequence.value,
            "tripped": self.switch.tripped,
            "blocked": self.blocked,
            "decisions": self.switch.decisions(),
        }


def kill_switch_from_env(env: Mapping[str, str]) -> OrchestratorKillSwitch | None:
    """The orchestrator kill-switch configured by ``FABRIKANT_KILL_SWITCH`` (``off`` default, ``pause``
    or ``stop``); None when off. An unknown value is logged and keeps it off."""
    value = env.get(KILL_SWITCH_ENV, KILL_SWITCH_OFF).strip().lower() or KILL_SWITCH_OFF
    if value == KILL_SWITCH_OFF:
        return None
    try:
        return OrchestratorKillSwitch(Consequence(value))
    except ValueError:
        _logger.warning("unknown %s=%r: kill-switch off", KILL_SWITCH_ENV, value)
        return None


def live_sinks(extra: Iterable[EventSink] = ()) -> list[EventSink]:
    """The process-wide live sinks to register on a run's pipeline (plus ``extra``)."""
    return [METRICS_SINK, ALERT_TAIL, LIVE_RUN_VIEW, STEP_PROGRESS_SERIES, *extra]


#: The orchestrator kill-switch of this process (set by :func:`configure_kill_switch` at server start).
_kill_switch: OrchestratorKillSwitch | None = None


def register_kill_switch_source(source: str) -> None:
    """Trust ``source`` to emit ``killswitch.sample`` events on the shared pipeline.

    The source is added to the process-wide trusted set for switches created afterwards and to the
    currently configured process kill-switch (if any). Every trusted source is expected to sample in
    each interval, so a registered source that goes silent counts as a breach.
    """
    source = source.strip()
    if not source:
        raise ValueError("kill-switch source must not be empty")
    _registered_kill_switch_sources.add(source)
    if _kill_switch is not None:
        _kill_switch.switch.trust_source(source)


def configure_kill_switch(env: Mapping[str, str]) -> OrchestratorKillSwitch | None:
    """Configure this process's orchestrator kill-switch from ``env`` (see :func:`kill_switch_from_env`).

    A previously configured switch is detached from the shared sample pipeline.
    """
    global _kill_switch
    previous, _kill_switch = _kill_switch, kill_switch_from_env(env)
    if previous is not None:
        previous.close()
    return _kill_switch


def kill_switch_status() -> dict[str, Any]:
    """The control-plane view of the kill-switch: always the documented keys ``enabled``,
    ``consequence``, ``tripped``, ``blocked`` and ``decisions`` (empty/off values when disabled)."""
    if _kill_switch is not None:
        return _kill_switch.status()
    return {"enabled": False, "consequence": None, "tripped": False, "blocked": False, "decisions": []}
