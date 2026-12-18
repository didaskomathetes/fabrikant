"""Run liveness lease: held around every run, respected by the restart reaper."""

from __future__ import annotations

import json
import os
import time

import pytest
from helpers import put_run, stored_run

from fabrikant import config, gitops, run_lease, runs, runstore
from fabrikant.engine import run_loop
from fabrikant.runstore import STORE, RunStoreError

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
def test_is_held_without_any_lease_is_false(runs_dir):
    """No file lease and no store row: the owner is gone (ADR 0099 stale sweep relies on this)."""
    assert run_lease.is_held(PROJECT, "never-claimed") is False


def test_is_held_counts_a_fresh_foreign_store_lease(runs_dir):
    assert STORE.run_lease_claim(PROJECT, "held-foreign", "other-host:1:x", time.time()) is True
    assert run_lease.is_held(PROJECT, "held-foreign") is True


def test_is_held_expired_store_lease_is_false(runs_dir):
    assert STORE.run_lease_claim(PROJECT, "held-expired", "other-host:1:x", time.time() - 10 * 3600) is True
    assert run_lease.is_held(PROJECT, "held-expired") is False


def test_is_held_counts_own_fresh_file_lease(runs_dir):
    _foreign_lease("held-file", pid=os.getpid(), heartbeat=time.time())
    assert run_lease.is_held(PROJECT, "held-file") is True


def test_is_held_store_error_fails_closed(runs_dir, monkeypatch):
    def _boom(*a, **k):
        raise RunStoreError("down")

    class _BoomStore:
        run_lease = staticmethod(_boom)

    monkeypatch.setattr(run_lease, "_store", lambda: _BoomStore())
    assert run_lease.is_held(PROJECT, "whatever") is True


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


def test_acquire_hands_lease_to_held_with_token_without_releasing(runs_dir):
    lease = run_lease.acquire(PROJECT, "r1")
    try:
        assert lease.is_owned()
        with run_lease.held(PROJECT, "r1", lease_token=lease.token) as adopted:
            assert adopted is lease
            assert lease.adopted is True
        assert lease.is_owned()  # the dispatcher's watcher releases the handed-off lease
        assert run_lease.is_held(PROJECT, "r1")
    finally:
        lease.release()
    assert not lease.is_owned()
    assert not _lease_file("r1").exists()
    assert STORE.run_lease(PROJECT, "r1") is None


def test_acquire_refuses_second_lease_in_process_and_wrong_token(runs_dir):
    lease = run_lease.acquire(PROJECT, "r2")
    try:
        with pytest.raises(gitops.LeaseHeldError):
            run_lease.acquire(PROJECT, "r2")
        with pytest.raises(gitops.LeaseHeldError), run_lease.held(PROJECT, "r2"):
            pytest.fail("pending handoff must not start without its lease token")
        with pytest.raises(gitops.LeaseHeldError), run_lease.held(PROJECT, "r2", lease_token="wrong"):
            pytest.fail("wrong token must not adopt")
        assert lease.is_owned()
    finally:
        lease.release()


def test_release_handoff_releases_pending_lease_for_remote_process(runs_dir):
    lease = run_lease.acquire(PROJECT, "r-handoff")
    assert run_lease.release_handoff(PROJECT, "r-handoff", "") is False
    assert run_lease.release_handoff(PROJECT, "r-handoff", "wrong") is False
    assert lease.is_owned()
    assert run_lease.release_handoff(PROJECT, "r-handoff", lease.token) is True
    assert not lease.is_owned()
    assert lease.handed_off is True
    assert lease.can_book_failure() is True
    assert not run_lease.is_held(PROJECT, "r-handoff")
    assert not _lease_file("r-handoff").exists()
    assert STORE.run_lease(PROJECT, "r-handoff") is None
    assert run_lease.release_handoff(PROJECT, "r-handoff", lease.token) is False


def test_lost_lease_may_not_book_failure(runs_dir):
    lease = run_lease.acquire(PROJECT, "r-lost")
    lease.release()
    assert lease.can_book_failure() is False


def test_held_is_reentrant_in_the_same_process_and_outer_releases(runs_dir):
    with run_lease.held(PROJECT, "r3") as outer:
        with run_lease.held(PROJECT, "r3") as inner:
            assert inner is outer
            assert outer.is_owned()
        assert outer.is_owned()
        assert run_lease.is_held(PROJECT, "r3")
    assert not outer.is_owned()
    assert not run_lease.is_held(PROJECT, "r3")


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


# ---------------------------------------------------------------- store lease (ADR 0075 stage 2)
OTHER = "other-host:4242:foreign"


def _foreign_store_lease(run_id: str, heartbeat: float):
    """A fresh/stale store lease as another host's orchestrator would hold it (no file lease)."""
    assert STORE.run_lease_claim(PROJECT, run_id, OTHER, heartbeat) is True


def test_held_claims_and_releases_the_store_lease(runs_dir):
    with run_lease.held(PROJECT, "r1"):
        row = STORE.run_lease(PROJECT, "r1")
        assert row is not None and row[0] == run_lease._OWNER
        assert not run_lease.is_held_elsewhere(PROJECT, "r1")  # own owner is not "elsewhere"
    assert STORE.run_lease(PROJECT, "r1") is None


def test_store_lease_of_another_host_protects_without_a_file_lease(runs_dir):
    _foreign_store_lease("r1", time.time())
    assert not _lease_file("r1").exists()  # the other host cannot write our file lease
    assert run_lease.is_held_elsewhere(PROJECT, "r1")


def test_store_lease_expired_or_nonfinite_does_not_protect(runs_dir):
    _foreign_store_lease("stale", time.time() - config.WORKTREE_LEASE_TIMEOUT_S - 60)
    assert not run_lease.is_held_elsewhere(PROJECT, "stale")
    assert STORE.run_lease_claim(PROJECT, "forever", OTHER, float("inf")) is True
    assert not run_lease.is_held_elsewhere(PROJECT, "forever")  # corrupt heartbeat never protects


def test_store_lease_expired_requires_an_expired_store_row(runs_dir):
    """ADR 0099: only an existing, expired store lease row counts as orphaned — no row is not visible."""
    assert run_lease.store_lease_expired(PROJECT, "never-claimed") is False
    _foreign_store_lease("fresh", time.time())
    assert run_lease.store_lease_expired(PROJECT, "fresh") is False
    _foreign_store_lease("dead", time.time() - config.WORKTREE_LEASE_TIMEOUT_S - 60)
    assert run_lease.store_lease_expired(PROJECT, "dead") is True


def test_store_lease_expired_fails_closed_on_store_error(runs_dir, monkeypatch):
    monkeypatch.setattr(run_lease, "_store", lambda: _BrokenStore())
    assert run_lease.store_lease_expired(PROJECT, "r1") is False


def test_reaper_spares_run_with_fresh_store_lease_on_another_host(runs_dir):
    """Stage 2 (#51): a second server/MCP sharing only the DB must not fail a live run."""
    put_run(PROJECT, {"id": "alive", "project": PROJECT, "loop": "l", "status": "running"})
    put_run(PROJECT, {"id": "dead", "project": PROJECT, "loop": "l", "status": "running"})
    _foreign_store_lease("alive", time.time())
    _foreign_store_lease("dead", time.time() - config.WORKTREE_LEASE_TIMEOUT_S - 60)

    assert runs.reap_orphaned_runs() == ["dead"]
    assert stored_run("alive", PROJECT)["status"] == "running"
    assert stored_run("dead", PROJECT)["failure_kind"] == "interrupted"
    assert STORE.run_lease(PROJECT, "alive") is not None  # foreign lease untouched
    assert STORE.run_lease(PROJECT, "dead") is None  # reaped run's stale row forgotten


def test_held_refuses_a_fresh_foreign_store_lease(runs_dir):
    """Duplicate start across hosts: the loser fails, the owner's store lease stays."""
    _foreign_store_lease("r1", time.time())
    with pytest.raises(gitops.LeaseHeldError), run_lease.held(PROJECT, "r1"):
        pytest.fail("block must not run")
    assert STORE.run_lease(PROJECT, "r1")[0] == OTHER
    assert not _lease_file("r1").exists()  # the loser's file lease was released again


def test_held_takes_over_a_stale_foreign_store_lease(runs_dir):
    _foreign_store_lease("r1", time.time() - config.WORKTREE_LEASE_TIMEOUT_S - 60)
    with run_lease.held(PROJECT, "r1"):
        assert STORE.run_lease(PROJECT, "r1")[0] == run_lease._OWNER


def test_store_lease_claim_renew_release_semantics(runs_dir):
    assert STORE.run_lease("other-project", "r1") is None  # unknown run
    assert STORE.run_lease_claim(PROJECT, "r1", "me", 1000.0) is True
    assert STORE.run_lease_claim(PROJECT, "r1", "me", 1001.0) is True  # same owner renews via claim
    assert STORE.run_lease_claim(PROJECT, "r1", OTHER, 1002.0) is False  # fresh foreign lease stands
    assert STORE.run_lease_renew(PROJECT, "r1", OTHER, 1003.0) is False  # not ours
    assert STORE.run_lease_renew("nope", "r1", "me", 1003.0) is False  # wrong project
    assert STORE.run_lease_renew(PROJECT, "r1", "me", 1004.0) is True
    assert STORE.run_lease(PROJECT, "r1") == ("me", 1004.0)
    STORE.run_lease_release(PROJECT, "r1", OTHER)  # foreign release does not delete ours
    assert STORE.run_lease(PROJECT, "r1") is not None
    STORE.run_lease_release(PROJECT, "r1", "me")
    assert STORE.run_lease(PROJECT, "r1") is None
    assert STORE.run_lease_claim(PROJECT, "bad", "me", 0.0) is False  # heartbeat must be > 0 (CHECK)
    assert STORE.run_lease("../evil", "r1") is None  # invalid ids read as no lease
    assert STORE.run_lease(PROJECT, "../evil") is None
    with pytest.raises(RunStoreError):
        STORE.run_lease_claim("../evil", "r1", "me", time.time())  # invalid project


def test_base_store_without_leases_degrades_gracefully():
    """The BaseRunStore defaults mean "no store lease" (callers fall back to the file lease)."""

    class _Minimal(runstore.BaseRunStore):
        def _modify(self, project, run_id, mutate):
            raise NotImplementedError

        def get_record(self, run_id, project=None):
            return None

        def load_records(self, project=None, status=None):
            return []

        def load_report(self, project=None):
            return [], runstore.LoadReport()

        def loop_triggers(self, project, loop, statuses=None):
            return set()

        def search(self, query):
            return []

    store = _Minimal()
    assert store.run_lease_claim(PROJECT, "r1", "me", time.time()) is None
    assert store.run_lease_renew(PROJECT, "r1", "me", time.time()) is False
    assert store.run_lease_release(PROJECT, "r1", "me") is None
    assert store.run_lease(PROJECT, "r1") is None


def test_store_heartbeat_thread_renews_until_stopped(runs_dir, monkeypatch):
    monkeypatch.setattr(config, "WORKTREE_LEASE_HEARTBEAT_S", 0.01)
    assert STORE.run_lease_claim(PROJECT, "r1", run_lease._OWNER, 1000.0) is True
    beat = run_lease._StoreHeartbeat(PROJECT, "r1")
    beat.start()
    try:
        deadline = time.time() + 5
        while STORE.run_lease(PROJECT, "r1")[1] <= 1000.0 and time.time() < deadline:
            time.sleep(0.01)
        assert STORE.run_lease(PROJECT, "r1")[1] > 1000.0  # renewed by the thread
    finally:
        beat.stop()
    assert STORE.run_lease(PROJECT, "r1") is None  # stop released the row


def test_store_heartbeat_thread_stops_when_the_lease_is_lost(runs_dir, monkeypatch):
    monkeypatch.setattr(config, "WORKTREE_LEASE_HEARTBEAT_S", 0.01)
    _foreign_store_lease("r1", time.time() - config.WORKTREE_LEASE_TIMEOUT_S - 60)
    assert STORE.run_lease_claim(PROJECT, "r1", run_lease._OWNER, time.time()) is True  # stale takeover
    beat = run_lease._StoreHeartbeat(PROJECT, "r1")
    beat.start()
    STORE.run_lease_release(PROJECT, "r1")  # taken away underneath (e.g. reaper forget)
    deadline = time.time() + 5
    while beat._thread.is_alive() and time.time() < deadline:
        time.sleep(0.01)
    assert not beat._thread.is_alive()  # renew returned False -> heartbeat gave up
    beat.stop()


class _BrokenStore:
    """Store whose lease operations fail (DB unavailable) — degradation/fail-closed paths."""

    def run_lease_claim(self, *a):
        raise RunStoreError("db down")

    def run_lease(self, *a):
        raise RunStoreError("db down")

    def run_lease_renew(self, *a):
        raise RunStoreError("db down")

    def run_lease_release(self, *a):
        raise RunStoreError("db down")


def test_held_degrades_to_file_lease_when_the_store_is_down(runs_dir, monkeypatch):
    monkeypatch.setattr(runstore, "STORE", _BrokenStore())
    with run_lease.held(PROJECT, "r1"):  # must not raise: the run continues file-lease only
        assert _lease_file("r1").exists()
    assert not _lease_file("r1").exists()
    assert run_lease.is_held_elsewhere(PROJECT, "r1")  # fail closed: store unreadable -> not reaped
    run_lease.forget(PROJECT, "r1")  # best effort: release errors are swallowed


def test_store_heartbeat_survives_store_hiccups(runs_dir, monkeypatch):
    monkeypatch.setattr(config, "WORKTREE_LEASE_HEARTBEAT_S", 0.01)
    calls = []

    class _FlakyStore(_BrokenStore):
        def run_lease_renew(self, *a):
            calls.append(1)
            raise RunStoreError("db down")

        def run_lease_release(self, *a):
            return None

    monkeypatch.setattr(runstore, "STORE", _FlakyStore())
    beat = run_lease._StoreHeartbeat(PROJECT, "r1")
    beat.start()
    deadline = time.time() + 5
    while not calls and time.time() < deadline:
        time.sleep(0.01)
    assert calls  # it kept trying instead of dying on the first error
    beat.stop()
