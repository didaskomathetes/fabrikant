"""Durable run checkpoints: the worktree state of a run as a git bundle / WIP ref, and recovery.

A run's worktree state exists in one durable place — nowhere — until the push step: the
run worktree dies with the run (a pod's emptyDir on k8s, ADR 0075), and the first git push
happens in `ship`, after the whole implementation phase. A run that fails at the test gate
(or a pod that dies) loses the phase, and a retry starts from main.

**Write side**:

- :func:`archive_failure` — when a run ends *failed*, its worktree state is committed
  ("worktree state at failure") and archived as a git bundle next to the run log —
  ``<runs>/<project>/<run_id>-<loop>.bundle``, carrying the ref ``refs/fabrikant/runs/<run_id>``
  (the result-bundle family).
- :func:`push_wip` — after *every step* (and at run end), the worktree state is committed as a
  bare WIP object and force-pushed to the run's ref ``refs/fabrikant/runs/<run_id>-wip`` on
  origin. Pod death (SIGKILL/preemption) bypasses the failure path, so the WIP ref is what a
  killed run leaves behind: at most the in-flight step is lost, and a retried run resumes from
  it. The secret scan decides push vs. withhold, exactly like the result-bundle path.

**Read side** (:func:`restore_previous`): a fresh run for the same project/loop/issue looks up
the last failed (or killed) run's state — the bundle first, else the run's WIP ref on origin —
fetches it, and verifies it before it becomes the run's starting state:

- prerequisite: the checkpoint and the current base share history (mismatch → discard);
- secret scan: the same scan as the push path (added lines and commit messages of every commit
  in the range, :func:`~fabrikant.secrets.secret_shapes`) — a bundle/ref cannot be redacted, so
  a checkpoint that contains a secret is withheld, never recovered;
- rebase onto the current base (conflict → discard).

The recovered commit is handed to the run as its starting worktree state
(``ctx["checkpoint"]``, plus ``ctx["checkpoint_source"]`` — the checkpoint's tip before the
rebase; the git step's branch start point uses them), so the loop starts "fresh" with the
previous work in place — lint/test re-run, no step-skipping logic. Recovery is best effort: any
problem discards the checkpoint and the run starts from scratch.
"""

from __future__ import annotations

import contextlib
import subprocess
from dataclasses import dataclass
from pathlib import Path

from . import gitops, run_lease
from .failures import GitError
from .gitenv import hardened_git_env
from .secrets import secret_shapes

#: Ref family of the run checkpoints (the result-bundle namespace).
RUN_REF_PREFIX = "refs/fabrikant/runs/"
#: Commit message of the failure-path checkpoint commit — the state is "at failure", not
# "before the agent step" (it may carry fix-round commits after a green round).
FAILURE_COMMIT_MESSAGE = "fabrikant: worktree state at failure"
#: Commit message of the periodic WIP checkpoint commit (the worktree state between steps).
WIP_COMMIT_MESSAGE = "fabrikant: WIP checkpoint"
#: Author of the checkpoint commits (a worktree has no identity of its own).
#: The dates are FIXED on purpose: checkpoint commits are content-addressed — the same state
#: must produce the same commit SHA every time, or push_wip's "nothing new" guard
#: (base == commit) can never fire (commit-tree would embed the current time). The rebase
#: below is unaffected: it takes the author from the replayed commits, and only the
#: committer identity comes from here.
_LOCAL_AUTHOR = {
    "GIT_AUTHOR_NAME": "fabrikant",
    "GIT_AUTHOR_EMAIL": "fabrikant@localhost",
    "GIT_COMMITTER_NAME": "fabrikant",
    "GIT_COMMITTER_EMAIL": "fabrikant@localhost",
    "GIT_AUTHOR_DATE": "1970-01-01T00:00:00+0000",
    "GIT_COMMITTER_DATE": "1970-01-01T00:00:00+0000",
}
GIT_TIMEOUT_S = 300
# Upper bound for the diffs a secret scan reads (a checkpoint beyond it is withheld: the
# scan must see every added line).
SCAN_MAX_DIFF_BYTES = 50 * 1024 * 1024
# The diff options of the secret scan — the same the push path diffs with (decisions/git_push).
_DIFF_OPTS = ("--no-color", "--no-ext-diff", "--no-textconv", "--no-renames", "--full-index")
#: Context keys the engine sets from a recovered checkpoint only: never from start variables
#: (a manual/API/MCP run must not pick the start commit), never persisted into the run record
#: (a stale value must not override a later git step's start point on resume).
ENGINE_ONLY_VARS = frozenset({"checkpoint", "checkpoint_source"})


def run_ref(run_id: str) -> str:
    """The ref a run's checkpoint bundle carries: ``refs/fabrikant/runs/<run_id>``."""
    return f"{RUN_REF_PREFIX}{run_id}"


def wip_ref(run_id: str) -> str:
    """The ref a run's periodic WIP checkpoint lives on: ``refs/fabrikant/runs/<run_id>-wip``."""
    return f"{RUN_REF_PREFIX}{run_id}-wip"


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


def _local_tip(workdir: Path, ref: str) -> str | None:
    """The commit ``ref`` names locally, ``None`` if it is missing."""
    try:
        return _git(workdir, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    except (GitError, OSError, subprocess.SubprocessError):
        return None


# ── write side: the failure path and the periodic WIP ref ─────────────────────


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


def push_wip(worktree: Path, run_id: str, base_branch: str = "") -> str | None:
    """The run's worktree state as a WIP ref on origin (force-pushed); ``None`` if nothing was.

    Durable checkpoint (ADR 0081): called after every step, the ref :func:`wip_ref` carries the
    worktree state — including the uncommitted changes the steps leave behind — to origin, so a
    pod death (SIGKILL) bypasses the failure path without losing the phase, and a retried run
    for the same issue resumes from it (:func:`recover_wip`).

    The WIP commit is a bare object (``commit-tree``): the run's branch and index are never
    moved, so the ship step still commits and pushes as usual. The secret scan — the push
    path's, over every commit the ref adds since the last one pushed — decides push vs.
    withhold: a ref that carries a secret is never published. Best effort: ``None`` when
    there is nothing new, the scan withholds, or git fails — a checkpoint error must never
    turn into a second failure."""
    try:
        head = _git(worktree, "rev-parse", "--verify", "HEAD^{commit}")
        head_tree = _git(worktree, "rev-parse", "HEAD^{tree}")
        _git(worktree, "add", "-A")
        try:
            tree = _git(worktree, "write-tree")
        finally:
            # The index goes back to HEAD: the worktree keeps its state, the steps re-add.
            with contextlib.suppress(GitError, OSError, subprocess.SubprocessError):
                _git(worktree, "reset", "-q")
        commit = head
        if tree != head_tree:
            commit = _git(worktree, "commit-tree", tree, "-p", head, "-m", WIP_COMMIT_MESSAGE, env=_LOCAL_AUTHOR)
        # What the scan reads from: what this run already pushed (its WIP ref), else the run's
        # base branch. Without either there is nothing sound to scan — the push is withheld.
        ref = wip_ref(run_id)
        base = _local_tip(worktree, ref)
        if base is None and base_branch:
            try:
                base = _git(worktree, "merge-base", f"refs/remotes/origin/{base_branch}", commit)
            except (GitError, OSError, subprocess.SubprocessError):
                base = None
        if base is None or base == commit:
            return None  # nothing new since the last push (or no sound scan base)
        if _secret_in(worktree, base, commit):
            return None  # withheld: a ref cannot be redacted
        gitops._git_remote(worktree, "push", "--force", gitops.ORIGIN, f"{commit}:{ref}")
        _git(worktree, "update-ref", ref, commit)  # remember what origin carries (next scan base)
    except (GitError, OSError, subprocess.SubprocessError):
        return None
    return commit


# ── read side: locate, fetch, scan, rebase ────────────────────────────────────


@dataclass(frozen=True)
class Checkpoint:
    """A located checkpoint: the failed run it comes from; its bundle file next to the log, or
    ``None`` for the run's WIP ref on origin (a killed run writes no bundle)."""

    run_id: str
    path: Path | None


@dataclass(frozen=True)
class Recovery:
    """A recovered checkpoint: ``sha`` is the commit the worktree stands on (the checkpoint
    rebased onto the current base); ``source_tip`` is the checkpoint's own tip *before* the
    rebase — a pushed remote work branch is an ancestor of that original tip (the rebase
    rewrote the SHAs), which is what the git step's start-point rule compares against."""

    sha: str
    source_tip: str


def find_checkpoint(project: str, loop: str, issue_number: str, worktree: Path | None = None) -> Checkpoint | None:
    """The newest failed run of the same project/loop/issue whose state is durable — the bundle
    next to its log, else (a killed run: SIGKILL writes no bundle) its WIP ref on origin;
    ``None``.

    Newer first (run ids are timestamps). A run without the issue number never matches: a
    checkpoint of another issue must not resume into this one. A ``running`` record matches
    only when its liveness lease is gone (the run died; the reaper has not ended it yet) — a
    run that is still alive keeps its own worktree. ``worktree``: a repo of the project, for
    the origin WIP-ref lookup (without it only bundles are found)."""
    from .runmodel import FAILED_RUN_STATUSES, RunStatus
    from .runs import list_runs, runs_dir_for

    if not issue_number:
        return None
    run_dir = runs_dir_for(project)
    wip_refs: set[str] | None = None  # lazy: one ls-remote per call
    for rec in list_runs(project):  # newest first
        status = str(rec.get("status") or "")
        if status not in FAILED_RUN_STATUSES and status != RunStatus.RUNNING.value:
            continue
        if rec.get("loop") != loop:
            continue
        run_id = str(rec.get("id") or "")
        if status == RunStatus.RUNNING.value and _run_alive(project, run_id):
            continue  # still running somewhere: its worktree is the live one
        vars_ = rec.get("vars") or {}
        if str(vars_.get("issue_number") or "") != issue_number:
            continue
        path = bundle_path(run_dir, run_id, str(rec.get("loop") or ""))
        if path.is_file():
            return Checkpoint(run_id, path)
        if worktree is not None:
            if wip_refs is None:
                wip_refs = _remote_wip_refs(worktree)
            if wip_ref(run_id) in wip_refs:
                return Checkpoint(run_id, None)
    return None


def _run_alive(project: str, run_id: str) -> bool:
    """Whether run ``run_id`` is still held by a live process (its liveness lease, as the
    reaper checks). An unreadable lease counts as alive: never recover over a live run."""
    try:
        return run_lease.is_held_elsewhere(project, run_id)
    except Exception:  # noqa: BLE001 - best effort: an unreadable lease must not start a resume
        return True


def _remote_wip_refs(worktree: Path) -> set[str]:
    """The run WIP refs origin carries (``refs/fabrikant/runs/<run_id>-wip``); empty when
    origin cannot be asked (best effort)."""
    try:
        p = gitops._git_remote(worktree, "ls-remote", gitops.ORIGIN, ok_codes=gitops.LS_REMOTE_OK_CODES)
    except (GitError, OSError, subprocess.SubprocessError):
        return set()
    refs = set()
    for ln in p.stdout.splitlines():
        _, _, name = ln.partition("\t")
        name = name.strip()
        if name.startswith(RUN_REF_PREFIX) and name.endswith("-wip"):
            refs.add(name)
    return refs


def recover(worktree: Path, bundle: Path, src_run_id: str) -> Recovery | None:
    """Fetch ``bundle`` into ``worktree``, verify it, and rebase it onto the worktree HEAD.

    Prerequisite: the checkpoint and HEAD share history — a checkpoint without common history
    or one already contained in HEAD is discarded. The secret scan (added lines and commit
    messages of every commit against the merge-base, like the push path) decides recover vs.
    withhold: a bundle cannot be redacted, so a checkpoint that contains a secret is never
    recovered. A conflicting rebase is discarded. On success the worktree stands on the
    recovered commit; ``None`` = nothing recovered."""
    ref = run_ref(src_run_id)
    try:
        _git(worktree, "fetch", str(bundle), f"+{ref}:{ref}")
    except (GitError, OSError, subprocess.SubprocessError):
        return None
    return _recover_fetched(worktree, ref)


def recover_wip(worktree: Path, src_run_id: str) -> Recovery | None:
    """Recover a killed run's checkpoint: its WIP ref from origin (SIGKILL writes no bundle).

    The same fetch, verification, secret scan and rebase as :func:`recover`."""
    ref = wip_ref(src_run_id)
    try:
        gitops._git_remote(worktree, "fetch", gitops.ORIGIN, f"+{ref}:{ref}")
    except (GitError, OSError, subprocess.SubprocessError):
        return None
    return _recover_fetched(worktree, ref)


def _recover_fetched(worktree: Path, ref: str) -> Recovery | None:
    """Verify the fetched checkpoint ``ref``, scan it and rebase it onto the worktree HEAD.

    Prerequisite: the checkpoint and HEAD share history — a checkpoint without common history
    or one already contained in HEAD is discarded. The secret scan decides recover vs.
    withhold: a bundle cannot be redacted, so a checkpoint that contains a secret is never
    recovered. A conflicting rebase is discarded. The ref is dropped again afterwards (the
    commits live on in the rebased HEAD); ``None`` = nothing recovered."""
    try:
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
    return Recovery(sha=recovered, source_tip=tip)


def _secret_in(worktree: Path, base: str, tip: str) -> bool:
    """The push path's secret scan over everything the checkpoint carries: the added lines and
    the commit messages of EVERY commit in ``base..tip`` — a secret added in one commit and
    removed in a later one stays in the bundle's history and is replayed on recovery, so it
    counts too (the net diff alone would miss it).

    The patches are parsed like the push path (:func:`~fabrikant.decisions.git_push.split_patch`
    over the same diff options): a content line starting with ``++`` is an added line, a binary
    addition is refused. Oversized scans are withheld: the scan must see every added line."""
    from .decisions.git_push import split_patch  # lazy: the decisions stack is heavy

    # The net diff (merge results included) plus every commit's own patch.
    patches = [_git(worktree, "diff", *_DIFF_OPTS, base, tip, "--", ":/")]
    for sha in _git(worktree, "rev-list", "--reverse", f"{base}..{tip}").split():
        patches.append(_git(worktree, "show", "--format=", *_DIFF_OPTS, sha, "--", ":/"))
    scanned = 0
    added: list[str] = []
    for patch in patches:
        scanned += len(patch)
        if scanned > SCAN_MAX_DIFF_BYTES:
            return True  # withheld: the scan must see every added line
        files = split_patch(patch)
        if any(f.binary for f in files):
            return True  # the push path refuses binary; a bundle cannot be redacted
        added += [ln for f in files for ln in f.added_lines()]
    messages = _git(worktree, "log", "--format=%B", f"{base}..{tip}")
    return bool(secret_shapes("\n".join([*added, messages])))


def restore_previous(project: str, loop: str, issue_number: str, worktree: Path) -> Recovery | None:
    """Locate + recover the last failed (or killed) run's checkpoint for this issue;
    ``None`` = start fresh.

    The engine's entry point: best effort, never raises — a problem discards the checkpoint
    and the run starts from scratch."""
    try:
        found = find_checkpoint(project, loop, issue_number, worktree)
    except Exception:  # noqa: BLE001 - best effort: a store error must not fail the run
        return None
    if found is None:
        return None
    try:
        if found.path is not None:
            return recover(worktree, found.path, found.run_id)
        return recover_wip(worktree, found.run_id)
    except Exception:  # noqa: BLE001 - best effort: recovery problems discard the checkpoint
        return None
