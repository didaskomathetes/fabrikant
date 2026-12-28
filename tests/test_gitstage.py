"""Staging plans that skip nested git repositories without commits (#66)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from fabrikant.gitops import stage as gitstage


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    path.mkdir()
    _git(path, "init", "-q")
    _git(path, "config", "user.name", "t")
    _git(path, "config", "user.email", "t@t")
    (path / "a.txt").write_text("a\n")
    _git(path, "add", "a.txt")
    _git(path, "commit", "-qm", "init")
    return path


def test_add_all_plan_without_nested_repo_is_plain_add(repo):
    plan = gitstage.add_all_plan(repo)

    assert plan.args == ("add", "-A")
    assert plan.skipped == () and plan.env == {}


def test_add_all_plan_skips_unborn_nested_repo_with_literal_exclusion(repo):
    nested = repo / "weird [dir]"
    nested.mkdir()
    _git(nested, "init", "-q")
    (nested / "x.txt").write_text("x\n")

    plan = gitstage.add_all_plan(repo)

    assert plan.skipped == ("weird [dir]",)
    assert plan.args == ("add", "-A", "--", ":(top)", ":(top,exclude,literal)weird [dir]")
    assert plan.env == {"GIT_LITERAL_PATHSPECS": "0"}


def test_add_all_plan_keeps_nested_repo_with_commits(repo):
    nested = repo / "sub"
    nested.mkdir()
    _git(nested, "init", "-q")
    _git(nested, "config", "user.name", "t")
    _git(nested, "config", "user.email", "t@t")
    (nested / "x.txt").write_text("x\n")
    _git(nested, "add", "x.txt")
    _git(nested, "commit", "-qm", "nested")

    plan = gitstage.add_all_plan(repo)

    assert plan.skipped == () and plan.args == ("add", "-A")


def test_unborn_nested_repos_is_best_effort_without_git_worktree(tmp_path):
    assert gitstage.unborn_nested_repos(tmp_path) == ()


def test_unborn_nested_repos_returns_empty_when_git_cannot_run(tmp_path, monkeypatch):
    def boom(*args, **kwargs):
        raise OSError("git missing")

    monkeypatch.setattr(gitstage.subprocess, "run", boom)

    assert gitstage.unborn_nested_repos(tmp_path) == ()
