"""Unit tests of ``fabrikant.review_worktree``: what is restored, and what happens when that fails."""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

from fabrikant import review_worktree
from fabrikant.gitops import run_worktree_path
from fabrikant.i18n import t
from fabrikant.review_worktree import discarding_changes

APPROVED = {"ok": True, "output": "verdict"}


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


@pytest.fixture
def ctx() -> dict:
    """A run worktree with one commit, plus the uncommitted state an earlier step left behind."""
    wt = run_worktree_path("p", "r1")
    wt.mkdir(parents=True)
    _git(wt, "init", "-q", "-b", "main")
    for key, value in (("user.name", "t"), ("user.email", "t@t"), ("commit.gpgsign", "false")):
        _git(wt, "config", key, value)
    (wt / ".gitignore").write_text("*.log\n")
    (wt / "a.txt").write_text("one\n")
    (wt / "sub").mkdir()
    (wt / "sub" / "b.txt").write_text("two\n")
    _git(wt, "add", "-A")
    _git(wt, "commit", "-q", "-m", "init")
    (wt / "a.txt").write_text("uncommitted\n")
    (wt / "staged.txt").write_text("staged\n")
    _git(wt, "add", "staged.txt")
    (wt / "untracked.txt").write_text("untracked\n")
    return {"workdir": str(wt), "project": "p", "run_id": "r1"}


def _state(wt: Path) -> tuple:
    files = {
        str(p.relative_to(wt)): p.read_bytes() for p in sorted(wt.rglob("*")) if p.is_file() and ".git" not in p.parts
    }
    return (
        files,
        _git(wt, "rev-parse", "HEAD"),
        _git(wt, "status", "--porcelain", "--untracked-files=all"),
        _git(wt, "rev-parse", "--abbrev-ref", "HEAD"),
    )


def _session(action: Callable[[Path], object], ctx: dict) -> Callable[[], dict]:
    def run() -> dict:
        action(Path(ctx["workdir"]))
        return APPROVED

    return run


def _guarded(ctx: dict, action: Callable[[Path], object]) -> tuple[dict, list[str]]:
    lines: list[str] = []
    return discarding_changes(ctx, lines.append, _session(action, ctx)), lines


def _replace_directory_with_file(wt: Path) -> None:
    (wt / "sub" / "b.txt").unlink()
    (wt / "sub").rmdir()
    (wt / "sub").write_text("now a file\n")


def _nested_repository(wt: Path) -> None:
    (wt / "nested").mkdir()
    _git(wt / "nested", "init", "-q")
    (wt / "nested" / "x").write_text("x\n")
    _git(wt / "nested", "add", "x")
    _git(wt / "nested", "-c", "user.name=n", "-c", "user.email=n@n", "commit", "-qm", "n")


def _commit_everything(wt: Path) -> None:
    (wt / "new.txt").write_text("new\n")
    _git(wt, "add", "-A")
    _git(wt, "commit", "-q", "-m", "reviewer commit")


def _switch_branch(wt: Path) -> None:
    _git(wt, "checkout", "-q", "-b", "other")


@pytest.mark.parametrize(
    "action",
    [
        lambda wt: (wt / "a.txt").write_text("overwritten\n"),
        lambda wt: (wt / "untracked.txt").unlink(),
        lambda wt: (wt / "odd [name]*.txt").write_text("glob characters\n"),
        lambda wt: _git(wt, "add", "-A"),
        _replace_directory_with_file,
        _nested_repository,
        _commit_everything,
        _switch_branch,
    ],
    ids=["edit", "delete", "glob-name", "stage", "dir-to-file", "nested-repo", "commit", "switch-branch"],
)
def test_run_worktree_is_restored(ctx, action):
    wt = Path(ctx["workdir"])
    before = _state(wt)

    result, _ = _guarded(ctx, action)

    assert result == APPROVED
    assert _state(wt) == before


def test_detached_head_is_restored(ctx):
    wt = Path(ctx["workdir"])
    _git(wt, "checkout", "-q", "--detach")
    before = _state(wt)

    _, lines = _guarded(ctx, _commit_everything)

    assert _state(wt) == before
    assert t("review_worktree.head_restored") in lines


def test_ignored_files_stay_and_clean_sessions_are_silent(ctx):
    _, lines = _guarded(ctx, lambda wt: (wt / "pytest.log").write_text("log\n"))

    assert (Path(ctx["workdir"]) / "pytest.log").exists()
    assert lines == []


def test_long_lists_of_discarded_paths_are_cut(ctx):
    def many(wt: Path) -> None:
        for i in range(13):
            (wt / f"f{i:02}.txt").write_text("x\n")

    _, lines = _guarded(ctx, many)

    assert "f00.txt" in lines[0] and "f12.txt" not in lines[0] and "(+3)" in lines[0]


def test_restores_even_if_the_session_raises(ctx):
    wt = Path(ctx["workdir"])
    before = _state(wt)

    def boom() -> dict:
        (wt / "a.txt").write_text("half done\n")
        raise RuntimeError("session died")

    with pytest.raises(RuntimeError, match="session died"):
        discarding_changes(ctx, lambda _: None, boom)

    assert _state(wt) == before


def test_plain_directory_runs_the_session_unguarded(tmp_path):
    result = discarding_changes({"workdir": str(tmp_path)}, lambda _: None, lambda: APPROVED)

    assert result == APPROVED


def test_nested_repository_without_commits_is_skipped_and_reported(ctx):
    """A pre-existing nested `git init` without commit must not fail the snapshot (#66)."""
    wt = Path(ctx["workdir"])
    (wt / "scratch").mkdir()
    _git(wt / "scratch", "init", "-q")
    (wt / "scratch" / "x.txt").write_text("x\n")
    before = _state(wt)

    result, lines = _guarded(ctx, lambda w: (w / "a.txt").write_text("changed\n"))

    assert result == APPROVED
    assert _state(wt) == before
    assert sum("scratch" in line for line in lines) == 1
    assert t("review_worktree.discarded", paths="a.txt") in "\n".join(lines)


def test_nested_repository_without_commits_created_by_the_session_is_discarded(ctx):
    """A nested `git init` the session creates itself is removed, not silently left behind (#66)."""
    wt = Path(ctx["workdir"])
    before = _state(wt)

    def action(w: Path) -> None:
        (w / "scratch").mkdir()
        _git(w / "scratch", "init", "-q")
        (w / "scratch" / "x.txt").write_text("x\n")
        (w / "a.txt").write_text("changed\n")

    result, lines = _guarded(ctx, action)

    assert result == APPROVED
    assert _state(wt) == before
    assert not (wt / "scratch").exists()
    assert t("review_worktree.discarded", paths="scratch, a.txt") in lines


def test_foreign_checkout_reports_nested_repository_without_commits(tmp_path):
    """In a checkout the run does not own, a new nested repo is only reported (left in place)."""
    wt = tmp_path / "foreign"
    wt.mkdir()
    _git(wt, "init", "-q", "-b", "main")
    for key, value in (("user.name", "t"), ("user.email", "t@t"), ("commit.gpgsign", "false")):
        _git(wt, "config", key, value)
    (wt / "a.txt").write_text("one\n")
    _git(wt, "add", "-A")
    _git(wt, "commit", "-q", "-m", "init")

    def action(w: Path) -> None:
        (w / "scratch").mkdir()
        _git(w / "scratch", "init", "-q")
        (w / "scratch" / "x.txt").write_text("x\n")

    lines: list[str] = []
    result = discarding_changes(
        {"workdir": str(wt), "project": "other", "run_id": "r2"},
        lines.append,
        _session(action, {"workdir": str(wt)}),
    )

    assert result == APPROVED
    assert (wt / "scratch").exists()
    assert t("review_worktree.left_in_place", paths="scratch") in lines


def test_unrecordable_worktree_fails_before_the_session(ctx):
    wt = Path(ctx["workdir"])
    (wt / ".git" / "index").write_bytes(b"not an index")
    ran: list[bool] = []

    result, _ = _guarded(ctx, lambda _: ran.append(True))

    assert result["ok"] is False and result["failure_kind"] == "environment"
    assert ran == []


def test_unrestorable_worktree_fails_the_step(ctx):
    result, lines = _guarded(ctx, lambda wt: (wt / ".git").rename(wt.parent / "gone.git"))

    assert result["ok"] is False and result["failure_kind"] == "environment"
    assert lines


def test_worktree_that_keeps_changing_fails_the_step(ctx, monkeypatch):
    monkeypatch.setattr(review_worktree, "_remove", lambda _path: None)

    result, _ = _guarded(ctx, lambda wt: (wt / "new.txt").write_text("stays\n"))

    assert result["ok"] is False and result["failure_kind"] == "environment"
