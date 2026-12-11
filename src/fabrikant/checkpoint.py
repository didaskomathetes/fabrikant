"""Durable run checkpoints: the worktree state of a failed run as a git bundle, and recovery.

A run's worktree state exists in one durable place — nowhere — until the push step: the
run worktree dies with the run (a pod's emptyDir on k8s, ADR 0075), and the first git push
happens in `ship`, after the whole implementation phase. A run that fails at the test gate
(or a pod that dies) loses the phase, and a retry starts from main.

**Write side** (:func:`archive_failure`): when a run ends failed, its worktree state is
committed ("worktree state at failure") and archived as a git bundle next to the run log —
``<runs>/<project>/<run_id>-<loop>.bundle``, carrying the ref ``refs/fabrikant/runs/<run_id>``
(the result-bundle family). Pod death (SIGKILL/preemption) bypasses this path — the
bundle is the recovery point for *failed* runs, not for killed ones.

**Read side** (:func:`restore_previous`): a fresh run for the same project/loop/issue looks up
the last failed run's bundle, fetches it, and verifies it before it becomes the run's starting
state:

- prerequisite: the checkpoint and the current base share history (mismatch → discard);
- secret scan: the same scan as the push path (added lines and commit messages,
  :func:`~fabrikant.secrets.secret_shapes`) — a bundle cannot be redacted, so a checkpoint
  that contains a secret is withheld, never recovered;
- rebase onto the current base (conflict → discard).

The recovered commit is handed to the run as its starting worktree state
(``ctx["checkpoint"]``; the git step's branch start point uses it), so the loop starts "fresh"
with the previous work in place — lint/test re-run, no step-skipping logic. Recovery is best
effort: any problem discards the checkpoint and the run starts from scratch.
"""

from __future__ import annotations

import contextlib
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .failures import GitError
from .gitenv import hardened_git_env
from .secrets import secret_shapes

#: Ref family of the run checkpoints (the result-bundle namespace).
RUN_REF_PREFIX = "refs/fabrikant/runs/"
#: Commit message of the failure-path checkpoint commit — the state is "at failure", not
# "before the agent step" (it may carry fix-round commits after a green round).
FAILURE_COMMIT_MESSAGE = "fabrikant: worktree state at failure"
#: Author of the checkpoint commit (a worktree has no identity of its own).
_LOCAL_AUTHOR = {
    "GIT_AUTHOR_NAME": "fabrikant",
    "GIT_AUTHOR_EMAIL": "fabrikant@localhost",
    "GIT_COMMITTER_NAME": "fabrikant",
    "GIT_COMMITTER_EMAIL": "fabrikant@localhost",
}
GIT_TIMEOUT_S = 300
# Upper bound for the diff a secret scan reads (a checkpoint diff beyond is withheld: the
# scan must see every added line).
SCAN_MAX_DIFF_BYTES = 50 * 1024 * 1024


def run_ref(run_id: str) -> str:
    """The ref a run's checkpoint bundle carries: ``refs/fabrikant/runs/<run_id>``."""
    return f"{RUN_REF_PREFIX}{run_id}"


def bundle_path(run_dir: Path, run_id: str, loop: str) -> Path:
    """Where a run's checkpoint bundle lives: next to the log, ``<run_id>-<loop>.bundle``."""
    return run_dir / f"{run_id}-{loop}.bundle"


def _git(workdir: Path, *args: str, env: dict[str, str] | None = None, stdin: str | None = None) -> str:
    """Run git in ``workdir`` and return stripped stdout; :class:`GitError` on a non-zero exit."""
    full = hardened_git_env()
    if env:
        full.update(env)
    p = subprocess.run(
        ["git", "-C", str(workdir), *args],
        capture_output=True,
        text=True,
        timeout=GIT_TIMEOUT_S,
        env=full,
        input=stdin,
    )
    if p.returncode != 0:
        raise GitError(f"git {' '.join(args)}: {p.stderr.strip()}", p.stderr)
    return p.stdout.strip()


def _exit_code(workdir: Path, *args: str) -> int:
    """The exit code of a git call whose non-zero exit is an answer, not an error."""
    p = subprocess.run(
        ["git", "-C", str(workdir), *args], capture_output=True, timeout=GIT_TIMEOUT_S, env=hardened_git_env()
    )
    return p.returncode


# ── write side: the failure path ──────────────────────────────────────────────


def archive_failure(worktree: Path, run_dir: Path, run_id: str, loop: str) -> Path | None:
    """The failed run's worktree state as a git bundle next to the log; ``None`` if none.

    Commits a dirty worktree (the state *at failure*), bundles it under
    :func:`run_ref`, and drops the temporary ref again (the bundle file is the durable
    artifact). Best effort: ``None`` when there is nothing to archive (no commits) or git
    fails — a checkpoint error must never turn into a second failure."""
    try:
        _git(worktree, "rev-parse", "--verify", "HEAD^{commit}")
    except (GitError, OSError, subprocess.SubprocessError):
        return None  # empty repository: nothing to checkpoint
    path = bundle_path(run_dir, run_id, loop)
    ref = run_ref(run_id)
    try:
        _git(worktree, "add", "-A")
        if _exit_code(worktree, "diff", "--cached", "--quiet") != 0:  # dirty: commit the state
            _git(worktree, "commit", "-m", FAILURE_COMMIT_MESSAGE, env=_LOCAL_AUTHOR)
        _git(worktree, "update-ref", ref, "HEAD")
        _git(worktree, "bundle", "create", "-q", str(path), ref)
    except (GitError, OSError, subprocess.SubprocessError):
        return None
    finally:
        # The bundle file is the durable artifact; the temporary ref only keeps the commit
        # reachable until it is written.
        with contextlib.suppress(GitError, OSError, subprocess.SubprocessError):
            _git(worktree, "update-ref", "-d", ref)
    return path if path.is_file() else None


# ── read side: locate, fetch, scan, rebase ────────────────────────────────────


@dataclass(frozen=True)
class Checkpoint:
    """A located checkpoint: the failed run it comes from and its bundle file."""

    run_id: str
    path: Path


def find_checkpoint(project: str, loop: str, issue_number: str) -> Checkpoint | None:
    """The newest failed run of the same project/loop/issue whose bundle exists; ``None``.

    Newer first (run ids are timestamps). A run without the issue number never matches: a
    checkpoint of another issue must not resume into this one."""
    from .runmodel import FAILED_RUN_STATUSES
    from .runs import list_runs, runs_dir_for

    if not issue_number:
        return None
    run_dir = runs_dir_for(project)
    for rec in list_runs(project):  # newest first
        if rec.get("status") not in FAILED_RUN_STATUSES:
            continue
        if rec.get("loop") != loop:
            continue
        vars_ = rec.get("vars") or {}
        if str(vars_.get("issue_number") or "") != issue_number:
            continue
        path = bundle_path(run_dir, str(rec.get("id") or ""), str(rec.get("loop") or ""))
        if path.is_file():
            return Checkpoint(str(rec.get("id") or ""), path)
    return None


def recover(worktree: Path, bundle: Path, src_run_id: str) -> str | None:
    """Fetch ``bundle`` into ``worktree``, verify it, and rebase it onto the worktree HEAD.

    Prerequisite: the checkpoint and HEAD share history — a checkpoint without common history
    or one already contained in HEAD is discarded. The secret scan (added lines and commit
    messages against the merge-base, like the push path) decides recover vs. withhold: a
    bundle cannot be redacted, so a checkpoint that contains a secret is never recovered. A
    conflicting rebase is discarded. On success the worktree stands on the recovered commit
    and its SHA is returned; ``None`` = nothing recovered."""
    ref = run_ref(src_run_id)
    try:
        _git(worktree, "fetch", str(bundle), f"+{ref}:{ref}")
        tip = _git(worktree, "rev-parse", "--verify", f"{ref}^{{commit}}")
        head = _git(worktree, "rev-parse", "HEAD")
        if tip == head:
            return None
        base = _git(worktree, "merge-base", head, tip)
        if base == tip:  # the checkpoint is already in the base: nothing to recover
            return None
        if _secret_in(worktree, base, tip):
            return None  # withheld: a bundle cannot be redacted
        _git(worktree, "checkout", "--detach", tip)
        try:
            # The replayed commits keep their authors; the committer identity is the
            # checkpoint's own (a project repository need not carry one).
            _git(worktree, "rebase", "--onto", head, base, env=_LOCAL_AUTHOR)
        except (GitError, OSError, subprocess.SubprocessError):
            with contextlib.suppress(GitError, OSError, subprocess.SubprocessError):
                _git(worktree, "rebase", "--abort")
            with contextlib.suppress(GitError, OSError, subprocess.SubprocessError):
                _git(worktree, "checkout", "--detach", head)
            return None
        recovered = _git(worktree, "rev-parse", "HEAD")
    except (GitError, OSError, subprocess.SubprocessError):
        return None
    finally:
        with contextlib.suppress(GitError, OSError, subprocess.SubprocessError):
            _git(worktree, "update-ref", "-d", ref)
    return recovered


def _secret_in(worktree: Path, base: str, tip: str) -> bool:
    """The push path's secret scan over what the checkpoint adds: added lines and commit
    messages (a removed secret may be removed — only additions count). Oversized diffs are
    withheld: the scan must see every added line."""
    diff = _git(worktree, "diff", "--no-color", "--no-ext-diff", "--no-textconv", base, tip, "--", ":/")
    if len(diff.encode("utf-8", "replace")) > SCAN_MAX_DIFF_BYTES:
        return True
    added = [ln[1:] for ln in diff.split("\n") if ln.startswith("+") and not ln.startswith("+++")]
    messages = _git(worktree, "log", "--format=%B", f"{base}..{tip}")
    return bool(secret_shapes("\n".join([*added, messages])))


def restore_previous(project: str, loop: str, issue_number: str, worktree: Path) -> str | None:
    """Locate + recover the last failed run's checkpoint for this issue; ``None`` = start fresh.

    The engine's entry point: best effort, never raises — a problem discards the checkpoint
    and the run starts from scratch."""
    try:
        found = find_checkpoint(project, loop, issue_number)
    except Exception:  # noqa: BLE001 - best effort: a store error must not fail the run
        return None
    if found is None:
        return None
    try:
        return recover(worktree, found.path, found.run_id)
    except Exception:  # noqa: BLE001 - best effort: recovery problems discard the checkpoint
        return None
