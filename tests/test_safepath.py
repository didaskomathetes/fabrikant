from pathlib import Path

import pytest

from fabrikant import config, gitops
from fabrikant.safepath import path_below


def test_path_below_returns_the_joined_path(tmp_path):
    assert path_below(tmp_path, "project", "run.log") == tmp_path / "project" / "run.log"


@pytest.mark.parametrize("root", [".", "relative", "./relative"])
def test_path_below_accepts_a_relative_root(tmp_path, monkeypatch, root):
    monkeypatch.chdir(tmp_path)
    assert path_below(Path(root), "p", "r") == tmp_path / root / "p" / "r"


@pytest.mark.parametrize("parts", [("..",), ("..", "x"), ("a", "..", ".."), ("/etc/passwd",), (".",), ("",)])
def test_path_below_rejects_paths_that_leave_the_root(tmp_path, parts):
    with pytest.raises(ValueError):
        path_below(tmp_path / "root", *parts)


def test_path_below_rejects_a_sibling_with_the_same_prefix(tmp_path):
    with pytest.raises(ValueError):
        path_below(tmp_path / "root", "..", "root-other")


def test_run_worktree_path_stays_below_the_worktrees_directory(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "WORKTREES_DIR", tmp_path / "worktrees")
    monkeypatch.setattr(config, "LEGACY_WORKTREES_DIR", tmp_path / "worktrees")
    assert gitops.run_worktree_path("p", "r") == tmp_path / "worktrees" / "p" / "r"
    with pytest.raises(ValueError):
        gitops.run_worktree_path("..", "r")
