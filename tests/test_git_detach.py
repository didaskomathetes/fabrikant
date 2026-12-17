"""git step `detach: true`: read-only loops check out the PR head as a detached HEAD.

A branch can be checked out in one worktree only. A run paused at an approval gate keeps its worktree (and so
the branch), and every other loop's `checkout -B <branch>` then failed with "already used by worktree" (git >= 2.42;
older git silently reset the branch under the other worktree instead — worse). A detached HEAD avoids both."""

from __future__ import annotations

import contextlib
import subprocess

import pytest
from test_steps_git_pr import _ctx, _make_repo

from fabrikant.specs import _validate_spec
from fabrikant.steps import git


def _sh(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


def _commit(wt, name: str) -> str:
    (wt / f"{name}.txt").write_text(name)
    _sh(wt, "add", f"{name}.txt")
    _sh(wt, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", name)
    return _sh(wt, "rev-parse", "HEAD")


@pytest.fixture
def held_branch(tmp_path):
    """`fabrik/7` on origin is one commit beyond main; another worktree (a paused run) holds the branch with an
    unpushed commit on top; a tag named `origin/fabrik/7` points at a third commit. Every candidate object is
    distinct, so only the right one passes."""
    repo = _make_repo(tmp_path)
    main_sha = _sh(repo, "rev-parse", "HEAD")
    paused = tmp_path / "paused"
    _sh(repo, "worktree", "add", "-q", "-b", "fabrik/7", str(paused), "main")
    pushed_sha = _commit(paused, "pr")
    _sh(paused, "push", "-q", "origin", "fabrik/7")
    unpushed_sha = _commit(paused, "unpushed")
    tag_wt = tmp_path / "tag"
    _sh(repo, "worktree", "add", "-q", "--detach", str(tag_wt), "main")
    tag_sha = _commit(tag_wt, "tag")
    _sh(repo, "update-ref", "refs/tags/origin/fabrik/7", tag_sha)  # a lightweight tag, whatever tag.gpgSign says
    _sh(repo, "update-ref", "-d", "refs/remotes/origin/fabrik/7")  # a fresh clone: the step must fetch it
    run_wt = tmp_path / "run"
    _sh(repo, "worktree", "add", "-q", "--detach", str(run_wt), "main")
    assert len({main_sha, pushed_sha, unpushed_sha, tag_sha}) == 4
    return repo, run_wt, pushed_sha


def test_detach_checks_out_the_origin_commit_beside_the_holder(held_branch):
    """Not main (no checkout), not the holder's unpushed commit (local branch), not the tag (short ref)."""
    _repo, run_wt, pushed_sha = held_branch
    res = git._step_git(_ctx(run_wt), {"branch": "fabrik/7", "detach": True})
    assert res["ok"] and "detached at origin/fabrik/7" in res["summary"]
    assert _sh(run_wt, "rev-parse", "--abbrev-ref", "HEAD") == "HEAD"
    assert _sh(run_wt, "rev-parse", "HEAD") == pushed_sha


def test_detach_checks_out_the_sha_read_under_the_fetch_lock(held_branch, monkeypatch):
    """Another run moving `origin/<branch>` after the lock is released does not change what is checked out."""
    repo, run_wt, pushed_sha = held_branch
    real_lock = git.repo_lock
    moved = []

    @contextlib.contextmanager
    def lock_then_move(base):
        with real_lock(base):
            yield
        if not moved:  # what a concurrent fetch would do, once the lock is free
            moved.append(True)
            _sh(repo, "update-ref", "refs/remotes/origin/fabrik/7", _sh(repo, "rev-parse", "main"))

    monkeypatch.setattr(git, "repo_lock", lock_then_move)
    git._step_git(_ctx(run_wt), {"branch": "fabrik/7", "detach": True})
    assert moved
    assert _sh(run_wt, "rev-parse", "HEAD") == pushed_sha


def test_work_branch_starts_at_origin_not_at_a_same_named_tag(held_branch, tmp_path):
    """The non-detached path resolves the tracking ref fully qualified too."""
    repo, _run_wt, pushed_sha = held_branch
    _sh(repo, "worktree", "remove", "--force", str(tmp_path / "paused"))
    _sh(repo, "branch", "-D", "fabrik/7")
    other = tmp_path / "other"
    _sh(repo, "worktree", "add", "-q", "--detach", str(other), "main")
    git._step_git(_ctx(other), {"branch": "fabrik/7"})
    assert _sh(other, "rev-parse", "HEAD") == pushed_sha


def test_detach_refuses_a_branch_that_does_not_exist(tmp_path):
    repo = _make_repo(tmp_path)
    with pytest.raises(ValueError, match="detach"):
        git._step_git(_ctx(repo), {"branch": "nope/1", "detach": True})


def _spec(tmp_path, step: dict) -> dict:
    return {"name": "p", "root": str(tmp_path), "loops": {"l": {"steps": [{"type": "git", **step}]}}}


def _nested_spec(tmp_path, step: dict) -> dict:
    verify = {"type": "verify", "name": "v", "checks": [{"type": "git", "name": "g", **step}]}
    return {"name": "p", "root": str(tmp_path), "loops": {"l": {"steps": [verify]}}}


def test_detach_validates(tmp_path):
    _validate_spec(_spec(tmp_path, {"branch": "b", "fetch": True, "detach": True}))


@pytest.mark.parametrize(
    ("step", "message"),
    [
        ({"detach": True}, "detach.*branch"),
        ({"branch": "b", "detach": True, "push": True}, "detach.*(commit|push)"),
        ({"branch": "b", "detach": True, "commit": {"message": "m"}}, "detach.*(commit|push)"),
        ({"branch": "b", "detach": True, "track": False}, "detach.*track: false"),
    ],
)
@pytest.mark.parametrize("make_spec", [_spec, _nested_spec], ids=["step", "verify-check"])
def test_detach_refuses_misuse(tmp_path, step, message, make_spec):
    with pytest.raises(ValueError, match=message):
        _validate_spec(make_spec(tmp_path, step))


def test_detach_validates_as_a_verify_check(tmp_path):
    _validate_spec(_nested_spec(tmp_path, {"branch": "b", "detach": True}))


def test_detach_refuses_a_branch_that_exists_only_locally(tmp_path):
    """A local branch may hold another run's unpushed commits: detach reads origin only."""
    repo = _make_repo(tmp_path)
    _sh(repo, "branch", "local/only")
    with pytest.raises(ValueError, match="origin"):
        git._step_git(_ctx(repo), {"branch": "local/only", "detach": True})


# ── issue #611: a writable checkout while a paused run holds the branch ─────────────────────────────


def test_held_branch_falls_back_to_detached_and_pushes_the_head(held_branch):
    """The reply run detaches at `origin/<branch>`, commits there and pushes `HEAD:<branch>`; the paused run's
    worktree and the shared local branch ref stay untouched, and the pushed head is what the paused run merges
    after approval (through the host, never its stale local state)."""
    _repo, run_wt, pushed_sha = held_branch
    paused = run_wt.parent / "paused"
    unpushed_sha = _sh(paused, "rev-parse", "HEAD")

    ctx = _ctx(run_wt)
    res = git._step_git(ctx, {"branch": "fabrik/7"})
    assert res["ok"] and "detached at" in res["summary"] and "held by another worktree" in res["summary"]
    assert ctx[git.DETACHED_PUSH_BRANCH_VAR] == "fabrik/7"
    assert _sh(run_wt, "rev-parse", "--abbrev-ref", "HEAD") == "HEAD"  # detached
    assert _sh(run_wt, "rev-parse", "HEAD") == pushed_sha  # origin's commit, not the holder's unpushed one

    (run_wt / "fix.txt").write_text("fix\n")  # the agent's edit
    res = git._step_git(ctx, {"commit": {"message": "reply fix"}, "push": True})
    assert res["ok"] and "push fabrik/7" in res["summary"]
    new_head = _sh(run_wt, "rev-parse", "HEAD")
    assert _sh(run_wt, "rev-parse", "HEAD^") == pushed_sha
    assert _sh(run_wt, "ls-remote", "origin", "refs/heads/fabrik/7").split()[0] == new_head  # on origin

    # The paused run is undisturbed: same HEAD, same local branch ref, clean worktree.
    assert _sh(paused, "rev-parse", "HEAD") == unpushed_sha
    assert _sh(paused, "rev-parse", "refs/heads/fabrik/7") == unpushed_sha
    assert _sh(paused, "status", "--porcelain") == ""
    assert (paused / "unpushed.txt").read_text() == "unpushed"
    # Approved later, it fetches/merges the remote head (the API merge) — the new head, not its local branch.
    _sh(paused, "fetch", "-q", "origin", "fabrik/7")
    assert _sh(paused, "rev-parse", "refs/remotes/origin/fabrik/7") == new_head
    assert _sh(paused, "rev-parse", "HEAD") == unpushed_sha


def test_held_branch_fallback_in_one_step_branch_commit_push(held_branch):
    """A single git step (branch + commit + push) detaches, commits and pushes `HEAD:<branch>`."""
    _repo, run_wt, pushed_sha = held_branch
    (run_wt / "fix.txt").write_text("fix\n")  # untracked: survives the detached checkout
    res = git._step_git(_ctx(run_wt), {"branch": "fabrik/7", "commit": {"message": "reply fix"}, "push": True})
    assert res["ok"] and "detached at" in res["summary"] and "push fabrik/7" in res["summary"]
    assert _sh(run_wt, "rev-parse", "HEAD^") == pushed_sha
    assert _sh(run_wt, "ls-remote", "origin", "refs/heads/fabrik/7").split()[0] == _sh(run_wt, "rev-parse", "HEAD")


def test_no_fallback_when_this_worktree_holds_the_branch(tmp_path):
    """`checkout -B` in the holding worktree itself stays a branch checkout (and clears a stale target)."""
    repo = _make_repo(tmp_path)
    run_wt = tmp_path / "run"
    _sh(repo, "worktree", "add", "-q", "-b", "fabrik/9", str(run_wt), "main")
    _commit(run_wt, "pr")
    _sh(run_wt, "push", "-q", "origin", "fabrik/9")
    ctx = _ctx(run_wt)
    ctx[git.DETACHED_PUSH_BRANCH_VAR] = "stale/branch"
    res = git._step_git(ctx, {"branch": "fabrik/9"})
    assert res["ok"] and "branch fabrik/9" in res["summary"] and "detached" not in res["summary"]
    assert _sh(run_wt, "rev-parse", "--abbrev-ref", "HEAD") == "fabrik/9"
    assert git.DETACHED_PUSH_BRANCH_VAR not in ctx


def test_detached_push_without_a_target_is_refused(tmp_path):
    """A detached HEAD whose branch nobody named has nothing to push to: the policy refuses it (protected)."""
    repo = _make_repo(tmp_path)
    _sh(repo, "checkout", "-q", "--detach")
    res = git._step_git(_ctx(repo), {"push": True})
    assert not res["ok"]


def test_detached_push_without_a_recorded_target_is_refused_even_if_bound(tmp_path, monkeypatch):
    """Review (high): a run worktree starts detached at `origin/<repo.branch>`; a push step with no held-branch
    fallback must not fall back to the run's bound branch — only a target the fallback checkout recorded counts."""
    repo = _make_repo(tmp_path)
    _sh(repo, "checkout", "-q", "-b", "feat")
    _commit(repo, "feat")
    _sh(repo, "push", "-q", "origin", "feat")
    origin_before = _sh(repo, "ls-remote", "origin", "refs/heads/feat").split()[0]
    _sh(repo, "checkout", "-q", "--detach", "feat")  # like ensure_worktree's initial state
    _commit(repo, "detached")
    monkeypatch.setattr(git, "bound_branch", lambda: "feat", raising=False)  # pre-fix the fallback; now unused

    res = git._step_git(_ctx(repo), {"push": True})

    assert not res["ok"]
    assert _sh(repo, "ls-remote", "origin", "refs/heads/feat").split()[0] == origin_before


def test_detach_true_clears_a_remembered_fallback_target(held_branch):
    """Review (medium): a read-only `detach: true` checkout clears a stale fallback target, so a later push
    cannot send this detached HEAD to the earlier branch."""
    _repo, run_wt, pushed_sha = held_branch
    ctx = _ctx(run_wt)
    ctx[git.DETACHED_PUSH_BRANCH_VAR] = "fabrik/7"

    res = git._step_git(ctx, {"branch": "fabrik/7", "detach": True})
    assert res["ok"]
    assert git.DETACHED_PUSH_BRANCH_VAR not in ctx
    assert _sh(run_wt, "rev-parse", "HEAD") == pushed_sha

    (run_wt / "fix.txt").write_text("fix\n")
    _sh(run_wt, "add", "fix.txt")
    _sh(run_wt, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "fix")
    res = git._step_git(ctx, {"push": True})
    assert not res["ok"]
