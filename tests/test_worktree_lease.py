"""Worktree lease (ADR 0028): ownership check in orphan cleanup."""

from __future__ import annotations

import json
import os
import threading
import time
import types

import pytest
from helpers import wait_until

from fabrikant import config, engine, filelock, gitops, procs
from fabrikant.i18n import t
from fabrikant.observability import Level

OTHER_PID = os.getpid() + 1


def _wt(tmp_path):
    wt = tmp_path / "proj" / "run1"
    wt.mkdir(parents=True)
    return wt


def _lease(wt, pid, heartbeat):
    gitops.lease_path(wt).write_text(json.dumps({"pid": pid, "heartbeat": heartbeat}))


@pytest.fixture
def alive(monkeypatch):
    monkeypatch.setattr(gitops, "_pid_alive", lambda pid: True)


def test_lease_timeout_exceeds_heartbeat_interval():
    """Invariant (ADR 0028): timeout > heartbeat interval + buffer.

    `lease_lock` is held only for the short lease check/claim, never across the
    `repo_lock` acquisition in `remove_worktree`; heartbeats of live runs can
    therefore never be blocked so long that a live lease expires. The timeout
    only needs to exceed the heartbeat interval plus a buffer for a blocked write
    — not the `repo_lock` hold."""
    assert config.WORKTREE_LEASE_HEARTBEAT_S * 2 < config.WORKTREE_LEASE_TIMEOUT_S


def test_active_lease_of_other_process(tmp_path, alive):
    wt = _wt(tmp_path)
    _lease(wt, OTHER_PID, time.time())
    assert gitops.lease_held_by_other(wt)


def test_expired_lease(tmp_path, alive):
    wt = _wt(tmp_path)
    _lease(wt, OTHER_PID, time.time() - config.WORKTREE_LEASE_TIMEOUT_S - 1)
    assert not gitops.lease_held_by_other(wt)


def test_dead_pid(tmp_path, monkeypatch):
    wt = _wt(tmp_path)
    monkeypatch.setattr(gitops, "_pid_alive", lambda pid: False)
    _lease(wt, OTHER_PID, time.time())
    assert not gitops.lease_held_by_other(wt)


def test_own_pid_is_not_protected(tmp_path, alive):
    wt = _wt(tmp_path)
    _lease(wt, os.getpid(), time.time())
    assert not gitops.lease_held_by_other(wt)


def test_missing_lease(tmp_path):
    assert not gitops.lease_held_by_other(_wt(tmp_path))


@pytest.mark.parametrize(
    "content",
    [
        "not json",
        "{}",
        '{"pid": "x", "heartbeat": 1}',
        "[]",
        '{"pid": 0, "heartbeat": 1}',
        '{"pid": 1, "heartbeat": NaN}',
        '{"pid": 1, "heartbeat": Infinity}',
        '{"pid": 1, "heartbeat": -1}',
    ],
)
def test_corrupt_lease(tmp_path, alive, content):
    wt = _wt(tmp_path)
    gitops.lease_path(wt).write_text(content)
    assert not gitops.lease_held_by_other(wt)


def test_pid_alive_real_processes():
    assert gitops._pid_alive(os.getpid())
    assert not gitops._pid_alive(2**22 + 12345)


def test_pid_alive_permission_error(monkeypatch):
    def deny(pid, sig):
        raise PermissionError

    monkeypatch.setattr(os, "kill", deny)
    assert gitops._pid_alive(1)


def test_write_and_release_lease(tmp_path):
    wt = _wt(tmp_path)
    gitops.write_lease(wt)
    data = json.loads(gitops.lease_path(wt).read_text())
    assert data["pid"] == os.getpid()
    gitops.release_lease(wt)
    gitops.release_lease(wt)  # idempotent
    assert not gitops.lease_path(wt).exists()


def test_release_does_not_remove_replacement_lease(tmp_path):
    wt = _wt(tmp_path)
    old_token = gitops.write_lease(wt)
    new_token = gitops.write_lease(wt)
    gitops.release_lease(wt, old_token)
    assert json.loads(gitops.lease_path(wt).read_text())["token"] == new_token


def test_worktree_lease_heartbeat_and_release(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "WORKTREE_LEASE_HEARTBEAT_S", 0.01)
    wt = _wt(tmp_path)
    lease = gitops.WorktreeLease(wt)
    lease.start()
    first = json.loads(gitops.lease_path(wt).read_text())["heartbeat"]
    deadline = time.monotonic() + 10
    heartbeat = first
    while heartbeat <= first and time.monotonic() < deadline:
        time.sleep(0.01)
        heartbeat = json.loads(gitops.lease_path(wt).read_text())["heartbeat"]
    assert heartbeat > first
    lease.release()
    lease.release()
    assert not gitops.lease_path(wt).exists()


def test_wait_for_lease_release_waits_for_active_lease(tmp_path):
    wt = _wt(tmp_path)
    lease = gitops.WorktreeLease(wt)
    lease.start()
    assert gitops.wait_for_lease_release(wt, timeout=0) is False
    done = threading.Event()
    results: list[bool] = []
    threading.Thread(target=lambda: (results.append(gitops.wait_for_lease_release(wt, timeout=1)), done.set())).start()
    assert not done.wait(0.05)
    lease.release()
    assert done.wait(1)
    assert results == [True]
    assert gitops.wait_for_lease_release(wt, timeout=0) is True


def test_worktree_lease_start_failure_unregisters_active_lease(tmp_path, monkeypatch):
    """If the heartbeat thread cannot start, the lease is no longer registered as active (#709)."""
    wt = _wt(tmp_path)
    lease = gitops.WorktreeLease(wt)

    def fail_start():
        raise RuntimeError("thread start failed")

    monkeypatch.setattr(lease._thread, "start", fail_start)
    with pytest.raises(RuntimeError, match="thread start failed"):
        lease.start()
    assert gitops.wait_for_lease_release(wt, timeout=0) is True
    assert gitops._lease_key(wt) not in gitops._active_leases
    lease.release()  # idempotent cleanup of the lease file written before start failed
    assert not gitops.lease_path(wt).exists()


def test_release_waits_for_inflight_heartbeat(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "WORKTREE_LEASE_HEARTBEAT_S", 0.01)
    wt = _wt(tmp_path)
    lease = gitops.WorktreeLease(wt)
    lease.start()
    entered = threading.Event()
    unblock = threading.Event()
    original_write = gitops.write_lease

    def blocked_write(wt, token):
        entered.set()
        unblock.wait()
        return original_write(wt, token)

    monkeypatch.setattr(gitops, "write_lease", blocked_write)
    assert entered.wait(1)
    release_done = threading.Event()
    threading.Thread(target=lambda: (lease.release(), release_done.set())).start()
    assert not release_done.wait(0.05)
    unblock.set()
    assert release_done.wait(1)
    assert not gitops.lease_path(wt).exists()


def test_heartbeat_survives_write_error(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "WORKTREE_LEASE_HEARTBEAT_S", 0.01)
    lease = gitops.WorktreeLease(_wt(tmp_path))
    gitops.write_lease(lease._wt, lease._token)  # heartbeat renews only its own lease
    calls = []

    def boom(wt, token):
        calls.append(wt)
        raise OSError("disk")

    monkeypatch.setattr(gitops, "write_lease", boom)
    lease._thread.start()
    try:
        assert wait_until(lambda: len(calls) > 1), "the heartbeat must go on after a write error"
    finally:
        lease._stop.set()
        lease._thread.join()


@pytest.fixture
def orphan_env(tmp_path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir()
    monkeypatch.setattr(config, "WORKTREES_DIR", tmp_path / "wt")
    monkeypatch.setattr(
        "fabrikant.specs.load_projects", lambda: {"proj": {"root": str(root), "repo": {"branch": "main"}}}
    )
    removed = []
    monkeypatch.setattr(gitops, "remove_worktree", lambda r, wt: removed.append(wt.name) or True)
    for name in ("live", "stale", "paused", "plain"):
        (tmp_path / "wt" / "proj" / name).mkdir(parents=True)
    return tmp_path / "wt" / "proj", removed


def test_cleanup_respects_leases_and_approval(orphan_env, monkeypatch, alive):
    proj, removed = orphan_env
    _lease(proj / "live", OTHER_PID, time.time())
    _lease(proj / "stale", OTHER_PID, time.time() - config.WORKTREE_LEASE_TIMEOUT_S - 1)
    _lease(proj / "paused", OTHER_PID, 0)
    monkeypatch.setattr(
        "fabrikant.runs.get_run", lambda rid, p: {"status": "needs_approval"} if rid == "paused" else None
    )
    gitops.cleanup_orphaned_worktrees()
    assert sorted(removed) == ["plain", "stale"]


def test_cleanup_respects_live_run_lease_from_another_pod(orphan_env, monkeypatch):
    """A run Job in another Pod has a foreign PID namespace: its fresh run-liveness lease
    protects its worktree even though its worktree-lease PID is not alive here (#858).

    Root cause of #858: the replacement server Pod's startup cleanup removed the worktree shared
    through the data volume while the run Job was still executing; the run then ended `error`
    in its next step instead of `pass`. The guard keeps that worktree and its lease."""
    proj, removed = orphan_env
    remote = proj / "remote"
    remote.mkdir()
    # The worktree lease looks foreign-dead here (same/own PID in this container's namespace).
    _lease(remote, os.getpid(), time.time())
    monkeypatch.setattr("fabrikant.runs.get_run", lambda rid, p: None)
    monkeypatch.setattr("fabrikant.run_lease.is_held_elsewhere", lambda project, run_id, now=None: run_id == "remote")
    gitops.cleanup_orphaned_worktrees()
    assert "remote" not in removed
    assert remote.is_dir()
    assert sorted(removed) == ["live", "paused", "plain", "stale"]


def test_cleanup_keeps_orphaned_lease_file_of_live_run_lease(orphan_env, monkeypatch):
    """A lease file without a worktree stays while the run's liveness lease is held elsewhere (#858)."""
    proj, _ = orphan_env
    path = proj / f"remote{config.WORKTREE_LEASE_SUFFIX}"
    path.write_text(json.dumps({"pid": os.getpid(), "heartbeat": time.time()}))
    monkeypatch.setattr("fabrikant.runs.get_run", lambda rid, p: None)
    monkeypatch.setattr("fabrikant.run_lease.is_held_elsewhere", lambda project, run_id, now=None: run_id == "remote")
    gitops.cleanup_orphaned_worktrees()
    assert path.exists()


def test_cleanup_reads_run_store_outside_lease_lock(orphan_env, monkeypatch):
    """ADR 0028: the shared run-lease read (database I/O) runs outside `lease_lock`.

    `lease_lock` must stay short so live heartbeats cannot expire behind a database read."""
    proj, _ = orphan_env
    orphan = proj / f"orphan{config.WORKTREE_LEASE_SUFFIX}"
    orphan.write_text(json.dumps({"pid": os.getpid(), "heartbeat": time.time()}))
    monkeypatch.setattr("fabrikant.runs.get_run", lambda rid, p: None)
    lock_key = str(proj.with_name(proj.name + ".lock"))
    checked: list[tuple[str, bool]] = []

    def check(project, run_id, now=None):
        checked.append((run_id, filelock._thread_lock(lock_key).locked()))
        return False

    monkeypatch.setattr("fabrikant.run_lease.is_held_elsewhere", check)
    gitops.cleanup_orphaned_worktrees()
    assert {"plain", "orphan"} <= {run_id for run_id, _ in checked}
    assert not any(locked for _, locked in checked)


def test_remove_worktree_releases_lease(tmp_path):
    wt = _wt(tmp_path)
    gitops.write_lease(wt)
    wt.rmdir()
    assert gitops.remove_worktree(tmp_path, wt)
    assert not gitops.lease_path(wt).exists()


def _own_lease(tmp_path):
    wt = _wt(tmp_path)
    lease = gitops.WorktreeLease(wt)
    gitops.write_lease(wt, lease._token)
    return wt, lease


def test_renew_stops_when_lease_removed(tmp_path):
    wt, lease = _own_lease(tmp_path)
    gitops.lease_path(wt).unlink()  # e.g. expired and cleared away by a foreign cleanup
    assert not lease._renew()
    assert not gitops.lease_path(wt).exists()


def test_renew_stops_when_lease_taken_over(tmp_path):
    wt, lease = _own_lease(tmp_path)
    other = gitops.write_lease(wt)
    assert not lease._renew()
    assert json.loads(gitops.lease_path(wt).read_text())["token"] == other


def test_renew_reclaims_corrupt_lease(tmp_path):
    wt, lease = _own_lease(tmp_path)
    gitops.lease_path(wt).write_text("not json")
    assert lease._renew()
    assert json.loads(gitops.lease_path(wt).read_text())["token"] == lease._token


def test_heartbeat_exits_after_lease_lost(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "WORKTREE_LEASE_HEARTBEAT_S", 0.01)
    wt, lease = _own_lease(tmp_path)
    gitops.lease_path(wt).unlink()
    lease._thread.start()
    lease._thread.join(1)
    assert not lease._thread.is_alive()
    assert not gitops.lease_path(wt).exists()


def test_renew_waits_while_cleanup_holds_lock(tmp_path):
    wt, lease = _own_lease(tmp_path)
    done = threading.Event()
    with gitops.lease_lock(wt):
        threading.Thread(target=lambda: (lease._renew(), done.set())).start()
        assert not done.wait(0.05)
    assert done.wait(1)


def test_cleanup_checks_under_lock_and_removes_outside(orphan_env, monkeypatch):
    """ADR 0028: lease check + claim under `lease_lock`, `remove_worktree` outside."""
    proj, _ = orphan_env
    monkeypatch.setattr("fabrikant.runs.get_run", lambda rid, p: None)
    lock_key = str(proj.with_name(proj.name + ".lock"))
    held: list[tuple[str, bool]] = []
    monkeypatch.setattr(
        gitops, "lease_held_by_other", lambda wt: held.append(("check", filelock._thread_lock(lock_key).locked()))
    )
    monkeypatch.setattr(
        gitops, "remove_worktree", lambda r, wt: held.append(("remove", filelock._thread_lock(lock_key).locked()))
    )
    gitops.cleanup_orphaned_worktrees()
    checks = [locked for op, locked in held if op == "check"]
    removes = [locked for op, locked in held if op == "remove"]
    assert checks and all(checks)
    assert removes and not any(removes)


def test_cleanup_claims_lease_before_removal(orphan_env, monkeypatch, alive):
    """ADR 0028: the lease is removed under `lease_lock` (claim) before `remove_worktree` runs;
    a fresh lease of a live process stays untouched."""
    proj, _ = orphan_env
    monkeypatch.setattr("fabrikant.runs.get_run", lambda rid, p: None)
    _lease(proj / "stale", OTHER_PID, time.time() - config.WORKTREE_LEASE_TIMEOUT_S - 1)
    _lease(proj / "live", OTHER_PID, time.time())
    seen: list[bool] = []

    def fake_remove(r, wt):
        seen.append(gitops.lease_path(wt).exists())
        return True

    monkeypatch.setattr(gitops, "remove_worktree", fake_remove)
    gitops.cleanup_orphaned_worktrees()
    assert seen and not any(seen)  # claim: lease gone before `remove_worktree` is called
    assert gitops.lease_path(proj / "live").exists()


def test_build_ctx_resume_waits_for_active_worktree_lease(tmp_path, monkeypatch):
    """A resume racing a pause transition waits for its worktree lease release before restoring (#709)."""
    monkeypatch.setattr(config, "WORKTREES_DIR", tmp_path / "wt")
    wt = gitops.run_worktree_path("proj", "r1")
    pause_lease = gitops.WorktreeLease(wt)
    pause_lease.start()
    entered = threading.Event()
    done = threading.Event()

    def fake_ensure(spec, run_id):
        entered.set()
        raise RuntimeError("stop")

    monkeypatch.setattr(engine, "ensure_worktree", fake_ensure)
    monkeypatch.setattr(engine, "_restore_pause_artifacts", lambda rn: False)
    rn = types.SimpleNamespace(
        spec={"repo": {"branch": "main"}},
        worktree=True,
        project="proj",
        run_id="r1",
        lease=None,
        record={},
        ctx={},
        emit=print,
    )

    def resume():
        with pytest.raises(RuntimeError, match="stop"):
            engine._build_ctx(rn, "develop", "", True, None)  # type: ignore[reportArgumentType]
        done.set()

    threading.Thread(target=resume).start()
    assert not entered.wait(0.05)
    pause_lease.release()
    assert entered.wait(1)
    assert done.wait(1)
    rn.lease.release()


def test_build_ctx_resume_times_out_waiting_for_worktree_lease(tmp_path, monkeypatch):
    """A lease that is never released defers the resume visibly instead of hanging (#709)."""
    monkeypatch.setattr(config, "WORKTREES_DIR", tmp_path / "wt")
    monkeypatch.setattr(config, "WORKTREE_LEASE_TIMEOUT_S", 0.01)
    wt = gitops.run_worktree_path("proj", "r1")
    pause_lease = gitops.WorktreeLease(wt)
    pause_lease.start()
    monkeypatch.setattr(engine, "ensure_worktree", lambda spec, run_id: pytest.fail("must not create a worktree"))
    emitted: list[tuple[str, object]] = []
    rn = types.SimpleNamespace(
        spec={"repo": {"branch": "main"}},
        worktree=True,
        project="proj",
        run_id="r1",
        lease=None,
        record={},
        ctx={},
        emit=lambda msg, level=None: emitted.append((msg, level)),
    )
    expected = t(
        "engine.worktree_lease_wait_timeout",
        run_id="r1",
        lease=gitops.lease_path(wt),
        timeout="0.01",
    )
    try:
        with pytest.raises(engine._PauseTransitionPending, match="r1") as exc:
            engine._build_ctx(rn, "develop", "", True, None)  # type: ignore[reportArgumentType]
    finally:
        pause_lease.release()
    assert str(exc.value) == expected
    assert emitted == [(expected, Level.WARNING)]


def test_build_ctx_writes_lease_before_worktree(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "WORKTREES_DIR", tmp_path / "wt")
    seen = []

    def fake_ensure(spec, run_id):
        seen.append(gitops.lease_path(gitops.run_worktree_path("proj", run_id)).exists())
        raise RuntimeError("stop")

    monkeypatch.setattr(engine, "ensure_worktree", fake_ensure)
    rn = types.SimpleNamespace(
        spec={"repo": {"branch": "main"}}, worktree=True, project="proj", run_id="r1", lease=None
    )
    with pytest.raises(RuntimeError, match="stop"):
        engine._build_ctx(rn, "develop", "", False, None)  # type: ignore[reportArgumentType]
    assert seen == [True]
    rn.lease.release()


def test_finish_workdir_releases_lease_after_merge_and_cleanup(monkeypatch):
    order = []
    monkeypatch.setattr(engine, "_merge_agent_state", lambda rn: order.append("merge"))
    monkeypatch.setattr(engine, "_cleanup_worktree", lambda p, r, e: order.append("cleanup"))
    lease = types.SimpleNamespace(release=lambda: order.append("release"))
    rn = types.SimpleNamespace(
        record={},
        worktree=True,
        spec={"repo": {"branch": "main"}},
        project="proj",
        run_id="r1",
        emit=print,
        lease=lease,
    )
    engine._finish_workdir(rn, paused=False)  # type: ignore[reportArgumentType]
    assert order == ["merge", "cleanup", "release"]
    assert rn.lease is None


@pytest.mark.parametrize(
    "content",
    [
        '{"pid": true, "heartbeat": 1}',
        '{"pid": 1.5, "heartbeat": 1}',
        '{"pid": 1, "heartbeat": false}',
        '{"pid": 1, "heartbeat": "1"}',
        '{"pid": 1, "heartbeat": 1, "token": 7}',
    ],
)
def test_lease_info_rejects_invalid_types(content):
    assert gitops.LeaseInfo.parse(content) is None


def test_lease_info_roundtrip():
    lease = gitops.LeaseInfo(42, 1.5, "tok")
    assert gitops.LeaseInfo.parse(lease.to_json()) == lease
    assert gitops.LeaseInfo.parse('{"pid": 42, "heartbeat": 2}') == gitops.LeaseInfo(42, 2.0, "")


def test_heartbeat_slightly_in_future_still_protects(tmp_path, alive):
    """Clock turned back (NTP): a live lease must not become unprotected."""
    wt = _wt(tmp_path)
    now = time.time()
    _lease(wt, OTHER_PID, now + config.WORKTREE_LEASE_TIMEOUT_S / 2)
    assert gitops.lease_held_by_other(wt, now=now)


def test_heartbeat_far_in_future_is_corrupt(tmp_path, alive):
    wt = _wt(tmp_path)
    now = time.time()
    _lease(wt, OTHER_PID, now + config.WORKTREE_LEASE_TIMEOUT_S + 1)
    assert not gitops.lease_held_by_other(wt, now=now)


@pytest.mark.parametrize(
    "content",
    ["not json", json.dumps({"pid": OTHER_PID, "heartbeat": 1.0})],
    ids=["corrupt", "stale-without-token"],
)
def test_remove_worktree_removes_foreign_or_corrupt_lease(tmp_path, content):
    wt = _wt(tmp_path)
    gitops.lease_path(wt).write_text(content)
    wt.rmdir()
    assert gitops.remove_worktree(tmp_path, wt)
    assert not gitops.lease_path(wt).exists()


def test_remove_worktree_releases_lease_on_git_failure(tmp_path, monkeypatch):
    wt = _wt(tmp_path)
    gitops.write_lease(wt)
    failed = types.SimpleNamespace(returncode=1, args=["git"], stdout="", stderr="boom")
    monkeypatch.setattr(procs, "run_group", lambda *a, **k: failed)
    with pytest.raises(gitops.subprocess.CalledProcessError):
        gitops.remove_worktree(tmp_path, wt)
    assert not gitops.lease_path(wt).exists()


def test_remove_worktree_keeps_lease_renewed_meanwhile(tmp_path, monkeypatch):
    wt = _wt(tmp_path)
    gitops.write_lease(wt)

    def renew_then_remove(*args, **kwargs):
        argv = list(args[0]) if args else []
        if "rev-parse" in argv:  # repo_lock → _git_common_dir: no git repo → no lock
            return types.SimpleNamespace(returncode=1, args=argv, stdout="", stderr="")
        gitops.write_lease(wt)  # e.g. heartbeat of the owner during the git call
        wt.rmdir()
        return types.SimpleNamespace(returncode=0, args=argv, stdout="", stderr="")

    monkeypatch.setattr(procs, "run_group", renew_then_remove)
    assert gitops.remove_worktree(tmp_path, wt)
    assert gitops.lease_path(wt).exists()


def test_cleanup_removes_orphaned_lease_files(orphan_env, monkeypatch, alive):
    proj, _ = orphan_env
    monkeypatch.setattr("fabrikant.runs.get_run", lambda rid, p: None)
    _lease(proj / "gone-stale", OTHER_PID, time.time() - config.WORKTREE_LEASE_TIMEOUT_S - 1)
    _lease(proj / "starting", OTHER_PID, time.time())  # run is just creating the worktree
    _lease(proj / "active", OTHER_PID, 1.0)
    gitops.cleanup_orphaned_worktrees(active_run_ids={"active"})
    assert not gitops.lease_path(proj / "gone-stale").exists()
    assert gitops.lease_path(proj / "starting").exists()
    assert gitops.lease_path(proj / "active").exists()


def test_finish_workdir_releases_lease_on_exception(monkeypatch):
    released = []

    def boom(rn):
        raise RuntimeError("merge broken")

    monkeypatch.setattr(engine, "_merge_agent_state", boom)
    rn = types.SimpleNamespace(
        record={},
        worktree=True,
        spec={"repo": {"branch": "main"}},
        project="proj",
        run_id="r1",
        emit=print,
        lease=types.SimpleNamespace(release=lambda: released.append(True)),
    )
    with pytest.raises(RuntimeError, match="merge broken"):
        engine._finish_workdir(rn, paused=False)  # type: ignore[reportArgumentType]
    assert released == [True]
    assert rn.lease is None
