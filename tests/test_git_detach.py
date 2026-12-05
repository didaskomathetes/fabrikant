"""git step `detach: true`: read-only loops check out the PR head as a detached HEAD.

A branch can be checked out in one worktree only. A run paused at an approval gate keeps its worktree (and so
the branch), and every other loop's `checkout -B <branch>` then failed with "already used by worktree" (git >= 2.42;
older git silently reset the branch under the other worktree instead — worse). A detached HEAD avoids both."""

from __future__ import annotations

import subprocess

import pytest
from test_steps_git_pr import _ctx, _make_repo

from fabrikant.specs import _validate_spec
from fabrikant.steps import git


def _sh(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def held_branch(tmp_path):
    """`origin/fabrik/7` exists and another worktree (a paused run) has the branch checked out."""
    repo = _make_repo(tmp_path)
    _sh(repo, "push", "-q", "origin", "HEAD:refs/heads/fabrik/7")
    _sh(repo, "fetch", "-q", "origin")
    _sh(repo, "worktree", "add", "-q", "-b", "fabrik/7", str(tmp_path / "paused"), "origin/fabrik/7")
    run_wt = tmp_path / "run"
    _sh(repo, "worktree", "add", "-q", "--detach", str(run_wt), "main")
    return repo, run_wt


def test_detach_checks_out_the_origin_commit_beside_the_holder(held_branch):
    repo, run_wt = held_branch
    res = git._step_git(_ctx(run_wt), {"branch": "fabrik/7", "detach": True})
    assert res["ok"] and "detached at origin/fabrik/7" in res["summary"]
    assert _sh(run_wt, "rev-parse", "--abbrev-ref", "HEAD") == "HEAD"
    assert _sh(run_wt, "rev-parse", "HEAD") == _sh(repo, "rev-parse", "origin/fabrik/7")


def test_detach_refuses_a_branch_that_does_not_exist(tmp_path):
    repo = _make_repo(tmp_path)
    with pytest.raises(ValueError, match="detach"):
        git._step_git(_ctx(repo), {"branch": "nope/1", "detach": True})


def _spec(tmp_path, step: dict) -> dict:
    return {"name": "p", "root": str(tmp_path), "loops": {"l": {"steps": [{"type": "git", **step}]}}}


def test_detach_validates(tmp_path):
    _validate_spec(_spec(tmp_path, {"branch": "b", "fetch": True, "detach": True}))


@pytest.mark.parametrize(
    ("step", "message"),
    [
        ({"detach": True}, "detach.*branch"),
        ({"branch": "b", "detach": True, "push": True}, "detach.*(commit|push)"),
        ({"branch": "b", "detach": True, "commit": {"message": "m"}}, "detach.*(commit|push)"),
    ],
)
def test_detach_refuses_misuse(tmp_path, step, message):
    with pytest.raises(ValueError, match=message):
        _validate_spec(_spec(tmp_path, step))


def test_detach_refuses_a_branch_that_exists_only_locally(tmp_path):
    """A local branch may hold another run's unpushed commits: detach reads origin only."""
    repo = _make_repo(tmp_path)
    _sh(repo, "branch", "local/only")
    with pytest.raises(ValueError, match="origin"):
        git._step_git(_ctx(repo), {"branch": "local/only", "detach": True})
