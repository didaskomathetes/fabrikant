"""Tests for the live side of the observability pipeline (ADR 0091 stage 3)."""

from __future__ import annotations

import logging
import threading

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

    def interval(healthy: bool) -> None:
        ks.handle(_sample(healthy))
        ks.tick()

    interval(False)
    interval(True)  # resets the breach streak
    interval(False)
    assert not ks.tripped
    interval(False)
    assert ks.tripped and trips == [live.Consequence.PAUSE]
    interval(False)  # already tripped: no second consequence
    assert trips == [live.Consequence.PAUSE]
    interval(True)
    assert ks.tripped  # one healthy interval is not enough
    interval(True)
    assert not ks.tripped
    assert [d.action for d in ks.audit] == ["pause", "rearm"]


def test_kill_switch_aggregates_all_trusted_sources_per_interval():
    policy = live.KillSwitchPolicy(trusted_sources=frozenset({"probe", "scheduler"}), trip_after=2, reset_after=2)
    ks = live.KillSwitch(policy)
    for _ in range(5):  # several unhealthy samples in one interval count once
        ks.handle(_sample(False, source="probe"))
        ks.handle(_sample(True, source="scheduler"))
    assert not ks.tripped  # handle alone does not close the interval
    ks.tick()
    assert not ks.tripped
    ks.handle(_sample(False, source="probe"))
    ks.handle(_sample(True, source="scheduler"))
    ks.tick()
    assert ks.tripped
    assert ks.audit[-1].source == "probe" and ks.audit[-1].reason.startswith("unhealthy sample")


def test_kill_switch_unhealthy_sample_is_sticky_within_an_interval():
    policy = live.KillSwitchPolicy(trusted_sources=frozenset({"probe"}), trip_after=1, reset_after=2)
    ks = live.KillSwitch(policy)
    ks.handle(_sample(False, source="probe"))
    ks.handle(_sample(True, source="probe"))
    ks.tick()
    assert ks.tripped
    assert ks.audit[-1].source == "probe" and "unhealthy sample" in ks.audit[-1].reason


def test_kill_switch_missing_trusted_source_is_a_breach_even_with_healthy_samples():
    policy = live.KillSwitchPolicy(trusted_sources=frozenset({"probe", "scheduler"}), trip_after=1, reset_after=2)
    ks = live.KillSwitch(policy)
    ks.handle(_sample(True, source="probe"))
    ks.tick()  # scheduler silent
    assert ks.tripped
    assert ks.audit[-1].source == "scheduler" and "missing sample" in ks.audit[-1].reason
    ks.handle(_sample(True, source="probe"))
    ks.handle(_sample(True, source="scheduler"))
    ks.tick()
    ks.handle(_sample(True, source="probe"))
    ks.handle(_sample(True, source="scheduler"))
    ks.tick()
    assert not ks.tripped


def test_kill_switch_ignored_samples_log_below_warning(caplog):
    caplog.set_level(logging.DEBUG)
    ks = live.KillSwitch(live.KillSwitchPolicy(trusted_sources=frozenset({"probe"}), trip_after=1))
    ks.handle(_sample(False, source="agent"))
    records = [r for r in caplog.records if "kill-switch" in r.getMessage()]
    assert records and all(r.levelno < logging.WARNING for r in records)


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


def _errors(tail: live.AlertTailSink, n: int) -> None:
    for _ in range(n):
        tail.handle(Event(kind="log", level=Level.ERROR))


def test_orchestrator_kill_switch_pauses_on_error_rate_and_rearms(monkeypatch):
    monkeypatch.setattr(live, "KILL_SWITCH_REARM_TICKS", 2)
    tail = live.AlertTailSink()
    tail.handle(Event(kind="log", level=Level.WARNING))  # warnings are not counted as errors
    ks = live.OrchestratorKillSwitch(live.Consequence.PAUSE, tail=tail, max_errors=1)
    for _ in range(live.KILL_SWITCH_TRIP_TICKS):
        assert not ks.blocked
        _errors(tail, 2)
        ks.tick()
    assert ks.blocked and not ks.stopped
    ks.tick()
    ks.tick()  # two quiet ticks re-arm (pause lifts)
    status = ks.status()
    assert not status["blocked"] and status["consequence"] == "pause"
    assert [d["action"] for d in status["decisions"]] == ["pause", "rearm"]
    assert all(d["source"] == live.SCHEDULER_SOURCE for d in status["decisions"])


def test_orchestrator_kill_switch_stop_holds_and_failing_producer_is_a_breach(monkeypatch):
    ks = live.OrchestratorKillSwitch(live.Consequence.STOP, tail=live.AlertTailSink())

    def broken():
        raise RuntimeError("probe down")

    monkeypatch.setattr(ks, "_sample", broken)
    for _ in range(live.KILL_SWITCH_TRIP_TICKS):
        ks.tick()
    assert ks.stopped and ks.blocked
    assert "missing sample" in ks.switch.audit[-1].reason
    ks.switch.tripped = False  # even a re-armed switch keeps a stopped scheduler blocked
    assert ks.blocked


def test_kill_switch_policy_defaults_match_the_orchestrator_constants():
    policy = live.KillSwitchPolicy(trusted_sources=frozenset())
    assert policy.trip_after == live.KILL_SWITCH_TRIP_TICKS
    assert policy.reset_after == live.KILL_SWITCH_REARM_TICKS


def test_kill_switch_status_has_stable_keys_when_off(monkeypatch):
    monkeypatch.setattr(live, "_kill_switch", None)
    assert live.kill_switch_status() == {
        "enabled": False,
        "consequence": None,
        "tripped": False,
        "blocked": False,
        "decisions": [],
    }
    ks = live.OrchestratorKillSwitch(live.Consequence.PAUSE, tail=live.AlertTailSink())
    monkeypatch.setattr(live, "_kill_switch", ks)
    assert set(live.kill_switch_status()) == {"enabled", "consequence", "tripped", "blocked", "decisions"}


@pytest.mark.parametrize(
    ("value", "expected"), [("", None), ("off", None), ("bogus", None), ("pause", "pause"), (" STOP ", "stop")]
)
def test_kill_switch_from_env(value, expected):
    ks = live.kill_switch_from_env({live.KILL_SWITCH_ENV: value})
    assert (ks.switch.policy.consequence.value if ks else None) == expected
    assert live.kill_switch_from_env({}) is None


def test_kill_switch_calls_on_trip_outside_the_lock():
    policy = live.KillSwitchPolicy(trusted_sources=frozenset({"probe"}), trip_after=1)
    reentered: list[dict] = []

    def on_trip(_consequence):
        # A callback reading the switch must not deadlock (the lock is already released).
        done = threading.Event()

        def read():
            reentered.append({"tripped": ks.tripped, "decisions": ks.decisions()})
            done.set()

        thread = threading.Thread(target=read)
        thread.start()
        thread.join(timeout=2)
        assert done.is_set(), "callback ran while the switch lock was held"

    ks = live.KillSwitch(policy, on_trip=on_trip)
    ks.handle(_sample(False))
    ks.tick()
    assert reentered and reentered[0]["decisions"][0]["action"] == "pause"


def test_kill_switch_audit_is_bounded():
    policy = live.KillSwitchPolicy(trusted_sources=frozenset({"probe"}), trip_after=1)
    ks = live.KillSwitch(policy, audit_size=2)
    for _ in range(5):
        ks.handle(_sample(False, source="agent"))
    assert len(ks.audit) == 2
    assert len(ks.decisions()) == 2
    default_ks = live.KillSwitch(policy)
    for _ in range(live.KILL_SWITCH_AUDIT_SIZE + 3):
        default_ks.handle(_sample(False, source="agent"))
    assert len(default_ks.audit) == live.KILL_SWITCH_AUDIT_SIZE


def test_orchestrator_routes_samples_through_the_shared_kill_switch_pipeline(monkeypatch):
    sample_pipeline = EventPipeline()
    process_events: list[Event] = []

    class Spy:
        def handle(self, event: Event) -> None:
            process_events.append(event)

    monkeypatch.setattr(live, "KILL_SWITCH_PIPELINE", sample_pipeline)
    monkeypatch.setattr(live, "PROCESS_PIPELINE", EventPipeline([Spy()]))
    tail = live.AlertTailSink()
    shared_tail_errors = live.ALERT_TAIL.errors_seen
    ks = live.OrchestratorKillSwitch(live.Consequence.PAUSE, tail=tail)
    assert ks._pipeline is sample_pipeline
    emitted = live.emit_kill_switch_sample(live.ERROR_RATE_SIGNAL, live.SCHEDULER_SOURCE, True)
    assert emitted.kind == live.KILL_SWITCH_SAMPLE_KIND
    ks.tick()
    assert process_events == []  # sample traffic stays off the alert/metrics stream
    assert tail.errors_seen == 0
    assert live.ALERT_TAIL.errors_seen == shared_tail_errors


def test_shared_sample_path_accepts_other_trusted_sources():
    pipeline = EventPipeline()
    ks = live.OrchestratorKillSwitch(live.Consequence.PAUSE, pipeline=pipeline, trusted_sources=("probe",))
    emitted = live.emit_kill_switch_sample("cpu_load", "probe", False, 0.99, pipeline=pipeline)
    assert emitted.kind == live.KILL_SWITCH_SAMPLE_KIND
    assert emitted.attributes == {"signal": "cpu_load", "source": "probe", "healthy": False, "value": 0.99}
    ks.tick()
    for _ in range(live.KILL_SWITCH_TRIP_TICKS - 2):
        live.emit_kill_switch_sample("cpu_load", "probe", False, pipeline=pipeline)
        ks.tick()
    assert not ks.blocked
    live.emit_kill_switch_sample("cpu_load", "probe", False, pipeline=pipeline)
    ks.tick()
    assert ks.blocked
    assert "value" not in live.emit_kill_switch_sample("cpu_load", "probe", True, pipeline=pipeline).attributes


def test_interleaved_probe_breaches_are_not_reset_by_healthy_scheduler_ticks():
    pipeline = EventPipeline()
    ks = live.OrchestratorKillSwitch(
        live.Consequence.PAUSE,
        tail=live.AlertTailSink(),
        pipeline=pipeline,
        trusted_sources=("probe",),
    )
    for _ in range(live.KILL_SWITCH_TRIP_TICKS):
        live.emit_kill_switch_sample("cpu_load", "probe", False, pipeline=pipeline)
        ks.tick()  # the scheduler samples healthy (no errors) in the same interval
    assert ks.blocked
    assert ks.switch.audit[-1].source == "probe"


def test_interleaved_healthy_probe_does_not_reset_unhealthy_error_rate():
    tail = live.AlertTailSink()
    pipeline = EventPipeline()
    ks = live.OrchestratorKillSwitch(
        live.Consequence.PAUSE,
        tail=tail,
        max_errors=0,
        pipeline=pipeline,
        trusted_sources=("probe",),
    )
    for _ in range(live.KILL_SWITCH_TRIP_TICKS):
        _errors(tail, 1)
        live.emit_kill_switch_sample("cpu_load", "probe", True, pipeline=pipeline)
        ks.tick()
    assert ks.blocked
    assert ks.switch.audit[-1].source == live.SCHEDULER_SOURCE


def test_burst_unhealthy_samples_count_once_and_two_sources_do_not_halve_rearm(monkeypatch):
    monkeypatch.setattr(live, "KILL_SWITCH_REARM_TICKS", 4)
    pipeline = EventPipeline()
    ks = live.OrchestratorKillSwitch(
        live.Consequence.PAUSE,
        tail=live.AlertTailSink(),
        pipeline=pipeline,
        trusted_sources=("probe",),
    )
    for _ in range(live.KILL_SWITCH_TRIP_TICKS * 3):
        live.emit_kill_switch_sample("cpu_load", "probe", False, pipeline=pipeline)
    assert not ks.blocked  # samples wait for the interval to close
    ks.tick()
    assert not ks.blocked and not ks.switch.audit  # one interval, one breach
    for _ in range(live.KILL_SWITCH_TRIP_TICKS - 1):
        live.emit_kill_switch_sample("cpu_load", "probe", False, pipeline=pipeline)
        ks.tick()
    assert ks.blocked
    for _ in range(live.KILL_SWITCH_REARM_TICKS - 1):
        live.emit_kill_switch_sample("cpu_load", "probe", True, pipeline=pipeline)
        ks.tick()  # scheduler samples healthy too, still one healthy interval per tick
        assert ks.blocked
    live.emit_kill_switch_sample("cpu_load", "probe", True, pipeline=pipeline)
    ks.tick()
    assert not ks.blocked


def test_missing_scheduler_sample_is_not_hidden_by_healthy_probe(monkeypatch):
    pipeline = EventPipeline()
    ks = live.OrchestratorKillSwitch(
        live.Consequence.STOP,
        tail=live.AlertTailSink(),
        pipeline=pipeline,
        trusted_sources=("probe",),
    )
    monkeypatch.setattr(ks, "_sample", lambda: (_ for _ in ()).throw(RuntimeError("probe down")))
    for _ in range(live.KILL_SWITCH_TRIP_TICKS):
        live.emit_kill_switch_sample("cpu_load", "probe", True, pipeline=pipeline)
        ks.tick()
    assert ks.stopped and ks.blocked
    assert ks.switch.audit[-1].source == live.SCHEDULER_SOURCE
    assert "missing sample" in ks.switch.audit[-1].reason


def test_silent_second_trusted_source_is_a_breach_while_scheduler_samples():
    pipeline = EventPipeline()
    ks = live.OrchestratorKillSwitch(
        live.Consequence.PAUSE,
        tail=live.AlertTailSink(),
        pipeline=pipeline,
        trusted_sources=("probe",),
    )
    for _ in range(live.KILL_SWITCH_TRIP_TICKS):
        ks.tick()
    assert ks.blocked
    assert ks.switch.audit[-1].source == "probe"
    assert "missing sample" in ks.switch.audit[-1].reason


def test_registered_source_is_trusted_by_the_configured_kill_switch():
    assert live.SCHEDULER_SOURCE in live.KILL_SWITCH_TRUSTED_SOURCES
    ks = live.configure_kill_switch({live.KILL_SWITCH_ENV: "pause"})
    assert ks is not None
    live.register_kill_switch_source("probe")
    assert "probe" in ks.switch.policy.trusted_sources
    for _ in range(live.KILL_SWITCH_TRIP_TICKS):
        live.emit_kill_switch_sample("cpu_load", "probe", False)
        ks.tick()
    assert ks.blocked
    with pytest.raises(ValueError):
        live.register_kill_switch_source("  ")


def test_kill_switch_from_env_uses_registered_sources():
    live.register_kill_switch_source("probe")
    ks = live.kill_switch_from_env({live.KILL_SWITCH_ENV: "pause"})
    assert ks is not None and {"scheduler", "probe"} <= ks.switch.policy.trusted_sources


def test_configure_kill_switch_detaches_the_previous_switch():
    first = live.configure_kill_switch({live.KILL_SWITCH_ENV: "pause"})
    second = live.configure_kill_switch({live.KILL_SWITCH_ENV: "stop"})
    assert first is not None and second is not None and first is not second
    for _ in range(live.KILL_SWITCH_TRIP_TICKS):
        live.emit_kill_switch_sample(live.ERROR_RATE_SIGNAL, live.SCHEDULER_SOURCE, True)
        first.switch.tick()  # detached: sees no samples, so missing-sample breaches trip it
        second.switch.tick()  # still subscribed: healthy intervals
    assert first.switch.tripped and "missing sample" in first.switch.audit[-1].reason
    assert not second.switch.tripped
    first.close()  # idempotent
