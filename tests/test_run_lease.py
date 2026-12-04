"""Run liveness lease: held around every run, respected by the restart reaper."""

from __future__ import annotations

import json
import os
import time

import pytest
from helpers import put_run, stored_run

from fabrikant import config, gitops, run_lease, runs
from fabrikant.engine import run_loop

PROJECT = "rl"


def _lease_file(run_id: str):
    return gitops.lease_path(run_lease.run_lease_anchor(PROJECT, run_id))


def _foreign_lease(run_id: str, *, pid: int, heartbeat: float) -> None:
    """Lease as another process would have written it."""
    path = _lease_file(run_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"pid": pid, "heartbeat": heartbeat, "token": "other"}))


def _dead_pid() -> int:
    """A PID that is not running (highest PIDs are practically never in use)."""
    pid = 4_000_000
    while gitops._pid_alive(pid):
        pid -= 1
    return pid


# ---------------------------------------------------------------- lease primitives
def test_anchor_lives_under_state_dir():
    assert run_lease.run_lease_anchor(PROJECT, "r1") == config.STATE_DIR / config.RUN_LEASES_DIRNAME / PROJECT / "r1"


def test_held_writes_own_lease_and_releases_it():
    with run_lease.held(PROJECT, "r1"):
        lease = gitops.read_lease(run_lease.run_lease_anchor(PROJECT, "r1"))
        assert lease is not None and lease.pid == os.getpid()
        assert not run_lease.is_held_elsewhere(PROJECT, "r1")  # own process is not "elsewhere"
    assert not _lease_file("r1").exists()


def test_held_releases_on_exception():
    with pytest.raises(RuntimeError), run_lease.held(PROJECT, "r1"):
        raise RuntimeError("boom")
    assert not _lease_file("r1").exists()


def test_held_refuses_a_lease_another_live_process_holds():
    """A duplicate start must neither overwrite nor (on release) remove the owner's lease."""
    _foreign_lease("r1", pid=os.getppid(), heartbeat=time.time())
    with pytest.raises(gitops.LeaseHeldError), run_lease.held(PROJECT, "r1"):
        pytest.fail("block must not run")
    lease = gitops.read_lease(run_lease.run_lease_anchor(PROJECT, "r1"))
    assert lease is not None and lease.token == "other"


def test_held_takes_over_a_dead_owners_lease():
    _foreign_lease("r1", pid=_dead_pid(), heartbeat=time.time())
    with run_lease.held(PROJECT, "r1"):
        lease = gitops.read_lease(run_lease.run_lease_anchor(PROJECT, "r1"))
        assert lease is not None and lease.pid == os.getpid()
    assert not _lease_file("r1").exists()


def test_held_elsewhere_by_live_process_with_fresh_heartbeat():
    _foreign_lease("r1", pid=os.getppid(), heartbeat=time.time())
    assert run_lease.is_held_elsewhere(PROJECT, "r1")


@pytest.mark.parametrize(
    ("pid", "age_s"),
    [
        (None, 0.0),  # dead owner
        (os.getppid(), config.WORKTREE_LEASE_TIMEOUT_S + 60),  # owner alive, heartbeat expired
    ],
)
def test_not_held_elsewhere_when_owner_dead_or_heartbeat_expired(pid, age_s):
    _foreign_lease("r1", pid=pid or _dead_pid(), heartbeat=time.time() - age_s)
    assert not run_lease.is_held_elsewhere(PROJECT, "r1")


def test_not_held_elsewhere_without_lease():
    assert not run_lease.is_held_elsewhere(PROJECT, "missing")


# ---------------------------------------------------------------- reaper
@pytest.mark.run_stores
def test_reaper_spares_run_alive_in_another_process(runs_dir, monkeypatch):
    """A CLI run started before `fabrikant serve` keeps running; only the dead one is reaped."""
    put_run(PROJECT, {"id": "alive", "project": PROJECT, "loop": "l", "status": "running"})
    put_run(PROJECT, {"id": "dead", "project": PROJECT, "loop": "l", "status": "running"})
    _foreign_lease("alive", pid=os.getppid(), heartbeat=time.time())
    _foreign_lease("dead", pid=_dead_pid(), heartbeat=time.time())

    assert runs.reap_orphaned_runs() == ["dead"]
    assert stored_run("alive", PROJECT)["status"] == "running"
    assert stored_run("dead", PROJECT)["failure_kind"] == "interrupted"


# ---------------------------------------------------------------- engine
@pytest.mark.run_stores
def test_run_loop_holds_the_lease_while_running(runs_dir, projects_dir, tmp_path):
    run_id = "20260101T000000Z-lease-s"
    root = tmp_path / "root"
    root.mkdir()
    lease = _lease_file(run_id)
    (projects_dir / f"{PROJECT}.fabrikant.yaml").write_text(
        f"name: {PROJECT}\nroot: {root}\nloops:\n  s:\n    steps:\n"
        f"      - name: probe\n        type: shell\n        cmd: test -f '{lease}'\n"
    )

    rec = run_loop(PROJECT, "s", run_id=run_id)

    assert rec["status"] == "pass", rec
    assert not lease.exists()


@pytest.mark.run_stores
def test_resume_of_a_run_another_process_runs_fails_and_keeps_its_lease(runs_dir, projects_dir, tmp_path):
    """Concurrent resume of the same approved run (e.g. CLI approve + server start): the loser
    fails before touching the record, the owner's lease stays."""
    run_id = "20260101T000000Z-lease-s"
    root = tmp_path / "root"
    root.mkdir()
    (projects_dir / f"{PROJECT}.fabrikant.yaml").write_text(
        f"name: {PROJECT}\nroot: {root}\nloops:\n  s:\n    steps:\n      - name: probe\n        type: shell\n        cmd: 'true'\n"
    )
    put_run(PROJECT, {"id": run_id, "project": PROJECT, "loop": "s", "status": "needs_approval", "steps": []})
    _foreign_lease(run_id, pid=os.getppid(), heartbeat=time.time())

    with pytest.raises(gitops.LeaseHeldError):
        run_loop(PROJECT, "s", trigger="approve", resume_id=run_id)

    assert stored_run(run_id, PROJECT)["status"] == "needs_approval"
    lease = gitops.read_lease(run_lease.run_lease_anchor(PROJECT, run_id))
    assert lease is not None and lease.token == "other"
