"""Engine: one worktree per run, cleanup and shared agent state (ADR 0028)."""

from __future__ import annotations

import json
import subprocess
import threading

from helpers import approve_gate, stored_run

from fabrikant import agent_state, config
from fabrikant.engine import run_loop

# The run store matters here: the SQL store on SQLite, in CI also on PostgreSQL (see conftest).


def _git(cwd, *a):
    subprocess.run(["git", "-C", str(cwd), *a], check=True, capture_output=True, text=True)


def _setup(projects_dir, tmp_path, monkeypatch, steps_yaml, name="wtp"):
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", "-q", "-b", "main", str(origin)], check=True)
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    (repo / "f.txt").write_text("x")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "c1")
    _git(repo, "remote", "add", "origin", str(origin))
    _git(repo, "push", "-q", "origin", "HEAD:refs/heads/main")
    monkeypatch.setattr(config, "WORKTREES_DIR", tmp_path / "wt")
    monkeypatch.setattr(config, "STATE_DIR", tmp_path / "state")
    body = "\n".join("      " + ln for ln in steps_yaml.strip().splitlines())
    (projects_dir / f"{name}.fabrikant.yaml").write_text(
        f"name: {name}\nroot: {repo}\nrepo: {{branch: main}}\nloops:\n  s:\n    steps:\n{body}\n"
    )
    return name


def test_run_uses_own_worktree_and_cleans_up(runs_dir, projects_dir, tmp_path, monkeypatch):
    name = _setup(projects_dir, tmp_path, monkeypatch, "- {name: w, type: shell, cmd: 'pwd'}")
    rec = run_loop(name, "s")
    assert rec["status"] == "pass"
    assert rec["vars"]["workdir"] == str(tmp_path / "wt" / name / rec["id"])
    assert not (tmp_path / "wt" / name / rec["id"]).exists()


def test_branch_variable_is_the_configured_branch(runs_dir, projects_dir, tmp_path, monkeypatch):
    name = _setup(projects_dir, tmp_path, monkeypatch, "- {name: w, type: shell, cmd: 'test {branch} = main'}")
    rec = run_loop(name, "s")
    assert rec["status"] == "pass"
    assert rec["vars"]["branch"] == "main"


def test_failed_run_also_cleans_up(runs_dir, projects_dir, tmp_path, monkeypatch):
    name = _setup(projects_dir, tmp_path, monkeypatch, "- {name: w, type: shell, cmd: 'exit 1'}")
    rec = run_loop(name, "s")
    assert rec["status"] == "fail"
    assert not (tmp_path / "wt" / name / rec["id"]).exists()


def test_parallel_runs_get_distinct_worktrees(runs_dir, projects_dir, tmp_path, monkeypatch):
    name = _setup(projects_dir, tmp_path, monkeypatch, "- {name: w, type: shell, cmd: 'sleep 0.3; pwd'}")
    results = []

    def run(issue: int) -> None:
        results.append(run_loop(name, "s", initial_vars={"issue_number": str(issue)}))

    # Distinct issue references: each direct entry point claims its own run key.
    threads = [threading.Thread(target=run, args=(i,)) for i in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert [r["status"] for r in results] == ["pass"] * 3
    assert len({r["vars"]["workdir"] for r in results}) == 3


def test_pause_keeps_worktree_and_resume_reuses_then_cleans(runs_dir, projects_dir, tmp_path, monkeypatch):
    name = _setup(
        projects_dir,
        tmp_path,
        monkeypatch,
        "- {name: w, type: shell, cmd: 'echo pre > pre.txt'}\n"
        "- {name: gate, type: shell, cmd: 'cat pre.txt', approval: true}",
    )
    rec = run_loop(name, "s")
    assert rec["status"] == "needs_approval"
    wt = tmp_path / "wt" / name / rec["id"]
    assert (wt / "pre.txt").is_file()
    approve_gate(name, rec["id"])
    rec2 = run_loop(name, "s", resume_id=rec["id"])
    assert rec2["status"] == "pass"  # pre.txt from before the pause is still there in the worktree
    assert not wt.exists()


def test_resume_leases_worktree_before_running_record(runs_dir, projects_dir, tmp_path, monkeypatch):
    """Issue #52: the resumed worktree lease is written before the record turns `running`.

    A server starting in between sees the record as `needs_approval` (protected) or the
    fresh lease (protected), never a `running` record without its worktree lease."""
    from fabrikant import engine, gitops

    name = _setup(
        projects_dir,
        tmp_path,
        monkeypatch,
        "- {name: gate, type: shell, cmd: 'true', approval: true}\n- {name: done, type: shell, cmd: 'true'}",
    )
    paused = run_loop(name, "s")
    wt = tmp_path / "wt" / name / paused["id"]
    approve_gate(name, paused["id"])
    observed: list[tuple[str, bool, list]] = []
    real_build_ctx = engine._build_ctx

    def observing_build_ctx(rn, *args, **kwargs):
        remaining = gitops.cleanup_orphaned_worktrees()
        observed.append((stored_run(paused["id"], name)["status"], gitops.lease_path(wt).exists(), remaining))
        return real_build_ctx(rn, *args, **kwargs)

    monkeypatch.setattr(engine, "_build_ctx", observing_build_ctx)
    resumed = run_loop(name, "s", resume_id=paused["id"])
    assert resumed["status"] == "pass", resumed
    assert observed and observed[0][0] == "running" and observed[0][1] and observed[0][2] == []
    assert not wt.exists()


def test_resume_lease_failure_does_not_touch_running_record(runs_dir, projects_dir, tmp_path, monkeypatch):
    """A failing worktree lease leaves the resumed record at `needs_approval`."""
    from fabrikant import engine, gitops

    name = _setup(
        projects_dir,
        tmp_path,
        monkeypatch,
        "- {name: gate, type: shell, cmd: 'true', approval: true}\n- {name: done, type: shell, cmd: 'true'}",
    )
    paused = run_loop(name, "s")
    wt = tmp_path / "wt" / name / paused["id"]
    approve_gate(name, paused["id"])

    class BoomLease:
        def __init__(self, _wt):
            pass

        def start(self):
            raise RuntimeError("lease disk full")

        def release(self):
            pass

    monkeypatch.setattr(engine, "WorktreeLease", BoomLease)
    try:
        run_loop(name, "s", resume_id=paused["id"])
    except RuntimeError as e:
        assert "lease disk full" in str(e)
    else:  # pragma: no cover
        raise AssertionError("lease failure must propagate")
    assert stored_run(paused["id"], name)["status"] == "needs_approval"
    assert not gitops.lease_path(wt).exists()


def test_resume_lease_timeout_on_claimed_record_persists_needs_approval(runs_dir, projects_dir, tmp_path, monkeypatch):
    """A dispatcher-claimed (`running`) resume that cannot wait for the pause transition returns to its gate."""
    from fabrikant import config, engine, gitops
    from fabrikant.runmodel import RunStatus

    name = _setup(
        projects_dir,
        tmp_path,
        monkeypatch,
        "- {name: gate, type: shell, cmd: 'true', approval: true}\n- {name: done, type: shell, cmd: 'true'}",
    )
    paused = run_loop(name, "s")
    wt = tmp_path / "wt" / name / paused["id"]
    approve_gate(name, paused["id"])
    claimed = dict(stored_run(paused["id"], name), status="running")
    engine.STORE.write(name, paused["id"], claimed, expect=RunStatus.NEEDS_APPROVAL)
    pause_lease = gitops.WorktreeLease(wt)
    pause_lease.start()
    monkeypatch.setattr(config, "WORKTREE_LEASE_TIMEOUT_S", 0.01)
    try:
        timed_out = run_loop(name, "s", resume_id=paused["id"], record_claimed=True)
    finally:
        pause_lease.release()
    assert timed_out["status"] == "needs_approval"
    assert stored_run(paused["id"], name)["status"] == "needs_approval"


def test_resume_write_failure_releases_early_worktree_lease(runs_dir, projects_dir, tmp_path, monkeypatch):
    """If the resumed record cannot be written, the early worktree lease does not stay behind."""
    from fabrikant import engine, gitops

    name = _setup(
        projects_dir,
        tmp_path,
        monkeypatch,
        "- {name: gate, type: shell, cmd: 'true', approval: true}\n- {name: done, type: shell, cmd: 'true'}",
    )
    paused = run_loop(name, "s")
    wt = tmp_path / "wt" / name / paused["id"]
    approve_gate(name, paused["id"])

    def fail_write(*args, **kwargs):
        assert gitops.lease_path(wt).exists()
        raise RuntimeError("store down")

    monkeypatch.setattr(engine, "_write_initial_record", fail_write)
    try:
        run_loop(name, "s", resume_id=paused["id"])
    except RuntimeError as e:
        assert "store down" in str(e)
    else:  # pragma: no cover
        raise AssertionError("write failure must propagate")
    assert not gitops.lease_path(wt).exists()
    assert stored_run(paused["id"], name)["status"] == "needs_approval"


def test_agent_state_merged_into_shared_state(runs_dir, projects_dir, tmp_path, monkeypatch):
    # like the agent: read the seeded state and add a key
    py = "import json; p='state/reviewed-prs.json'; d=json.load(open(p)); d['7']='sha7'; json.dump(d, open(p, 'w'))"
    cmd = f'python3 -c "{py}"'
    step = json.dumps({"name": "w", "type": "shell", "cmd": cmd})  # JSON is valid YAML
    name = _setup(projects_dir, tmp_path, monkeypatch, f"- {step}")
    shared = agent_state.shared_dir(name) / "reviewed-prs.json"
    shared.parent.mkdir(parents=True)
    shared.write_text(json.dumps({"1": "sha1"}))
    rec = run_loop(name, "s")
    assert rec["status"] == "pass"
    assert json.loads(shared.read_text()) == {"1": "sha1", "7": "sha7"}


def _stored(name, rec):
    return stored_run(rec["id"], name)


def test_worktree_cleanup_error_is_persisted_not_raised(runs_dir, projects_dir, tmp_path, monkeypatch):
    from fabrikant import engine

    name = _setup(projects_dir, tmp_path, monkeypatch, "- {name: w, type: shell, cmd: 'true'}")

    def boom(*a, **k):
        raise subprocess.TimeoutExpired("git", 120)

    monkeypatch.setattr(engine, "cleanup_run_worktree", boom)
    rec = run_loop(name, "s")
    assert rec["status"] == "pass"  # a cleanup error does not fail the run
    assert "Worktree cleanup failed" in rec["worktree_cleanup_error"]
    assert "Worktree cleanup failed" in _stored(name, rec)["worktree_cleanup_error"]
    log = (runs_dir / name / f"{rec['id']}.log").read_text()
    assert "Worktree cleanup failed" in log


def test_worktree_cleanup_incomplete_is_reported(runs_dir, projects_dir, tmp_path, monkeypatch):
    """Cleanup reports 'not removed' (False) -> error in the record instead of silent success."""
    from fabrikant import engine

    name = _setup(projects_dir, tmp_path, monkeypatch, "- {name: w, type: shell, cmd: 'true'}")
    monkeypatch.setattr(engine, "cleanup_run_worktree", lambda *a, **k: False)
    rec = run_loop(name, "s")
    assert rec["status"] == "pass"
    assert "unvollständig" in rec["worktree_cleanup_error"]


def test_unexpected_cleanup_error_is_not_swallowed(runs_dir, projects_dir, tmp_path, monkeypatch):
    """No broad except: a programming error in cleanup surfaces as a run error."""
    from fabrikant import engine

    name = _setup(projects_dir, tmp_path, monkeypatch, "- {name: w, type: shell, cmd: 'true'}")

    def boom(*a, **k):
        raise RuntimeError("bug")

    monkeypatch.setattr(engine, "cleanup_run_worktree", boom)
    try:
        run_loop(name, "s")
    except RuntimeError as e:
        assert "bug" in str(e)
    else:  # pragma: no cover
        raise AssertionError("RuntimeError must propagate")


def test_state_merge_error_is_persisted_and_keeps_worktree(runs_dir, projects_dir, tmp_path, monkeypatch):
    """Merge fails -> error in the record, the worktree (unmerged state) stays, cleanup is not attempted."""
    from fabrikant import engine

    name = _setup(projects_dir, tmp_path, monkeypatch, "- {name: w, type: shell, cmd: 'true'}")

    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(engine.agent_state, "merge_back", boom)
    cleanups = []
    monkeypatch.setattr(engine, "cleanup_run_worktree", lambda *a, **k: cleanups.append(a) or True)
    rec = run_loop(name, "s")
    assert rec["status"] == "pass"
    assert "Agent state merge failed" in rec["state_merge_error"]
    assert "Agent state merge failed" in _stored(name, rec)["state_merge_error"]
    assert "worktree_cleanup_error" not in rec
    assert cleanups == []
    assert (tmp_path / "wt" / name / rec["id"]).is_dir()


def test_cleanup_error_on_pause_is_persisted(runs_dir, projects_dir, tmp_path, monkeypatch):
    from fabrikant import engine

    name = _setup(
        projects_dir,
        tmp_path,
        monkeypatch,
        "- {name: gate, type: shell, cmd: 'true', approval: true}",
    )

    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(engine.agent_state, "merge_back", boom)
    rec = run_loop(name, "s")
    assert rec["status"] == "needs_approval"
    assert "Agent state merge failed" in _stored(name, rec)["state_merge_error"]
    assert (tmp_path / "wt" / name / rec["id"]).is_dir()  # the pause keeps the worktree


def test_cleanup_rejected_run_removes_worktree_and_reports_errors(runs_dir, projects_dir, tmp_path, monkeypatch):
    from fabrikant import engine

    name = _setup(projects_dir, tmp_path, monkeypatch, "- {name: gate, type: shell, cmd: 'true', approval: true}")
    rec = run_loop(name, "s")
    wt = tmp_path / "wt" / name / rec["id"]
    assert wt.is_dir()
    msgs: list[str] = []
    engine.cleanup_rejected_run(name, rec["id"], msgs.append)
    assert not wt.exists() and msgs == []

    monkeypatch.setattr(engine, "cleanup_run_worktree", lambda *a, **k: False)
    engine.cleanup_rejected_run(name, rec["id"], msgs.append)
    assert len(msgs) == 1 and "unvollständig" in msgs[0]
