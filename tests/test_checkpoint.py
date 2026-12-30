"""Durable run checkpoints (ADR 0082): the write side, the run-artifact stores, and the recovery.

A run's worktree state (its own commits plus a snapshot of the uncommitted changes) is bundled into the
installation's run-artifact store after every step; the run record names the store and the sha. A fresh run for the
same project/loop/issue recovers it: only from that store, only that sha, after the protected-path check and the
secret scan, rebased onto the current base. The git step's branch start point picks the recovered state up
(``ctx["checkpoint"]``) and turns the snapshot commit back into uncommitted changes.
"""

from __future__ import annotations

import logging
import subprocess
from pathlib import Path

import pytest

from fabrikant import checkpoint, config, runartifacts
from fabrikant.pushpolicy import PushPolicy
from fabrikant.runstore import STORE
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


def _commit(repo: Path, message: str) -> str:
    _sh(repo, "add", "-A")
    _sh(repo, "commit", "-q", "-m", message)
    return _sh(repo, "rev-parse", "HEAD")


def _has_ref(repo: Path, ref: str) -> bool:
    """Whether ``repo`` carries ``ref`` (a missing ref is the answer, not an error)."""
    p = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    return p.returncode == 0


def _record(
    run_id: str, status: str = "fail", issue: str = "42", loop: str = LOOP, pr_branch: str = "", **fields
) -> None:
    """A run record in the store (the database adapter's chunks hang off it)."""
    started = f"2026-12-03T{run_id[9:11]}:00:00+00:00"
    variables = {"issue_number": issue}
    if pr_branch:
        variables["pr_head_branch"] = pr_branch
    STORE.create(
        PROJECT,
        run_id,
        {"id": run_id, "loop": loop, "status": status, "started": started, "vars": variables, **fields},
    )


@pytest.fixture(params=[runartifacts.StoreName.DIRECTORY, runartifacts.StoreName.DATABASE])
def store(request, runs_dir, monkeypatch) -> runartifacts.ArtifactStore:
    """Each adapter of the run-artifact port, as the installation's configured store."""
    monkeypatch.setenv(runartifacts.STORE_ENV, request.param.value)
    return runartifacts.configured_store()


def _save(wt: Path, store: runartifacts.ArtifactStore, run_id: str = RUN_OLD) -> checkpoint.Checkpoint:
    """Save ``wt``'s state as run ``run_id``'s checkpoint and record it (as the engine does)."""
    if STORE.get_record(run_id, PROJECT) is None:
        _record(run_id)
    res = checkpoint.save(wt, PROJECT, run_id, store)
    assert res.saved, res
    STORE.update_fields(PROJECT, run_id, {checkpoint.STORE_FIELD: store.name.value, checkpoint.SHA_FIELD: res.sha})
    return checkpoint.Checkpoint(run_id, store.name.value, res.sha)


def _bundled_tip(repo: Path, data: bytes, tmp_path: Path) -> str:
    path = tmp_path / "check.bundle"
    path.write_bytes(data)
    tip, ref = _sh(repo, "bundle", "list-heads", str(path)).split()
    assert ref == checkpoint.run_ref(RUN_OLD)
    return tip


# ── write side ────────────────────────────────────────────────────────────────


def test_save_stores_the_worktree_state_without_touching_the_run(tmp_path, store):
    origin = _repo(tmp_path / "origin")
    wt = _clone(origin, tmp_path / "wt")
    head = _sh(wt, "rev-parse", "HEAD")
    _write(wt, "file.txt", "work in progress\n")  # dirty: the uncommitted state must survive
    _write(wt, "new.txt", "new file\n")
    status = _sh(wt, "status", "--porcelain")

    found = _save(wt, store)

    data = store.get(PROJECT, RUN_OLD, runartifacts.ArtifactKind.CHECKPOINT)
    assert data and _bundled_tip(wt, data, tmp_path) == found.sha
    assert _sh(wt, "log", "-1", "--format=%B", found.sha) == checkpoint.SNAPSHOT_MESSAGE
    assert _sh(wt, "show", f"{found.sha}:file.txt") == "work in progress"  # the state is carried…
    assert _sh(wt, "show", f"{found.sha}:new.txt") == "new file"
    # …and the run is untouched: same HEAD, same (unstaged) worktree state, no ref left behind.
    assert _sh(wt, "rev-parse", "HEAD") == head
    assert _sh(wt, "status", "--porcelain") == status
    assert not _has_ref(wt, checkpoint.run_ref(RUN_OLD))
    # The same state again: nothing stored (the snapshot is content-addressed).
    again = checkpoint.save(wt, PROJECT, RUN_OLD, store, last_sha=found.sha)
    assert again.outcome is checkpoint.SaveOutcome.UNCHANGED and again.sha == found.sha


def test_save_skips_and_logs_nested_repo_without_commits(tmp_path, store, caplog):
    """A nested `git init` without commit must not fail the checkpoint snapshot (#66)."""
    origin = _repo(tmp_path / "origin")
    wt = _clone(origin, tmp_path / "wt")
    _write(wt, "file.txt", "work in progress\n")
    nested = wt / "scratch"
    nested.mkdir()
    _sh(nested, "init", "-q")
    _write(nested, "x.txt", "x\n")
    _record(RUN_OLD)
    with caplog.at_level(logging.WARNING):
        res = checkpoint.save(wt, PROJECT, RUN_OLD, store)
    assert res.saved, res
    assert "scratch" in caplog.text
    assert _sh(wt, "show", f"{res.sha}:file.txt") == "work in progress"
    assert _sh(wt, "ls-tree", "-r", "--name-only", res.sha).splitlines() == ["file.txt"]


def test_save_keeps_staging_and_merge_state(tmp_path, store):
    """The snapshot is built in a temporary index: the run's staged changes and an unfinished merge survive it."""
    origin = _repo(tmp_path / "origin")
    wt = _clone(origin, tmp_path / "wt")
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

    found = _save(wt, store)

    assert _sh(wt, "rev-parse", "MERGE_HEAD") == merge_head  # the merge is still in progress
    assert _sh(wt, "status", "--porcelain") == status  # staged/unmerged entries exactly as before
    assert _sh(wt, "show", f"{found.sha}:staged.txt") == "staged"


def test_save_without_changes_of_its_own_stores_nothing(tmp_path, store):
    """A run on a published commit with a clean worktree — a review run on a pull request's head — has nothing of
    its own to lose."""
    origin = _repo(tmp_path / "origin")
    _sh(origin, "checkout", "-q", "-b", "pr")
    _write(origin, "pr.txt", "the pr\n")
    _commit(origin, "pr")
    wt = _clone(origin, tmp_path / "wt")
    _sh(wt, "checkout", "-q", "--detach", "origin/pr")

    res = checkpoint.save(wt, PROJECT, RUN_OLD, store)

    assert res.outcome is checkpoint.SaveOutcome.NO_CHANGES and not res.outcome.notable
    assert not store.exists(PROJECT, RUN_OLD, runartifacts.ArtifactKind.CHECKPOINT)


def test_save_bundles_only_what_origin_lacks(tmp_path, store):
    """Origin's commits are the bundle's prerequisites: a checkpoint carries the run's own work, not the history."""
    origin = _repo(tmp_path / "origin")
    for i in range(3):
        _write(origin, f"hist{i}.txt", "x" * 10_000 + str(i))
        _commit(origin, f"history {i}")
    wt = _clone(origin, tmp_path / "wt")
    _write(wt, "work.txt", "work\n")

    _save(wt, store)

    data = store.get(PROJECT, RUN_OLD, runartifacts.ArtifactKind.CHECKPOINT) or b""
    path = tmp_path / "b.bundle"
    path.write_bytes(data)
    verify = subprocess.run(["git", "-C", str(wt), "bundle", "verify", str(path)], capture_output=True, text=True)
    assert "requires" in (verify.stdout + verify.stderr)  # prerequisites, not a full history


def test_save_empty_repository(tmp_path, store):
    empty = tmp_path / "empty"
    empty.mkdir()
    _sh(empty, "init", "-q")
    assert checkpoint.save(empty, PROJECT, RUN_OLD, store).outcome is checkpoint.SaveOutcome.NO_COMMITS


def test_save_over_the_cap_is_reported(tmp_path, store, monkeypatch):
    monkeypatch.setattr(runartifacts, "MAX_BYTES", 10)
    origin = _repo(tmp_path / "origin")
    wt = _clone(origin, tmp_path / "wt")
    _write(wt, "work.txt", "more than ten bytes of work\n")
    _record(RUN_OLD)

    res = checkpoint.save(wt, PROJECT, RUN_OLD, store)

    assert res.outcome is checkpoint.SaveOutcome.TOO_LARGE and res.outcome.notable
    assert not store.exists(PROJECT, RUN_OLD, runartifacts.ArtifactKind.CHECKPOINT)


def test_drop_deletes_the_checkpoint(tmp_path, store):
    origin = _repo(tmp_path / "origin")
    wt = _clone(origin, tmp_path / "wt")
    _write(wt, "work.txt", "work\n")
    _save(wt, store)

    assert checkpoint.drop(PROJECT, RUN_OLD, store.name.value)
    assert not store.exists(PROJECT, RUN_OLD, runartifacts.ArtifactKind.CHECKPOINT)
    assert checkpoint.drop(PROJECT, RUN_OLD, store.name.value)  # already gone: no error
    assert not checkpoint.drop(PROJECT, RUN_OLD, "nonsense")  # an unknown store: reported, not raised


# ── read side: fetch, sha, protected paths, secret scan, rebase ───────────────


def _failed_run(tmp_path: Path, store, *, content: str = "work\n", dirty: str = "") -> tuple[Path, Path, str]:
    """(origin, fresh worktree at the base, base sha) after a failed run saved its checkpoint (``dirty``: an
    uncommitted file on top of the committed work)."""
    origin = _repo(tmp_path / "origin")
    base = _sh(origin, "rev-parse", "HEAD")
    old_wt = _clone(origin, tmp_path / "old-wt")
    _write(old_wt, "file.txt", content)
    _commit(old_wt, "wip")
    if dirty:
        _write(old_wt, "dirty.txt", dirty)
    _save(old_wt, store)
    return origin, _clone(origin, tmp_path / "fresh"), base


def _found(store) -> checkpoint.Checkpoint:
    found = checkpoint.find_checkpoint(PROJECT, LOOP, "42")
    assert found is not None and found.store == store.name.value
    return found


def test_recover_resumes_from_the_checkpoint(tmp_path, store):
    _, fresh, base = _failed_run(tmp_path, store)

    rec = checkpoint.recover(fresh, PROJECT, _found(store))

    assert rec.sha != base and rec.run_id == RUN_OLD
    assert _sh(fresh, "rev-parse", "HEAD") == rec.sha
    assert (fresh / "file.txt").read_text() == "work\n"  # the recovered work is in place
    assert not _has_ref(fresh, checkpoint.run_ref(RUN_OLD))  # the fetched ref is dropped again


def test_recover_accepts_only_the_recorded_sha(tmp_path, store):
    """The run record names the commit: a stored bundle that carries another one (overwritten, tampered with) is
    refused before anything is fetched."""
    _, fresh, base = _failed_run(tmp_path, store)
    found = _found(store)
    forged = checkpoint.Checkpoint(found.run_id, found.store, "0" * 40)

    with pytest.raises(checkpoint.Discarded) as exc:
        checkpoint.recover(fresh, PROJECT, forged)

    assert exc.value.reason is checkpoint.Discard.SHA_MISMATCH
    assert _sh(fresh, "rev-parse", "HEAD") == base


def test_recover_reads_only_from_the_recorded_store(tmp_path, store, monkeypatch):
    """Switching the installation's store keeps old checkpoints findable: the record names the store."""
    _, fresh, _ = _failed_run(tmp_path, store)
    other = next(n for n in runartifacts.StoreName if n is not store.name)
    monkeypatch.setenv(runartifacts.STORE_ENV, other.value)  # the operator switched the mode

    rec = checkpoint.recover(fresh, PROJECT, _found(store))

    assert (fresh / "file.txt").read_text() == "work\n" and rec.run_id == RUN_OLD
    # A record that names a store without the checkpoint: missing, nothing recovered.
    with pytest.raises(checkpoint.Discarded) as exc:
        checkpoint.recover(fresh, PROJECT, checkpoint.Checkpoint(RUN_OLD, other.value, rec.source_tip))
    assert exc.value.reason is checkpoint.Discard.MISSING


def test_recover_rebases_onto_a_moved_main(tmp_path, store):
    origin, fresh, base = _failed_run(tmp_path, store)
    _write(origin, "other.txt", "from main\n")  # main moves while the run failed
    main_now = _commit(origin, "main moved")
    _sh(fresh, "fetch", "-q", "origin")
    _sh(fresh, "reset", "-q", "--hard", main_now)  # the fresh run stands on the new main

    rec = checkpoint.recover(fresh, PROJECT, _found(store))

    assert rec.sha != base and rec.sha != rec.source_tip  # the rebase rewrote the SHAs
    assert (fresh / "file.txt").read_text() == "work\n"  # the checkpoint's work…
    assert (fresh / "other.txt").read_text() == "from main\n"  # …and the new main are both there
    assert _is_ancestor(fresh, main_now, rec.sha)  # linear on top of main
    assert rec.onto == main_now
    # The replayed commit gets a real committer date — the fixed snapshot dates are for commit-tree only.
    assert int(_sh(fresh, "log", "-1", "--format=%ct", rec.sha)) > 0
    assert _sh(fresh, "log", "-1", "--format=%cn", rec.sha) == "fabrikant"


def test_recover_rebases_a_pr_branch_checkpoint_onto_the_remote_pr_branch(tmp_path, store):
    """A PR-branch loop's worktree is detached at the project branch: recovery must descend from
    origin/<PR branch>, not from that detached HEAD, so the recovered work stays fast-forward pushable."""
    origin = _repo(tmp_path / "origin")
    _sh(origin, "checkout", "-q", "-b", "fabrikant/k8s/573")
    _write(origin, "pr.txt", "pr work\n")
    pr_tip = _commit(origin, "pr work")
    _sh(origin, "checkout", "-q", "main")
    _write(origin, "main.txt", "main moved\n")
    main_now = _commit(origin, "main moved")

    old_wt = _clone(origin, tmp_path / "old-wt")
    _sh(old_wt, "checkout", "-q", "-b", "fabrikant/k8s/573", "origin/fabrikant/k8s/573")
    _write(old_wt, "file.txt", "unpushed work\n")
    work_tip = _commit(old_wt, "wip")
    _record(RUN_OLD, pr_branch="fabrikant/k8s/573")
    _save(old_wt, store)

    fresh = _clone(origin, tmp_path / "fresh")  # stands on main, like the engine's detached worktree
    assert _sh(fresh, "rev-parse", "HEAD") == main_now

    key = checkpoint.TargetKey("pr_head_branch", "fabrikant/k8s/573")
    restore = checkpoint.restore_previous(PROJECT, LOOP, key, fresh)

    assert restore.recovery is not None
    rec = restore.recovery
    assert rec.onto == pr_tip  # rebased onto origin/<PR branch>…
    assert rec.source_tip == work_tip
    assert rec.sha == work_tip  # …which is already an ancestor: no rewrite
    assert _is_ancestor(fresh, pr_tip, rec.sha)  # a push to the PR branch is fast-forward
    assert not _is_ancestor(fresh, main_now, rec.sha)  # not onto the detached project-branch HEAD
    assert (fresh / "pr.txt").read_text() == "pr work\n"
    assert (fresh / "file.txt").read_text() == "unpushed work\n"


def _policy(action: str, *paths: str) -> PushPolicy:
    return PushPolicy.from_spec({"protected_paths": [{"paths": list(paths), "action": action}]})


@pytest.mark.parametrize("action", ["block", "decide"])
def test_recover_discards_a_protected_path(tmp_path, store, action):
    """The push policy (ADR 0078) applies on recovery: a ``block`` or ``decide`` path never comes back into a run."""
    _, fresh, base = _failed_run(tmp_path, store)

    with pytest.raises(checkpoint.Discarded) as exc:
        checkpoint.recover(fresh, PROJECT, _found(store), _policy(action, "file.txt"))

    assert exc.value.reason is checkpoint.Discard.PROTECTED_PATHS and "file.txt" in exc.value.detail
    assert _sh(fresh, "rev-parse", "HEAD") == base
    # Other paths pass the same policy.
    assert checkpoint.recover(fresh, PROJECT, _found(store), _policy(action, "deploy/")).run_id == RUN_OLD


def test_recover_discards_a_protected_path_only_in_the_history(tmp_path, store):
    """Changed and reverted: the net change is clean, but the replayed history would carry the protected path."""
    origin = _repo(tmp_path / "origin")
    old_wt = _clone(origin, tmp_path / "old-wt")
    _write(old_wt, "deploy.txt", "deploy\n")
    _commit(old_wt, "touch")
    _sh(old_wt, "rm", "-q", "deploy.txt")
    _commit(old_wt, "revert")
    _write(old_wt, "work.txt", "work\n")
    _save(old_wt, store)
    fresh = _clone(origin, tmp_path / "fresh")

    with pytest.raises(checkpoint.Discarded) as exc:
        checkpoint.recover(fresh, PROJECT, _found(store), _policy("block", "deploy.txt"))

    assert exc.value.reason is checkpoint.Discard.PROTECTED_PATHS and "deploy.txt" in exc.value.detail


@pytest.mark.parametrize("content", [f"token = {AWS_KEY}\n", f"++{AWS_KEY}\n"])
def test_recover_discards_a_secret(tmp_path, store, content):
    """The secret scan stays (defense in depth). An added line whose content starts with ``++`` looks like a ``+++``
    file header to a naive scan — the push path's parser treats it as an added line, and so does this one."""
    _, fresh, base = _failed_run(tmp_path, store, content=content)

    with pytest.raises(checkpoint.Discarded) as exc:
        checkpoint.recover(fresh, PROJECT, _found(store))

    assert exc.value.reason is checkpoint.Discard.SECRET_SCAN
    assert _sh(fresh, "rev-parse", "HEAD") == base
    assert (fresh / "file.txt").read_text() == "base\n"


def test_recover_discards_a_secret_added_and_removed_between_commits(tmp_path, store):
    """The net diff stays clean, but the checkpoint's history carries the secret — recovery replays it, so the
    per-commit scan withholds it like the push path does."""
    origin = _repo(tmp_path / "origin")
    old_wt = _clone(origin, tmp_path / "old-wt")
    _write(old_wt, "secret.txt", f"token = {AWS_KEY}\n")
    _commit(old_wt, "add secret")
    _write(old_wt, "secret.txt", "clean\n")
    _commit(old_wt, "remove secret")
    _save(old_wt, store)
    fresh = _clone(origin, tmp_path / "fresh")

    with pytest.raises(checkpoint.Discarded) as exc:
        checkpoint.recover(fresh, PROJECT, _found(store))
    assert exc.value.reason is checkpoint.Discard.SECRET_SCAN


def test_recover_discards_a_secret_added_only_in_a_merge_resolution(tmp_path, store):
    """A merge commit's resolution can add a line neither parent has; a later commit removes it again. The net diff
    and every non-merge commit are clean, and the default `git show` of a merge is a combined `diff --cc` the patch
    parser does not read — the scan reads the resolution (``--remerge-diff``) and withholds the checkpoint."""
    origin = _repo(tmp_path / "origin")
    old_wt = _clone(origin, tmp_path / "old-wt")
    _sh(old_wt, "checkout", "-q", "-b", "side")
    _write(old_wt, "file.txt", "side\n")
    _commit(old_wt, "side")
    _sh(old_wt, "checkout", "-q", "main")
    _write(old_wt, "file.txt", "main\n")
    _commit(old_wt, "main")
    subprocess.run(["git", "-C", str(old_wt), "merge", "-q", "side"], capture_output=True, text=True, timeout=60)
    _write(old_wt, "file.txt", f"resolved\ntoken = {AWS_KEY}\n")  # only in the resolution
    _commit(old_wt, "merge side")
    _write(old_wt, "file.txt", "resolved\n")
    _commit(old_wt, "drop the token")
    _save(old_wt, store)
    fresh = _clone(origin, tmp_path / "fresh")

    with pytest.raises(checkpoint.Discarded) as exc:
        checkpoint.recover(fresh, PROJECT, _found(store))
    assert exc.value.reason is checkpoint.Discard.SECRET_SCAN


def test_recover_discards_a_binary_addition(tmp_path, store):
    origin = _repo(tmp_path / "origin")
    old_wt = _clone(origin, tmp_path / "old-wt")
    (old_wt / "img.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00binary\x01")  # binary: git prints no lines
    _commit(old_wt, "binary")
    _save(old_wt, store)
    fresh = _clone(origin, tmp_path / "fresh")

    with pytest.raises(checkpoint.Discarded) as exc:
        checkpoint.recover(fresh, PROJECT, _found(store))
    assert exc.value.detail == checkpoint.ScanFinding.BINARY
    assert not (fresh / "img.png").exists()


def test_recover_discards_a_conflict(tmp_path, store):
    _, fresh, _ = _failed_run(tmp_path, store, content="checkpoint line\n")
    _write(fresh, "file.txt", "main line\n")  # the same line changed on main
    main_now = _commit(fresh, "main changed it too")

    with pytest.raises(checkpoint.Discarded) as exc:
        checkpoint.recover(fresh, PROJECT, _found(store))

    assert exc.value.reason is checkpoint.Discard.CONFLICT
    assert _sh(fresh, "rev-parse", "HEAD") == main_now  # the worktree stands on main again


def test_recover_discards_a_checkpoint_already_in_the_base(tmp_path, store):
    _, fresh, _ = _failed_run(tmp_path, store)
    found = _found(store)
    rec = checkpoint.recover(fresh, PROJECT, found)
    _sh(fresh, "checkout", "-q", "-B", "main", rec.sha)  # the work landed on main

    with pytest.raises(checkpoint.Discarded) as exc:
        checkpoint.recover(fresh, PROJECT, found)
    assert exc.value.reason is checkpoint.Discard.ALREADY_IN_BASE


def test_recover_discards_an_unrelated_repository(tmp_path, store):
    _failed_run(tmp_path, store)
    unrelated = tmp_path / "unrelated"
    unrelated.mkdir()
    _sh(unrelated, "init", "-q", "-b", "main")
    _sh(unrelated, "config", "user.name", "someone else")
    _sh(unrelated, "config", "user.email", "else@localhost")
    _write(unrelated, "other.txt", "another project\n")
    _commit(unrelated, "another root")  # no common history (and no origin to fetch the prerequisites from)

    with pytest.raises(checkpoint.Discarded) as exc:
        checkpoint.recover(unrelated, PROJECT, _found(store))
    assert exc.value.reason is checkpoint.Discard.UNRELATED


# ── locate: the last failed run of the same issue ─────────────────────────────


def test_find_checkpoint_picks_the_newest_failed_run_with_a_checkpoint(runs_dir):
    _record(RUN_OLD, checkpoint_store="directory", checkpoint_sha="a" * 40)
    _record(RUN_NEW, checkpoint_store="database", checkpoint_sha="b" * 40)

    found = checkpoint.find_checkpoint(PROJECT, LOOP, "42")

    assert found == checkpoint.Checkpoint(RUN_NEW, "database", "b" * 40)  # newest first, as the record names it


def test_find_checkpoint_looks_past_the_newest_runs_page(runs_dir):
    """The lookup reads every run of the project, not only list_runs' default page of the newest 50: a failed run
    behind many newer runs of other issues is still found (real store, list_runs not patched)."""
    from fabrikant.runs import list_runs

    _record(RUN_OLD, checkpoint_store="directory", checkpoint_sha="a" * 40)
    for i in range(60):  # more newer runs than list_runs' default page (50)
        run_id = f"20261203T12{i:04d}Z-other"
        STORE.create(
            PROJECT,
            run_id,
            {
                "id": run_id,
                "loop": LOOP,
                "status": "pass",
                "started": f"2026-12-03T12:00:{i:02d}+00:00",
                "vars": {"issue_number": "99"},
            },
        )
    assert RUN_OLD not in {r["id"] for r in list_runs(PROJECT)}  # outside the default page

    found = checkpoint.find_checkpoint(PROJECT, LOOP, "42")

    assert found is not None and found.run_id == RUN_OLD


def test_find_checkpoint_skips_runs_without_a_checkpoint(runs_dir):
    _record(RUN_OLD, checkpoint_store="directory", checkpoint_sha="a" * 40)
    _record(RUN_NEW)  # died before its first checkpoint

    found = checkpoint.find_checkpoint(PROJECT, LOOP, "42")

    assert found is not None and found.run_id == RUN_OLD


@pytest.mark.parametrize(
    ("status", "issue", "loop"),
    [("fail", "99", LOOP), ("pass", "42", LOOP), ("fail", "42", "review")],
)
def test_find_checkpoint_never_resumes_another_issue_loop_or_a_finished_run(runs_dir, status, issue, loop):
    _record(RUN_OLD, status, issue, loop, checkpoint_store="directory", checkpoint_sha="a" * 40)

    assert checkpoint.find_checkpoint(PROJECT, LOOP, "42") is None
    assert checkpoint.find_checkpoint(PROJECT, LOOP, "") is None  # no issue: no resume


@pytest.mark.parametrize("finished", ["pass", "rejected"])
def test_find_checkpoint_stops_at_a_later_finished_run(runs_dir, finished):
    """A run of the issue that finished without failing makes every older checkpoint stale: its work shipped (or a
    human turned it down) — an older failed run's work must not come back."""
    _record(RUN_OLD, checkpoint_store="directory", checkpoint_sha="a" * 40)
    _record(RUN_NEW, finished)

    assert checkpoint.find_checkpoint(PROJECT, LOOP, "42") is None


def test_find_checkpoint_matches_a_running_run_only_when_its_lease_is_gone(runs_dir, monkeypatch):
    """A ``running`` record is a killed run the reaper has not ended yet — it matches only while its liveness lease
    is gone: a run that is still alive keeps its own worktree."""
    _record(RUN_OLD, "running", checkpoint_store="database", checkpoint_sha="a" * 40)

    monkeypatch.setattr(checkpoint.run_lease, "is_held_elsewhere", lambda project, run_id, now=None: True)
    assert checkpoint.find_checkpoint(PROJECT, LOOP, "42") is None  # alive elsewhere
    monkeypatch.setattr(checkpoint.run_lease, "is_held_elsewhere", lambda project, run_id, now=None: False)
    found = checkpoint.find_checkpoint(PROJECT, LOOP, "42")
    assert found is not None and found.run_id == RUN_OLD  # the lease is gone: the run died


def test_restore_previous_end_to_end(tmp_path, store):
    _, fresh, base = _failed_run(tmp_path, store)

    restore = checkpoint.restore_previous(PROJECT, LOOP, "42", fresh)

    assert restore.recovery is not None and restore.source is not None and restore.discarded is None
    assert _sh(fresh, "rev-parse", "HEAD") == restore.recovery.sha
    # Nothing to recover → the run starts fresh; a discarded one says why.
    assert checkpoint.restore_previous(PROJECT, LOOP, "43", fresh) == checkpoint.Restore()
    _sh(fresh, "checkout", "-q", "--detach", base)
    discarded = checkpoint.restore_previous(PROJECT, LOOP, "42", fresh, _policy("block", "file.txt"))
    assert discarded.recovery is None and discarded.discarded is not None
    assert discarded.discarded.reason is checkpoint.Discard.PROTECTED_PATHS


# ── the git step: the recovered state is the branch start point ───────────────


def _git_ctx(repo: Path, **extra) -> dict:
    return {"workdir": str(repo), "project": PROJECT, "run_id": "r", **extra}


def test_git_step_turns_the_snapshot_back_into_uncommitted_changes(tmp_path, store):
    """The snapshot commit (fixed 1970 dates, fabrikant's identity) never reaches the branch: the work branch carries
    the run's real commits, and the uncommitted changes are uncommitted again — the commit step commits them."""
    _, fresh, _ = _failed_run(tmp_path, store, dirty="in flight\n")
    rec = checkpoint.recover(fresh, PROJECT, _found(store))
    assert _sh(fresh, "log", "-1", "--format=%s", rec.sha) == checkpoint.SNAPSHOT_MESSAGE
    ctx = _git_ctx(fresh, **rec.ctx_vars())

    res = git_step._step_git(ctx, {"type": "git", "branch": "work", "commit": {"message": "ship it"}})

    assert res["ok"] and git_step.CHECKPOINT_UNCOMMITTED_SUMMARY in res["summary"]
    log = _sh(fresh, "log", "--format=%s|%ae|%at", "main..work").splitlines()
    assert [ln.split("|")[0] for ln in log] == ["ship it", "wip"]  # the real commit + the step's own, no snapshot
    assert all(int(ln.split("|")[2]) > 0 for ln in log)  # no 1970 date on the branch
    assert _sh(fresh, "show", "work:dirty.txt") == "in flight"  # the uncommitted work is committed by the step


def test_git_step_keeps_a_real_commit_at_the_tip(tmp_path):
    """Without a snapshot (a clean checkpoint) HEAD is a real commit: nothing is reset."""
    repo = _repo(tmp_path / "repo")
    base = _sh(repo, "rev-parse", "HEAD")
    _write(repo, "file.txt", "checkpoint work\n")
    checkpoint_sha = _commit(repo, "checkpoint")
    _sh(repo, "reset", "-q", "--hard", base)  # the fresh run stands on the base again

    res = git_step._step_git(_git_ctx(repo, checkpoint=checkpoint_sha), {"type": "git", "branch": "work"})

    assert res["ok"] and git_step.CHECKPOINT_UNCOMMITTED_SUMMARY not in res["summary"]
    assert _sh(repo, "rev-parse", "HEAD") == checkpoint_sha  # the recovered work survived `prepare`
    assert _sh(repo, "rev-parse", "--abbrev-ref", "HEAD") == "work"
    assert not checkpoint.unsnapshot(repo)


def test_git_step_consumes_the_checkpoint(tmp_path):
    """The first work-branch checkout takes the checkpoint: a later git step with ``branch:`` starts as usual, never
    reset to the checkpoint again."""
    repo = _repo(tmp_path / "repo")
    base = _sh(repo, "rev-parse", "HEAD")
    _write(repo, "file.txt", "checkpoint work\n")
    checkpoint_sha = _commit(repo, "checkpoint")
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
    develop = _commit(origin, "develop")
    _sh(origin, "checkout", "-q", "main")
    repo = _clone(origin, tmp_path / "wt")  # stands on main (the project branch)
    main = _sh(repo, "rev-parse", "HEAD")
    _write(repo, "work.txt", "recovered work\n")
    recovered = _commit(repo, "recovered")
    ctx = _git_ctx(repo, checkpoint=recovered, checkpoint_source=recovered, checkpoint_onto=main)

    res = git_step._step_git(ctx, {"type": "git", "branch": "work", "base": "develop"})

    assert res["ok"]
    assert _sh(repo, "rev-parse", "HEAD^") == develop  # on the loop's base…
    assert (repo / "work.txt").read_text() == "recovered work\n"  # …with the recovered work
    assert (repo / "develop.txt").exists()
    assert _sh(repo, "rev-parse", "HEAD") != recovered


def test_git_step_discards_a_checkpoint_that_conflicts_with_the_loop_base(tmp_path):
    origin = _repo(tmp_path / "origin")
    _sh(origin, "checkout", "-q", "-b", "develop")
    _write(origin, "file.txt", "develop line\n")
    develop = _commit(origin, "develop")
    _sh(origin, "checkout", "-q", "main")
    repo = _clone(origin, tmp_path / "wt")
    main = _sh(repo, "rev-parse", "HEAD")
    _write(repo, "file.txt", "checkpoint line\n")
    recovered = _commit(repo, "recovered")
    ctx = _git_ctx(repo, checkpoint=recovered, checkpoint_source=recovered, checkpoint_onto=main)

    res = git_step._step_git(ctx, {"type": "git", "branch": "work", "base": "develop"})

    assert res["ok"] and git_step.CHECKPOINT_DISCARDED_SUMMARY in res["summary"]
    assert _sh(repo, "rev-parse", "HEAD") == develop  # the branch starts at the base
    assert _sh(repo, "status", "--porcelain") == ""  # no rebase left behind


@pytest.mark.parametrize(
    "error", [subprocess.TimeoutExpired(["git", "rebase"], 1), OSError("git not found")], ids=["timeout", "oserror"]
)
def test_git_step_discards_the_checkpoint_when_the_rebase_onto_the_loop_base_fails(tmp_path, monkeypatch, error):
    """Best effort (ADR 0082): not only a git error — a timeout or a missing binary discards the checkpoint too; the
    branch starts at the base instead of the step failing."""
    origin = _repo(tmp_path / "origin")
    _sh(origin, "checkout", "-q", "-b", "develop")
    _write(origin, "develop.txt", "develop only\n")
    develop = _commit(origin, "develop")
    _sh(origin, "checkout", "-q", "main")
    repo = _clone(origin, tmp_path / "wt")
    main = _sh(repo, "rev-parse", "HEAD")
    _write(repo, "work.txt", "recovered work\n")
    recovered = _commit(repo, "recovered")
    ctx = _git_ctx(repo, checkpoint=recovered, checkpoint_source=recovered, checkpoint_onto=main)

    def failing_rebase(*args, **kwargs):
        raise error

    monkeypatch.setattr(checkpoint, "rebase_onto", failing_rebase)
    res = git_step._step_git(ctx, {"type": "git", "branch": "work", "base": "develop"})

    assert res["ok"] and git_step.CHECKPOINT_DISCARDED_SUMMARY in res["summary"]
    assert _sh(repo, "rev-parse", "HEAD") == develop


def test_git_step_without_checkpoint_starts_at_head(tmp_path):
    repo = _repo(tmp_path / "repo")
    base = _sh(repo, "rev-parse", "HEAD")

    res = git_step._step_git(_git_ctx(repo), {"type": "git", "branch": "work"})

    assert res["ok"]
    assert _sh(repo, "rev-parse", "HEAD") == base


def test_git_step_keeps_a_diverged_remote_branch(tmp_path):
    origin = _repo(tmp_path / "origin")
    repo = _clone(origin, tmp_path / "wt")
    _sh(repo, "checkout", "-q", "-b", "work")
    _write(repo, "file.txt", "checkpoint work\n")
    checkpoint_sha = _commit(repo, "checkpoint")
    _sh(repo, "checkout", "-q", "main")
    # Meanwhile the remote work branch moves to a commit the checkpoint does not carry.
    _sh(origin, "checkout", "-q", "-b", "work")
    _write(origin, "file.txt", "remote work\n")
    remote_sha = _commit(origin, "remote")
    _sh(repo, "fetch", "-q", "origin")

    res = git_step._step_git(_git_ctx(repo, checkpoint=checkpoint_sha), {"type": "git", "branch": "work"})

    assert res["ok"]
    assert _sh(repo, "rev-parse", "HEAD") == remote_sha  # the diverged remote branch wins


def test_git_step_checkpoint_wins_over_a_pushed_ancestor_after_the_rebase(tmp_path, store):
    """The recovery rebase rewrote the checkpoint's SHAs: the pushed remote work branch is an ancestor of the
    checkpoint's ORIGINAL tip (``checkpoint_source``), not of the rebased one. The checkpoint still wins (it carries
    the pushed work plus the unpushed rounds), and the branch merges the remote so the push is a fast-forward."""
    origin = _repo(tmp_path / "origin")
    old_wt = _clone(origin, tmp_path / "old-wt")
    _sh(old_wt, "checkout", "-q", "-b", "work")
    _write(old_wt, "file.txt", "pushed work\n")
    pushed_sha = _commit(old_wt, "pushed")
    _sh(old_wt, "push", "-q", "origin", "work")  # the run pushed its first round…
    _write(old_wt, "file.txt", "unpushed work\n")
    _commit(old_wt, "unpushed")  # …and kept working without pushing
    _save(old_wt, store)
    _write(origin, "other.txt", "from main\n")  # meanwhile main moves
    _commit(origin, "main moved")
    fresh = _clone(origin, tmp_path / "fresh")  # the retry stands on the new main

    rec = checkpoint.recover(fresh, PROJECT, _found(store))
    assert rec.sha != rec.source_tip  # the rebase rewrote the SHAs
    res = git_step._step_git(_git_ctx(fresh, **rec.ctx_vars()), {"type": "git", "branch": "work"})

    assert res["ok"] and git_step.CHECKPOINT_SUMMARY in res["summary"]
    assert _sh(fresh, "rev-parse", "--abbrev-ref", "HEAD") == "work"
    assert _is_ancestor(fresh, pushed_sha, _sh(fresh, "rev-parse", "HEAD"))  # fast-forward from the remote
    assert _sh(fresh, "rev-parse", "origin/work") == pushed_sha  # remote commits untouched
    assert (fresh / "file.txt").read_text() == "unpushed work\n"  # unpushed work kept
    assert (fresh / "other.txt").read_text() == "from main\n"  # moved base kept
    _sh(fresh, "push", "-q", "origin", "work")  # no non-fast-forward rejection
    assert _sh(fresh, "rev-parse", "origin/work") == _sh(fresh, "rev-parse", "HEAD")


def test_git_step_checkpoint_fast_forwards_when_remote_equals_the_original_tip(tmp_path, store):
    """The remote branch already at the checkpoint's original tip and a moved base: the recovered work stays, the
    remote stays an ancestor and the push is a fast-forward."""
    origin = _repo(tmp_path / "origin")
    old_wt = _clone(origin, tmp_path / "old-wt")
    _sh(old_wt, "checkout", "-q", "-b", "work")
    _write(old_wt, "file.txt", "pushed work\n")
    tip = _commit(old_wt, "pushed")
    _save(old_wt, store)
    _sh(old_wt, "push", "-q", "origin", "work")
    _write(origin, "other.txt", "from main\n")
    _commit(origin, "main moved")
    fresh = _clone(origin, tmp_path / "fresh")

    rec = checkpoint.recover(fresh, PROJECT, _found(store))
    res = git_step._step_git(_git_ctx(fresh, **rec.ctx_vars()), {"type": "git", "branch": "work"})

    assert res["ok"]
    assert _is_ancestor(fresh, tip, _sh(fresh, "rev-parse", "HEAD"))
    assert _sh(fresh, "rev-parse", "origin/work") == tip
    assert (fresh / "file.txt").read_text() == "pushed work\n"
    assert (fresh / "other.txt").read_text() == "from main\n"
    _sh(fresh, "push", "-q", "origin", "work")


def test_git_step_checkpoint_with_snapshot_and_pushed_remote(tmp_path, store):
    """An uncommitted checkpoint on top of pushed work: the snapshot becomes uncommitted changes again on a branch
    that fast-forwards the remote, never reaching the remote as a commit."""
    origin = _repo(tmp_path / "origin")
    old_wt = _clone(origin, tmp_path / "old-wt")
    _sh(old_wt, "checkout", "-q", "-b", "work")
    _write(old_wt, "file.txt", "pushed work\n")
    pushed = _commit(old_wt, "pushed")
    _sh(old_wt, "push", "-q", "origin", "work")
    _write(old_wt, "dirty.txt", "in flight\n")
    _save(old_wt, store)
    _write(origin, "other.txt", "from main\n")
    _commit(origin, "main moved")
    fresh = _clone(origin, tmp_path / "fresh")

    rec = checkpoint.recover(fresh, PROJECT, _found(store))
    res = git_step._step_git(
        _git_ctx(fresh, **rec.ctx_vars()), {"type": "git", "branch": "work", "commit": {"message": "ship it"}}
    )

    assert res["ok"] and git_step.CHECKPOINT_UNCOMMITTED_SUMMARY in res["summary"]
    assert _is_ancestor(fresh, pushed, _sh(fresh, "rev-parse", "HEAD"))
    assert _sh(fresh, "log", "-1", "--format=%s", "HEAD") == "ship it"
    assert checkpoint.SNAPSHOT_MESSAGE not in _sh(fresh, "log", "--format=%s")
    assert _sh(fresh, "show", "work:dirty.txt") == "in flight"
    assert (fresh / "other.txt").read_text() == "from main\n"
    assert _sh(fresh, "rev-parse", "origin/work") == pushed
    _sh(fresh, "push", "-q", "origin", "work")


def test_git_step_snapshot_merge_restores_uncommitted_changes_when_head_moved(tmp_path, store):
    """The snapshot is restored even when an earlier step moved HEAD away from the recovered commit."""
    origin = _repo(tmp_path / "origin")
    old_wt = _clone(origin, tmp_path / "old-wt")
    _sh(old_wt, "checkout", "-q", "-b", "work")
    _write(old_wt, "file.txt", "pushed work\n")
    pushed = _commit(old_wt, "pushed")
    _sh(old_wt, "push", "-q", "origin", "work")
    _write(old_wt, "dirty.txt", "in flight\n")
    _save(old_wt, store)
    _write(origin, "other.txt", "from main\n")
    _commit(origin, "main moved")
    fresh = _clone(origin, tmp_path / "fresh")

    rec = checkpoint.recover(fresh, PROJECT, _found(store))
    _sh(fresh, "checkout", "-q", "--detach", "main")  # an earlier step moved HEAD
    res = git_step._step_git(
        _git_ctx(fresh, **rec.ctx_vars()), {"type": "git", "branch": "work", "commit": {"message": "ship it"}}
    )

    assert res["ok"] and git_step.CHECKPOINT_UNCOMMITTED_SUMMARY in res["summary"]
    assert _sh(fresh, "show", "work:dirty.txt") == "in flight"
    assert _sh(fresh, "log", "-1", "--format=%s", "HEAD") == "ship it"
    assert _is_ancestor(fresh, pushed, _sh(fresh, "rev-parse", "HEAD"))
    assert (fresh / "other.txt").read_text() == "from main\n"
    _sh(fresh, "push", "-q", "origin", "work")


def test_git_step_checkpoint_keeps_unpushed_work_across_a_second_failure_and_base_move(tmp_path, store):
    """A second failure and base move after the remote merge: the next recovery replays only the original commits,
    keeps the unpushed work instead of discarding the checkpoint, and still fast-forwards the remote."""
    origin = _repo(tmp_path / "origin")
    old_wt = _clone(origin, tmp_path / "old-wt")
    _sh(old_wt, "checkout", "-q", "-b", "work")
    _write(old_wt, "file.txt", "pushed work\n")
    pushed = _commit(old_wt, "pushed")
    _sh(old_wt, "push", "-q", "origin", "work")
    _write(old_wt, "file.txt", "unpushed work\n")
    _commit(old_wt, "unpushed")
    _save(old_wt, store)
    _write(origin, "other.txt", "from main\n")
    _commit(origin, "main moved")
    first = _clone(origin, tmp_path / "first")

    rec = checkpoint.recover(first, PROJECT, _found(store))
    res = git_step._step_git(_git_ctx(first, **rec.ctx_vars()), {"type": "git", "branch": "work"})
    assert res["ok"] and (first / "file.txt").read_text() == "unpushed work\n"
    _save(first, store)  # the rerun failed before its push

    _write(origin, "later.txt", "main moved again\n")
    _commit(origin, "main moved again")
    second = _clone(origin, tmp_path / "second")
    rec = checkpoint.recover(second, PROJECT, _found(store))
    res = git_step._step_git(_git_ctx(second, **rec.ctx_vars()), {"type": "git", "branch": "work"})

    assert res["ok"] and git_step.CHECKPOINT_SUMMARY in res["summary"]
    assert (second / "file.txt").read_text() == "unpushed work\n"
    assert (second / "other.txt").read_text() == "from main\n"
    assert (second / "later.txt").read_text() == "main moved again\n"
    assert _is_ancestor(second, pushed, _sh(second, "rev-parse", "HEAD"))
    assert _sh(second, "rev-parse", "origin/work") == pushed
    _sh(second, "push", "-q", "origin", "work")
    assert _sh(second, "rev-parse", "origin/work") == _sh(second, "rev-parse", "HEAD")


def test_git_step_checkpoint_merge_when_the_rebase_dropped_the_snapshot(tmp_path, store):
    """The snapshot's change already in the moved base: the rebase drops the snapshot, the merge still keeps the
    original lineage (the pushed commit) and the new base with the snapshot's change."""
    origin = _repo(tmp_path / "origin")
    old_wt = _clone(origin, tmp_path / "old-wt")
    _sh(old_wt, "checkout", "-q", "-b", "work")
    _write(old_wt, "other.txt", "pushed work\n")
    pushed = _commit(old_wt, "pushed")
    _sh(old_wt, "push", "-q", "origin", "work")
    _write(old_wt, "file.txt", "in flight\n")
    _save(old_wt, store)
    _write(origin, "file.txt", "in flight\n")
    _commit(origin, "main moved")
    fresh = _clone(origin, tmp_path / "fresh")

    rec = checkpoint.recover(fresh, PROJECT, _found(store))
    assert checkpoint.snapshot_parent(fresh, rec.sha) is None  # the rebase dropped the snapshot
    res = git_step._step_git(_git_ctx(fresh, **rec.ctx_vars()), {"type": "git", "branch": "work"})

    assert res["ok"] and git_step.CHECKPOINT_SUMMARY in res["summary"]
    assert git_step.CHECKPOINT_UNCOMMITTED_SUMMARY not in res["summary"]
    assert _sh(fresh, "rev-parse", "HEAD^1") == pushed  # the original lineage, not the rebased duplicate
    assert (fresh / "file.txt").read_text() == "in flight\n"
    assert (fresh / "other.txt").read_text() == "pushed work\n"
    _sh(fresh, "push", "-q", "origin", "work")


# ── the run-artifact port ─────────────────────────────────────────────────────


def test_store_round_trip_and_replace(store):
    _record(RUN_OLD)
    kind = runartifacts.ArtifactKind.CHECKPOINT
    big = bytes(range(256)) * (runartifacts.CHUNK_BYTES // 256 + 7)  # more than one database chunk

    assert not store.exists(PROJECT, RUN_OLD, kind)
    with pytest.raises(runartifacts.ArtifactNotFound):
        store.get(PROJECT, RUN_OLD, kind)
    store.put(PROJECT, RUN_OLD, kind, big)
    assert store.exists(PROJECT, RUN_OLD, kind)
    assert store.get(PROJECT, RUN_OLD, kind) == big
    store.put(PROJECT, RUN_OLD, kind, b"small")  # replaces, never appends
    assert store.get(PROJECT, RUN_OLD, kind) == b"small"
    store.delete(PROJECT, RUN_OLD, kind)
    assert not store.exists(PROJECT, RUN_OLD, kind)
    with pytest.raises(runartifacts.ArtifactNotFound):
        store.get(PROJECT, RUN_OLD, kind)


def test_store_refuses_invalid_ids_and_oversize(store, monkeypatch):
    kind = runartifacts.ArtifactKind.CHECKPOINT
    with pytest.raises(runartifacts.ArtifactStoreError):
        store.put(PROJECT, "../escape", kind, b"x")
    monkeypatch.setattr(runartifacts, "MAX_BYTES", 3)
    with pytest.raises(runartifacts.ArtifactTooLarge):
        store.put(PROJECT, RUN_OLD, kind, b"four")


def test_directory_store_lives_next_to_the_run_log_or_under_its_root(runs_dir, tmp_path):
    kind = runartifacts.ArtifactKind.CHECKPOINT
    default = runartifacts.store_for("directory", {})
    assert isinstance(default, runartifacts.DirectoryStore)
    assert default.path(PROJECT, RUN_OLD, kind) == runs_dir / PROJECT / f"{RUN_OLD}.checkpoint"
    shared = runartifacts.store_for("directory", {runartifacts.DIR_ENV: str(tmp_path / "rwx")})
    shared.put(PROJECT, RUN_OLD, kind, b"x")
    assert (tmp_path / "rwx" / PROJECT / f"{RUN_OLD}.checkpoint").read_bytes() == b"x"


@pytest.mark.parametrize(
    ("project", "run_id"),
    [
        ("..", RUN_OLD),
        (".", RUN_OLD),
        ("", RUN_OLD),
        ("/etc", RUN_OLD),
        ("a/b", RUN_OLD),
        ("a\\b", RUN_OLD),
        (PROJECT, ".."),
        (PROJECT, "../../escape"),
        (PROJECT, "/etc/passwd"),
        (PROJECT, "a/b"),
        (PROJECT, "a\\b"),
        (PROJECT, ""),
    ],
)
def test_directory_store_refuses_traversal(tmp_path, project, run_id):
    kind = runartifacts.ArtifactKind.CHECKPOINT
    store = runartifacts.DirectoryStore(tmp_path / "root")
    for call in (
        lambda: store.path(project, run_id, kind),
        lambda: store.put(project, run_id, kind, b"x"),
        lambda: store.get(project, run_id, kind),
        lambda: store.delete(project, run_id, kind),
    ):
        with pytest.raises(runartifacts.ArtifactStoreError):
            call()
    assert not any(p.is_file() for p in tmp_path.rglob("*"))


def test_directory_store_refuses_a_symlink_that_leaves_the_root(tmp_path):
    kind = runartifacts.ArtifactKind.CHECKPOINT
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / f"{RUN_OLD}.checkpoint").write_bytes(b"secret")
    root = tmp_path / "root"
    root.mkdir()
    (root / PROJECT).symlink_to(outside, target_is_directory=True)
    store = runartifacts.DirectoryStore(root)
    with pytest.raises(runartifacts.ArtifactStoreError):
        store.get(PROJECT, RUN_OLD, kind)
    with pytest.raises(runartifacts.ArtifactStoreError):
        store.put(PROJECT, RUN_OLD, kind, b"x")
    with pytest.raises(runartifacts.ArtifactStoreError):
        store.delete(PROJECT, RUN_OLD, kind)
    assert (outside / f"{RUN_OLD}.checkpoint").read_bytes() == b"secret"
    (root / "other").mkdir()  # a symlinked artifact file is refused as well
    (root / "other" / f"{RUN_OLD}.checkpoint").symlink_to(outside / f"{RUN_OLD}.checkpoint")
    with pytest.raises(runartifacts.ArtifactStoreError):
        store.get("other", RUN_OLD, kind)


def test_directory_store_accepts_a_symlinked_root(tmp_path):
    kind = runartifacts.ArtifactKind.CHECKPOINT
    (tmp_path / "volume").mkdir()
    (tmp_path / "mount").symlink_to(tmp_path / "volume", target_is_directory=True)
    store = runartifacts.DirectoryStore(tmp_path / "mount")
    store.put(PROJECT, RUN_OLD, kind, b"x")
    assert store.get(PROJECT, RUN_OLD, kind) == b"x"
    assert (tmp_path / "volume" / PROJECT / f"{RUN_OLD}.checkpoint").read_bytes() == b"x"


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({}, runartifacts.StoreName.DIRECTORY),
        ({runartifacts.KUBERNETES_ENV: "10.0.0.1"}, runartifacts.StoreName.DATABASE),
        (
            {runartifacts.KUBERNETES_ENV: "10.0.0.1", runartifacts.STORE_ENV: "directory"},
            runartifacts.StoreName.DIRECTORY,
        ),
        ({runartifacts.STORE_ENV: " Database "}, runartifacts.StoreName.DATABASE),
    ],
)
def test_configured_store_defaults_per_environment(env, expected):
    assert runartifacts.configured_store_name(env) is expected
    assert runartifacts.configured_store(env).name is expected


def test_unknown_store_is_refused():
    with pytest.raises(runartifacts.ArtifactStoreError, match="s3"):
        runartifacts.configured_store_name({runartifacts.STORE_ENV: "s3"})
    with pytest.raises(runartifacts.ArtifactStoreError):
        runartifacts.store_for("codehost")


def test_check_setup_on_kubernetes():
    """``directory`` on Kubernetes needs storage every run job reaches: a warning while runs share the server pod's
    volume, a refusal for a launcher that starts them elsewhere without a shared directory."""
    k8s = {runartifacts.KUBERNETES_ENV: "10.0.0.1"}
    assert runartifacts.check_setup({}) == []  # a host: the directory is the default
    assert runartifacts.check_setup(k8s) == []  # the database: reachable from every run job
    warning = runartifacts.check_setup({**k8s, runartifacts.STORE_ENV: "directory"})
    assert len(warning) == 1 and "ReadWriteMany" in warning[0]
    jobs = {**k8s, runartifacts.STORE_ENV: "directory", config.LAUNCHER_ENV: "k8s"}
    with pytest.raises(runartifacts.ArtifactStoreError, match="ReadWriteMany"):
        runartifacts.check_setup(jobs)
    assert runartifacts.check_setup({**jobs, runartifacts.DIR_ENV: "/shared"})  # a shared mount: only the warning


# ── engine: the checkpoint vars are engine-only ───────────────────────────────


def test_build_ctx_never_takes_the_checkpoint_from_start_or_resume_vars(tmp_path, monkeypatch):
    """``ctx["checkpoint"]`` is set by the engine only (a recovered checkpoint): start variables and the persisted
    record vars must not pick the start commit."""
    import types

    from fabrikant import engine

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
    """A replay / golden eval (``replay_of`` set, ADR 0061/0065/0068) never recovers a checkpoint, even when a failed
    run for the same issue left one behind: its pinned inputs must re-execute from the original base. A normal fresh
    run for the same issue still recovers."""
    import types

    from fabrikant import engine

    looked_up: list = []
    source = checkpoint.Checkpoint("old", "directory", "tip")

    def fake_restore(*args, **kwargs):
        looked_up.append(args[:4])
        return checkpoint.Restore(checkpoint.Recovery("deadbeef1234", "tip"), source)

    monkeypatch.setattr(engine.checkpoint, "restore_previous", fake_restore)

    def make_run(record):
        return types.SimpleNamespace(
            project="p",
            spec={},
            record=record,
            base=tmp_path,
            emit=lambda m: None,
            checkpoints=True,
            checkpoint_source=None,
        )

    # A replay (replay_of set): the checkpoint is not even looked up.
    replay_rn = make_run({"replay_of": "orig-1"})
    assert engine._recover_checkpoint(replay_rn, "develop", {"issue_number": "42"}) is None  # type: ignore[arg-type]
    assert looked_up == []

    # A normal fresh run (no replay_of) recovers from the same checkpoint and remembers its source.
    fresh_rn = make_run({})
    rec = engine._recover_checkpoint(fresh_rn, "develop", {"issue_number": "42"})  # type: ignore[arg-type]
    assert rec is not None and rec.sha == "deadbeef1234" and fresh_rn.checkpoint_source == source
    assert looked_up == [("p", "develop", checkpoint.TargetKey("issue_number", "42"), tmp_path)]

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
    """A run that dies before it ends — a pod death — still carries its issue number in the record from the start:
    that is what the durable checkpoint matches a retried run against."""
    from fabrikant import engine
    from fabrikant.engine import RunStart

    spec = {"_path": str(tmp_path / "none.yaml")}
    rec, _, _ = engine._init_record(
        spec,
        {},
        RunStart(
            "p",
            "l",
            initial_vars={
                "issue_number": "42",
                "decision_token": "forge",
                **dict.fromkeys(checkpoint.ENGINE_ONLY_VARS, "forged"),
            },
            run_id="r1",
        ),
        runs_dir,
    )

    assert rec["vars"] == {"issue_number": "42"}  # decision_* and checkpoint* stay engine-only


def test_target_key_and_find_checkpoint_match_pr_head_branch(runs_dir):
    """Loops whose work lives on a PR branch key recovery on the PR head branch: pr_head_branch and pr_head_ref
    name one normalized target, and a PR-branch loop prefers the branch over issue_number."""
    branch = "fabrikant/k8s/573"
    run_ref = "20261203T120000Z-ref"
    _record(RUN_OLD, checkpoint_store="directory", checkpoint_sha="a" * 40)
    STORE.create(
        PROJECT,
        RUN_NEW,
        {
            "id": RUN_NEW,
            "loop": LOOP,
            "status": "fail",
            "started": "2026-12-03T11:00:00+00:00",
            "vars": {"issue_number": "42", "pr_head_branch": branch},
            "checkpoint_store": "database",
            "checkpoint_sha": "b" * 40,
        },
    )
    STORE.create(
        PROJECT,
        run_ref,
        {
            "id": run_ref,
            "loop": LOOP,
            "status": "fail",
            "started": "2026-12-03T12:00:00+00:00",
            "vars": {"issue_number": "42", "pr_head_ref": f" {branch} "},
            "checkpoint_store": "database",
            "checkpoint_sha": "c" * 40,
        },
    )
    expected = checkpoint.Checkpoint(run_ref, "database", "c" * 40)

    key = checkpoint.target_key({"pr_head_branch": branch, "issue_number": "42"})
    assert key == checkpoint.TargetKey("pr_head_branch", branch)  # the PR branch wins for a PR-branch loop
    assert key is not None
    assert checkpoint.target_key({"pr_head_branch": branch, "issue_number": "42"}, prefer_pr=False) == (
        checkpoint.TargetKey("issue_number", "42")
    )
    assert checkpoint.target_key({"pr_head_branch": f" {branch} "}) == checkpoint.TargetKey("pr_head_branch", branch)
    assert checkpoint.find_checkpoint(PROJECT, LOOP, key) == expected
    assert checkpoint.find_checkpoint(PROJECT, LOOP, branch) == expected
    # PR key names are interchangeable and both sides are whitespace-normalized.
    assert checkpoint.find_checkpoint(PROJECT, LOOP, checkpoint.TargetKey("pr_head_ref", f" {branch} ")) == expected
    assert checkpoint.find_checkpoint(PROJECT, LOOP, f" {branch} ", "pr_head_ref") == expected
    # The key category matters: an issue number equal to that branch must not match the PR-branch run.
    assert checkpoint.find_checkpoint(PROJECT, LOOP, checkpoint.TargetKey("issue_number", branch)) is None
    assert checkpoint.find_checkpoint(PROJECT, LOOP, branch, "issue_number") is None
    # Another PR branch of the same issue must not match this branch's run through the issue number.
    other = checkpoint.target_key({"issue_number": "42", "pr_head_branch": "fabrikant/k8s/other"})
    assert other == checkpoint.TargetKey("pr_head_branch", "fabrikant/k8s/other")
    assert other is not None
    assert checkpoint.find_checkpoint(PROJECT, LOOP, other) is None
    # Empty / missing keys never resume.
    assert checkpoint.target_key({}) is None
    assert checkpoint.find_checkpoint(PROJECT, LOOP, "") is None
