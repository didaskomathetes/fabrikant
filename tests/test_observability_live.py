"""Tests for the live side of the observability pipeline (ADR 0091 stage 3)."""

from __future__ import annotations

import pytest

from fabrikant import observability_live as live
from fabrikant.metrics import Counter
from fabrikant.observability import Correlation, Event, EventPipeline, Level, log_event


def _sample(healthy: bool, source: str = "probe", signal: str = "error_rate") -> Event:
    return Event(kind=live.KILL_SWITCH_SAMPLE_KIND, attributes={"signal": signal, "source": source, "healthy": healthy})


def test_metrics_sink_counts_kind_and_level():
    counter = Counter("t_events_total", "test", ["kind", "level"])
    EventPipeline([live.MetricsSink(counter)]).emit(Event(kind="log", level=Level.WARNING))
    assert 't_events_total{kind="log",level="warning"} 1' in counter.render()


def test_default_metrics_sink_uses_registered_family():
    from fabrikant import metrics

    live.METRICS_SINK.handle(Event(kind="test.metrics_default"))
    assert 'fabrikant_events_total{kind="test.metrics_default",level="info"}' in metrics.render()


def test_alert_tail_keeps_only_warnings_and_errors_bounded():
    tail = live.AlertTailSink(size=2)
    for level in (Level.INFO, Level.WARNING, Level.ERROR, Level.ERROR):
        tail.handle(Event(kind="log", message=level.value, level=level))
    assert [a["level"] for a in tail.tail()] == ["error", "error"]
    assert len(tail.tail(1)) == 1
    assert tail.tail(0) == []


def test_alert_tail_sees_redacted_events(monkeypatch):
    from fabrikant import secrets

    monkeypatch.setattr(secrets, "_redact", lambda s: s.replace("hunter2", "***"))
    monkeypatch.setattr("fabrikant.observability._redact", secrets._redact)
    tail = live.AlertTailSink()
    EventPipeline([tail]).emit(Event(kind="log", message="pw hunter2", level=Level.ERROR))
    assert tail.tail()[0]["message"] == "pw ***"


def test_live_run_view_per_run_bounded_and_lru():
    view = live.LiveRunView(per_run=2, runs=2)
    view.handle(Event(kind="log"))  # no run id → ignored
    for i in range(3):
        view.handle(log_event(f"a{i}", Correlation(run_id="a")))
    view.handle(log_event("b", Correlation(run_id="b")))
    view.handle(log_event("a3", Correlation(run_id="a")))  # touches a → b is now oldest
    view.handle(log_event("c", Correlation(run_id="c")))
    assert [e["message"] for e in view.events("a")] == ["a2", "a3"]
    assert view.events("b") == []
    assert [e["message"] for e in view.events("c")] == ["c"]


def test_live_sinks_include_extra():
    extra = live.AlertTailSink()
    sinks = live.live_sinks([extra])
    assert sinks[:3] == [live.METRICS_SINK, live.ALERT_TAIL, live.LIVE_RUN_VIEW]
    assert sinks[-1] is extra


def test_kill_switch_trips_with_hysteresis_and_rearms():
    trips: list[live.Consequence] = []
    policy = live.KillSwitchPolicy(trusted_sources=frozenset({"probe"}), trip_after=2, reset_after=2)
    ks = live.KillSwitch(policy, on_trip=trips.append)
    ks.handle(_sample(False))
    ks.handle(_sample(True))  # resets the breach streak
    ks.handle(_sample(False))
    assert not ks.tripped
    ks.handle(_sample(False))
    assert ks.tripped and trips == [live.Consequence.PAUSE]
    ks.handle(_sample(False))  # already tripped: no second consequence
    assert trips == [live.Consequence.PAUSE]
    ks.handle(_sample(True))
    assert ks.tripped  # one healthy sample is not enough
    ks.handle(_sample(True))
    assert not ks.tripped
    assert [d.action for d in ks.audit] == ["pause", "rearm"]


def test_kill_switch_ignores_untrusted_and_other_kinds():
    ks = live.KillSwitch(live.KillSwitchPolicy(trusted_sources=frozenset({"probe"}), trip_after=1))
    ks.handle(Event(kind="log"))
    ks.handle(_sample(False, source="agent"))
    assert not ks.tripped
    assert [(d.action, d.source) for d in ks.audit] == [("ignored", "agent")]


def test_kill_switch_missing_samples_count_as_breach():
    policy = live.KillSwitchPolicy(
        trusted_sources=frozenset({"probe"}), trip_after=2, consequence=live.Consequence.STOP
    )
    ks = live.KillSwitch(policy)  # no callback: consequence is audited only
    ks.handle(_sample(True))
    ks.tick()  # interval had a sample → no breach
    ks.tick()
    assert not ks.tripped
    ks.tick()
    assert ks.tripped
    assert ks.audit[-1].action == "stop" and "missing sample" in ks.audit[-1].reason


@pytest.mark.parametrize(("trip", "reset"), [(0, 1), (1, 0)])
def test_kill_switch_policy_rejects_zero_thresholds(trip, reset):
    with pytest.raises(ValueError):
        live.KillSwitchPolicy(trusted_sources=frozenset(), trip_after=trip, reset_after=reset)
