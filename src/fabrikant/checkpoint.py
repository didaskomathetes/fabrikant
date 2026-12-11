"""Durable run checkpoints: the worktree state of a run as a git bundle / WIP ref, and recovery (ADR 0082).

A run's worktree state exists in one durable place — nowhere — until the push step: the run worktree dies with the
run (a pod's emptyDir on k8s, ADR 0075), and the first git push happens in `ship`, after the whole implementation
phase. A run that fails at the test gate (or a pod that dies) loses the phase, and a retry starts from main.

Only loops that produce changes take part — a loop with a pushing step (:func:`fabrikant.pushtarget.pushing_steps`);
the engine decides that. A read-only loop (review, scan) neither writes nor recovers checkpoints.

**Write side** — the state is a *snapshot*: HEAD, or for a dirty worktree a bare commit of it on HEAD, built in a
temporary index (:func:`_snapshot`): the run's branch, index and merge state are never touched.

- :func:`archive_failure` — when a run ends *failed*, its snapshot ("worktree state at failure") is archived as a git
  bundle next to the run log — ``<runs>/<project>/<run_id>-<loop>.bundle``, carrying the ref
  ``refs/fabrikant/runs/<run_id>`` (the result-bundle family).
- :func:`push_wip` — after every step (and at a failed run's end) the snapshot is force-pushed to the run's ref
  ``refs/fabrikant/runs/<run_id>-wip`` on origin, if the run has changes of its own (commits origin does not have).
  Pod death (SIGKILL/preemption) bypasses the failure path, so the WIP ref is what a killed run leaves behind. The
  push passes the protected-path policy (:func:`fabrikant.pushpolicy.evaluate_paths`, ADR 0078 decision 8: a
  ``block`` or ``decide`` path withholds it — nothing unreviewed reaches origin) and the secret scan of the push path.
  The result says what happened and why (:class:`WipResult`).
- :func:`drop_wip` — the ref is deleted when the run ends successfully, and once a run that recovered it has pushed
  its own WIP ref (which carries the recovered work on).

**Read side** (:func:`restore_previous`): a fresh run for the same project/loop/issue looks up the last failed (or
killed) run's state — newer than any finished run of that issue — the bundle first, else the run's WIP ref on origin,
fetches it, and verifies it before it becomes the run's starting state:

- prerequisite: the checkpoint and the current base share history (mismatch → discard);
- secret scan: the same scan as the push path (added lines and commit messages of every commit in the range) — a
  bundle/ref cannot be redacted, so a checkpoint that contains a secret is withheld, never recovered;
- rebase onto the current base (conflict → discard).

The recovered commit is handed to the run as its starting state (:meth:`Recovery.ctx_vars`); the first git step that
starts a work branch consumes it (:func:`consume`) and rebases the recovered work onto the loop's ``base`` when the
branch starts from one (:func:`rebase_onto`). Recovery is best effort: any problem discards the checkpoint and the run
starts from scratch.
"""

from __future__ import annotations

import contextlib
import shutil
import subprocess
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from . import gitops, pushpolicy, run_lease
from .failures import GitError
from .pushpolicy import DETERMINISTIC_IDENTITY, DIFF_OPTS, LOCAL_IDENTITY, PolicyAction, PushPolicy, git
from .secrets import secret_shapes

#: Ref family of the run checkpoints (the result-bundle namespace).
RUN_REF_PREFIX = "refs/fabrikant/runs/"
#: Suffix of a run's WIP ref (:func:`wip_ref`).
WIP_REF_SUFFIX = "-wip"
#: Commit message of the failure-path snapshot — the state is "at failure", not "before the agent step" (it may carry
#: fix-round commits after a green round).
FAILURE_COMMIT_MESSAGE = "fabrikant: worktree state at failure"
#: Commit message of the periodic WIP snapshot (the worktree state between steps).
WIP_COMMIT_MESSAGE = "fabrikant: WIP checkpoint"
#: Upper bound for the diffs a secret scan reads (a checkpoint beyond it is withheld: the scan must see every added
#: line).
SCAN_MAX_DIFF_BYTES = 50 * 1024 * 1024
#: Context keys the engine sets from a recovered checkpoint only (:meth:`Recovery.ctx_vars`): never from start
#: variables (a manual/API/MCP run must not pick the start commit), never persisted into the run record (a stale value
#: must not override a later git step's start point on resume).
CHECKPOINT_VAR = "checkpoint"  # the recovered commit
CHECKPOINT_SOURCE_VAR = "checkpoint_source"  # the checkpoint's tip before the recovery rebase
CHECKPOINT_ONTO_VAR = "checkpoint_onto"  # the commit the recovery rebased it onto
ENGINE_ONLY_VARS = frozenset({CHECKPOINT_VAR, CHECKPOINT_SOURCE_VAR, CHECKPOINT_ONTO_VAR})
# What a failing git call raises (best effort everywhere: a checkpoint error never becomes a run error).
_GIT_ERRORS = (GitError, OSError, subprocess.SubprocessError)


def run_ref(run_id: str) -> str:
    """The ref a run's checkpoint bundle carries: ``refs/fabrikant/runs/<run_id>``."""
    return f"{RUN_REF_PREFIX}{run_id}"


def wip_ref(run_id: str) -> str:
    """The ref a run's periodic WIP checkpoint lives on: ``refs/fabrikant/runs/<run_id>-wip``."""
    return f"{RUN_REF_PREFIX}{run_id}{WIP_REF_SUFFIX}"


def bundle_path(run_dir: Path, run_id: str, loop: str) -> Path:
    """Where a run's checkpoint bundle lives: next to the log, ``<run_id>-<loop>.bundle``."""
    return run_dir / f"{run_id}-{loop}.bundle"


def _rev(workdir: Path, rev: str) -> str:
    """The commit ``rev`` names; :class:`GitError` if none."""
    return git(workdir, "rev-parse", "--verify", f"{rev}^{{commit}}").strip()


def _local_tip(workdir: Path, ref: str) -> str | None:
    """The commit ``ref`` names locally, ``None`` if it is missing."""
    try:
        return _rev(workdir, ref)
    except _GIT_ERRORS:
        return None


def _snapshot(worktree: Path, message: str) -> str:
    """The worktree state as a commit: HEAD if the worktree is clean, else a bare commit of it on HEAD.

    The tree is built in a temporary index (a copy of the real one, for its stat cache): the run's index, branch and
    merge state (``MERGE_HEAD``, staged changes) are never touched. The commit has fixed dates
    (:data:`~fabrikant.pushpolicy.DETERMINISTIC_IDENTITY`): the same state gives the same commit id, which is what
    :func:`push_wip`'s "unchanged since the last push" guard compares. Raises :class:`GitError` without a HEAD."""
    head = _rev(worktree, "HEAD")
    head_tree = git(worktree, "rev-parse", f"{head}^{{tree}}").strip()
    real_index = Path(git(worktree, "rev-parse", "--path-format=absolute", "--git-path", "index").strip())
    with tempfile.TemporaryDirectory(prefix="fabrikant-checkpoint-") as tmp:
        index = Path(tmp) / "index"
        env = {"GIT_INDEX_FILE": str(index)}
        if real_index.is_file():
            shutil.copyfile(real_index, index)
        else:
            git(worktree, "read-tree", head, env=env)
        git(worktree, "add", "-A", env=env)
        tree = git(worktree, "write-tree", env=env).strip()
    if tree == head_tree:
        return head
    return git(worktree, "commit-tree", tree, "-p", head, stdin=f"{message}\n", env=DETERMINISTIC_IDENTITY).strip()


# ── write side: the failure path and the periodic WIP ref ─────────────────────


def archive_failure(worktree: Path, run_dir: Path, run_id: str, loop: str) -> Path | None:
    """The failed run's worktree state as a git bundle next to the log; ``None`` if none.

    Bundles the snapshot (:func:`_snapshot`, "worktree state at failure") under :func:`run_ref` and drops the
    temporary ref again (the bundle file is the durable artifact). Best effort: ``None`` when there is nothing to
    archive (no commits) or git fails — a checkpoint error must never turn into a second failure."""
    try:
        commit = _snapshot(worktree, FAILURE_COMMIT_MESSAGE)
    except _GIT_ERRORS:
        return None  # empty repository (or git failed): nothing to checkpoint
    path = bundle_path(run_dir, run_id, loop)
    ref = run_ref(run_id)
    try:
        git(worktree, "update-ref", ref, commit)
        git(worktree, "bundle", "create", "-q", str(path), ref)
    except _GIT_ERRORS:
        return None
    finally:
        # The temporary ref only keeps the commit reachable until the bundle is written.
        with contextlib.suppress(*_GIT_ERRORS):
            git(worktree, "update-ref", "-d", ref)
    return path if path.is_file() else None


class WipOutcome(StrEnum):
    """What :func:`push_wip` did."""

    PUSHED = "pushed"
    NO_COMMITS = "no_commits"  # empty repository: nothing to checkpoint
    NO_CHANGES = "no_changes"  # the run has no changes of its own (nothing origin lacks)
    UNCHANGED = "unchanged"  # the same state as the run's last push
    WITHHELD = "withheld"  # the push policy or the secret scan keeps it off origin (``detail`` says why)
    FAILED = "failed"  # git failed (``detail``: the error)

    @property
    def notable(self) -> bool:
        """Whether an operator should see it: a checkpoint that was withheld or failed."""
        return self in (WipOutcome.WITHHELD, WipOutcome.FAILED)


@dataclass(frozen=True)
class WipResult:
    """The result of :func:`push_wip`: the outcome, the snapshot commit (if one was made) and why."""

    outcome: WipOutcome
    sha: str = ""
    detail: str = ""

    @property
    def pushed(self) -> bool:
        return self.outcome is WipOutcome.PUSHED


class ScanFinding(StrEnum):
    """Why the secret scan withholds a checkpoint (it can be neither redacted nor published in part)."""

    SECRET = "secret"  # a secret shape in an added line or a commit message
    BINARY = "binary"  # a binary addition (the push path refuses binary, too)
    OVERSIZE = "oversize"  # more diff than the scan reads: it must see every added line


def push_wip(worktree: Path, run_id: str, policy: PushPolicy | None = None) -> WipResult:
    """The run's worktree state as its WIP ref on origin, force-pushed (durable checkpoint, ADR 0082).

    Pushed only if the snapshot carries changes of the run's own — commits origin has on none of its refs (a review
    run on a pull request's head has none) — and if it differs from the run's last push. What would be pushed is
    judged like a branch push (:func:`~fabrikant.pushpolicy.plan_push`: the run's own change since the published
    base): ``policy``'s protected paths first — a ``block`` or ``decide`` path, also one only in the pending history,
    withholds it (a checkpoint is never reviewed, so it never publishes what a human must decide on) — then the push
    path's secret scan over every pending commit. Best effort: never raises; the result says what happened."""
    try:
        if _local_tip(worktree, "HEAD") is None:
            return WipResult(WipOutcome.NO_COMMITS)
        commit = _snapshot(worktree, WIP_COMMIT_MESSAGE)
        ref = wip_ref(run_id)
        if _local_tip(worktree, ref) == commit:
            return WipResult(WipOutcome.UNCHANGED, commit)
        plan = pushpolicy.plan_push(worktree, ref, tracked=False, head=commit)
        if not plan.commits:
            return WipResult(WipOutcome.NO_CHANGES, commit)
        if reason := _policy_withholds(policy or PushPolicy(), plan):
            return WipResult(WipOutcome.WITHHELD, commit, reason)
        if finding := _scan(worktree, plan.own_base or plan.base, commit, plan.commits):
            return WipResult(WipOutcome.WITHHELD, commit, f"secret scan: {finding}")
        gitops._git_remote(worktree, "push", "--force", gitops.ORIGIN, f"{commit}:{ref}")
        git(worktree, "update-ref", ref, commit)  # what origin carries: the "unchanged" guard compares against it
    except _GIT_ERRORS as e:
        return WipResult(WipOutcome.FAILED, detail=str(e))
    return WipResult(WipOutcome.PUSHED, commit)


def _policy_withholds(policy: PushPolicy, plan: pushpolicy.PushPlan) -> str:
    """Why the protected-path policy keeps a checkpoint off origin; ``""``: it does not.

    The policy's own judgement (:func:`~fabrikant.pushpolicy.evaluate_paths`); everything but a plain push withholds:
    a checkpoint can neither wait for a decision nor be squashed (it is a snapshot of the run, not its result)."""
    if not policy.active:
        return ""
    subject = pushpolicy.PushSubject(plan.branch, frozenset(plan.net), frozenset(plan.history))
    try:
        verdict = pushpolicy.evaluate_paths(policy, subject)
    except pushpolicy.PushBlocked:
        verdict = None
    if verdict is pushpolicy.Verdict.PUSH:
        return ""
    paths = sorted(
        {*policy.matched(plan.touched, PolicyAction.BLOCK), *policy.matched(plan.touched, PolicyAction.DECIDE)}
    )
    return f"protected paths ({verdict or PolicyAction.BLOCK}): {', '.join(paths)}"


def drop_wip(worktree: Path, run_id: str) -> bool:
    """Delete run ``run_id``'s WIP ref on origin (and the local copy); whether the push that deletes it succeeded.

    Called when the run ends successfully (its work is on its branch) and when a later run that recovered the
    checkpoint has pushed its own WIP ref (which carries the work on). Best effort: never raises."""
    ref = wip_ref(run_id)
    try:
        gitops._git_remote(worktree, "push", gitops.ORIGIN, f":{ref}")
    except _GIT_ERRORS:
        return False
    with contextlib.suppress(*_GIT_ERRORS):
        git(worktree, "update-ref", "-d", ref)
    return True


def pushed_wip(worktree: Path, run_id: str) -> bool:
    """Whether a WIP ref was pushed for run ``run_id`` from this repository (its local copy exists): no remote call."""
    return _local_tip(worktree, wip_ref(run_id)) is not None


# ── read side: locate, fetch, scan, rebase ────────────────────────────────────


@dataclass(frozen=True)
class Checkpoint:
    """A located checkpoint: the failed run it comes from; its bundle file next to the log, or ``None`` for the run's
    WIP ref on origin (a killed run writes no bundle)."""

    run_id: str
    path: Path | None


@dataclass(frozen=True)
class Recovery:
    """A recovered checkpoint.

    ``sha``: the commit the worktree stands on (the checkpoint rebased onto ``onto``, the worktree's HEAD at the run's
    start); ``source_tip``: the checkpoint's own tip *before* the rebase — a pushed remote work branch is an ancestor
    of that original tip (the rebase rewrote the SHAs), which is what the git step's start-point rule compares
    against; ``run_id``: the run the checkpoint comes from."""

    sha: str
    source_tip: str
    onto: str = ""
    run_id: str = ""

    def ctx_vars(self) -> dict[str, str]:
        """The engine-only context variables the git step reads (:data:`ENGINE_ONLY_VARS`)."""
        return {CHECKPOINT_VAR: self.sha, CHECKPOINT_SOURCE_VAR: self.source_tip, CHECKPOINT_ONTO_VAR: self.onto}


def consume(ctx: dict) -> dict[str, str]:
    """Take the recovered checkpoint's variables out of ``ctx`` (the first git step that starts a work branch does):
    a later git step must not reset its branch to the checkpoint again."""
    taken = {k: str(ctx.pop(k) or "") for k in ENGINE_ONLY_VARS if k in ctx}
    return {k: v for k, v in taken.items() if v}


def find_checkpoint(project: str, loop: str, issue_number: str, worktree: Path | None = None) -> Checkpoint | None:
    """The newest failed run of the same project/loop/issue whose state is durable — the bundle next to its log, else
    (a killed run: SIGKILL writes no bundle) its WIP ref on origin; ``None``.

    Newer first (run ids are timestamps). The search stops at a run of the issue that finished without failing
    (``pass``, ``rejected``): a checkpoint older than it is stale — its work shipped, or a human turned it down. A run
    without the issue number never matches: a checkpoint of another issue must not resume into this one. A
    ``running`` record matches only when its liveness lease is gone (the run died; the reaper has not ended it yet) —
    a run that is still alive keeps its own worktree. ``worktree``: a repo of the project, for the origin WIP-ref
    lookup (without it only bundles are found)."""
    from .runmodel import FAILED_RUN_STATUSES, TERMINAL_RUN_STATUSES, RunStatus
    from .runs import list_runs, runs_dir_for

    if not issue_number:
        return None
    run_dir = runs_dir_for(project)
    wip_refs: set[str] | None = None  # lazy: one ls-remote per call
    for rec in list_runs(project):  # newest first
        if rec.get("loop") != loop or str((rec.get("vars") or {}).get("issue_number") or "") != issue_number:
            continue
        status = str(rec.get("status") or "")
        if status in TERMINAL_RUN_STATUSES and status not in FAILED_RUN_STATUSES:
            return None  # a later run finished: every older checkpoint is stale
        if status not in FAILED_RUN_STATUSES and status != RunStatus.RUNNING:
            continue  # queued / waiting for approval: no checkpoint of its own
        run_id = str(rec.get("id") or "")
        if status == RunStatus.RUNNING and _run_alive(project, run_id):
            continue  # still running somewhere: its worktree is the live one
        path = bundle_path(run_dir, run_id, loop)
        if path.is_file():
            return Checkpoint(run_id, path)
        if worktree is not None:
            if wip_refs is None:
                wip_refs = _remote_wip_refs(worktree)
            if wip_ref(run_id) in wip_refs:
                return Checkpoint(run_id, None)
    return None


def _run_alive(project: str, run_id: str) -> bool:
    """Whether run ``run_id`` is still held by a live process (its liveness lease, as the reaper checks). An unreadable
    lease counts as alive: never recover over a live run."""
    try:
        return run_lease.is_held_elsewhere(project, run_id)
    except Exception:  # noqa: BLE001 - best effort: an unreadable lease must not start a resume
        return True


def _remote_wip_refs(worktree: Path) -> set[str]:
    """The run WIP refs origin carries (``refs/fabrikant/runs/<run_id>-wip``); empty when origin cannot be asked."""
    try:
        p = gitops._git_remote(worktree, "ls-remote", gitops.ORIGIN, ok_codes=gitops.LS_REMOTE_OK_CODES)
    except _GIT_ERRORS:
        return set()
    refs = set()
    for ln in p.stdout.splitlines():
        _, _, name = ln.partition("\t")
        name = name.strip()
        if name.startswith(RUN_REF_PREFIX) and name.endswith(WIP_REF_SUFFIX):
            refs.add(name)
    return refs


def recover(worktree: Path, bundle: Path, src_run_id: str) -> Recovery | None:
    """Fetch ``bundle`` into ``worktree``, verify it, and rebase it onto the worktree HEAD (:func:`_recover_fetched`);
    ``None`` = nothing recovered."""
    ref = run_ref(src_run_id)
    try:
        git(worktree, "fetch", str(bundle), f"+{ref}:{ref}")
    except _GIT_ERRORS:
        return None
    return _recover_fetched(worktree, ref, src_run_id)


def recover_wip(worktree: Path, src_run_id: str) -> Recovery | None:
    """Recover a killed run's checkpoint: its WIP ref from origin (SIGKILL writes no bundle).

    The same verification, secret scan and rebase as :func:`recover`."""
    ref = wip_ref(src_run_id)
    try:
        gitops._git_remote(worktree, "fetch", gitops.ORIGIN, f"+{ref}:{ref}")
    except _GIT_ERRORS:
        return None
    return _recover_fetched(worktree, ref, src_run_id)


def _recover_fetched(worktree: Path, ref: str, src_run_id: str) -> Recovery | None:
    """Verify the fetched checkpoint ``ref``, scan it and rebase it onto the worktree HEAD.

    Prerequisite: the checkpoint and HEAD share history — a checkpoint without common history or one already contained
    in HEAD is discarded. The secret scan decides recover vs. withhold: a bundle cannot be redacted, so a checkpoint
    that contains a secret is never recovered. A conflicting rebase is discarded. The local ref is dropped again
    afterwards (the commits live on in the rebased HEAD); ``None`` = nothing recovered."""
    try:
        tip = _rev(worktree, ref)
        head = _rev(worktree, "HEAD")
        if tip == head:
            return None
        base = git(worktree, "merge-base", head, tip).strip()
        if base == tip:  # the checkpoint is already in the base: nothing to recover
            return None
        commits = git(worktree, "rev-list", "--reverse", f"{base}..{tip}").split()
        if _scan(worktree, base, tip, commits):
            return None  # withheld: a bundle cannot be redacted
        recovered = rebase_onto(worktree, tip, upstream=base, onto=head)
    except _GIT_ERRORS:
        return None
    finally:
        with contextlib.suppress(*_GIT_ERRORS):
            git(worktree, "update-ref", "-d", ref)
    return Recovery(sha=recovered, source_tip=tip, onto=head, run_id=src_run_id) if recovered else None


def rebase_onto(worktree: Path, tip: str, *, upstream: str, onto: str) -> str | None:
    """Replay the commits ``upstream..tip`` onto ``onto``; returns the new tip, with HEAD detached on it. ``None``: a
    conflict — the rebase is aborted and HEAD is back where it was.

    The replayed commits keep their authors and author dates; the committer is fabrikant
    (:data:`~fabrikant.pushpolicy.LOCAL_IDENTITY`: a project repository need not carry an identity) with the current
    date — never the fixed dates of a snapshot. Raises :class:`GitError` if a revision is missing."""
    previous = _rev(worktree, "HEAD")
    already_there = _rev(worktree, upstream) == _rev(worktree, onto)
    git(worktree, "checkout", "-q", "--detach", tip)
    if already_there:
        return tip  # nothing to move: the commits already stand on `onto`
    try:
        git(worktree, "rebase", "--onto", onto, upstream, env=LOCAL_IDENTITY)
    except _GIT_ERRORS:
        with contextlib.suppress(*_GIT_ERRORS):
            git(worktree, "rebase", "--abort")
        with contextlib.suppress(*_GIT_ERRORS):
            git(worktree, "checkout", "-q", "--detach", previous)
        return None
    return _rev(worktree, "HEAD")


def _scan(worktree: Path, base: str, tip: str, commits: Sequence[str]) -> ScanFinding | None:
    """The push path's secret scan over everything a checkpoint carries; ``None``: nothing found.

    Reads the net diff ``base..tip`` (merge results included; ``base`` may be a tree) and the patch and message of
    EVERY one of ``commits`` — a secret added in one commit and removed in a later one stays in the history and is
    replayed on recovery, so it counts too (the net diff alone would miss it). The patches are parsed like the push
    path (:func:`~fabrikant.decisions.git_push.split_patch` over the same diff options): a content line starting with
    ``++`` is an added line, a binary addition is refused. Oversized scans are withheld: the scan must see every added
    line."""
    from .decisions.git_push import split_patch  # lazy: the decisions stack is heavy

    scanned = 0
    added: list[str] = []
    net = git(worktree, "diff", *DIFF_OPTS, base, tip, "--", ":/")
    per_commit = (git(worktree, "show", "--format=", *DIFF_OPTS, sha, "--", ":/") for sha in commits)
    for patch in (net, *per_commit):
        scanned += len(patch)
        if scanned > SCAN_MAX_DIFF_BYTES:
            return ScanFinding.OVERSIZE
        files = split_patch(patch)
        if any(f.binary for f in files):
            return ScanFinding.BINARY
        added += [ln for f in files for ln in f.added_lines()]
    # Without revisions `git log` would read HEAD: no commits, no messages.
    stdin = "".join(f"{c}\n" for c in commits)
    messages = git(worktree, "log", "--no-walk=unsorted", "--stdin", "--format=%B", stdin=stdin) if commits else ""
    return ScanFinding.SECRET if secret_shapes("\n".join([*added, messages])) else None


def restore_previous(project: str, loop: str, issue_number: str, worktree: Path) -> Recovery | None:
    """Locate + recover the last failed (or killed) run's checkpoint for this issue; ``None`` = start fresh.

    The engine's entry point: best effort, never raises — a problem discards the checkpoint and the run starts from
    scratch."""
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
