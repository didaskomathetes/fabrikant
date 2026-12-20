"""Issue #709: a paused run releases its local branch; another run can work on the same PR branch and the paused
run resumes afterwards (detached if the branch is held elsewhere, re-attached when free)."""

from __future__ import annotations

import subprocess

from helpers import approve_gate

from fabrikant import config, engine, gitops, pauseartifacts, runartifacts
from fabrikant.engine import run_loop
from fabrikant.failures import GitError
from fabrikant.hosting import CompareResult, MergeQueue, MergeQueueStatus, PullRequest
from fabrikant.i18n import t
from fabrikant.observability import Level
from fabrikant.runartifacts import ArtifactKind, DirectoryStore
from fabrikant.steps import pr as pr_step
from fabrikant.steps import pr_merge


def _git(cwd, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


def _repo(tmp_path):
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
    return repo, origin


def test_release_worktree_branch_detaches_and_keeps_changes(tmp_path):
    repo, _origin = _repo(tmp_path)
    wt = tmp_path / "wt"
    _git(repo, "worktree", "add", "-q", "-b", "feat/7", str(wt), "main")
    (wt / "work.txt").write_text("committed")
    _git(wt, "add", ".")
    _git(wt, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "work")
    head = _git(wt, "rev-parse", "HEAD")
    (wt / "dirty.txt").write_text("dirty")

    assert gitops.release_worktree_branch(wt) == "feat/7"
    assert _git(wt, "rev-parse", "--abbrev-ref", "HEAD") == "HEAD"
    assert _git(wt, "rev-parse", "HEAD") == head
    assert (wt / "dirty.txt").read_text() == "dirty"
    assert gitops.release_worktree_branch(wt) == ""  # already detached
    assert gitops.release_worktree_branch(tmp_path / "not-git") == ""
    assert gitops.worktree_branch(tmp_path / "not-git") == ""
    assert gitops.worktree_branch(wt) == ""  # detached
    _git(wt, "checkout", "-q", "feat/7")
    assert gitops.worktree_branch(wt) == "feat/7"


def _spec(projects_dir, repo, name: str, steps: list[str]) -> None:
    body = "\n".join("      - " + line for line in steps)
    (projects_dir / f"{name}.fabrikant.yaml").write_text(
        f"name: {name}\nroot: {repo}\nrepo: {{branch: main}}\nloops:\n  s:\n    steps:\n{body}\n"
    )


def test_second_run_on_a_paused_branch_checks_out_commits_and_pushes(runs_dir, projects_dir, tmp_path, monkeypatch):
    repo, origin = _repo(tmp_path)
    monkeypatch.setattr(config, "WORKTREES_DIR", tmp_path / "wt")
    monkeypatch.setattr(config, "STATE_DIR", tmp_path / "state")
    _spec(
        projects_dir,
        repo,
        "develop",
        [
            "{name: prepare, type: git, branch: feat/7, base: main}",
            "{name: work, type: shell, cmd: 'echo one > one.txt && git add one.txt && git commit -qm one && git push -q origin feat/7'}",
            "{name: gate, type: shell, cmd: 'test -f one.txt', approval: true}",
            "{name: done, type: shell, cmd: 'test \"$(git rev-parse --abbrev-ref HEAD)\" = feat/7'}",
        ],
    )
    _spec(
        projects_dir,
        repo,
        "fix",
        [
            "{name: edit, type: shell, cmd: 'echo two > two.txt'}",
            "{name: ship, type: git, branch: feat/7, commit: {message: two}, push: true}",
        ],
    )

    paused = run_loop("develop", "s")
    assert paused["status"] == "needs_approval"
    wt = tmp_path / "wt" / "develop" / paused["id"]
    assert _git(wt, "rev-parse", "--abbrev-ref", "HEAD") == "HEAD"

    second = run_loop("fix", "s")
    assert second["status"] == "pass", second
    origin_head = _git(origin, "rev-parse", "refs/heads/feat/7")
    assert _git(origin, "show", "-s", "--format=%s", origin_head) == "two"

    approve_gate("develop", paused["id"])
    resumed = run_loop("develop", "s", resume_id=paused["id"])
    assert resumed["status"] == "pass", resumed


def test_resumed_run_merge_reports_the_head_moved_by_the_second_run(runs_dir, projects_dir, tmp_path, monkeypatch):
    repo, origin = _repo(tmp_path)
    monkeypatch.setattr(config, "WORKTREES_DIR", tmp_path / "wt")
    monkeypatch.setattr(config, "STATE_DIR", tmp_path / "state")

    class MovingHeadHost:
        name = "movinghead"

        def _pr(self):
            head = _git(origin, "rev-parse", "refs/heads/feat/7")
            return PullRequest(7, "t", "", "open", [], "https://host/pull/7", "feat/7", head, "main", from_fork=False)

        def list_prs(self, ref, **_kw):
            return [self._pr()]

        def get_pr(self, ref, number):
            return self._pr()

        def compare(self, ref, base, head):
            return CompareResult(ahead_by=1, behind_by=0)

        def merge_queue(self, ref, branch):
            return MergeQueue(merge_method="squash")

        def merge_queue_status(self, ref, number):
            return MergeQueueStatus()

    host = MovingHeadHost()
    monkeypatch.setattr(pr_step, "get_provider", lambda repo: host)
    monkeypatch.setattr(pr_merge, "get_provider", lambda repo: host)
    _spec(
        projects_dir,
        repo,
        "develop",
        [
            "{name: prepare, type: git, branch: feat/7, base: main}",
            "{name: work, type: shell, cmd: 'echo one > one.txt && git add one.txt && git commit -qm one && git push -q origin feat/7'}",
            "{name: pr, type: pr, repo: o/r, base: main, head: feat/7}",
            "{name: gate, type: shell, cmd: 'true', approval: true}",
            "{name: merge, type: pr_merge, repo: o/r, method: squash, queue: always}",
        ],
    )
    _spec(
        projects_dir,
        repo,
        "fix",
        [
            "{name: edit, type: shell, cmd: 'echo two > two.txt'}",
            "{name: ship, type: git, branch: feat/7, commit: {message: two}, push: true}",
        ],
    )

    paused = run_loop("develop", "s")
    assert paused["status"] == "needs_approval"
    head_one = _git(origin, "rev-parse", "refs/heads/feat/7")
    second = run_loop("fix", "s")
    assert second["status"] == "pass", second
    head_two = _git(origin, "rev-parse", "refs/heads/feat/7")
    assert head_two != head_one

    approve_gate("develop", paused["id"])
    resumed = run_loop("develop", "s", resume_id=paused["id"])
    assert resumed["status"] == "fail"
    merge = next(step for step in resumed["steps"] if step["name"] == "merge")
    assert merge["status"] == "fail" and merge["failure_kind"] == "outcome"
    expected = t(
        "steps.pr_merge.approval_stale",
        pr_number=7,
        expected=head_one[:12],
        head=head_two[:12],
    )
    assert expected in merge["summary"]


def test_restore_with_the_branch_held_by_another_worktree_stays_detached(tmp_path):
    repo, _origin = _repo(tmp_path)
    work = tmp_path / "work"
    _git(repo, "worktree", "add", "-q", "-b", "feat/7", str(work), "main")
    (work / "w.txt").write_text("w")
    _git(work, "add", ".")
    _git(work, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "work")
    head = _git(work, "rev-parse", "HEAD")
    store = DirectoryStore(tmp_path / "artifacts")
    store.put("proj", "run-1", ArtifactKind.WORKSPACE_BUNDLE, pauseartifacts.workspace_bundle("proj", "run-1", work))

    assert gitops.release_worktree_branch(work) == "feat/7"
    holder = tmp_path / "holder"
    _git(repo, "worktree", "add", "-q", str(holder), "feat/7")
    # Advance the holder so a resetting restore (`checkout -B`) would visibly move it; the saved head differs.
    (holder / "holder.txt").write_text("holder")
    _git(holder, "add", ".")
    _git(holder, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "holder")
    holder_head = _git(holder, "rev-parse", "HEAD")
    assert holder_head != head

    messages: list[tuple[str, Level]] = []
    assert (
        pauseartifacts.restore_workspace(
            "proj", "run-1", work, store, emit=lambda msg, level: messages.append((msg, level))
        )
        is True
    )
    assert _git(work, "rev-parse", "--abbrev-ref", "HEAD") == "HEAD"
    assert _git(work, "rev-parse", "HEAD") == head
    assert _git(holder, "rev-parse", "--abbrev-ref", "HEAD") == "feat/7"
    assert _git(holder, "rev-parse", "HEAD") == holder_head
    assert (work / "w.txt").read_text() == "w"
    assert messages and "feat/7" in messages[0][0] and "⚠" in messages[0][0]
    assert messages[0][1] == Level.WARNING
    assert _git(repo, "for-each-ref", "--format=%(refname)", "refs/fabrikant/branch-backup") == ""


def test_restore_preserves_displaced_branch_tip_under_backup_ref(tmp_path):
    repo, _origin = _repo(tmp_path)
    work = tmp_path / "work"
    _git(repo, "worktree", "add", "-q", "-b", "feat/7", str(work), "main")
    (work / "w.txt").write_text("w")
    _git(work, "add", ".")
    _git(work, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "work")
    head = _git(work, "rev-parse", "HEAD")
    store = DirectoryStore(tmp_path / "artifacts")
    store.put("proj", "run-1", ArtifactKind.WORKSPACE_BUNDLE, pauseartifacts.workspace_bundle("proj", "run-1", work))

    assert gitops.release_worktree_branch(work) == "feat/7"
    other = tmp_path / "other"
    _git(repo, "worktree", "add", "-q", str(other), "feat/7")
    (other / "other.txt").write_text("other")
    _git(other, "add", ".")
    _git(other, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "other")
    advanced = _git(other, "rev-parse", "HEAD")
    assert advanced != head
    _git(repo, "worktree", "remove", "--force", str(other))

    assert pauseartifacts.restore_workspace("proj", "run-1", work, store) is True
    assert _git(work, "rev-parse", "--abbrev-ref", "HEAD") == "feat/7"
    assert _git(work, "rev-parse", "HEAD") == head
    assert _git(repo, "rev-parse", f"refs/fabrikant/branch-backup/run-1/{advanced}") == advanced


def test_pause_branch_stays_attached_when_pause_artifacts_not_saved(runs_dir, projects_dir, tmp_path, monkeypatch):
    repo, _origin = _repo(tmp_path)
    monkeypatch.setattr(config, "WORKTREES_DIR", tmp_path / "wt")
    monkeypatch.setattr(config, "STATE_DIR", tmp_path / "state")
    _spec(
        projects_dir,
        repo,
        "develop",
        [
            "{name: prepare, type: git, branch: feat/7, base: main}",
            "{name: gate, type: shell, cmd: 'true', approval: true}",
        ],
    )
    monkeypatch.setattr(engine, "_save_pause_artifacts", lambda rn: False)

    paused = run_loop("develop", "s")

    assert paused["status"] == "needs_approval", paused
    wt = tmp_path / "wt" / "develop" / paused["id"]
    assert _git(wt, "rev-parse", "--abbrev-ref", "HEAD") == "feat/7"


def test_resume_lease_timeout_keeps_paused_run_resumable(runs_dir, projects_dir, tmp_path, monkeypatch):
    repo, _origin = _repo(tmp_path)
    monkeypatch.setattr(config, "WORKTREES_DIR", tmp_path / "wt")
    monkeypatch.setattr(config, "STATE_DIR", tmp_path / "state")
    _spec(
        projects_dir,
        repo,
        "develop",
        [
            "{name: prepare, type: git, branch: feat/7, base: main}",
            "{name: gate, type: shell, cmd: 'true', approval: true}",
            "{name: done, type: shell, cmd: 'true'}",
        ],
    )
    paused = run_loop("develop", "s")
    assert paused["status"] == "needs_approval", paused
    wt = tmp_path / "wt" / "develop" / paused["id"]
    store = runartifacts.configured_store()
    assert wt.is_dir()
    assert store.exists("develop", paused["id"], ArtifactKind.WORKSPACE_BUNDLE)

    pause_lease = gitops.WorktreeLease(wt)
    pause_lease.start()
    monkeypatch.setattr(config, "WORKTREE_LEASE_TIMEOUT_S", 0.01)
    approve_gate("develop", paused["id"])
    try:
        timed_out = run_loop("develop", "s", resume_id=paused["id"])
    finally:
        pause_lease.release()

    assert timed_out["status"] == "needs_approval", timed_out
    assert wt.is_dir()
    assert store.exists("develop", paused["id"], ArtifactKind.WORKSPACE_BUNDLE)
    expected = t(
        "engine.worktree_lease_wait_timeout",
        run_id=paused["id"],
        lease=gitops.lease_path(wt),
        timeout="0.01",
    )
    assert expected in (runs_dir / "develop" / f"{paused['id']}.log").read_text()

    resumed = run_loop("develop", "s", resume_id=paused["id"])
    assert resumed["status"] == "pass", resumed


def test_pause_branch_release_failure_is_logged(runs_dir, projects_dir, tmp_path, monkeypatch):
    repo, _origin = _repo(tmp_path)
    monkeypatch.setattr(config, "WORKTREES_DIR", tmp_path / "wt")
    monkeypatch.setattr(config, "STATE_DIR", tmp_path / "state")
    _spec(
        projects_dir,
        repo,
        "develop",
        [
            "{name: prepare, type: git, branch: feat/7, base: main}",
            "{name: gate, type: shell, cmd: 'true', approval: true}",
        ],
    )

    def boom(_base, *, branch=None):
        raise gitops.GitError("release failed", "release failed")

    monkeypatch.setattr(gitops, "release_worktree_branch", boom)
    paused = run_loop("develop", "s")
    assert paused["status"] == "needs_approval", paused
    log = (runs_dir / "develop" / f"{paused['id']}.log").read_text()
    assert t("engine.pause_branch_release_failed", branch="feat/7", error="release failed") in log


def test_pause_branch_release_warns_with_dash_when_branch_lookup_fails(runs_dir, projects_dir, tmp_path, monkeypatch):
    repo, _origin = _repo(tmp_path)
    monkeypatch.setattr(config, "WORKTREES_DIR", tmp_path / "wt")
    monkeypatch.setattr(config, "STATE_DIR", tmp_path / "state")
    _spec(
        projects_dir,
        repo,
        "develop",
        [
            "{name: prepare, type: git, branch: feat/7, base: main}",
            "{name: gate, type: shell, cmd: 'true', approval: true}",
        ],
    )

    def boom(_base):
        raise gitops.GitError("lookup failed", "lookup failed")

    monkeypatch.setattr(gitops, "worktree_branch", boom)
    paused = run_loop("develop", "s")
    assert paused["status"] == "needs_approval", paused
    log = (runs_dir / "develop" / f"{paused['id']}.log").read_text()
    assert t("engine.pause_branch_release_failed", branch="-", error="lookup failed") in log


def _advanced_branch_repo(tmp_path):
    """Repo with a free local branch ``feat/7`` advanced beyond ``main`` and a detached worktree at ``main``."""
    repo, _origin = _repo(tmp_path)
    work = tmp_path / "work"
    _git(repo, "worktree", "add", "-q", "-b", "feat/7", str(work), "main")
    (work / "advanced.txt").write_text("advanced")
    _git(work, "add", ".")
    _git(work, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "advanced")
    advanced = _git(work, "rev-parse", "HEAD")
    target = _git(repo, "rev-parse", "main")
    _git(repo, "worktree", "remove", "--force", str(work))
    detached = tmp_path / "detached"
    _git(repo, "worktree", "add", "-q", "--detach", str(detached), "main")
    return repo, detached, target, advanced


def _failing_git(monkeypatch, failing_args: tuple[str, ...]):
    real_git = pauseartifacts.git

    def wrapper(root, *args, **kwargs):
        if args[: len(failing_args)] == failing_args:
            raise GitError("simulated git failure", "simulated git failure")
        return real_git(root, *args, **kwargs)

    monkeypatch.setattr(pauseartifacts, "git", wrapper)


def test_reattach_failed_branch_move_removes_new_backup_ref(tmp_path, monkeypatch):
    repo, detached, target, advanced = _advanced_branch_repo(tmp_path)
    _failing_git(monkeypatch, ("branch", "-f"))
    messages: list[tuple[str, Level]] = []

    pauseartifacts._reattach_branch(
        detached, "run-1", "feat/7", target, lambda msg, level: messages.append((msg, level))
    )

    assert _git(detached, "rev-parse", "--abbrev-ref", "HEAD") == "HEAD"
    assert _git(detached, "rev-parse", "HEAD") == target
    assert _git(repo, "rev-parse", "refs/heads/feat/7") == advanced
    assert _git(repo, "for-each-ref", "--format=%(refname)", "refs/fabrikant/branch-backup") == ""
    assert messages and messages[0][1] == Level.WARNING
    assert "feat/7" in messages[0][0] and "⚠" in messages[0][0]


def test_reattach_failed_branch_move_keeps_existing_backup_ref(tmp_path, monkeypatch):
    repo, detached, target, advanced = _advanced_branch_repo(tmp_path)
    backup = f"refs/fabrikant/branch-backup/run-1/{advanced}"
    _git(repo, "update-ref", backup, advanced)
    _failing_git(monkeypatch, ("branch", "-f"))
    messages: list[tuple[str, Level]] = []

    pauseartifacts._reattach_branch(
        detached, "run-1", "feat/7", target, lambda msg, level: messages.append((msg, level))
    )

    assert _git(repo, "rev-parse", backup) == advanced
    assert messages and messages[0][1] == Level.WARNING


def test_reattach_moved_branch_keeps_backup_when_checkout_fails(tmp_path, monkeypatch):
    repo, detached, target, advanced = _advanced_branch_repo(tmp_path)
    backup = f"refs/fabrikant/branch-backup/run-1/{advanced}"
    _failing_git(monkeypatch, ("checkout", "-q", "feat/7"))
    messages: list[tuple[str, Level]] = []

    pauseartifacts._reattach_branch(
        detached, "run-1", "feat/7", target, lambda msg, level: messages.append((msg, level))
    )

    assert _git(repo, "rev-parse", "refs/heads/feat/7") == target
    assert _git(repo, "rev-parse", backup) == advanced
    assert _git(detached, "rev-parse", "--abbrev-ref", "HEAD") == "HEAD"
    assert _git(detached, "rev-parse", "HEAD") == target
    assert messages and messages[0][1] == Level.WARNING
    assert "feat/7" in messages[0][0] and "⚠" in messages[0][0]
