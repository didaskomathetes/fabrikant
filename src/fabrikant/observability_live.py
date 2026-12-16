"""Live side of the observability pipeline (ADR 0091 stage 3): sinks and consumers of the event stream.

- :class:`MetricsSink` — Prometheus live counters derived from the stream (``fabrikant_events_total``
  by kind and level; the per-step metric families of #540/#284 render from the same stream there).
- :class:`AlertTailSink` — bounded tail of the warning/error events (newest last).
- :class:`LiveRunView` — bounded per-run tail of recent events for the live run view.
- :class:`KillSwitch` — the orchestrator kill-switch (decision 5): trusted signals only, a missing
  sample counts as a breach, hysteresis on trip and re-arm, a defined consequence, every decision
  audited.

All of them only ever see redacted events (they are pipeline sinks), so they need no redaction of
their own. :func:`live_sinks` returns the process-wide instances to register on a run's pipeline.
"""

from __future__ import annotations

import logging
import threading
from collections import OrderedDict, deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from .metrics import FABRIKANT_EVENTS_TOTAL, Counter
from .observability import Event, EventSink, Level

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


class MetricsSink:
    """Counts every event by kind and level on a Prometheus counter (process-lifetime, live)."""

    def __init__(self, counter: Counter = FABRIKANT_EVENTS_TOTAL):
        self._counter = counter

    def handle(self, event: Event) -> None:
        """Increment the counter for the event's kind and level."""
        self._counter.inc(kind=event.kind, level=event.level.value)


class AlertTailSink:
    """Keeps the newest warning/error events (bounded); :meth:`tail` reads them as JSON dicts."""

    def __init__(self, size: int = ALERT_TAIL_SIZE):
        self._events: deque[Event] = deque(maxlen=size)
        self._lock = threading.Lock()

    def handle(self, event: Event) -> None:
        """Append warning/error events; other levels are not alerts."""
        if event.level in ALERT_LEVELS:
            with self._lock:
                self._events.append(event)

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
    trips after ``trip_after`` consecutive breaches (unhealthy or missing samples) and re-arms after
    ``reset_after`` consecutive healthy samples."""

    trusted_sources: frozenset[str]
    trip_after: int = 3
    reset_after: int = 3
    consequence: Consequence = Consequence.PAUSE

    def __post_init__(self) -> None:
        if self.trip_after < 1 or self.reset_after < 1:
            raise ValueError("kill-switch thresholds must be >= 1")


class KillSwitch:
    """Orchestrator kill-switch consuming ``killswitch.sample`` events (ADR 0091 decision 5).

    Only samples from a trusted source count (others are audited as ignored). :meth:`tick` closes one
    sampling interval: an interval without a trusted sample counts as a breach, so a silent signal
    cannot keep the switch armed. ``on_trip`` receives the consequence when the switch trips.
    """

    def __init__(self, policy: KillSwitchPolicy, on_trip: Callable[[Consequence], None] | None = None):
        self.policy = policy
        self._on_trip = on_trip
        self.tripped = False
        self.audit: list[KillSwitchDecision] = []
        self._breaches = 0
        self._healthy = 0
        self._sampled = False
        self._lock = threading.Lock()

    def handle(self, event: Event) -> None:
        """Consume one sample event; other kinds are ignored."""
        if event.kind != KILL_SWITCH_SAMPLE_KIND:
            return
        signal = str(event.attributes.get("signal", ""))
        source = str(event.attributes.get("source", ""))
        with self._lock:
            if source not in self.policy.trusted_sources:
                self._record("ignored", "untrusted source", signal, source)
                return
            self._sampled = True
            self._observe(event.attributes.get("healthy") is True, signal, source)

    def tick(self) -> None:
        """Close a sampling interval: no trusted sample since the last tick is a breach."""
        with self._lock:
            if not self._sampled:
                self._observe(False, "", "", reason="missing sample")
            self._sampled = False

    def _observe(self, healthy: bool, signal: str, source: str, reason: str = "unhealthy sample") -> None:
        if healthy:
            self._breaches = 0
            self._healthy += 1
            if self.tripped and self._healthy >= self.policy.reset_after:
                self.tripped = False
                self._record("rearm", f"{self._healthy} healthy samples", signal, source)
            return
        self._healthy = 0
        self._breaches += 1
        if not self.tripped and self._breaches >= self.policy.trip_after:
            self.tripped = True
            self._record(self.policy.consequence.value, f"{reason} ({self._breaches} breaches)", signal, source)
            if self._on_trip is not None:
                self._on_trip(self.policy.consequence)

    def _record(self, action: str, reason: str, signal: str, source: str) -> None:
        decision = KillSwitchDecision(action=action, reason=reason, signal=signal, source=source)
        self.audit.append(decision)
        _logger.warning("kill-switch %s: %s (signal=%s, source=%s)", action, reason, signal, source)


#: Process-wide live sinks (one stream feeds them all; read by the control plane).
METRICS_SINK = MetricsSink()
ALERT_TAIL = AlertTailSink()
LIVE_RUN_VIEW = LiveRunView()


def live_sinks(extra: Iterable[EventSink] = ()) -> list[EventSink]:
    """The process-wide live sinks to register on a run's pipeline (plus ``extra``)."""
    return [METRICS_SINK, ALERT_TAIL, LIVE_RUN_VIEW, *extra]
