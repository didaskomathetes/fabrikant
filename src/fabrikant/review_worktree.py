"""Keep a review session's file changes out of the run (``review`` and ``pr_review`` steps).

A reviewer only has to answer with a verdict, but its agent session runs in the run worktree (in the
sandbox its changes are copied back there). Anything it leaves behind — a lock file written while
running the tests, an "improved" source file — would be part of the next commit, e.g. of a
``pr_review`` fix round, which stages everything.

:func:`discarding_changes` therefore records the worktree before the session and restores it
afterwards: files, index and ``HEAD``. Ignored files are left alone; they are never committed.

Files are only restored in the run's own worktree. If the workdir is a checkout fabrikant didn't
create (project without a ``repo`` block), somebody else may be editing it, so the changes are only
reported.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from .failures import failed
from .gitops import run_worktree_path
from .gitops import stage as gitstage
from .gitops.env import hardened_git_env
from .i18n import t
from .runmodel import FailureKind

# Restoring a `.gitignore` can reveal files the reviewer had hidden, so restoring repeats until
# nothing differs anymore. Two passes are enough for that; the third only confirms.
_RESTORE_PASSES = 3
_REPORTED_PATHS = 10  # changed paths named in the run log
_GIT_TIMEOUT_S = 300


class _GitFailed(Exception):
    """A git command on the worktree failed."""


def _git(top: Path, *args: str, index: Path | None = None, extra_env: Mapping[str, str] | None = None) -> str:
    """Output of a git command in ``top``; ``index`` replaces the worktree's index file."""
    env = hardened_git_env({**os.environ, "GIT_LITERAL_PATHSPECS": "1", **(extra_env or {})})
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    p = subprocess.run(
        ["git", *args],
        cwd=top,
        env=env,
        capture_output=True,
        text=True,
        errors="surrogateescape",
        timeout=_GIT_TIMEOUT_S,
        check=False,
    )
    if p.returncode != 0:
        raise _GitFailed(f"git {args[0]} (exit {p.returncode}): {p.stderr.strip()}")
    return p.stdout


def _tree(
    top: Path,
    index: Path,
    warn: Callable[[str], None] | None = None,
    known_skipped: frozenset[str] = frozenset(),
) -> tuple[str, tuple[str, ...]]:
    """Tree of all files in the worktree (tracked and untracked, without ignored ones), built in a
    copy of the index so that the real one stays untouched. Also returns the skipped directories."""
    with tempfile.TemporaryDirectory(prefix="fabrikant-review-") as tmp:
        scratch = Path(tmp) / "index"
        if index.exists():
            shutil.copy2(index, scratch)  # copy2: git needs the mtime to detect changes reliably
        plan = gitstage.add_all_plan(top)
        if warn is not None:
            for path in plan.skipped:
                if path not in known_skipped:
                    warn(t("gitstage.nested_repo_skipped", path=path))
        _git(top, *plan.args, index=scratch, extra_env=plan.env)
        return _git(top, "write-tree", index=scratch).strip(), plan.skipped


@dataclass(frozen=True)
class _Snapshot:
    """State of a worktree before a review session."""

    top: Path
    head: str  # commit of HEAD
    branch: str  # full ref HEAD points to, "" when detached
    index_path: Path
    index: bytes
    tree: str
    skipped: frozenset[str]  # nested repositories without commits present before the session

    @classmethod
    def take(cls, top: Path, warn: Callable[[str], None] | None = None) -> _Snapshot:
        index_path = top / _git(top, "rev-parse", "--git-path", "index").strip()
        tree, skipped = _tree(top, index_path, warn)
        return cls(
            top=top,
            head=_git(top, "rev-parse", "HEAD").strip(),
            branch=_branch(top),
            index_path=index_path,
            index=index_path.read_bytes(),
            tree=tree,
            skipped=frozenset(skipped),
        )

    def changes(self, warn: Callable[[str], None] | None = None) -> list[tuple[str, str]]:
        """``(status, path)`` of every file that differs from the snapshot (``A``, ``M``, ``D``, ``T``)."""
        now, _ = _tree(self.top, self.index_path, warn, self.skipped)
        out = _git(self.top, "diff-tree", "-r", "-z", "--no-renames", "--name-status", self.tree, now)
        tokens = out.split("\0")
        return list(zip(tokens[0::2], tokens[1::2], strict=False))

    def new_nested_repos(self) -> list[str]:
        """Nested repositories without commits now present that the snapshot did not skip."""
        return [path for path in gitstage.unborn_nested_repos(self.top) if path not in self.skipped]

    def head_moved(self) -> bool:
        return _git(self.top, "rev-parse", "HEAD").strip() != self.head or _branch(self.top) != self.branch

    def restore(self, warn: Callable[[str], None] | None = None) -> list[str]:
        """Put files, index and HEAD back. Returns the paths that had to be restored."""
        if self.head_moved():
            if self.branch:
                _git(self.top, "update-ref", self.branch, self.head)
                _git(self.top, "symbolic-ref", "HEAD", self.branch)
            else:
                _git(self.top, "update-ref", "--no-deref", "HEAD", self.head)
        restored: dict[str, None] = {}  # ordered set
        for _ in range(_RESTORE_PASSES):
            self.index_path.write_bytes(self.index)
            changes = self.changes(warn)
            new_repos = self.new_nested_repos()
            if not changes and not new_repos:
                return list(restored)
            # Added files first: one may sit where a deleted file or directory has to return.
            for path in new_repos:
                _remove(self.top / path)
                restored[path] = None
            for status, path in changes:
                if status == "A":
                    _remove(self.top / path)
            if existing := [path for status, path in changes if status != "A"]:
                _git(self.top, "restore", f"--source={self.tree}", "--worktree", "--", *existing)
            restored.update(dict.fromkeys(path for _, path in changes))
        raise _GitFailed("the worktree still differs after restoring it")


def _branch(top: Path) -> str:
    try:
        return _git(top, "symbolic-ref", "-q", "HEAD").strip()
    except _GitFailed:  # detached
        return ""


def _remove(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():  # a nested repository shows up as one entry
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def _worktree_top(workdir: str) -> Path | None:
    """Root of the git worktree containing ``workdir``; None for a plain directory (scratch workdir)."""
    try:
        return Path(_git(Path(workdir), "rev-parse", "--show-toplevel").strip())
    except (_GitFailed, OSError):
        return None


def _is_run_worktree(ctx: dict, top: Path) -> bool:
    project, run_id = ctx.get("project"), ctx.get("run_id")
    if not (project and run_id):
        return False
    return os.path.realpath(top) == os.path.realpath(run_worktree_path(project, run_id))


def _listed(paths: list[str]) -> str:
    more = len(paths) - _REPORTED_PATHS
    return ", ".join(paths[:_REPORTED_PATHS]) + (f" (+{more})" if more > 0 else "")


def discarding_changes(ctx: dict, emit, session: Callable[[], dict]) -> dict:
    """Run a review ``session`` and discard what it changed in the worktree.

    Returns the session's step result. If the worktree cannot be recorded or restored, the result is
    a failure of class ``environment`` instead: later steps must not commit an unknown state."""
    top = _worktree_top(str(ctx.get("workdir") or "."))
    if top is None:
        return session()
    try:
        before = _Snapshot.take(top, emit)
    except (_GitFailed, OSError, subprocess.TimeoutExpired) as e:
        return failed(t("review_worktree.cannot_record", error=e), FailureKind.ENVIRONMENT)
    own = _is_run_worktree(ctx, top)
    error = None
    try:
        result = session()
    finally:  # also when the session raises: a retry or resume must not find its leftovers
        try:
            if own:
                if before.head_moved():
                    emit(t("review_worktree.head_restored"))
                if paths := before.restore(emit):
                    emit(t("review_worktree.discarded", paths=_listed(paths)))
            elif paths := list(dict.fromkeys([path for _, path in before.changes(emit)] + before.new_nested_repos())):
                emit(t("review_worktree.left_in_place", paths=_listed(paths)))
        except (_GitFailed, OSError, subprocess.TimeoutExpired) as e:
            error = e
            emit(t("review_worktree.cannot_restore", error=e))
    if error is not None and own:
        return failed(t("review_worktree.cannot_restore", error=error), FailureKind.ENVIRONMENT)
    return result
