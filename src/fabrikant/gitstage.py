"""Staging a whole worktree while skipping nested git repositories without commits (#66).

A nested repository whose ``HEAD`` is unborn (``git init`` without a commit) makes
``git add -A`` exit 128. Its files cannot be represented in the outer tree anyway, so
whole-worktree snapshots exclude such directories before staging and report them.
"""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .gitenv import hardened_git_env

_GIT_TIMEOUT_S = 300


@dataclass(frozen=True)
class StagePlan:
    """Arguments for ``git add`` staging the whole worktree, plus the skipped directories."""

    args: tuple[str, ...]
    skipped: tuple[str, ...] = ()

    @property
    def env(self) -> dict[str, str]:
        """Extra git environment needed for the pathspec exclusions (empty without skips)."""
        return {"GIT_LITERAL_PATHSPECS": "0"} if self.skipped else {}


def _unborn(path: Path, env: dict[str, str]) -> bool:
    """Whether the repository at ``path`` has no commit at HEAD."""
    proc = subprocess.run(
        ["git", "-C", str(path), "rev-parse", "--verify", "--quiet", "HEAD^{commit}"],
        env=env,
        capture_output=True,
        timeout=_GIT_TIMEOUT_S,
        check=False,
    )
    return proc.returncode != 0


def unborn_nested_repos(workdir: str | Path) -> tuple[str, ...]:
    """Relative POSIX paths of nested git repositories in ``workdir`` whose HEAD has no commit.

    Best effort: an empty tuple when git cannot list the worktree, so the caller's
    subsequent ``git add`` reports the underlying error."""
    env = hardened_git_env({**os.environ})
    try:
        proc = subprocess.run(
            ["git", "-C", str(workdir), "status", "--porcelain", "-z", "--untracked-files=all"],
            env=env,
            capture_output=True,
            timeout=_GIT_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ()
    if proc.returncode != 0:
        return ()
    skipped: list[str] = []
    for entry in proc.stdout.decode(errors="surrogateescape").split("\0"):
        if not (entry.startswith("?? ") and entry.endswith("/")):
            continue
        path = entry[3:-1]
        if path and _unborn(Path(workdir) / path, env):
            skipped.append(path)
    return tuple(skipped)


def add_all_plan(workdir: str | Path) -> StagePlan:
    """Plan ``git add`` for all worktree changes, excluding nested repositories without commits.

    Without skipped directories the command is plain ``git add -A`` as before. Otherwise the
    skipped directories are excluded with literal top-anchored pathspecs (:attr:`StagePlan.env`
    enables pathspec magic)."""
    skipped = unborn_nested_repos(workdir)
    if not skipped:
        return StagePlan(("add", "-A"))
    excludes = tuple(f":(top,exclude,literal){path}" for path in skipped)
    return StagePlan(("add", "-A", "--", ":(top)", *excludes), skipped)
