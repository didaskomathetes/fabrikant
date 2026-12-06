"""`lane: system`: light, worktree-less loops run in the bounded system lane, not the worker pool, so a token refresh never queues
behind long agent runs (with FABRIKANT_WORKERS=1 a queued refresh let the tokens expire and every later run fail
with 401)."""

from __future__ import annotations

import threading
import time

import pytest

from fabrikant import config, engine
from fabrikant.launcher.inprocess import InProcessLauncher
from fabrikant.runs import lane_step_defaults
from fabrikant.specs import _validate_spec


def _spec(tmp_path, loop: dict) -> dict:
    return {"name": "p", "root": str(tmp_path), "loops": {"l": loop}}


SHELL = {"type": "shell", "cmd": "true"}


# ---------------------------------------------------------------- validation
def test_system_lane_accepts_light_worktree_less_loop(tmp_path):
    loop = {"lane": "system", "worktree": False, "steps": [SHELL, {"type": "pr_merge", "pr": "1"}]}
    _validate_spec(_spec(tmp_path, loop))


@pytest.mark.parametrize(
    ("loop", "message"),
    [
        ({"lane": "system", "steps": [SHELL]}, "worktree: false"),
        ({"lane": "system", "worktree": False, "steps": [SHELL, {"type": "llm", "prompt": "x"}]}, "llm"),
        ({"lane": "system", "worktree": False, "steps": [{**SHELL, "sandboxed": True}]}, "sandboxed"),
    ],
)
def test_system_lane_refuses_heavy_or_worktree_loops(tmp_path, loop, message):
    with pytest.raises(ValueError, match=message):
        _validate_spec(_spec(tmp_path, loop))


def test_unknown_lane_is_refused(tmp_path):
    with pytest.raises(ValueError, match="lane"):
        _validate_spec(_spec(tmp_path, {"lane": "fast", "worktree": False, "steps": [SHELL]}))


# ---------------------------------------------------------------- dispatch
class _RecordingLauncher:
    def __init__(self):
        self.pool, self.system, self.priority = [], [], []

    def submit(self, work):
        self.pool.append(work)

    def submit_system(self, work):
        self.system.append(work)

    def submit_priority(self, work):
        self.priority.append(work)


@pytest.fixture
def launcher(monkeypatch):
    rec = _RecordingLauncher()
    monkeypatch.setattr(engine, "_get_launcher", lambda: rec)
    monkeypatch.setattr(engine, "_queued_triggers", {})
    return rec


@pytest.mark.parametrize(("lane", "expect_system"), [("system", True), ("default", False), (None, False)])
def test_safe_run_dispatches_by_lane(monkeypatch, launcher, lane, expect_system):
    loop = {"worktree": False, "steps": [SHELL], **({"lane": lane} if lane else {})}
    monkeypatch.setattr(engine, "load_projects", lambda: {"p": {"loops": {"l": loop}}})
    engine._safe_run("p", "l", "cron")
    assert (len(launcher.system), len(launcher.pool)) == ((1, 0) if expect_system else (0, 1))
    assert launcher.priority == []  # the lane is its own bounded context, not an untracked priority thread


def test_safe_run_falls_back_to_the_pool_when_the_spec_is_unreadable(monkeypatch, launcher):
    def boom():
        raise OSError("spec dir gone")

    monkeypatch.setattr(engine, "load_projects", boom)
    engine._safe_run("p", "l", "cron")
    assert (len(launcher.system), len(launcher.pool)) == (0, 1)


def test_safe_run_drops_the_queued_trigger_when_the_lane_refuses(monkeypatch):
    """A drained launcher refuses system-lane work; the trigger is not suppressed for good."""
    lau = InProcessLauncher(pool_factory=lambda: None, pool_or_none=lambda: None)
    lau.shutdown(timeout=0)
    monkeypatch.setattr(engine, "_get_launcher", lambda: lau)
    monkeypatch.setattr(engine, "_queued_triggers", {})
    loop = {"lane": "system", "worktree": False, "steps": [SHELL]}
    monkeypatch.setattr(engine, "load_projects", lambda: {"p": {"loops": {"l": loop}}})
    with pytest.raises(RuntimeError, match="shut down"):
        engine._safe_run("p", "l", "cron")
    assert engine._queued_triggers == {}


# ---------------------------------------------------------------- bounded lane (in-process)
def _until(cond, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(0.01)
    return cond()


def _blocking_jobs(n: int):
    """n work items that signal their start and block until `release` is set."""
    release = threading.Event()
    started = [threading.Event() for _ in range(n)]

    def job(ev):
        def work():
            ev.set()
            release.wait(10)

        return work

    return release, started, [job(ev) for ev in started]


@pytest.fixture
def lane_launcher(monkeypatch):
    monkeypatch.setenv("FABRIKANT_SYSTEM_WORKERS", "2")
    lau = InProcessLauncher(pool_factory=lambda: None, pool_or_none=lambda: None)
    yield lau
    lau.shutdown(timeout=0)


def test_system_lane_respects_its_cap_and_reports_it(lane_launcher):
    """N+1 submissions with cap N: N run, 1 waits in the lane's queue; status shows cap, busy and queued."""
    assert lane_launcher.status()["system_workers"] == 2  # configured cap before the lane exists
    release, started, jobs = _blocking_jobs(3)
    for work in jobs:
        lane_launcher.submit_system(work)
    assert started[0].wait(5) and started[1].wait(5)
    assert not started[2].wait(0.2), "a third run started although the cap is 2"
    status = lane_launcher.status()
    assert (status["system_workers"], status["system_busy"], status["system_queue"]) == (2, 2, 1)
    assert status["beside"] == 0  # system-lane work is not untracked priority work
    release.set()
    assert started[2].wait(5)
    assert _until(lambda: lane_launcher.status()["system_busy"] == 0)
    assert lane_launcher.status()["system_queue"] == 0


def test_system_lane_cap_is_independent_of_the_worker_pool(monkeypatch):
    """FABRIKANT_WORKERS=1 with a busy pool worker: a system-lane run still starts."""
    monkeypatch.setenv("FABRIKANT_WORKERS", "1")
    pool = engine._WorkerPool(1)
    lau = InProcessLauncher(pool_factory=lambda: pool, pool_or_none=lambda: pool)
    release, started, jobs = _blocking_jobs(2)
    try:
        lau.submit(jobs[0])
        assert started[0].wait(5)
        lau.submit_system(jobs[1])
        assert started[1].wait(5)
    finally:
        release.set()
        lau.shutdown(timeout=5)


def test_shutdown_waits_for_running_but_drops_queued_system_lane_work(lane_launcher):
    """Once the lane is closed, queued items are dropped, not started; only the running ones are awaited."""
    release, started, jobs = _blocking_jobs(3)
    finished = []
    for i, work in enumerate(jobs):
        lane_launcher.submit_system(lambda w=work, i=i: (w(), finished.append(i)))
    assert started[0].wait(5) and started[1].wait(5)
    # Busy lane, short deadline: shutdown reports it is not idle.
    assert lane_launcher.shutdown(timeout=0.1) is False
    assert lane_launcher.status()["system_queue"] == 0  # the queued third item is gone
    with pytest.raises(RuntimeError, match="shut down"):
        lane_launcher.submit_system(lambda: None)  # refused once draining
    threading.Timer(0.2, release.set).start()
    assert lane_launcher.shutdown(timeout=5) is True  # idempotent; waits for the running items
    assert sorted(finished) == [0, 1]
    assert not started[2].is_set(), "a queued item was started during shutdown"


def test_worker_pool_shutdown_drops_queued_work():
    """The worker pool, too, starts no queued run once the server ends."""
    pool = engine._WorkerPool(1)
    release, started, jobs = _blocking_jobs(2)
    pool.submit(jobs[0])
    assert started[0].wait(5)
    pool.submit(jobs[1])
    pool.shutdown()
    release.set()
    assert _until(lambda: pool.busy == 0)
    assert not started[1].wait(0.2), "a queued pool item was started after shutdown"


def test_drain_timeout_leaves_the_pod_grace_period_for_the_kill():
    """The drain must end clearly before Kubernetes sends SIGKILL, so the step process groups are still killed."""
    import pathlib
    import re

    values = pathlib.Path(__file__).resolve().parents[1] / "deploy/helm/fabrikant/values.yaml"
    grace = int(re.search(r"^terminationGracePeriodSeconds:\s*(\d+)", values.read_text(), re.M).group(1))
    assert grace >= config.SYSTEM_LANE_DRAIN_S + config.SHUTDOWN_KILL_MARGIN_S


def test_shutdown_without_lane_is_a_noop_and_refuses_later_work(lane_launcher):
    assert lane_launcher.shutdown(timeout=0) is True
    with pytest.raises(RuntimeError, match="shut down"):
        lane_launcher.submit_system(lambda: None)


def test_shutdown_launcher_drops_the_singletons(monkeypatch):
    """Server end drains the launcher; a later use builds a fresh one instead of a drained pool."""
    monkeypatch.setattr(engine, "_launcher", None)
    monkeypatch.setattr(engine, "_run_pool", None)
    first = engine._get_launcher()
    engine.shutdown_launcher(timeout=0)
    assert engine._launcher is None and engine._run_pool is None
    assert engine._get_launcher() is not first


def test_inprocess_status_counts_priority_work_beside_the_pool():
    """Manual/resume runs are visible in the launcher status (they occupy no pool worker)."""
    lau = InProcessLauncher(pool_factory=lambda: None, pool_or_none=lambda: None)
    started, release = threading.Event(), threading.Event()

    def work():
        started.set()
        release.wait(5)

    lau.submit_priority(work)
    assert started.wait(5)
    assert lau.status()["beside"] == 1
    release.set()
    assert _until(lambda: lau.status()["beside"] == 0)


# ---------------------------------------------------------------- step timeout default
def test_system_lane_shell_steps_get_a_default_timeout():
    loop = {"lane": "system", "worktree": False, "steps": [SHELL]}
    assert lane_step_defaults(loop, SHELL)["timeout"] == config.SYSTEM_LANE_STEP_TIMEOUT_S
    assert lane_step_defaults(loop, {**SHELL, "timeout": 900})["timeout"] == 900  # an explicit timeout wins
    assert "timeout" not in lane_step_defaults({"worktree": False}, SHELL)  # default lane: shell's own default
    http = {"type": "http", "url": "https://example.invalid"}
    assert lane_step_defaults(loop, http) is http  # http already defaults to 30 s


def test_shutdown_launcher_forgets_the_queued_triggers_it_dropped(monkeypatch):
    """A trigger queued behind a busy pool is dropped at shutdown; its key must not keep it from being queued again
    (several servers in one process, tests)."""
    monkeypatch.setenv("FABRIKANT_WORKERS", "1")
    monkeypatch.setattr(engine, "_launcher", None)
    monkeypatch.setattr(engine, "_run_pool", None)
    monkeypatch.setattr(engine, "_system_lane", lambda project, loop: False)
    release, started, jobs = _blocking_jobs(1)
    engine._get_launcher().submit(jobs[0])
    assert started[0].wait(5)
    engine._safe_run("p", "l", "cron")
    assert [(q["project"], q["loop"]) for q in engine.queued_trigger_snapshot()] == [("p", "l")]

    engine.shutdown_launcher(timeout=5)

    release.set()
    assert engine.queued_trigger_snapshot() == []
