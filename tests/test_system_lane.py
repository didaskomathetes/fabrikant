"""`lane: system`: light, worktree-less loops start beside the worker pool, so a token refresh never queues
behind long agent runs (with FABRIKANT_WORKERS=1 a queued refresh let the tokens expire and every later run fail
with 401)."""

from __future__ import annotations

import pytest

from fabrikant import engine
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
        self.pool, self.beside = [], []

    def submit(self, work):
        self.pool.append(work)

    def submit_priority(self, work):
        self.beside.append(work)


@pytest.fixture
def launcher(monkeypatch):
    rec = _RecordingLauncher()
    monkeypatch.setattr(engine, "_get_launcher", lambda: rec)
    monkeypatch.setattr(engine, "_queued_triggers", {})
    return rec


@pytest.mark.parametrize(("lane", "expect_beside"), [("system", True), ("default", False), (None, False)])
def test_safe_run_dispatches_by_lane(monkeypatch, launcher, lane, expect_beside):
    loop = {"worktree": False, "steps": [SHELL], **({"lane": lane} if lane else {})}
    monkeypatch.setattr(engine, "load_projects", lambda: {"p": {"loops": {"l": loop}}})
    engine._safe_run("p", "l", "cron")
    assert (len(launcher.beside), len(launcher.pool)) == ((1, 0) if expect_beside else (0, 1))


def test_safe_run_falls_back_to_the_pool_when_the_spec_is_unreadable(monkeypatch, launcher):
    def boom():
        raise OSError("spec dir gone")

    monkeypatch.setattr(engine, "load_projects", boom)
    engine._safe_run("p", "l", "cron")
    assert (len(launcher.beside), len(launcher.pool)) == (0, 1)


def test_inprocess_status_counts_work_beside_the_pool():
    """Lane and manual runs are visible in the launcher status (they occupy no pool worker)."""
    import threading

    from fabrikant.launcher.inprocess import InProcessLauncher

    lau = InProcessLauncher(pool_factory=lambda: None, pool_or_none=lambda: None)
    started, release = threading.Event(), threading.Event()

    def work():
        started.set()
        release.wait(5)

    lau.submit_priority(work)
    assert started.wait(5)
    assert lau.status()["beside"] == 1
    release.set()
    for _ in range(100):
        if lau.status()["beside"] == 0:
            break
        threading.Event().wait(0.01)
    assert lau.status()["beside"] == 0
