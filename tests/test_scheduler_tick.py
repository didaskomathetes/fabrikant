"""Scheduler: tick() (trigger dispatch), _check_issue, _check_stale_runs."""

from __future__ import annotations

import threading
import time
from datetime import UTC, datetime, timedelta

import pytest
from helpers import put_run, stored_run
from sqlalchemy.exc import SQLAlchemyError

from fabrikant import config, gitops, retry_chains, runs, scheduler
from fabrikant.hosting.github import _issue_from
from fabrikant.i18n import t
from fabrikant.runstore import STORE, sql_store
from fabrikant.runstore_sql import SqlRunStore
from fabrikant.scheduler import Scheduler
from fabrikant.steps.notify import ChannelResult, alert_summary

# The run store matters here: the SQL store on SQLite, in CI also on PostgreSQL (see conftest).


class _FakeSched(Scheduler):
    """Real scheduler, thread never started: tests call tick()/_check_* directly."""


class _FakePool:
    def __init__(self, submitted):
        self._submitted = submitted

    def submit(self, fn):
        self._submitted.append(fn)
        return None


# ---------------------------------------------------------------- tick()
def test_tick_dispatches_cron(projects_dir, tmp_path, monkeypatch):
    root = tmp_path / "proj"
    root.mkdir()
    (projects_dir / "p.fabrikant.yaml").write_text(
        f'name: p\nroot: {root}\nloops:\n  l:\n    triggers:\n      - {{type: cron, cron: "* * * * *"}}\n'
        '    steps:\n      - {type: shell, cmd: "true"}\n'
    )
    fired = []
    monkeypatch.setattr(scheduler, "_safe_run", lambda n, ln, t, **kw: fired.append(t))
    s = _FakeSched()
    s.tick()
    assert len(fired) == 1
    assert fired[0] == "cron"


def test_tick_poll_skips_push_on_alert_triggers(projects_dir, tmp_path, monkeypatch):
    """Push `on_alert` sources (Sentry/CloudWatch) are not polling triggers; only Datadog creates a poll job."""
    root = tmp_path / "proj"
    root.mkdir()
    (projects_dir / "p.fabrikant.yaml").write_text(
        f"name: p\nroot: {root}\nloops:\n"
        "  push:\n    triggers:\n      - {type: on_alert, source: sentry, secret_env: SENTRY_SECRET}\n"
        '    steps:\n      - {type: shell, cmd: "true"}\n'
        "  poll:\n    triggers:\n"
        "      - {type: on_alert, source: datadog, token_env: DD_TOKEN, monitors: [123]}\n"
        '    steps:\n      - {type: shell, cmd: "true"}\n'
    )
    polled: list[tuple[str, str]] = []
    monkeypatch.setattr(
        scheduler.Scheduler,
        "_check_datadog",
        lambda self, name, lname, spec, trig: polled.append((lname, trig.get("source"))),
    )
    _FakeSched().tick()
    assert polled == [("poll", "datadog")]


def test_tick_onetime_store_error_does_not_block_cron(projects_dir, tmp_path, monkeypatch):
    """A broken one-time store must not stop cron triggers on every tick."""
    root = tmp_path / "proj"
    root.mkdir()
    (projects_dir / "p.fabrikant.yaml").write_text(
        f'name: p\nroot: {root}\nloops:\n  l:\n    triggers:\n      - {{type: cron, cron: "* * * * *"}}\n'
        '    steps:\n      - {type: shell, cmd: "true"}\n'
    )
    fired = []
    monkeypatch.setattr(scheduler, "_safe_run", lambda n, ln, t, **kw: fired.append(t))

    def broken_store(now):
        raise OSError("disk full")

    monkeypatch.setattr(scheduler.schedule, "pop_due", broken_store)
    _FakeSched().tick()
    assert fired == ["cron"]


def test_tick_cron_no_double_fire_same_minute(projects_dir, tmp_path, monkeypatch):
    root = tmp_path / "proj"
    root.mkdir()
    (projects_dir / "p.fabrikant.yaml").write_text(
        f'name: p\nroot: {root}\nloops:\n  l:\n    triggers:\n      - {{type: cron, cron: "* * * * *"}}\n'
        '    steps:\n      - {type: shell, cmd: "true"}\n'
    )
    fired = []
    monkeypatch.setattr(scheduler, "_safe_run", lambda n, ln, t, **kw: fired.append(t))
    s = _FakeSched()
    s.tick()
    s.tick()  # same minute → no second fire
    assert len(fired) == 1


def _cron_spec(projects_dir, tmp_path, trigger: str) -> None:
    root = tmp_path / "proj"
    root.mkdir(exist_ok=True)
    (projects_dir / "p.fabrikant.yaml").write_text(
        f"name: p\nroot: {root}\nloops:\n  l:\n    triggers:\n      - {trigger}\n"
        '    steps:\n      - {type: shell, cmd: "true"}\n'
    )


def _tick_at(monkeypatch, s, minute: int) -> None:
    """A tick at (local and UTC) time 10:<minute>."""
    t = datetime(2026, 11, 3, 10, minute)

    class _Fixed(datetime):
        @classmethod
        def now(cls, tz=None):
            return t

    monkeypatch.setattr(scheduler, "datetime", _Fixed)
    monkeypatch.setattr(scheduler.config, "utcnow", lambda: t.replace(tzinfo=UTC))
    s.tick()


def test_tick_cron_on_start_fires_once_outside_schedule(projects_dir, tmp_path, monkeypatch):
    """Regression (2026-11-03): the server starts at 14:26 with an expired token; token-refresh
    fires only at 14:30 — at the same time as relay-dispatch, which still read the old token (401)."""
    _cron_spec(projects_dir, tmp_path, '{type: cron, cron: "*/30 * * * *", on_start: true}')
    fired = []
    monkeypatch.setattr(scheduler, "_safe_run", lambda n, ln, t, **kw: fired.append((n, ln, t)))
    s = _FakeSched()
    _tick_at(monkeypatch, s, 26)  # start outside the schedule → fires immediately
    _tick_at(monkeypatch, s, 27)  # only once per process
    _tick_at(monkeypatch, s, 30)  # then the normal schedule
    assert fired == [("p", "l", "cron"), ("p", "l", "cron")]


def test_tick_cron_on_start_no_double_fire_when_start_matches_schedule(projects_dir, tmp_path, monkeypatch):
    _cron_spec(projects_dir, tmp_path, '{type: cron, cron: "*/30 * * * *", on_start: true}')
    fired = []
    monkeypatch.setattr(scheduler, "_safe_run", lambda n, ln, t, **kw: fired.append(t))
    s = _FakeSched()
    _tick_at(monkeypatch, s, 30)
    _tick_at(monkeypatch, s, 30)
    assert fired == ["cron"]


def test_tick_cron_without_on_start_waits_for_schedule(projects_dir, tmp_path, monkeypatch):
    _cron_spec(projects_dir, tmp_path, '{type: cron, cron: "*/30 * * * *"}')
    fired = []
    monkeypatch.setattr(scheduler, "_safe_run", lambda n, ln, t, **kw: fired.append(t))
    _tick_at(monkeypatch, _FakeSched(), 26)
    assert fired == []


def test_tick_cron_on_start_fires_on_first_tick_after_resume(projects_dir, tmp_path, monkeypatch):
    """Paused at start → on_start catches up the fire at the first active tick."""
    _cron_spec(projects_dir, tmp_path, '{type: cron, cron: "*/30 * * * *", on_start: true}')
    fired = []
    monkeypatch.setattr(scheduler, "_safe_run", lambda n, ln, t, **kw: fired.append(t))
    paused = {"v": True}
    monkeypatch.setattr(scheduler.pause, "trigger_blocked", lambda n, ln: paused["v"])
    s = _FakeSched()
    _tick_at(monkeypatch, s, 26)
    assert fired == []
    paused["v"] = False
    _tick_at(monkeypatch, s, 27)
    assert fired == ["cron"]


# ---------------------------------------------------------------- cron catch-up and tick order (#389)
def _tick_at_time(monkeypatch, s, t: datetime) -> None:
    """One tick at the local time `t` (seconds included: a slow tick ends mid-minute)."""

    class _Fixed(datetime):
        @classmethod
        def now(cls, tz=None):
            return t

    monkeypatch.setattr(scheduler, "datetime", _Fixed)
    monkeypatch.setattr(scheduler.config, "utcnow", lambda: t.replace(tzinfo=UTC))
    s.tick()


def _recorded_cron(monkeypatch) -> list[str]:
    fired: list[str] = []
    monkeypatch.setattr(scheduler, "_safe_run", lambda n, ln, t, **kw: fired.append(f"{n}/{ln}"))
    return fired


def test_cron_slow_tick_across_due_minute_fires_once_late(projects_dir, tmp_path, monkeypatch, logs):
    """Regression (#389): a 90 s tick jumped over 10:00 and token-refresh (*/30) never fired; 401s for 90 min."""
    _cron_spec(projects_dir, tmp_path, '{type: cron, cron: "*/30 * * * *"}')
    fired = _recorded_cron(monkeypatch)
    s = _FakeSched()
    _tick_at_time(monkeypatch, s, datetime(2026, 12, 8, 9, 59, 30))
    _tick_at_time(monkeypatch, s, datetime(2026, 12, 8, 10, 1, 0))  # the tick before took 90 s
    _tick_at_time(monkeypatch, s, datetime(2026, 12, 8, 10, 1, 2))
    assert fired == ["p/l"]
    assert "Cron p/l 60 s verspätet gefeuert (fällig 10:00)" in logs()
    fire = scheduler.schedule.last_cron_fire("p", "l")
    assert (fire.due, fire.late_s) == (datetime(2026, 12, 8, 10, 0), 60)


def test_cron_two_missed_minutes_in_one_tick_fire_once(projects_dir, tmp_path, monkeypatch):
    _cron_spec(projects_dir, tmp_path, '{type: cron, cron: "*/30 * * * *"}')
    fired = _recorded_cron(monkeypatch)
    s = _FakeSched()
    _tick_at_time(monkeypatch, s, datetime(2026, 12, 8, 9, 29))
    _tick_at_time(monkeypatch, s, datetime(2026, 12, 8, 10, 1))  # 9:30 and 10:00 passed in between
    _tick_at_time(monkeypatch, s, datetime(2026, 12, 8, 10, 2))
    assert fired == ["p/l"]
    assert scheduler.schedule.last_cron_fire("p", "l").due == datetime(2026, 12, 8, 10, 0)  # the latest one


def test_cron_catchup_is_bounded_after_a_long_stop(projects_dir, tmp_path, monkeypatch):
    """No catch-up storm: a long gap fires at most once, and only a minute within 2x the cron's shortest interval."""
    _cron_spec(projects_dir, tmp_path, '{type: cron, cron: "*/30 * * * *"}')
    fired = _recorded_cron(monkeypatch)
    s = _FakeSched()
    _tick_at_time(monkeypatch, s, datetime(2026, 12, 8, 10, 1))
    _tick_at_time(monkeypatch, s, datetime(2026, 12, 8, 15, 7))  # 10 due minutes passed: one fire
    _tick_at_time(monkeypatch, s, datetime(2026, 12, 8, 15, 8))
    assert fired == ["p/l"]
    assert scheduler.schedule.last_cron_fire("p", "l").due == datetime(2026, 12, 8, 15, 0)


def test_cron_catchup_ignores_minutes_older_than_the_window():
    # Shortest interval 1 h → window 2 h; the last due minute (10:00 the day before) is 22 h old.
    assert scheduler.due_cron_minute("0 9,10 * * *", datetime(2026, 12, 7, 8, 0), datetime(2026, 12, 8, 8, 0)) is None
    assert scheduler.due_cron_minute("0 9,10 * * *", datetime(2026, 12, 8, 8, 0), datetime(2026, 12, 8, 10, 30)) == (
        datetime(2026, 12, 8, 10, 0)
    )


def test_cron_first_evaluation_after_start_has_no_catchup(projects_dir, tmp_path, monkeypatch):
    """After a server start only the current minute counts (plus `on_start`): nothing missed while it was down."""
    _cron_spec(projects_dir, tmp_path, '{type: cron, cron: "*/30 * * * *"}')
    fired = _recorded_cron(monkeypatch)
    _tick_at_time(monkeypatch, _FakeSched(), datetime(2026, 12, 8, 10, 1))
    assert fired == []


def test_cron_clock_going_back_counts_the_current_minute_only():
    """DST fall-back: the local clock jumps back an hour; the repeated hour's due minutes still fire."""
    assert scheduler.due_cron_minute("*/30 * * * *", datetime(2026, 10, 25, 2, 59), datetime(2026, 10, 25, 2, 0)) == (
        datetime(2026, 10, 25, 2, 0)
    )


def test_cron_paused_loop_does_not_catch_up_after_resume(projects_dir, tmp_path, monkeypatch):
    _cron_spec(projects_dir, tmp_path, '{type: cron, cron: "*/30 * * * *"}')
    fired = _recorded_cron(monkeypatch)
    paused = {"v": False}
    monkeypatch.setattr(scheduler.pause, "trigger_blocked", lambda n, ln: paused["v"])
    s = _FakeSched()
    _tick_at_time(monkeypatch, s, datetime(2026, 12, 8, 9, 59))
    paused["v"] = True
    _tick_at_time(monkeypatch, s, datetime(2026, 12, 8, 10, 0))  # due while paused: skipped
    paused["v"] = False
    _tick_at_time(monkeypatch, s, datetime(2026, 12, 8, 10, 2))  # resumed: 10:00 is not caught up
    assert fired == []


def _poll_and_cron_specs(projects_dir, tmp_path) -> None:
    """Project a (polled first by name) with an on_pr loop, project b with a cron loop."""
    step = '    steps:\n      - {type: shell, cmd: "true"}\n'
    for name, trigger in (("a", "{type: on_pr, repo: o/a}"), ("b", '{type: cron, cron: "* * * * *"}')):
        root = tmp_path / name
        root.mkdir()
        (projects_dir / f"{name}.fabrikant.yaml").write_text(
            f"name: {name}\nroot: {root}\nloops:\n  l:\n    triggers:\n      - {trigger}\n" + step
        )


def _slow_polls(monkeypatch, s, events: list[str], took: float) -> None:
    """Every PR poll of `s` takes `took` seconds on a fake monotonic clock."""
    clock = {"t": 1000.0}
    monkeypatch.setattr(scheduler.time, "monotonic", lambda: clock["t"])

    def slow_poll(n, ln, spec, trig):
        events.append(f"poll {n}/{ln}")
        clock["t"] += took

    monkeypatch.setattr(s, "_check_pr", slow_poll)


def test_tick_evaluates_crons_of_all_projects_before_the_polls(projects_dir, tmp_path, monkeypatch):
    """A slow poll of project a must not delay project b's cron in the same tick (#389)."""
    _poll_and_cron_specs(projects_dir, tmp_path)
    events: list[str] = []
    monkeypatch.setattr(scheduler, "_safe_run", lambda n, ln, t, **kw: events.append(f"cron {n}/{ln}"))
    s = _FakeSched()
    _slow_polls(monkeypatch, s, events, took=90)
    _tick_at_time(monkeypatch, s, datetime(2026, 12, 8, 10, 0))
    assert events == ["cron b/l", "poll a/l"]


def test_tick_slower_than_threshold_logs_a_warning_with_the_slowest_trigger(projects_dir, tmp_path, monkeypatch, logs):
    _poll_and_cron_specs(projects_dir, tmp_path)
    _recorded_cron(monkeypatch)
    s = _FakeSched()
    _slow_polls(monkeypatch, s, [], took=45)
    _tick_at_time(monkeypatch, s, datetime(2026, 12, 8, 10, 0))
    assert "WARNUNG: Scheduler-Tick dauerte 45 s (langsamster: a/l on_pr, 45 s)" in logs()


def test_tick_fast_does_not_warn(projects_dir, tmp_path, monkeypatch, logs):
    _poll_and_cron_specs(projects_dir, tmp_path)
    _recorded_cron(monkeypatch)
    s = _FakeSched()
    _slow_polls(monkeypatch, s, [], took=1)
    _tick_at_time(monkeypatch, s, datetime(2026, 12, 8, 10, 0))
    assert "Scheduler-Tick dauerte" not in logs()


def test_tick_poll_budget_defers_the_rest_to_the_next_tick_first(projects_dir, tmp_path, monkeypatch, logs):
    """Polls past the budget wait for the next tick and go first there: a slow repo cannot starve the others."""
    _poll_and_cron_specs(projects_dir, tmp_path)
    (projects_dir / "c.fabrikant.yaml").write_text(
        f"name: c\nroot: {tmp_path / 'b'}\nloops:\n  l:\n    triggers:\n      - {{type: on_pr, repo: o/c}}\n"
        '    steps:\n      - {type: shell, cmd: "true"}\n'
    )
    _recorded_cron(monkeypatch)
    events: list[str] = []
    s = _FakeSched()
    _slow_polls(monkeypatch, s, events, took=config.POLL_BUDGET_S)
    _tick_at_time(monkeypatch, s, datetime(2026, 12, 8, 10, 0))
    assert events == ["poll a/l"]
    assert "1 Trigger-Poll(s) laufen im nächsten Tick weiter" in logs()
    _tick_at_time(monkeypatch, s, datetime(2026, 12, 8, 10, 0, 30))
    assert events == ["poll a/l", "poll c/l"]


def _start_gate_spec(projects_dir, tmp_path) -> None:
    """token-refresh (on_start) + relay-dispatch (cron every minute) + PR poll in one project."""
    root = tmp_path / "proj"
    root.mkdir(exist_ok=True)
    step = '    steps:\n      - {type: shell, cmd: "true"}\n'
    (projects_dir / "p.fabrikant.yaml").write_text(
        f"name: p\nroot: {root}\nloops:\n"
        '  dispatch:\n    triggers:\n      - {type: cron, cron: "* * * * *"}\n'
        + step
        + "  review:\n    triggers:\n      - {type: on_pr, repo: o/r}\n"
        + step
        + '  refresh:\n    triggers:\n      - {type: cron, cron: "*/30 * * * *", on_start: true}\n'
        + step
    )


def _gated_sched(monkeypatch):
    """Scheduler whose runs are only recorded; returns (s, fired, polled, start_done)."""
    fired: list[str] = []
    start_done: list[threading.Event] = []

    def fake_safe_run(n, ln, t, initial_vars=None, done=None):
        fired.append(ln)
        if done is not None:
            start_done.append(done)

    monkeypatch.setattr(scheduler, "_safe_run", fake_safe_run)
    s = _FakeSched()
    polled: list[str] = []
    monkeypatch.setattr(s, "_check_pr", lambda n, ln, spec, trig: polled.append(ln))
    return s, fired, polled, start_done


def test_tick_on_start_runs_before_other_triggers_and_gates_them(projects_dir, tmp_path, monkeypatch):
    """Regression (2026-11-09): the start tick polled PRs in parallel with token-refresh using
    the expired token (HTTP 401). Now: on_start first, the remaining triggers wait until it finishes."""
    _start_gate_spec(projects_dir, tmp_path)
    s, fired, polled, start_done = _gated_sched(monkeypatch)
    _tick_at(monkeypatch, s, 26)
    assert (fired, polled) == (["refresh"], [])  # refresh running (spec order irrelevant) → rest waits
    _tick_at(monkeypatch, s, 26)
    assert (fired, polled) == (["refresh"], [])
    start_done[0].set()
    _tick_at(monkeypatch, s, 26)  # same minute: the deferred cron fires now
    assert (fired, polled) == (["refresh", "dispatch"], ["review"])


def test_tick_start_gate_releases_after_max_wait(projects_dir, tmp_path, monkeypatch):
    """If the start run hangs (e.g. behind busy workers), it does not block the remaining triggers forever."""
    _start_gate_spec(projects_dir, tmp_path)
    s, fired, polled, _ = _gated_sched(monkeypatch)
    clock = {"t": 1000.0}
    monkeypatch.setattr(scheduler.time, "monotonic", lambda: clock["t"])
    _tick_at(monkeypatch, s, 26)
    assert polled == []
    clock["t"] += scheduler.START_GATE_MAX_S
    _tick_at(monkeypatch, s, 26)
    assert (fired, polled) == (["refresh", "dispatch"], ["review"])


def test_tick_start_gate_is_per_project(projects_dir, tmp_path, monkeypatch):
    """A running on_start run of one project does not hold up triggers of other projects."""
    _start_gate_spec(projects_dir, tmp_path)
    other = tmp_path / "other"
    other.mkdir()
    (projects_dir / "q.fabrikant.yaml").write_text(
        f"name: q\nroot: {other}\nloops:\n  poll:\n    triggers:\n      - {{type: on_pr, repo: o/q}}\n"
        '    steps:\n      - {type: shell, cmd: "true"}\n'
    )
    s, _, polled, _ = _gated_sched(monkeypatch)
    _tick_at(monkeypatch, s, 26)
    assert polled == ["poll"]


def test_tick_on_start_covered_by_requeued_cron_run_gates_until_it_finishes(projects_dir, tmp_path, monkeypatch):
    """Restart: a requeued on_start cron is still running → no second fire, and the
    start gate holds the remaining triggers until it finishes (no premature opening
    via the in-memory dedup)."""
    _start_gate_spec(projects_dir, tmp_path)
    s, fired, polled, _ = _gated_sched(monkeypatch)
    gate = threading.Event()
    monkeypatch.setattr(scheduler, "restart_cron_gate", lambda n, ln: gate if (n, ln) == ("p", "refresh") else None)
    _tick_at(monkeypatch, s, 26)
    assert (fired, polled) == ([], [])  # no second on_start run, rest waits
    _tick_at(monkeypatch, s, 26)
    assert (fired, polled) == ([], [])
    gate.set()
    _tick_at(monkeypatch, s, 26)
    assert (fired, polled) == (["dispatch"], ["review"])  # refresh never fired


def test_tick_on_start_covered_by_finished_requeued_cron_run(projects_dir, tmp_path, monkeypatch):
    """Restart: the requeued on_start cron was already finished before the first tick →
    no second fire, and the gate is open immediately."""
    _start_gate_spec(projects_dir, tmp_path)
    s, fired, polled, _ = _gated_sched(monkeypatch)
    gate = threading.Event()
    gate.set()
    monkeypatch.setattr(scheduler, "restart_cron_gate", lambda n, ln: gate if (n, ln) == ("p", "refresh") else None)
    _tick_at(monkeypatch, s, 26)
    assert (fired, polled) == (["dispatch"], ["review"])


def test_tick_on_start_covered_by_queued_cron_record(projects_dir, tmp_path, monkeypatch):
    """Restart fallback without a gate: a persisted queued cron record of the loop
    covers the on_start fire (no duplicate); the gate holds until there is a
    completion event (here: gate-timeout path, the rest waits in the tick)."""
    _start_gate_spec(projects_dir, tmp_path)
    s, fired, polled, _ = _gated_sched(monkeypatch)
    monkeypatch.setattr(scheduler, "restart_cron_gate", lambda *_a: None)
    monkeypatch.setattr(scheduler, "inflight_trigger_event", lambda *_a: None)
    put_run(
        "p",
        {
            "id": "r-queued",
            "project": "p",
            "loop": "refresh",
            "trigger": "cron",
            "note": "",
            "status": "queued",
            "queued_vars": {},
            "started": "2026-11-03T10:00:00+00:00",
        },
    )
    _tick_at(monkeypatch, s, 26)
    assert (fired, polled) == ([], [])


def test_tick_cron_skipped_when_retry_chain_pending_starts_exactly_one_run(projects_dir, tmp_path, monkeypatch):
    """Regression (#290, ADR 0036 decision 2): a due pending chain → the cron tick
    is skipped and the chain starts the attempt — exactly one run, never two."""
    root = tmp_path / "proj"
    root.mkdir()
    (projects_dir / "p.fabrikant.yaml").write_text(
        f'name: p\nroot: {root}\nloops:\n  l:\n    triggers:\n      - {{type: cron, cron: "* * * * *"}}\n'
        "    retry: {max: 3, backoff: [30s, 40s]}\n"  # backoff < interval (otherwise a spec error)
        '    steps:\n      - {type: shell, cmd: "true"}\n'
    )
    now = datetime.now(UTC)
    store = retry_chains.ChainStore(path=tmp_path / "chains.json")
    store.create("p", "l", "cron:* * * * *", next_attempt_at=now - timedelta(minutes=1), last_run_id="r1", now=now)
    monkeypatch.setattr(retry_chains, "ChainStore", lambda: store)
    monkeypatch.setattr(retry_chains, "get_run", lambda rid, proj: None)
    fired, submitted = [], []
    monkeypatch.setattr(scheduler, "_safe_run", lambda n, ln, t, **kw: fired.append(t))
    monkeypatch.setattr("fabrikant.engine._get_run_pool", lambda: _FakePool(submitted))
    s = _FakeSched()
    s.tick()
    assert fired == []  # cron tick skipped (chain pending)
    assert len(submitted) == 1  # exactly the chain's attempt
    assert store.get("p", "l", "cron:* * * * *").is_claimed


def test_tick_skips_error_spec(projects_dir, monkeypatch):
    (projects_dir / "bad.fabrikant.yaml").write_text("name: bad\nroot: /nonexistent\nloops: {}\n")
    fired = []
    monkeypatch.setattr(scheduler, "_safe_run", lambda n, ln, t, **kw: fired.append(t))
    s = _FakeSched()
    s.tick()  # must not crash
    assert fired == []


def test_tick_on_file(projects_dir, tmp_path, monkeypatch):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "a.txt").write_text("x")
    (projects_dir / "p.fabrikant.yaml").write_text(
        f"name: p\nroot: {root}\nloops:\n  l:\n    triggers:\n"
        '      - {type: on_file, glob: "*.txt", debounce: 0}\n'
        '    steps:\n      - {type: shell, cmd: "true"}\n'
    )
    fired = []
    monkeypatch.setattr(scheduler, "_safe_run", lambda n, ln, t, **kw: fired.append(t))
    s = _FakeSched()
    s.tick()  # init
    s.tick()  # debounce=0 → fires
    assert len(fired) >= 1


# ---------------------------------------------------------------- _check_issue
def _issue(num, title="t", body="b"):
    return {"number": num, "title": title, "body": body}


def _mk_issue_test(monkeypatch, issues):
    s = _FakeSched()
    fired = []
    monkeypatch.setattr(scheduler, "_safe_run", lambda n, ln, t, **kw: fired.append((t, kw)))
    monkeypatch.setattr(gitops, "_gh_token", lambda role="dev": "tok")
    monkeypatch.setattr(gitops, "_gh_token_safe", lambda role="dev": "tok")
    monkeypatch.setattr(gitops, "_gh_api", lambda m, u, t, payload=None: list(issues))
    trig = {"repo": "o/r", "poll": 0}
    return s, fired, trig


def test_check_issue_first_poll_no_fire(monkeypatch):
    s, fired, trig = _mk_issue_test(monkeypatch, [_issue(1)])
    s._check_issue("p", "l", {"github": "o/r"}, trig)
    assert fired == []


def test_check_issue_new_fires(monkeypatch):
    s, fired, trig = _mk_issue_test(monkeypatch, [_issue(1)])
    s._check_issue("p", "l", {"github": "o/r"}, trig)
    monkeypatch.setattr(gitops, "_gh_api", lambda m, u, t, payload=None: [_issue(1), _issue(2, "new", "body")])
    s._check_issue("p", "l", {"github": "o/r"}, trig)
    assert len(fired) == 1
    assert fired[0][0] == "on_issue:#2"
    assert fired[0][1]["initial_vars"]["issue_number"] == 2
    assert fired[0][1]["initial_vars"]["issue_title"] == "new"


def test_check_issue_filters_prs(monkeypatch):
    s, fired, trig = _mk_issue_test(monkeypatch, [])
    s._check_issue("p", "l", {"github": "o/r"}, trig)
    monkeypatch.setattr(
        gitops, "_gh_api", lambda m, u, t, payload=None: [{"number": 5, "title": "pr", "pull_request": {}}]
    )
    s._check_issue("p", "l", {"github": "o/r"}, trig)
    assert fired == []  # PRs are filtered


def test_check_issue_no_repo(monkeypatch):
    s = _FakeSched()
    fired = []
    monkeypatch.setattr(scheduler, "_safe_run", lambda n, ln, t, **kw: fired.append(t))
    s._check_issue("p", "l", {}, {"type": "on_issue"})
    assert fired == []


def test_check_issue_no_token(monkeypatch):
    s = _FakeSched()
    fired = []
    api = []
    monkeypatch.setattr(scheduler, "_safe_run", lambda n, ln, t, **kw: fired.append(t))

    monkeypatch.setattr(gitops, "_gh_token_safe", lambda role="dev": "")
    monkeypatch.setattr(gitops, "_gh_api", lambda m, u, t, payload=None: api.append(1) or [])
    s._check_issue("p", "l", {"github": "o/r"}, {"repo": "o/r", "poll": 0})
    assert api == []
    assert fired == []


def test_check_issue_api_error(monkeypatch):
    s = _FakeSched()
    fired = []
    monkeypatch.setattr(scheduler, "_safe_run", lambda n, ln, t, **kw: fired.append(t))
    monkeypatch.setattr(gitops, "_gh_token", lambda role="dev": "tok")
    monkeypatch.setattr(gitops, "_gh_token_safe", lambda role="dev": "tok")

    def _boom(m, u, t, payload=None):
        raise RuntimeError("down")

    monkeypatch.setattr(gitops, "_gh_api", _boom)
    s._check_issue("p", "l", {"github": "o/r"}, {"repo": "o/r", "poll": 0})
    assert fired == []


# ---------------------------------------------------------------- _check_issue reconcile (ADR 0014)
def _write_run(num, status="pass", loop="l", project="p"):
    rec = {"id": f"{loop}-{num}-{status}", "loop": loop, "trigger": f"on_issue:#{num}", "status": status}
    put_run(project, rec)


def test_loop_run_triggers_reads_the_store():
    """Trigger strings of one project/loop from the SQL store, optionally filtered by status (#62)."""
    _write_run(1, status="running")
    _write_run(2, status="pass")
    _write_run(3, status="running", loop="other")
    _write_run(4, status="running", project="q")
    assert scheduler.loop_run_triggers("p", "l") == {"on_issue:#1", "on_issue:#2"}
    assert scheduler.loop_run_triggers("p", "l", scheduler.ACTIVE_RUN_STATUSES) == {"on_issue:#1"}
    assert scheduler.loop_run_triggers("missing", "l") == set()
    assert scheduler.loop_run_triggers("../p", "l") == set()  # invalid project name: no query


def test_loop_run_triggers_propagates_store_errors(monkeypatch):
    """A DB error is not swallowed: an incomplete set would break the reconcile idempotence (double run)."""
    from fabrikant.runstore import RunStoreError

    _write_run(1)

    def _down(*_args, **_kwargs):
        raise SQLAlchemyError("db down")

    monkeypatch.setattr(SqlRunStore, "_filter", _down)
    with pytest.raises((RunStoreError, SQLAlchemyError)):
        scheduler.loop_run_triggers("p", "l")


def _mk_reconcile_test(monkeypatch, issues, **trig_extra):
    """Fake API with pagination: returns `issues` (oldest first) page by page."""
    s = _FakeSched()
    fired, urls = [], []
    per = scheduler.GH_PER_PAGE

    def _api(m, u, t, payload=None):
        urls.append(u)
        page = int(u.split("&page=")[1].split("&")[0])
        return issues[(page - 1) * per : page * per]

    monkeypatch.setattr(scheduler, "_safe_run", lambda n, ln, t, **kw: fired.append(t))
    monkeypatch.setattr(gitops, "_gh_token", lambda role="dev": "tok")
    monkeypatch.setattr(gitops, "_gh_token_safe", lambda role="dev": "tok")
    monkeypatch.setattr(gitops, "_gh_api", _api)
    return s, fired, urls, {"repo": "o/r", "poll": 0, "reconcile": True, **trig_extra}


def test_check_issue_reconcile_first_poll_fires_on_backlog(monkeypatch, tmp_path):
    """The first poll fires on the existing backlog (oldest first), throttled to the default."""
    s, fired, urls, trig = _mk_reconcile_test(monkeypatch, [_issue(n) for n in (3, 5, 7)])
    s._check_issue("p", "l", {"github": "o/r"}, trig)
    assert fired == ["on_issue:#3", "on_issue:#5"]
    assert scheduler.DEFAULT_MAX_PER_POLL == 2
    assert "direction=asc" in urls[0]


def test_check_issue_reconcile_restart_skips_issues_with_any_run(monkeypatch, tmp_path):
    """New scheduler instance (restart): issues with a run (also a failed one) do not fire again."""
    _write_run(3, status="pass")
    _write_run(5, status="error")  # failed → no auto-retry
    _write_run(7, status="pass", loop="other")  # a different loop does not count
    s, fired, _, trig = _mk_reconcile_test(monkeypatch, [_issue(n) for n in (3, 5, 7, 9)])
    s._check_issue("p", "l", {"github": "o/r"}, trig)
    assert fired == ["on_issue:#7", "on_issue:#9"]


def test_check_issue_reconcile_no_second_run_for_pending_retry_chain(monkeypatch, tmp_path):
    """Regression (#290, builds on #258): #42 has run 0 (fail) and a pending retry chain
    with a claimed, not-yet-written attempt. The poll must not start a second run for
    #42 — the chain's attempt is the only run. Newly appeared #43 fires unchanged."""
    _write_run(42, status="fail")  # Run 0
    now = datetime.now(UTC)
    store = retry_chains.ChainStore(path=tmp_path / "chains.json")
    store.create("p", "l", "issue:o/r#42", next_attempt_at=now - timedelta(minutes=1), last_run_id="r1", now=now)
    assert store.claim("p", "l", "issue:o/r#42", "r2", now)  # attempt running (no record)
    s, fired, _, trig = _mk_reconcile_test(monkeypatch, [_issue(42), _issue(43)])
    s._check_issue("p", "l", {"github": "o/r"}, trig)
    assert fired == ["on_issue:#43"]
    chain = store.get("p", "l", "issue:o/r#42")
    assert (chain.state, chain.claimed_run_id) == (retry_chains.ChainState.PENDING, "r2")  # untouched


def test_check_issue_reconcile_throttle_and_progress(monkeypatch, tmp_path):
    """max_per_poll limits per poll; follow-up polls work off the rest."""
    s, fired, _, trig = _mk_reconcile_test(monkeypatch, [_issue(n) for n in (1, 2, 3)], max_per_poll=1)
    for _ in range(4):
        s._check_issue("p", "l", {"github": "o/r"}, trig)
        if fired:
            _write_run(int(fired[-1].split("#")[1]))  # run record like engine.run_loop
    assert fired == ["on_issue:#1", "on_issue:#2", "on_issue:#3"]


def test_check_issue_reconcile_paginates_past_processed_page(monkeypatch, tmp_path):
    """First page fully processed → the next page is read; then stop."""
    per = scheduler.GH_PER_PAGE
    for n in range(1, per + 1):
        _write_run(n)
    issues = [_issue(n) for n in range(1, per + 3)]
    s, fired, urls, trig = _mk_reconcile_test(monkeypatch, issues)
    s._check_issue("p", "l", {"github": "o/r"}, trig)
    assert fired == [f"on_issue:#{per + 1}", f"on_issue:#{per + 2}"]
    assert len(urls) == 2


def test_check_issue_reconcile_label_filter_and_prs(monkeypatch, tmp_path):
    """Labels go (quoted) to the API; PRs from the issues API do not fire."""
    items = [{"number": 1, "title": "pr", "pull_request": {}}, _issue(2)]
    s, fired, urls, trig = _mk_reconcile_test(monkeypatch, items, labels=["ready for development"])
    s._check_issue("p", "l", {"github": "o/r"}, trig)
    assert fired == ["on_issue:#2"]
    assert "&labels=ready%20for%20development" in urls[0]


def test_check_issue_reconcile_invalid_max_per_poll_clamped(monkeypatch, tmp_path):
    s, fired, _, trig = _mk_reconcile_test(monkeypatch, [_issue(1), _issue(2)], max_per_poll=0)
    s._check_issue("p", "l", {"github": "o/r"}, trig)
    assert fired == ["on_issue:#1"]


# ---------------------------------------------------------------- skip_blocked (ADR 0031)
def _dep_issue(num, total_blocked_by=0):
    return {**_issue(num), "issue_dependencies_summary": {"blocked_by": 0, "total_blocked_by": total_blocked_by}}


def _mk_blocked_test(monkeypatch, tmp_path, issues, blockers: dict[int, list[tuple]]):
    """Reconcile test with a fake blocker API: `blockers` = {issue: [(number, state[, state_reason]), …]}."""
    s, fired, _, trig = _mk_reconcile_test(monkeypatch, issues, skip_blocked=True)
    dep_calls: list[int] = []

    def _blocked_by(repo, number, tok, kind="blocked_by"):
        dep_calls.append(number)
        return [
            {"number": b[0], "state": b[1], "state_reason": b[2] if len(b) > 2 else None}
            for b in blockers.get(number, [])
        ]

    monkeypatch.setattr(gitops, "_gh_dependencies", _blocked_by)
    return s, fired, trig, dep_calls


def test_skip_blocked_skips_open_blockers_without_using_quota(monkeypatch, tmp_path):
    """A blocked issue does not start and uses no max_per_poll quota."""
    issues = [_dep_issue(1, 1), _dep_issue(2), _dep_issue(3)]
    s, fired, trig, _ = _mk_blocked_test(monkeypatch, tmp_path, issues, {1: [(9, "open")]})
    s._check_issue("p", "l", {"github": "o/r"}, trig)
    assert fired == ["on_issue:#2", "on_issue:#3"]


def test_skip_blocked_completed_blockers_do_not_block(monkeypatch, tmp_path):
    """A blocker closed as completed (PR merged) = done; old issues without a reason likewise."""
    blockers = {1: [(8, "closed", "completed"), (9, "closed")]}
    s, fired, trig, _ = _mk_blocked_test(monkeypatch, tmp_path, [_dep_issue(1, 2)], blockers)
    s._check_issue("p", "l", {"github": "o/r"}, trig)
    assert fired == ["on_issue:#1"]


@pytest.mark.parametrize("reason", ["duplicate", "not_planned"])
def test_skip_blocked_duplicate_or_not_planned_still_blocks(monkeypatch, tmp_path, logs, reason):
    """The preparatory work is still missing → the issue waits; the reason is in the log."""
    s, fired, trig, _ = _mk_blocked_test(monkeypatch, tmp_path, [_dep_issue(1, 1)], {1: [(9, "closed", reason)]})
    s._check_issue("p", "l", {"github": "o/r"}, trig)
    assert fired == []
    assert f"#9 ({reason})" in logs()


def test_skip_blocked_fires_after_blocker_closes(monkeypatch, tmp_path):
    """No run record for the blocked issue → a later poll starts it."""
    blockers: dict[int, list[tuple]] = {1: [(9, "open")]}
    s, fired, trig, _ = _mk_blocked_test(monkeypatch, tmp_path, [_dep_issue(1, 1)], blockers)
    s._check_issue("p", "l", {"github": "o/r"}, trig)
    assert fired == []
    blockers[1] = [(9, "closed", "completed")]
    s._check_issue("p", "l", {"github": "o/r"}, trig)
    assert fired == ["on_issue:#1"]


def test_skip_blocked_uses_summary_to_avoid_calls(monkeypatch, tmp_path):
    """Without blockers (or without a summary, e.g. an old API) no dependency call."""
    issues = [_dep_issue(1), _issue(2), _dep_issue(3, 1)]
    s, fired, trig, dep_calls = _mk_blocked_test(monkeypatch, tmp_path, issues, {})
    trig["max_per_poll"] = 5
    s._check_issue("p", "l", {"github": "o/r"}, trig)
    assert fired == ["on_issue:#1", "on_issue:#2", "on_issue:#3"]
    assert dep_calls == [3]


def test_skip_blocked_api_error_fails_closed(monkeypatch, tmp_path):
    """Dependency API error → poll aborts, nothing starts."""
    s, fired, trig, _ = _mk_blocked_test(monkeypatch, tmp_path, [_dep_issue(1, 1), _dep_issue(2)], {})

    def _boom(repo, number, tok, kind="blocked_by"):
        raise RuntimeError("HTTP 502")

    monkeypatch.setattr(gitops, "_gh_dependencies", _boom)
    s._check_issue("p", "l", {"github": "o/r"}, trig)
    assert fired == []


def test_skip_blocked_off_ignores_dependencies(monkeypatch, tmp_path):
    """Without skip_blocked the behavior is unchanged (no dependency call)."""
    s, fired, _, trig = _mk_reconcile_test(monkeypatch, [_dep_issue(1, 1)])
    monkeypatch.setattr(gitops, "_gh_dependencies", lambda *a: pytest.fail("no call expected"))
    s._check_issue("p", "l", {"github": "o/r"}, trig)
    assert fired == ["on_issue:#1"]


def test_skip_blocked_logs_only_on_change(monkeypatch, tmp_path, logs):
    blockers: dict[int, list[tuple]] = {1: [(9, "open")]}
    s, _, trig, _ = _mk_blocked_test(monkeypatch, tmp_path, [_dep_issue(1, 2)], blockers)
    s._check_issue("p", "l", {"github": "o/r"}, trig)
    s._check_issue("p", "l", {"github": "o/r"}, trig)
    assert logs().count("wartet auf Blocker: #9\n") == 1
    blockers[1] = [(9, "open"), (10, "open")]
    s._check_issue("p", "l", {"github": "o/r"}, trig)
    assert "#9, #10" in logs()


def test_check_issue_reconcile_unexpected_run_read_error_aborts_poll(monkeypatch, tmp_path, logs):
    """An unexpected error reading the run records aborts the reconcile poll
    (no fire) — no duplicate run when a run record exists."""
    s, fired, _, trig = _mk_reconcile_test(monkeypatch, [_issue(1), _issue(2)])

    def _boom(project, loop, statuses=None):
        raise PermissionError("simulated")

    monkeypatch.setattr(scheduler, "loop_run_triggers", _boom)
    s._check_issue("p", "l", {"github": "o/r"}, trig)
    assert fired == []  # poll aborted, nothing fired
    out = logs()
    assert "on_issue poll o/r failed" in out


# ---------------------------------------------------------------- _check_stale_runs
def test_stale_runs_marks_old_running(runs_dir, projects_dir, tmp_path, monkeypatch):
    root = tmp_path / "proj"
    root.mkdir()
    (projects_dir / "p.fabrikant.yaml").write_text(
        f'name: p\nroot: {root}\nloops:\n  l:\n    steps:\n      - {{type: shell, cmd: "true"}}\n'
    )
    # run from 10h ago in 'running' → stale (default limit 6h)
    old = time.time() - 10 * 3600
    from datetime import datetime

    started = datetime.fromtimestamp(old, tz=UTC).isoformat()
    put_run("p", {"id": "r1", "project": "p", "loop": "l", "status": "running", "started": started})
    sent = []
    monkeypatch.setattr(scheduler, "_notify", lambda spec, rec, **kw: sent.append(1) or [])
    s = _FakeSched()
    s._check_stale_runs()
    rec = stored_run("r1", "p")
    assert rec["status"] == "error"
    assert rec["error"] == t("runs.stale_error", hours="6")
    assert rec["failure_kind"] == "interrupted"  # ADR 0035: Dead-Man's-Switch → interrupted


def _run_start_event(run_id: str, seq: int, ts: str) -> None:
    """Seed a ``run_start`` session-log event for a stored run (as a start/resume does)."""
    sql_store().session_log.event(run_id, seq, ts, "run_start", "", "", "", '{"loop": "l", "trigger": "approve"}')


def test_stale_runs_leaves_resumed_run_alone_when_resumed_execution_is_young(runs_dir):
    """#711: time paused at a gate does not count; age is measured from the latest run_start (resume)."""
    started = datetime.fromtimestamp(time.time() - 10 * 3600, tz=UTC).isoformat()
    put_run("p", {"id": "r1", "project": "p", "loop": "l", "status": "running", "started": started})
    _run_start_event("r1", 1, started)
    _run_start_event("r1", 2, datetime.fromtimestamp(time.time() - 45 * 60, tz=UTC).isoformat())
    _FakeSched()._check_stale_runs()
    assert stored_run("r1", "p")["status"] == "running"


def test_stale_runs_reaps_resumed_run_whose_resumed_execution_exceeded_limit(runs_dir, monkeypatch):
    """#711: a resumed run still stuck longer than the limit since its latest start is reaped as today."""
    from fabrikant import metrics

    started = datetime.fromtimestamp(time.time() - 16 * 3600, tz=UTC).isoformat()
    resumed = datetime.fromtimestamp(time.time() - 7 * 3600, tz=UTC).isoformat()
    put_run("p", {"id": "r1", "project": "p", "loop": "l", "status": "running", "started": started})
    _run_start_event("r1", 1, started)
    _run_start_event("r1", 2, resumed)
    monkeypatch.setattr(scheduler, "_notify", lambda spec, rec, **kw: [])
    before = metrics.FABRIKANT_REAPED_RUNS_TOTAL.value(reason="stale")
    _FakeSched()._check_stale_runs()
    rec = stored_run("r1", "p")
    assert rec["status"] == "error"
    assert rec["error"] == t("runs.stale_error", hours="6")
    assert rec["failure_kind"] == "interrupted"
    assert metrics.FABRIKANT_REAPED_RUNS_TOTAL.value(reason="stale") == before + 1


def test_stale_runs_increments_reaped_metric(runs_dir, projects_dir, tmp_path, monkeypatch):
    """The dead man's switch increments the reaper KPI (production wiring)."""
    from datetime import datetime

    from fabrikant import metrics

    root = tmp_path / "proj"
    root.mkdir()
    (projects_dir / "p.fabrikant.yaml").write_text(
        f'name: p\nroot: {root}\nloops:\n  l:\n    steps:\n      - {{type: shell, cmd: "true"}}\n'
    )
    old = time.time() - 10 * 3600
    started = datetime.fromtimestamp(old, tz=UTC).isoformat()
    put_run("p", {"id": "r1", "project": "p", "loop": "l", "status": "running", "started": started})
    monkeypatch.setattr(scheduler, "_notify", lambda spec, rec, **kw: [])
    before = metrics.FABRIKANT_REAPED_RUNS_TOTAL.value(reason="stale")
    s = _FakeSched()
    s._check_stale_runs()
    # stale run → error + exactly one counter increment.
    rec = stored_run("r1", "p")
    assert rec["status"] == "error"
    assert metrics.FABRIKANT_REAPED_RUNS_TOTAL.value(reason="stale") == before + 1


def test_stale_runs_log_reports_delivered_and_failed_channels(runs_dir, projects_dir, monkeypatch, logs):
    started = datetime.fromtimestamp(time.time() - 10 * 3600, tz=UTC).isoformat()
    put_run("p", {"id": "r1", "project": "p", "loop": "l", "status": "running", "started": started})
    results = [ChannelResult("slack:200", ok=True), ChannelResult("dd:500", ok=False)]
    monkeypatch.setattr(scheduler, "_notify", lambda spec, rec, **kw: results)

    _FakeSched()._check_stale_runs()

    assert f"{alert_summary(results)}\n" in logs()


def test_stale_runs_ignores_fresh(runs_dir, monkeypatch):
    """A young running run whose owner still holds its liveness lease is left alone (ADR 0099)."""
    from datetime import datetime

    started = datetime.now(UTC).isoformat()
    put_run("p", {"id": "r1", "project": "p", "loop": "l", "status": "running", "started": started})
    monkeypatch.setattr(scheduler.run_lease, "is_held", lambda *a, **k: True)
    s = _FakeSched()
    s._check_stale_runs()
    rec = stored_run("r1", "p")
    assert rec["status"] == "running"  # unchanged


def test_stale_runs_reaps_young_run_whose_lease_expired(runs_dir, projects_dir, tmp_path, monkeypatch, logs):
    """#605/ADR 0099: a young 'running' run with an expired shared store lease row (owner process gone) is
    ``interrupted`` at once, not after the stale-hours limit — so retry/reconcile can pick the work up."""
    from datetime import datetime

    root = tmp_path / "proj"
    root.mkdir()
    (projects_dir / "p.fabrikant.yaml").write_text(
        f'name: p\nroot: {root}\nloops:\n  l:\n    steps:\n      - {{type: shell, cmd: "true"}}\n'
    )
    started = datetime.now(UTC).isoformat()
    put_run("p", {"id": "r1", "project": "p", "loop": "l", "status": "running", "started": started})
    assert STORE.run_lease_claim("p", "r1", "other-host:1:x", time.time() - 10 * 3600) is True
    monkeypatch.setattr(scheduler, "_notify", lambda spec, rec, **kw: [])
    _FakeSched()._check_stale_runs()
    rec = stored_run("r1", "p")
    assert rec["status"] == "error"
    assert rec["error"] == t("runs.orphaned_error")
    assert rec["failure_kind"] == "interrupted"
    line = logs()
    assert "orphaned run r1" in line and "STALE RUN" not in line


def test_stale_runs_does_not_reap_young_run_without_a_store_lease_row(runs_dir):
    """ADR 0099: a young run with no shared store lease row is not assumed orphaned (degraded/file-lease-only
    mode, or a live foreign process): it waits for the stale-age limit."""
    started = datetime.now(UTC).isoformat()
    put_run("p", {"id": "r1", "project": "p", "loop": "l", "status": "running", "started": started})
    _FakeSched()._check_stale_runs()
    assert stored_run("r1", "p")["status"] == "running"


def test_stale_runs_skips_malformed_started_timestamp(runs_dir):
    put_run("p", {"id": "bad", "project": "p", "loop": "l", "status": "running", "started": "not-a-timestamp"})
    _FakeSched()._check_stale_runs()
    assert stored_run("bad", "p")["status"] == "running"


def test_stale_runs_does_not_reap_live_foreign_run(runs_dir):
    """ADR 0099: a fresh shared store lease held by another owner keeps the young run alive."""
    started = datetime.now(UTC).isoformat()
    put_run("p", {"id": "r1", "project": "p", "loop": "l", "status": "running", "started": started})
    assert STORE.run_lease_claim("p", "r1", "other-host:1:x", time.time()) is True
    _FakeSched()._check_stale_runs()
    assert stored_run("r1", "p")["status"] == "running"
    assert STORE.run_lease("p", "r1") is not None


@pytest.mark.parametrize("old", [True, False], ids=["stale", "orphaned"])
def test_stale_runs_books_a_cancel_requested_run_canceled_without_retry(runs_dir, monkeypatch, old):
    """ADR 0098/0099: a run a human asked to cancel is booked ``canceled``, never retried and no failure."""
    started = (
        datetime.fromtimestamp(time.time() - 10 * 3600, tz=UTC).isoformat() if old else datetime.now(UTC).isoformat()
    )
    put_run(
        "p",
        {
            "id": "r1",
            "project": "p",
            "loop": "l",
            "status": "running",
            "started": started,
            "cancel_requested_at": datetime.now(UTC).isoformat(),
            "cancel_requested_by": "ann",
        },
    )
    if not old:
        assert STORE.run_lease_claim("p", "r1", "other-host:1:x", time.time() - 10 * 3600) is True
    monkeypatch.setattr(scheduler, "_notify", lambda *a, **k: pytest.fail("no alert for a canceled run"))
    monkeypatch.setattr(retry_chains, "on_run_finished_safe", lambda *a, **k: pytest.fail("never retry"))
    _FakeSched()._check_stale_runs()
    rec = stored_run("r1", "p")
    assert rec["status"] == "canceled"
    assert rec["cancel_requested_by"] == "ann"
    assert not rec.get("failure_kind")
    assert STORE.run_lease("p", "r1") is None


@pytest.mark.parametrize(
    ("lang", "stale_prefix", "orphaned_prefix"),
    [("en", "stale:", "orphaned:"), ("de", "veraltet:", "verwaist:")],
)
def test_stale_reap_error_text_is_localized(runs_dir, monkeypatch, lang, stale_prefix, orphaned_prefix):
    """ADR 0099: the stored reap error goes through the message catalogs (en/de), never hard-coded English."""
    monkeypatch.setenv("FABRIKANT_LANG", lang)
    put_run(
        "p",
        {
            "id": "old",
            "project": "p",
            "loop": "l",
            "status": "running",
            "started": datetime.fromtimestamp(time.time() - 10 * 3600, tz=UTC).isoformat(),
        },
    )
    put_run(
        "p",
        {"id": "young", "project": "p", "loop": "l", "status": "running", "started": datetime.now(UTC).isoformat()},
    )
    assert STORE.run_lease_claim("p", "young", "other-host:1:x", time.time() - 10 * 3600) is True
    monkeypatch.setattr(scheduler, "_notify", lambda *a, **k: [])
    _FakeSched()._check_stale_runs()
    assert stored_run("old", "p")["error"].startswith(stale_prefix)
    assert stored_run("young", "p")["error"].startswith(orphaned_prefix)


def test_requeue_approved_swallows_errors(monkeypatch, logs):
    """The periodic requeue (ADR 0099) is best effort: a broken sweep never stops the tick."""

    def _boom():
        raise RuntimeError("store down")

    monkeypatch.setattr("fabrikant.chat.requeue_approved_runs", _boom)
    scheduler.Scheduler._requeue_approved()  # does not raise
    assert "approved runs" in logs()


def test_tick_requeues_approved_runs_on_the_sixtieth_tick(projects_dir, monkeypatch):
    """ADR 0099: the tick itself runs the approved-run requeue (with the stale sweep, ~every 2 min) — the
    wiring that picks up a decision a CLI process recorded and then exited."""
    calls: list[bool] = []
    monkeypatch.setattr("fabrikant.chat.requeue_approved_runs", lambda: calls.append(True) or [])
    s = _FakeSched()
    for _ in range(59):
        s.tick()
    assert calls == []  # not on every tick
    s.tick()
    assert calls == [True]


def test_tripped_kill_switch_does_not_requeue_approved_runs(monkeypatch):
    """ADR 0091/0099: the requeue runs only after the kill-switch check — a tripped switch resumes nothing."""
    from fabrikant import observability_live as live

    calls: list[int] = []
    monkeypatch.setattr("fabrikant.chat.requeue_approved_runs", lambda: calls.append(1) or [])
    ks = live.OrchestratorKillSwitch(live.Consequence.STOP, tail=live.AlertTailSink())
    ks.stopped = True
    s = Scheduler(ks)
    s._tick_n = 59  # the next tick is the 60th: where the periodic requeue would run
    s.tick()
    assert calls == []


def test_requeue_approved_requeues_an_approval_queued_run(runs_dir, monkeypatch):
    """ADR 0099: ``Scheduler._requeue_approved`` hands a run whose approval was queued elsewhere (no process
    resumed it) to the resume worker."""
    from fabrikant import chat

    put_run(
        "p",
        {
            "id": "r1",
            "project": "p",
            "loop": "l",
            "status": "needs_approval",
            "started": datetime.now(UTC).isoformat(),
            "approval_queued": datetime.now(UTC).isoformat(),
            "approved_by": "cli:ann",
        },
    )
    started: list[str] = []
    monkeypatch.setattr(chat, "_start_resume_worker", lambda project, run: started.append(run["id"]) or True)
    scheduler.Scheduler._requeue_approved()
    assert started == ["r1"]


def test_stale_runs_ignores_non_running(runs_dir, monkeypatch):
    put_run("p", {"id": "r1", "project": "p", "loop": "l", "status": "pass"})
    s = _FakeSched()
    s._check_stale_runs()
    rec = stored_run("r1", "p")
    assert rec["status"] == "pass"


def _reap_stale() -> list:
    _FakeSched()._check_stale_runs()
    return []


@pytest.mark.parametrize("reap", [_reap_stale, runs.reap_orphaned_runs], ids=["stale", "orphaned"])
def test_reaping_rolls_back_when_the_db_write_fails(projects_dir, monkeypatch, reap):
    """A failing transaction leaves run and child rows untouched (SQL counterpart of the atomic rename)."""
    started = datetime.fromtimestamp(time.time() - 10 * 3600, tz=UTC).isoformat()
    step = {"name": "s", "type": "shell", "status": "pass"}
    put_run("p", {"id": "r1", "loop": "l", "status": "running", "started": started, "steps": [step]})
    before = stored_run("r1", "p")
    save = SqlRunStore._save

    def _save_then_fail(conn, rows, *, exists):
        save(conn, rows, exists=exists)
        raise SQLAlchemyError("simulated crash before commit")

    monkeypatch.setattr(SqlRunStore, "_save", staticmethod(_save_then_fail))
    monkeypatch.setattr(scheduler, "_notify", lambda spec, rec, **kw: [])
    assert reap() == []
    assert stored_run("r1", "p") == before


# ---------------------------------------------------------------- on_issue priority_labels (ADR 0021)
PRIO = ["p0", "p1", "p2", "p3"]


def _prio_issue(num, *labels):
    return {**_issue(num), "labels": [{"name": x} for x in labels]}


def test_priority_rank():
    def rank(*labels):
        return scheduler._priority_rank(_issue_from(_prio_issue(1, *labels)), PRIO)

    assert rank("fabrikant", "p2") == 2
    assert rank("p3", "p1") == 1  # the highest tier wins
    assert rank("fabrikant") == len(PRIO)
    for labels in (None, ["p0"]):  # missing or no label objects in the GitHub payload
        issue = _issue_from({"number": 1, "labels": labels})
        assert scheduler._priority_rank(issue, PRIO) == len(PRIO)


def test_check_issue_reconcile_priority_before_age(monkeypatch, tmp_path):
    """Higher priority before age; same tier oldest first; unlabeled last."""
    issues = [_prio_issue(1), _prio_issue(2, "p3"), _prio_issue(3, "p1"), _prio_issue(4, "p0"), _prio_issue(5, "p1")]
    s, fired, _, trig = _mk_reconcile_test(monkeypatch, issues, max_per_poll=3, priority_labels=PRIO)
    s._check_issue("p", "l", {"github": "o/r"}, trig)
    assert fired == ["on_issue:#4", "on_issue:#3", "on_issue:#5"]


def test_check_issue_reconcile_priority_reads_all_pages(monkeypatch, tmp_path):
    """With priorities no lazy abort: a p0 on page 2 beats older unlabeled issues."""
    per = scheduler.GH_PER_PAGE
    issues = [_prio_issue(n) for n in range(1, per + 1)] + [_prio_issue(per + 1, "p0")]
    s, fired, urls, trig = _mk_reconcile_test(monkeypatch, issues, max_per_poll=1, priority_labels=PRIO)
    s._check_issue("p", "l", {"github": "o/r"}, trig)
    assert fired == [f"on_issue:#{per + 1}"]
    assert len(urls) == 2


def test_check_issue_reconcile_priority_skips_processed(monkeypatch, tmp_path):
    _write_run(2, status="error")
    issues = [_prio_issue(1, "p2"), _prio_issue(2, "p0")]
    s, fired, _, trig = _mk_reconcile_test(monkeypatch, issues, priority_labels=PRIO)
    s._check_issue("p", "l", {"github": "o/r"}, trig)
    assert fired == ["on_issue:#1"]


def test_check_issue_event_mode_priority_order(monkeypatch):
    """Event mode: several new issues in one poll fire by priority."""
    s, fired, trig = _mk_issue_test(monkeypatch, [_prio_issue(1)])
    trig["priority_labels"] = PRIO
    s._check_issue("p", "l", {"github": "o/r"}, trig)
    new = [_prio_issue(3, "p2"), _prio_issue(2, "p0"), _prio_issue(1)]
    monkeypatch.setattr(gitops, "_gh_api", lambda m, u, t, payload=None: list(new))
    s._check_issue("p", "l", {"github": "o/r"}, trig)
    assert [t for t, _ in fired] == ["on_issue:#2", "on_issue:#3"]


def test_check_issue_event_mode_priority_same_tier_oldest_first(monkeypatch):
    """Event mode reads newest first — within a tier still oldest first."""
    s, fired, trig = _mk_issue_test(monkeypatch, [_prio_issue(1)])
    trig["priority_labels"] = PRIO
    s._check_issue("p", "l", {"github": "o/r"}, trig)
    new = [_prio_issue(4, "p1"), _prio_issue(3), _prio_issue(2, "p1"), _prio_issue(1)]
    monkeypatch.setattr(gitops, "_gh_api", lambda m, u, t, payload=None: list(new))
    s._check_issue("p", "l", {"github": "o/r"}, trig)
    assert [t for t, _ in fired] == ["on_issue:#2", "on_issue:#4", "on_issue:#3"]


# ---------------------------------------------------------------- reap_orphaned_runs
def test_reap_orphaned_runs_restart(runs_dir, monkeypatch):
    """running → error (reason+finished), needs_approval unchanged, no alert,
    and r1 afterwards no longer counts as active (loop_run_triggers)."""
    rec = {"id": "r1", "project": "p", "loop": "l", "trigger": "on_pr:#1", "status": "running"}
    appr = {"id": "r2", "project": "p", "loop": "l", "trigger": "on_pr:#2", "status": "needs_approval"}
    put_run("p", rec)
    put_run("p", appr)
    appr = stored_run("r2", "p")
    sent = []
    monkeypatch.setattr(scheduler, "_notify", lambda spec, r, **kw: sent.append(1) or [])
    assert runs.reap_orphaned_runs() == ["r1"]
    got = stored_run("r1", "p")
    assert got["status"] == "error"
    assert got["error"] == "abgebrochen: fabrikant serve neu gestartet"
    assert got["finished"]
    assert got["failure_kind"] == "interrupted"  # ADR 0035: reaper → interrupted
    assert stored_run("r2", "p") == appr
    assert sent == []
    active = scheduler.loop_run_triggers("p", "l", scheduler.ACTIVE_RUN_STATUSES)
    assert active == {"on_pr:#2"}


def test_reap_orphaned_runs_no_runs_dir(tmp_path, monkeypatch):
    from fabrikant import runs

    monkeypatch.setattr(config, "RUNS_DIR", tmp_path / "missing")
    assert runs.reap_orphaned_runs() == []


def test_reap_orphaned_runs_records_last_completed_and_inflight_step(runs_dir, monkeypatch):
    """#788: the reaper surfaces the step progress from the session log into the interrupted run record."""
    from fabrikant import sessionlog

    put_run("p", {"id": "r3", "project": "p", "loop": "l", "status": "running"})
    lg = sessionlog.SessionLog("r3", "p", "l")
    lg.start()
    lg.event("step_start", step_name="develop", step_type="agent")
    lg.event("step_done", step_name="develop", step_type="agent", status="pass")
    lg.event("step_start", step_name="test", step_type="shell")
    monkeypatch.setattr(scheduler, "_notify", lambda spec, rec, **kw: [])

    assert runs.reap_orphaned_runs() == ["r3"]

    rec = stored_run("r3", "p")
    assert rec["status"] == "error"
    assert rec["failure_kind"] == "interrupted"
    assert rec["error"] == (
        f"{t('runs.restart_error')} — {t('runs.interrupted_last_completed', step='develop')}; "
        f"{t('runs.interrupted_during', step='test')}"
    )


def test_stale_reaper_records_last_completed_step(runs_dir, monkeypatch):
    """#788: dead-man's-switch reaps name the failed reason and last completed step."""
    from fabrikant import sessionlog

    started = datetime.now(UTC).isoformat()
    put_run("p", {"id": "r4", "project": "p", "loop": "l", "status": "running", "started": started})
    assert STORE.run_lease_claim("p", "r4", "other-host:1:x", time.time() - 10 * 3600) is True
    lg = sessionlog.SessionLog("r4", "p", "l")
    lg.start()
    lg.event("step_start", step_name="develop", step_type="agent")
    lg.event("step_done", step_name="develop", step_type="agent", status="pass")
    monkeypatch.setattr(scheduler, "_notify", lambda spec, rec, **kw: [])

    _FakeSched()._check_stale_runs()

    rec = stored_run("r4", "p")
    assert rec["status"] == "error"
    assert rec["failure_kind"] == "interrupted"
    assert rec["error"] == f"{t('runs.orphaned_error')} — {t('runs.interrupted_last_completed', step='develop')}"


def test_cron_matches_zero_step_is_invalid():
    from datetime import datetime

    from fabrikant.scheduler import cron_matches

    assert cron_matches("*/0 * * * *", datetime(2026, 1, 1, 12, 0)) is False


def test_trigger_vars_helpers():
    from fabrikant.hosting.github import _pr_from
    from fabrikant.scheduler import issue_vars, pr_vars

    assert issue_vars(_issue_from({"number": 1, "title": "t", "body": None})) == {
        "issue_number": 1,
        "issue_title": "t",
        "issue_body": "",
        "issue_commit_type": "chore",
    }
    v = pr_vars(_pr_from({"number": 7, "title": "t", "html_url": "u", "head": {"ref": "b", "sha": "s"}}))
    assert (v["pr_number"], v["pr_head_ref"], v["pr_head_sha"], v["pr_body"]) == (7, "b", "s", "")


def test_cron_chain_pending_tolerates_corrupt_store(monkeypatch, tmp_path):
    from fabrikant import retry_chains
    from fabrikant.scheduler import _cron_chain_pending

    path = tmp_path / "retry-chains.json"
    path.write_text("{broken")
    store = retry_chains.ChainStore(path)
    monkeypatch.setattr(retry_chains, "ChainStore", lambda: store)
    spec = {"loops": {"l": {"triggers": [{"type": "cron", "cron": "* * * * *"}]}}}
    assert _cron_chain_pending("p", "l", spec) is False


# ---------------------------------------------------------------- the stale check of decision requests (#378)
def test_tick_checks_pending_requests_for_staleness_every_reconcile(projects_dir, monkeypatch):
    from fabrikant import chat
    from fabrikant.decisions import staleness

    calls = []
    monkeypatch.setattr(staleness, "reconcile_pending", lambda wake=None: calls.append(wake) or [])
    s = _FakeSched()
    for _ in range(scheduler.HUMAN_INPUT_RECONCILE_TICKS):
        s.tick()
    assert calls == [chat.wake_waiting_run]  # once per reconcile period, ending runs with the server's waker


def test_a_failing_stale_check_never_stops_the_tick(monkeypatch, logs):
    from fabrikant.decisions import staleness

    def broken(wake=None):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(staleness, "reconcile_pending", broken)
    Scheduler._reconcile_stale_requests()
    assert "database is locked" in logs()


def test_tripped_kill_switch_holds_back_the_tick(monkeypatch):
    """ADR 0091 decision 5: the scheduler ticks the kill-switch and starts nothing while it blocks."""
    from fabrikant import observability_live as live
    from fabrikant.scheduler import Scheduler

    ks = live.OrchestratorKillSwitch(live.Consequence.STOP, tail=live.AlertTailSink())
    ks.stopped = True
    loaded: list[int] = []
    monkeypatch.setattr("fabrikant.scheduler.load_projects", lambda: loaded.append(1) or {})
    Scheduler(ks).tick()
    assert loaded == [] and len(ks.switch.audit) == 0  # the tick sampled (healthy) and returned early
    ks.stopped = False
    monkeypatch.setattr("fabrikant.scheduler.retry_chains.start_due_attempts", lambda projects: None)
    Scheduler(ks).tick()
    assert loaded == [1]
