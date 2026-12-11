"""Durable run checkpoints: the write side (failure-path bundle, WIP ref) and the recovery.

A run's worktree state goes to origin as its WIP ref after every step — a pod death (SIGKILL:
no bundle) leaves it behind — and a failed run additionally archives it as a git bundle next
to the log; a fresh run for the same project/loop/issue resumes from whichever the last run
left (secret scan + prerequisite + rebase). The git step's branch start point picks the
recovered state up (``ctx["checkpoint"]``); ``ctx["checkpoint_source"]`` is the pre-rebase
tip a pushed remote work branch is compared against.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from fabrikant import checkpoint, config
from fabrikant.pushpolicy import PushPolicy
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


def _has_ref(repo: Path, ref: str) -> bool:
    """Whether ``repo`` carries ``ref`` (a missing ref is the answer, not an error)."""
    p = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    return p.returncode == 0


# ── write side: the failure-path bundle ───────────────────────────────────────


def test_archive_failure_bundles_the_worktree_state_without_touching_the_run(tmp_path):
    repo = _repo(tmp_path / "repo")
    run_dir = tmp_path / "runs"
    run_dir.mkdir()
    head = _sh(repo, "rev-parse", "HEAD")
    _write(repo, "file.txt", "work in progress\n")  # dirty: the uncommitted state must survive
    _write(repo, "new.txt", "new file\n")
    status = _sh(repo, "status", "--porcelain")

    path = checkpoint.archive_failure(repo, run_dir, RUN_OLD, LOOP)

    assert path == run_dir / f"{RUN_OLD}-{LOOP}.bundle" and path.is_file()
    tip, ref = _sh(repo, "bundle", "list-heads", str(path)).split()
    assert ref == checkpoint.run_ref(RUN_OLD)
    _sh(repo, "fetch", "-q", str(path), f"{ref}:refs/test/bundled")
    assert _sh(repo, "log", "-1", "--format=%B", tip) == checkpoint.FAILURE_COMMIT_MESSAGE
    assert _sh(repo, "show", f"{tip}:file.txt") == "work in progress"  # the state is carried…
    assert _sh(repo, "show", f"{tip}:new.txt") == "new file"
    # …and the run is untouched: same HEAD, same (unstaged) worktree state.
    assert _sh(repo, "rev-parse", "HEAD") == head
    assert _sh(repo, "status", "--porcelain") == status
    assert not _has_ref(repo, checkpoint.run_ref(RUN_OLD))  # the temporary ref is gone again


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


# ── write side: the periodic WIP ref (what a pod death leaves behind) ─────────


def _wip_origin(tmp_path: Path) -> tuple[Path, Path]:
    """(origin, worktree clone) for the WIP-ref tests."""
    origin = _repo(tmp_path / "origin")
    return origin, _clone(origin, tmp_path / "wt")


def test_push_wip_pushes_the_state_without_moving_the_branch(tmp_path):
    origin, wt = _wip_origin(tmp_path)
    base = _sh(origin, "rev-parse", "HEAD")
    _write(wt, "work.txt", "in-flight work\n")  # the uncommitted state the steps left behind
    head = _sh(wt, "rev-parse", "HEAD")
    branch = _sh(wt, "rev-parse", "--abbrev-ref", "HEAD")

    res = checkpoint.push_wip(wt, RUN_OLD)

    assert res.pushed and res.outcome is checkpoint.WipOutcome.PUSHED and res.sha != head
    # The WIP commit is a bare object: the run's branch and index are never moved, so the
    # ship step still commits and pushes as usual.
    assert _sh(wt, "rev-parse", "HEAD") == head
    assert _sh(wt, "rev-parse", "--abbrev-ref", "HEAD") == branch
    assert _sh(wt, "status", "--porcelain") == "?? work.txt"  # the worktree keeps its state, nothing staged
    assert _sh(origin, "rev-parse", checkpoint.wip_ref(RUN_OLD)) == res.sha
    assert "in-flight work" in _sh(origin, "show", f"{res.sha}:work.txt")  # the state is carried
    assert _sh(origin, "rev-parse", "refs/heads/main") == base  # no run branch moved
    assert checkpoint.pushed_wip(wt, RUN_OLD)
    # Nothing new since the last push: no push (the snapshot is content-addressed).
    again = checkpoint.push_wip(wt, RUN_OLD)
    assert again.outcome is checkpoint.WipOutcome.UNCHANGED and again.sha == res.sha


def test_push_wip_without_changes_of_its_own_pushes_nothing(tmp_path):
    """A run on a published commit with a clean worktree — a review run on a pull request's head — has nothing of
    its own to lose: no WIP ref."""
    origin, wt = _wip_origin(tmp_path)
    _sh(origin, "checkout", "-q", "-b", "pr")
    _write(origin, "pr.txt", "the pr\n")
    _sh(origin, "add", "-A")
    _sh(origin, "commit", "-q", "-m", "pr")
    _sh(wt, "fetch", "-q", "origin")
    _sh(wt, "checkout", "-q", "--detach", "origin/pr")  # merge-base with main != HEAD, but published

    res = checkpoint.push_wip(wt, RUN_OLD)

    assert res.outcome is checkpoint.WipOutcome.NO_CHANGES and not res.outcome.notable
    assert not _has_ref(origin, checkpoint.wip_ref(RUN_OLD))


def test_push_wip_keeps_staging_and_merge_state(tmp_path):
    """The snapshot is built in a temporary index: the run's staged changes and an unfinished merge survive it."""
    origin, wt = _wip_origin(tmp_path)
    _sh(wt, "checkout", "-q", "-b", "other")
    _write(wt, "file.txt", "other side\n")
    _sh(wt, "commit", "-q", "-am", "other")
    _sh(wt, "checkout", "-q", "main")
    _write(wt, "file.txt", "main side\n")
    _sh(wt, "commit", "-q", "-am", "main")
    subprocess.run(["git", "-C", str(wt), "merge", "-q", "other"], capture_output=True, timeout=60)  # conflicts
    merge_head = _sh(wt, "rev-parse", "MERGE_HEAD")
    _write(wt, "staged.txt", "staged\n")
    _sh(wt, "add", "staged.txt")
    status = _sh(wt, "status", "--porcelain")

    res = checkpoint.push_wip(wt, RUN_OLD)

    assert res.pushed
    assert _sh(wt, "rev-parse", "MERGE_HEAD") == merge_head  # the merge is still in progress
    assert _sh(wt, "status", "--porcelain") == status  # staged/unmerged entries exactly as before
    assert "staged" in _sh(origin, "show", f"{res.sha}:staged.txt")


@pytest.mark.parametrize(
    ("content", "detail"),
    [
        (f"token = {AWS_KEY}\n", checkpoint.ScanFinding.SECRET),
        (b"\x89PNG\r\n\x1a\n\x00bin", checkpoint.ScanFinding.BINARY),
    ],
)
def test_push_wip_withholds_what_the_scan_refuses(tmp_path, content, detail):
    _origin, wt = _wip_origin(tmp_path)
    target = wt / "work.bin"
    target.write_bytes(content) if isinstance(content, bytes) else target.write_text(content)

    res = checkpoint.push_wip(wt, RUN_OLD)

    assert res.outcome is checkpoint.WipOutcome.WITHHELD and res.outcome.notable  # a ref cannot be redacted
    assert str(detail) in res.detail
    assert not _has_ref(wt, checkpoint.wip_ref(RUN_OLD))  # nothing pushed, nothing remembered


def test_push_wip_scans_every_pending_commit(tmp_path):
    """A secret added in one commit and removed in a later one stays in the ref's history —
    the net diff would miss it, the per-commit scan does not."""
    origin, wt = _wip_origin(tmp_path)
    _write(wt, "work.txt", "clean work\n")
    first = checkpoint.push_wip(wt, RUN_OLD)
    assert first.pushed
    _write(wt, "secret.txt", f"token = {AWS_KEY}\n")  # the secret arrives…
    _sh(wt, "add", "-A")
    _sh(wt, "commit", "-q", "-m", "add secret")
    _write(wt, "secret.txt", "clean\n")  # …and is removed again: the net diff stays clean
    _sh(wt, "add", "-A")
    _sh(wt, "commit", "-q", "-m", "remove secret")

    res = checkpoint.push_wip(wt, RUN_OLD)

    assert res.outcome is checkpoint.WipOutcome.WITHHELD  # the scan sees the intermediate commit
    assert _sh(origin, "rev-parse", checkpoint.wip_ref(RUN_OLD)) == first.sha  # the ref stays behind


def _policy(action: str, *paths: str) -> PushPolicy:
    return PushPolicy.from_spec({"protected_paths": [{"paths": list(paths), "action": action}]})


@pytest.mark.parametrize("action", ["block", "decide"])
def test_push_wip_withholds_a_protected_path(tmp_path, action):
    """The push policy (ADR 0078 decision 8) applies to the WIP ref, too: a checkpoint is never reviewed, so a
    ``block`` or ``decide`` path keeps it off origin."""
    origin, wt = _wip_origin(tmp_path)
    (wt / ".github" / "workflows").mkdir(parents=True)
    _write(wt / ".github" / "workflows", "ci.yml", "on: push\n")

    res = checkpoint.push_wip(wt, RUN_OLD, _policy(action, ".github/workflows/"))

    assert res.outcome is checkpoint.WipOutcome.WITHHELD
    assert ".github/workflows/ci.yml" in res.detail and action in res.detail
    assert not _has_ref(origin, checkpoint.wip_ref(RUN_OLD))
    # Other paths pass the same policy.
    assert checkpoint.push_wip(wt, RUN_NEW, _policy(action, "deploy/")).pushed


def test_push_wip_withholds_a_protected_path_only_in_the_history(tmp_path):
    """Changed and reverted: the net patch is clean, but the pushed history would carry the protected path — a branch
    push would be squashed, a checkpoint is withheld."""
    origin, wt = _wip_origin(tmp_path)
    _write(wt, "deploy.txt", "secret deploy\n")
    _sh(wt, "add", "-A")
    _sh(wt, "commit", "-q", "-m", "touch")
    _sh(wt, "rm", "-q", "deploy.txt")
    _sh(wt, "commit", "-q", "-m", "revert")
    _write(wt, "work.txt", "work\n")

    res = checkpoint.push_wip(wt, RUN_OLD, _policy("block", "deploy.txt"))

    assert res.outcome is checkpoint.WipOutcome.WITHHELD and "deploy.txt" in res.detail
    assert not _has_ref(origin, checkpoint.wip_ref(RUN_OLD))


def test_push_wip_without_origin_reports_the_failure(tmp_path):
    repo = _repo(tmp_path / "repo")  # no origin: the push cannot go anywhere
    _write(repo, "work.txt", "in-flight work\n")

    res = checkpoint.push_wip(repo, RUN_OLD)

    assert res.outcome is checkpoint.WipOutcome.FAILED and res.outcome.notable and res.detail
    assert not _has_ref(repo, checkpoint.wip_ref(RUN_OLD))


def test_push_wip_empty_repository(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    _sh(empty, "init", "-q")
    assert checkpoint.push_wip(empty, RUN_OLD).outcome is checkpoint.WipOutcome.NO_COMMITS


def test_drop_wip_deletes_the_ref_on_origin_and_locally(tmp_path):
    origin, wt = _wip_origin(tmp_path)
    _write(wt, "work.txt", "work\n")
    assert checkpoint.push_wip(wt, RUN_OLD).pushed

    assert checkpoint.drop_wip(wt, RUN_OLD)

    assert not _has_ref(origin, checkpoint.wip_ref(RUN_OLD))
    assert not checkpoint.pushed_wip(wt, RUN_OLD)
    checkpoint.drop_wip(wt, RUN_OLD)  # already gone: best effort, never raises
    # Without origin the deletion fails: reported, not raised.
    assert not checkpoint.drop_wip(_repo(tmp_path / "no-origin"), RUN_OLD)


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

    rec = checkpoint.recover(fresh, bundle, RUN_OLD)

    assert rec and rec.sha != base
    assert _sh(fresh, "rev-parse", "HEAD") == rec.sha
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

    rec = checkpoint.recover(fresh, bundle, RUN_OLD)

    assert rec and rec.sha != base and rec.sha != rec.source_tip  # the rebase rewrote the SHAs
    assert (fresh / "file.txt").read_text() == "work\n"  # the checkpoint's work…
    assert (fresh / "other.txt").read_text() == "from main\n"  # …and the new main are both there
    assert _is_ancestor(fresh, main_now, rec.sha)  # linear on top of main
    assert rec.onto == main_now and rec.run_id == RUN_OLD
    # The replayed commit gets a real committer date — the fixed snapshot dates are for commit-tree only.
    assert int(_sh(fresh, "log", "-1", "--format=%ct", rec.sha)) > 0
    assert _sh(fresh, "log", "-1", "--format=%cn", rec.sha) == "fabrikant"


def test_recover_discards_a_secret(tmp_path):
    bundle, fresh, base = _checkpoint_bundle(tmp_path, content=f"token = {AWS_KEY}\n")

    assert checkpoint.recover(fresh, bundle, RUN_OLD) is None  # withheld, never recovered
    assert _sh(fresh, "rev-parse", "HEAD") == base
    assert (fresh / "file.txt").read_text() == "base\n"


def test_recover_discards_a_secret_added_and_removed_between_commits(tmp_path):
    """The net diff stays clean, but the checkpoint's history carries the secret — recovery
    replays it, so the per-commit scan withholds it like the push path does."""
    origin = _repo(tmp_path / "origin")
    old_wt = _clone(origin, tmp_path / "old-wt")
    _write(old_wt, "secret.txt", f"token = {AWS_KEY}\n")
    _sh(old_wt, "add", "-A")
    _sh(old_wt, "commit", "-q", "-m", "add secret")
    _write(old_wt, "secret.txt", "clean\n")
    _sh(old_wt, "add", "-A")
    _sh(old_wt, "commit", "-q", "-m", "remove secret")
    bundle_dir = tmp_path / "runs"
    bundle_dir.mkdir()
    bundle = checkpoint.archive_failure(old_wt, bundle_dir, RUN_OLD, LOOP)
    assert bundle is not None
    fresh = _clone(origin, tmp_path / "fresh")
    base = _sh(origin, "rev-parse", "HEAD")

    assert checkpoint.recover(fresh, bundle, RUN_OLD) is None  # withheld, never recovered
    assert _sh(fresh, "rev-parse", "HEAD") == base


def test_recover_discards_a_secret_on_an_added_line_starting_with_plus_plus(tmp_path):
    """An added line whose content starts with ``++`` looks like a ``+++`` file header to a
    naive scan — the push path's parser treats it as an added line, and so must this one."""
    bundle, fresh, base = _checkpoint_bundle(tmp_path, content=f"++{AWS_KEY}\n")

    assert checkpoint.recover(fresh, bundle, RUN_OLD) is None
    assert _sh(fresh, "rev-parse", "HEAD") == base


def test_recover_discards_a_binary_addition(tmp_path):
    origin = _repo(tmp_path / "origin")
    old_wt = _clone(origin, tmp_path / "old-wt")
    (old_wt / "img.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00binary\x01")  # binary: git prints no lines
    _sh(old_wt, "add", "-A")
    _sh(old_wt, "commit", "-q", "-m", "binary")
    bundle_dir = tmp_path / "runs"
    bundle_dir.mkdir()
    bundle = checkpoint.archive_failure(old_wt, bundle_dir, RUN_OLD, LOOP)
    assert bundle is not None
    fresh = _clone(origin, tmp_path / "fresh")

    assert checkpoint.recover(fresh, bundle, RUN_OLD) is None  # the push path refuses binary too
    assert not (fresh / "img.png").exists()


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


# ── read side: the WIP ref of a killed run (SIGKILL writes no bundle) ─────────


def test_recover_wip_resumes_from_the_origin_ref(tmp_path):
    origin, old_wt = _wip_origin(tmp_path)
    _write(old_wt, "work.txt", "in-flight work\n")
    sha = checkpoint.push_wip(old_wt, RUN_OLD).sha
    assert sha
    fresh = _clone(origin, tmp_path / "fresh")

    rec = checkpoint.recover_wip(fresh, RUN_OLD)

    assert rec is not None
    assert rec.sha == rec.source_tip == sha  # fresh stands on the same base: the rebase is a no-op
    assert _sh(fresh, "rev-parse", "HEAD") == sha
    assert (fresh / "work.txt").read_text() == "in-flight work\n"  # the killed run's state is in place
    assert checkpoint.recover_wip(fresh, RUN_NEW) is None  # a run without a WIP ref: nothing


def test_recover_wip_discards_a_secret(tmp_path):
    origin, old_wt = _wip_origin(tmp_path)
    _write(old_wt, "work.txt", f"token = {AWS_KEY}\n")
    _sh(old_wt, "add", "-A")
    _sh(old_wt, "commit", "-q", "-m", "wip with secret")
    # A ref that carries a secret (pushed before the scan, e.g. by an older version) is never
    # recovered: the read side scans it like the write side does.
    _sh(old_wt, "push", "-q", "origin", f"HEAD:{checkpoint.wip_ref(RUN_OLD)}")
    fresh = _clone(origin, tmp_path / "fresh")
    base = _sh(origin, "rev-parse", "HEAD")

    assert checkpoint.recover_wip(fresh, RUN_OLD) is None  # withheld, never recovered
    assert _sh(fresh, "rev-parse", "HEAD") == base  # the fresh run starts from main
    assert not (fresh / "work.txt").exists()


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


@pytest.mark.parametrize("finished", ["pass", "rejected"])
def test_find_checkpoint_stops_at_a_later_finished_run(store, finished):
    """A run of the issue that finished without failing makes every older checkpoint stale: its work shipped (or a
    human turned it down) — an older failed run's work must not come back."""
    runs_dir, add = store
    (runs_dir / f"{RUN_OLD}-{LOOP}.bundle").write_bytes(b"x")
    add((RUN_NEW, finished, LOOP, "42"), (RUN_OLD, "fail", LOOP, "42"))

    assert checkpoint.find_checkpoint(PROJECT, LOOP, "42") is None
    # A finished run of ANOTHER issue does not stop the search.
    add((RUN_NEW, finished, LOOP, "43"), (RUN_OLD, "fail", LOOP, "42"))
    found = checkpoint.find_checkpoint(PROJECT, LOOP, "42")
    assert found is not None and found.run_id == RUN_OLD


def test_find_checkpoint_falls_back_to_the_wip_ref(store, tmp_path):
    """A killed run writes no bundle: its WIP ref on origin is the checkpoint (and the run
    record carries the issue number from its start vars, not only from the first persist)."""
    runs_dir, add = store
    origin = _repo(tmp_path / "origin")
    old_wt = _clone(origin, tmp_path / "old-wt")
    _write(old_wt, "work.txt", "wip work\n")
    assert checkpoint.push_wip(old_wt, RUN_OLD).pushed  # the run died before its ship step
    add((RUN_OLD, "fail", LOOP, "42"))  # no bundle next to the log
    fresh = _clone(origin, tmp_path / "fresh")

    found = checkpoint.find_checkpoint(PROJECT, LOOP, "42", worktree=fresh)

    assert found is not None and found.run_id == RUN_OLD and found.path is None
    # Without the worktree there is no origin lookup: only bundles are found.
    assert checkpoint.find_checkpoint(PROJECT, LOOP, "42") is None
    # …and the recovery resumes from the ref end to end.
    rec = checkpoint.restore_previous(PROJECT, LOOP, "42", fresh)
    assert rec is not None and (fresh / "work.txt").read_text() == "wip work\n"


def test_find_checkpoint_matches_a_running_run_only_when_its_lease_is_gone(store, tmp_path, monkeypatch):
    """A ``running`` record is a killed run the reaper has not ended yet — it matches only
    while its liveness lease is gone: a run that is still alive keeps its own worktree."""
    runs_dir, add = store
    origin = _repo(tmp_path / "origin")
    old_wt = _clone(origin, tmp_path / "old-wt")
    _write(old_wt, "work.txt", "wip work\n")
    assert checkpoint.push_wip(old_wt, RUN_OLD).pushed
    add((RUN_OLD, "running", LOOP, "42"))
    fresh = _clone(origin, tmp_path / "fresh")

    def _alive(project, run_id, now=None):
        return True

    monkeypatch.setattr(checkpoint.run_lease, "is_held_elsewhere", _alive)
    assert checkpoint.find_checkpoint(PROJECT, LOOP, "42", worktree=fresh) is None  # alive elsewhere
    monkeypatch.setattr(checkpoint.run_lease, "is_held_elsewhere", lambda project, run_id, now=None: False)
    found = checkpoint.find_checkpoint(PROJECT, LOOP, "42", worktree=fresh)
    assert found is not None and found.run_id == RUN_OLD  # the lease is gone: the run died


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

    rec = checkpoint.restore_previous(PROJECT, LOOP, "42", fresh)

    assert rec and _sh(fresh, "rev-parse", "HEAD") == rec.sha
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


def test_git_step_consumes_the_checkpoint(tmp_path):
    """The first work-branch checkout takes the checkpoint: a later git step with ``branch:`` starts as usual, never
    reset to the checkpoint again."""
    repo = _repo(tmp_path / "repo")
    base = _sh(repo, "rev-parse", "HEAD")
    _write(repo, "file.txt", "checkpoint work\n")
    _sh(repo, "commit", "-q", "-am", "checkpoint")
    checkpoint_sha = _sh(repo, "rev-parse", "HEAD")
    _sh(repo, "reset", "-q", "--hard", base)
    ctx = _git_ctx(repo, checkpoint=checkpoint_sha, checkpoint_source=checkpoint_sha, checkpoint_onto=base)

    first = git_step._step_git(ctx, {"type": "git", "branch": "work"})

    assert first["ok"] and git_step.CHECKPOINT_SUMMARY in first["summary"]
    assert not checkpoint.ENGINE_ONLY_VARS & ctx.keys()  # consumed
    _sh(repo, "checkout", "-q", "--detach", base)
    second = git_step._step_git(ctx, {"type": "git", "branch": "other"})
    assert second["ok"]
    assert _sh(repo, "rev-parse", "HEAD") == base  # HEAD, not the checkpoint


def test_git_step_rebases_the_checkpoint_onto_the_loop_base(tmp_path):
    """A work branch from the loop's ``base`` (not the project branch the worktree stands on): the recovered work
    moves onto the fetched base."""
    origin = _repo(tmp_path / "origin")
    _sh(origin, "checkout", "-q", "-b", "develop")
    _write(origin, "develop.txt", "develop only\n")
    _sh(origin, "add", "-A")
    _sh(origin, "commit", "-q", "-m", "develop")
    develop = _sh(origin, "rev-parse", "HEAD")
    _sh(origin, "checkout", "-q", "main")
    repo = _clone(origin, tmp_path / "wt")  # stands on main (the project branch)
    main = _sh(repo, "rev-parse", "HEAD")
    _write(repo, "work.txt", "recovered work\n")
    _sh(repo, "add", "-A")
    _sh(repo, "commit", "-q", "-m", "recovered")
    recovered = _sh(repo, "rev-parse", "HEAD")
    ctx = _git_ctx(repo, checkpoint=recovered, checkpoint_source=recovered, checkpoint_onto=main)

    res = git_step._step_git(ctx, {"type": "git", "branch": "work", "base": "develop"})

    assert res["ok"]
    head = _sh(repo, "rev-parse", "HEAD")
    assert _sh(repo, "rev-parse", "HEAD^") == develop  # on the loop's base…
    assert (repo / "work.txt").read_text() == "recovered work\n"  # …with the recovered work
    assert (repo / "develop.txt").exists()
    assert head != recovered


def test_git_step_discards_a_checkpoint_that_conflicts_with_the_loop_base(tmp_path):
    origin = _repo(tmp_path / "origin")
    _sh(origin, "checkout", "-q", "-b", "develop")
    _write(origin, "file.txt", "develop line\n")
    _sh(origin, "commit", "-q", "-am", "develop")
    develop = _sh(origin, "rev-parse", "HEAD")
    _sh(origin, "checkout", "-q", "main")
    repo = _clone(origin, tmp_path / "wt")
    main = _sh(repo, "rev-parse", "HEAD")
    _write(repo, "file.txt", "checkpoint line\n")
    _sh(repo, "commit", "-q", "-am", "recovered")
    recovered = _sh(repo, "rev-parse", "HEAD")
    ctx = _git_ctx(repo, checkpoint=recovered, checkpoint_source=recovered, checkpoint_onto=main)

    res = git_step._step_git(ctx, {"type": "git", "branch": "work", "base": "develop"})

    assert res["ok"] and git_step.CHECKPOINT_DISCARDED_SUMMARY in res["summary"]
    assert _sh(repo, "rev-parse", "HEAD") == develop  # the branch starts at the base
    assert _sh(repo, "status", "--porcelain") == ""  # no rebase left behind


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


def test_git_step_checkpoint_wins_over_a_pushed_ancestor_after_the_rebase(tmp_path):
    """The recovery rebase rewrote the checkpoint's SHAs: the pushed remote work branch is an
    ancestor of the checkpoint's ORIGINAL tip (``checkpoint_source``), not of the rebased one —
    the checkpoint still wins over it (it carries the pushed work plus the unpushed rounds)."""
    origin = _repo(tmp_path / "origin")
    old_wt = _clone(origin, tmp_path / "old-wt")
    _sh(old_wt, "checkout", "-q", "-b", "work")
    _write(old_wt, "file.txt", "pushed work\n")
    _sh(old_wt, "add", "-A")
    _sh(old_wt, "commit", "-q", "-m", "pushed")
    pushed_sha = _sh(old_wt, "rev-parse", "HEAD")
    _sh(old_wt, "push", "-q", "origin", "work")  # the run pushed its first round…
    _write(old_wt, "file.txt", "unpushed work\n")
    _sh(old_wt, "add", "-A")
    _sh(old_wt, "commit", "-q", "-m", "unpushed")  # …and kept working without pushing
    bundle_dir = tmp_path / "runs"
    bundle_dir.mkdir()
    bundle = checkpoint.archive_failure(old_wt, bundle_dir, RUN_OLD, LOOP)
    assert bundle is not None
    _write(origin, "other.txt", "from main\n")  # meanwhile main moves
    _sh(origin, "add", "-A")
    _sh(origin, "commit", "-q", "-m", "main moved")
    fresh = _clone(origin, tmp_path / "fresh")  # the retry stands on the new main

    rec = checkpoint.recover(fresh, bundle, RUN_OLD)

    assert rec and rec.sha != rec.source_tip  # the rebase rewrote the SHAs
    res = git_step._step_git(
        _git_ctx(fresh, checkpoint=rec.sha, checkpoint_source=rec.source_tip), {"type": "git", "branch": "work"}
    )

    assert res["ok"]
    assert _sh(fresh, "rev-parse", "HEAD") == rec.sha  # the checkpoint wins over the pushed branch
    assert _sh(fresh, "rev-parse", "--abbrev-ref", "HEAD") == "work"
    assert _sh(fresh, "rev-parse", "origin/work") == pushed_sha  # its ancestor the checkpoint still carries


# ── engine: the checkpoint vars are engine-only ───────────────────────────────


def test_build_ctx_never_takes_the_checkpoint_from_start_or_resume_vars(tmp_path, monkeypatch):
    """``ctx["checkpoint"]`` is set by the engine only (a recovered checkpoint): start
    variables and the persisted record vars must not pick the start commit."""
    import types

    from fabrikant import config, engine

    monkeypatch.setattr(config, "SCRATCH_DIR", tmp_path)
    rn = types.SimpleNamespace(
        spec={"root": "/r", "loops": {"l": {}}},
        worktree=False,
        project="p",
        run_id="r1",
        record={},
        trigger="cron",
        log=None,
        emit=lambda m: None,
    )
    start_vars = {"issue_number": "7", "checkpoint": "abc123", "checkpoint_source": "def456", "checkpoint_onto": "x"}
    ctx = engine._build_ctx(rn, "l", "", False, start_vars)  # type: ignore[arg-type]
    assert not checkpoint.ENGINE_ONLY_VARS & ctx.keys()
    assert ctx["issue_number"] == "7"  # the other start vars land
    # Resume: the record's vars drop the engine-only keys, too.
    rn.record = {"vars": {"checkpoint": "abc123", "checkpoint_source": "def456", "issue_number": "7"}}
    ctx = engine._build_ctx(rn, "l", "", True, None)  # type: ignore[arg-type]
    assert not checkpoint.ENGINE_ONLY_VARS & ctx.keys()
    assert ctx["issue_number"] == "7"


def test_recover_checkpoint_skips_a_replay(tmp_path, monkeypatch):
    """A replay / golden eval (``replay_of`` set, ADR 0061/0065/0068) never recovers a
    checkpoint, even when a failed run for the same issue left one behind: its pinned inputs
    must re-execute from the original base (input determinism, golden baselines). A normal
    fresh run for the same issue still recovers."""
    import types

    from fabrikant import engine

    looked_up: list = []

    def fake_restore(*args, **kwargs):
        looked_up.append(args)
        return engine.checkpoint.Recovery("deadbeef1234", "tip")

    monkeypatch.setattr(engine.checkpoint, "restore_previous", fake_restore)

    def make_run(record):
        return types.SimpleNamespace(project="p", record=record, base=tmp_path, emit=lambda m: None, checkpoints=True)

    # A replay (replay_of set): the checkpoint is not even looked up.
    replay_rn = make_run({"replay_of": "orig-1"})
    assert engine._recover_checkpoint(replay_rn, "develop", {"issue_number": "42"}) is None  # type: ignore[arg-type]
    assert looked_up == []

    # A normal fresh run (no replay_of) recovers from the same checkpoint.
    fresh_rn = make_run({})
    rec = engine._recover_checkpoint(fresh_rn, "develop", {"issue_number": "42"})  # type: ignore[arg-type]
    assert rec is not None and rec.sha == "deadbeef1234"
    assert looked_up == [("p", "develop", "42", tmp_path)]

    # A loop that produces no changes (no pushing step) neither: nothing of its own to resume.
    read_only = make_run({})
    read_only.checkpoints = False
    assert engine._recover_checkpoint(read_only, "review", {"issue_number": "42"}) is None  # type: ignore[arg-type]
    assert len(looked_up) == 1


def test_persist_vars_drops_the_engine_only_keys():
    from fabrikant import engine

    record: dict = {}
    engine._persist_vars(
        record, {"issue_number": "7", "checkpoint": "abc", "checkpoint_source": "def", "checkpoint_onto": "x", "n": 3}
    )

    assert record["vars"] == {"issue_number": "7", "n": 3}


def test_init_record_seeds_the_start_vars(runs_dir, tmp_path):
    """A run that dies before it ends — a pod death — still carries its issue number in the
    record from the start: that is what the durable checkpoint matches a retried run against."""
    from fabrikant import engine

    spec = {"_path": str(tmp_path / "none.yaml")}
    rec, _, _ = engine._init_record(
        spec,
        "p",
        {},
        "l",
        "manual",
        "",
        None,
        "r1",
        runs_dir,
        initial_vars={"issue_number": "42", "decision_token": "forge"},
    )

    assert rec["vars"]["issue_number"] == "42"
    assert "decision_token" not in rec["vars"]  # decision_* stay engine-only
