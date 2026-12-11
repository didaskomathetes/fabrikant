"""Durable run checkpoints: the failure-path bundle (write) and the recovery (read).

A failed run archives its worktree state as a git bundle next to the log; a fresh run for
the same project/loop/issue resumes from it (secret scan + prerequisite + rebase). The git
step's branch start point picks the recovered state up (``ctx["checkpoint"]``).
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from fabrikant import checkpoint, config
from fabrikant.steps import git as git_step

PROJECT = "demo"
LOOP = "develop"
RUN_OLD = "20261203T100000Z-old"
RUN_NEW = "20261203T110000Z-new"
AWS_KEY = "AKIAIOSFODNN7EXAMPLE"  # AWS access key shape (secrets._SECRET_SHAPES)


def _sh(cwd: Path, *args: str) -> str:
    p = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, f"git {args}: {p.stderr}"
    return p.stdout.strip()


def _repo(path: Path, name: str = "main") -> Path:
    """A git repository with one commit on ``name`` and an author identity."""
    path.mkdir(parents=True, exist_ok=True)
    _sh(path, "init", "-q", "-b", name)
    _sh(path, "config", "user.name", "tester")
    _sh(path, "config", "user.email", "tester@localhost")
    (path / "file.txt").write_text("base\n", encoding="utf-8")
    _sh(path, "add", "-A")
    _sh(path, "commit", "-q", "-m", "base")
    return path


def _clone(src: Path, dst: Path) -> Path:
    """A clone with an author identity (clones do not inherit it)."""
    _sh(src.parent, "clone", "-q", str(src), str(dst))
    _sh(dst, "config", "user.name", "tester")
    _sh(dst, "config", "user.email", "tester@localhost")
    return dst


def _is_ancestor(cwd: Path, ancestor: str, descendant: str) -> bool:
    p = subprocess.run(
        ["git", "-C", str(cwd), "merge-base", "--is-ancestor", ancestor, descendant],
        capture_output=True,
        text=True,
        timeout=60,
    )
    return p.returncode == 0


def _write(path: Path, name: str, text: str) -> None:
    (path / name).write_text(text, encoding="utf-8")


# ── write side: the failure-path bundle ───────────────────────────────────────


def test_archive_failure_commits_and_bundles_the_worktree_state(tmp_path):
    repo = _repo(tmp_path / "repo")
    run_dir = tmp_path / "runs"
    run_dir.mkdir()
    _write(repo, "file.txt", "work in progress\n")  # dirty: the uncommitted state must survive
    _write(repo, "new.txt", "new file\n")

    path = checkpoint.archive_failure(repo, run_dir, RUN_OLD, LOOP)

    assert path == run_dir / f"{RUN_OLD}-{LOOP}.bundle" and path.is_file()
    heads = _sh(repo, "bundle", "list-heads", str(path))
    assert heads.split() == [_sh(repo, "rev-parse", "HEAD"), checkpoint.run_ref(RUN_OLD)]
    assert "worktree state at failure" in _sh(repo, "log", "-1", "--format=%B")
    # The worktree state is committed: a clean tree afterwards, nothing lost.
    assert _sh(repo, "status", "--porcelain") == ""
    # The temporary ref is gone again (the bundle file is the durable artifact).
    gone = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", f"{checkpoint.run_ref(RUN_OLD)}^{{commit}}"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert gone.returncode == 1  # missing ref


def test_archive_failure_clean_worktree(tmp_path):
    repo = _repo(tmp_path / "repo")
    run_dir = tmp_path / "runs"
    run_dir.mkdir()
    head = _sh(repo, "rev-parse", "HEAD")

    path = checkpoint.archive_failure(repo, run_dir, RUN_OLD, LOOP)

    assert path is not None and path.is_file()
    assert _sh(repo, "bundle", "list-heads", str(path)).startswith(head)


def test_archive_failure_no_commits_is_none(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    run_dir = tmp_path / "runs"
    run_dir.mkdir()
    assert checkpoint.archive_failure(empty, run_dir, RUN_OLD, LOOP) is None


# ── read side: fetch, prerequisite, secret scan, rebase ───────────────────────


def _checkpoint_bundle(tmp_path: Path, *, content: str = "work\n") -> tuple[Path, Path, str]:
    """(bundle, fresh worktree at the base, base sha) of a failed run's checkpoint."""
    origin = _repo(tmp_path / "origin")
    base = _sh(origin, "rev-parse", "HEAD")
    old_wt = _clone(origin, tmp_path / "old-wt")
    _write(old_wt, "file.txt", content)
    _sh(old_wt, "add", "-A")
    _sh(old_wt, "commit", "-q", "-m", "wip")
    bundle_dir = tmp_path / "runs"
    bundle_dir.mkdir()
    bundle = checkpoint.archive_failure(old_wt, bundle_dir, RUN_OLD, LOOP)
    assert bundle is not None
    return bundle, _clone(origin, tmp_path / "fresh"), base


def test_recover_resumes_from_the_checkpoint(tmp_path):
    bundle, fresh, base = _checkpoint_bundle(tmp_path)

    sha = checkpoint.recover(fresh, bundle, RUN_OLD)

    assert sha and sha != base
    assert _sh(fresh, "rev-parse", "HEAD") == sha
    assert (fresh / "file.txt").read_text() == "work\n"  # the recovered work is in place


def test_recover_rebases_onto_a_moved_main(tmp_path):
    bundle, fresh, base = _checkpoint_bundle(tmp_path)
    origin = tmp_path / "origin"
    _write(origin, "other.txt", "from main\n")  # main moves while the run failed
    _sh(origin, "add", "-A")
    _sh(origin, "commit", "-q", "-m", "main moved")
    main_now = _sh(origin, "rev-parse", "HEAD")
    _sh(fresh, "fetch", "-q", "origin")
    _sh(fresh, "reset", "-q", "--hard", main_now)  # the fresh run stands on the new main

    sha = checkpoint.recover(fresh, bundle, RUN_OLD)

    assert sha and sha != base
    assert (fresh / "file.txt").read_text() == "work\n"  # the checkpoint's work…
    assert (fresh / "other.txt").read_text() == "from main\n"  # …and the new main are both there
    assert _is_ancestor(fresh, main_now, sha)  # linear on top of main


def test_recover_discards_a_secret(tmp_path):
    bundle, fresh, base = _checkpoint_bundle(tmp_path, content=f"token = {AWS_KEY}\n")

    assert checkpoint.recover(fresh, bundle, RUN_OLD) is None  # withheld, never recovered
    assert _sh(fresh, "rev-parse", "HEAD") == base
    assert (fresh / "file.txt").read_text() == "base\n"


def test_recover_discards_a_conflict(tmp_path):
    bundle, fresh, base = _checkpoint_bundle(tmp_path, content="checkpoint line\n")
    _write(fresh, "file.txt", "main line\n")  # the same line changed on main
    _sh(fresh, "add", "-A")
    _sh(fresh, "commit", "-q", "-m", "main changed it too")
    main_now = _sh(fresh, "rev-parse", "HEAD")

    assert checkpoint.recover(fresh, bundle, RUN_OLD) is None
    assert _sh(fresh, "rev-parse", "HEAD") == main_now  # the worktree stands on main again


def test_recover_discards_a_checkpoint_already_in_the_base(tmp_path):
    bundle, fresh, _ = _checkpoint_bundle(tmp_path)
    _sh(fresh, "fetch", "-q", str(bundle), f"+{checkpoint.run_ref(RUN_OLD)}:{checkpoint.run_ref(RUN_OLD)}")
    _sh(fresh, "merge", "-q", checkpoint.run_ref(RUN_OLD), "-m", "merged")

    assert checkpoint.recover(fresh, bundle, RUN_OLD) is None


def test_recover_discards_an_unrelated_bundle(tmp_path):
    other = _repo(tmp_path / "unrelated-repo")
    _sh(other, "update-ref", "refs/heads/other", "HEAD")
    unrelated = tmp_path / "unrelated.bundle"
    _sh(other, "bundle", "create", "-q", str(unrelated), "refs/heads/other")
    _, fresh, base = _checkpoint_bundle(tmp_path)

    assert checkpoint.recover(fresh, unrelated, "x") is None  # the ref is not in the bundle
    assert _sh(fresh, "rev-parse", "HEAD") == base


# ── locate: the last failed run of the same issue ─────────────────────────────


def _records(*specs: tuple[str, str, str, str]) -> list[dict]:
    """(run_id, status, loop, issue_number) → raw run records, newest first."""
    return [
        {"id": rid, "status": status, "loop": loop, "vars": {"issue_number": issue}}
        for rid, status, loop, issue in specs
    ]


@pytest.fixture
def store(tmp_path, monkeypatch):
    """Run directory (``config.RUNS_DIR/<project>``) + a fake run store (newest first)."""
    monkeypatch.setattr(config, "RUNS_DIR", tmp_path)
    runs_dir = tmp_path / PROJECT
    runs_dir.mkdir()
    records = {"items": []}
    monkeypatch.setattr("fabrikant.runs.list_runs", lambda project=None, limit=None: records["items"])

    def add(*specs):
        records["items"] = _records(*specs)

    return runs_dir, add


def test_find_checkpoint_picks_the_newest_failed_run_with_a_bundle(store):
    runs_dir, add = store
    (runs_dir / f"{RUN_OLD}-{LOOP}.bundle").write_bytes(b"x")
    (runs_dir / f"{RUN_NEW}-{LOOP}.bundle").write_bytes(b"x")
    add((RUN_NEW, "fail", LOOP, "42"), (RUN_OLD, "fail", LOOP, "42"))

    found = checkpoint.find_checkpoint(PROJECT, LOOP, "42")

    assert found is not None and found.run_id == RUN_NEW  # newest first …
    assert found.path == runs_dir / f"{RUN_NEW}-{LOOP}.bundle"


def test_find_checkpoint_skips_runs_without_a_bundle(store):
    runs_dir, add = store
    add((RUN_NEW, "fail", LOOP, "42"))  # newest failed run: pod died, no bundle
    (runs_dir / f"{RUN_OLD}-{LOOP}.bundle").write_bytes(b"x")
    add((RUN_NEW, "fail", LOOP, "42"), (RUN_OLD, "fail", LOOP, "42"))

    found = checkpoint.find_checkpoint(PROJECT, LOOP, "42")

    assert found is not None and found.run_id == RUN_OLD


def test_find_checkpoint_never_resumes_another_issue(store):
    runs_dir, add = store
    (runs_dir / f"{RUN_OLD}-{LOOP}.bundle").write_bytes(b"x")
    add((RUN_OLD, "fail", LOOP, "99"))

    assert checkpoint.find_checkpoint(PROJECT, LOOP, "42") is None  # other issue
    add((RUN_OLD, "pass", LOOP, "42"))
    assert checkpoint.find_checkpoint(PROJECT, LOOP, "42") is None  # not failed
    add((RUN_OLD, "fail", "review", "42"))
    assert checkpoint.find_checkpoint(PROJECT, LOOP, "42") is None  # other loop
    assert checkpoint.find_checkpoint(PROJECT, LOOP, "") is None  # no issue: no resume


def test_restore_previous_end_to_end(store, tmp_path):
    runs_dir, add = store
    origin = _repo(tmp_path / "origin")
    old_wt = _clone(origin, tmp_path / "old-wt")
    _write(old_wt, "file.txt", "recovered work\n")
    _sh(old_wt, "add", "-A")
    _sh(old_wt, "commit", "-q", "-m", "wip")
    bundle = checkpoint.archive_failure(old_wt, runs_dir, RUN_OLD, LOOP)
    assert bundle is not None
    add((RUN_OLD, "fail", LOOP, "42"))
    fresh = _clone(origin, tmp_path / "fresh")

    sha = checkpoint.restore_previous(PROJECT, LOOP, "42", fresh)

    assert sha and _sh(fresh, "rev-parse", "HEAD") == sha
    assert (fresh / "file.txt").read_text() == "recovered work\n"
    # Nothing to recover → the run starts fresh.
    assert checkpoint.restore_previous(PROJECT, LOOP, "43", fresh) is None


# ── the git step: the recovered state is the branch start point ───────────────


def _git_ctx(repo: Path, **extra) -> dict:
    return {"workdir": str(repo), "project": PROJECT, "run_id": "r", **extra}


def test_git_step_starts_the_work_branch_at_the_checkpoint(tmp_path):
    repo = _repo(tmp_path / "repo")
    base = _sh(repo, "rev-parse", "HEAD")
    _write(repo, "file.txt", "checkpoint work\n")
    _sh(repo, "add", "-A")
    _sh(repo, "commit", "-q", "-m", "checkpoint")
    checkpoint_sha = _sh(repo, "rev-parse", "HEAD")
    _sh(repo, "reset", "-q", "--hard", base)  # the fresh run stands on the base again

    res = git_step._step_git(_git_ctx(repo, checkpoint=checkpoint_sha), {"type": "git", "branch": "work"})

    assert res["ok"]
    assert _sh(repo, "rev-parse", "HEAD") == checkpoint_sha  # the recovered work survived `prepare`
    assert _sh(repo, "rev-parse", "--abbrev-ref", "HEAD") == "work"


def test_git_step_without_checkpoint_starts_at_head(tmp_path):
    repo = _repo(tmp_path / "repo")
    base = _sh(repo, "rev-parse", "HEAD")

    res = git_step._step_git(_git_ctx(repo), {"type": "git", "branch": "work"})

    assert res["ok"]
    assert _sh(repo, "rev-parse", "HEAD") == base


def test_git_step_keeps_a_diverged_remote_branch(tmp_path):
    origin = _repo(tmp_path / "origin")
    repo = _clone(origin, tmp_path / "wt")
    # The run's checkpoint commit (local work branch "work").
    _sh(repo, "checkout", "-q", "-b", "work")
    _write(repo, "file.txt", "checkpoint work\n")
    _sh(repo, "add", "-A")
    _sh(repo, "commit", "-q", "-m", "checkpoint")
    checkpoint_sha = _sh(repo, "rev-parse", "HEAD")
    _sh(repo, "checkout", "-q", "main")
    # Meanwhile the remote work branch moves to a commit the checkpoint does not carry.
    _sh(origin, "checkout", "-q", "-b", "work")
    _write(origin, "file.txt", "remote work\n")
    _sh(origin, "add", "-A")
    _sh(origin, "commit", "-q", "-m", "remote")
    remote_sha = _sh(origin, "rev-parse", "HEAD")
    _sh(repo, "fetch", "-q", "origin")

    res = git_step._step_git(_git_ctx(repo, checkpoint=checkpoint_sha), {"type": "git", "branch": "work"})

    assert res["ok"]
    assert _sh(repo, "rev-parse", "HEAD") == remote_sha  # the diverged remote branch wins
