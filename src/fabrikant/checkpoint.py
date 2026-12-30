"""Durable run checkpoints: a run's worktree state as a git bundle in the run-artifact store, and recovery (ADR 0082).

A run's worktree state exists in one durable place — nowhere — until the push step: the run worktree dies with the
run, and the first git push happens in `ship`, after the whole implementation phase. A run that fails at the test
gate (or a pod that dies) loses the phase, and a retry starts from main.

Only loops that can produce changes take part — a loop with a pushing step, or an agent step in a loop with a push
target (:func:`fabrikant.pushtarget.produces_changes`); the engine decides that. A read-only loop (review, scan)
neither writes nor recovers checkpoints.

**Write side** (:func:`save`) — after every step and at a failed run's end the engine stores a *snapshot*: HEAD, or
for a dirty worktree a commit of the uncommitted changes on HEAD (:data:`SNAPSHOT_MESSAGE`), built in a temporary
index (:func:`_snapshot`): the run's branch, index and merge state are never touched. The snapshot is bundled with
the run's own commits (those origin lacks) under ``refs/fabrikant/runs/<run_id>`` and put into the installation's
run-artifact store (:mod:`fabrikant.runartifacts`: ``directory`` or ``database``). The engine records the store and
the snapshot's sha on the run record (:data:`STORE_FIELD`, :data:`SHA_FIELD`).

**Read side** (:func:`restore_previous`): a fresh run for the same project/loop/target (an issue number, or a PR head
branch for loops whose work is on a pull request branch — ``pr_head_branch`` and ``pr_head_ref`` name the same
target) looks up the last failed (or killed) run that recorded a checkpoint — newer than any finished run of that
target — and recovers it:

- only from the store its record names, and only the sha its record names (a bundle whose tip differs is refused);
- prerequisite: the checkpoint and the current base share history (mismatch → discard);
- the project's protected paths (``block``/``decide``, the push policy of ADR 0078) in the net change or the history
  → discard: a checkpoint never carries what a human must decide on into a new run;
- secret scan (defense in depth): the push path's scan over the added lines and messages of every commit;
- rebase onto the current base (conflict → discard).

The recovered commit is handed to the run as its starting state (:meth:`Recovery.ctx_vars`); the first git step that
starts a work branch consumes it (:func:`consume`), rebases it onto the loop's ``base`` when the branch starts from
one (:func:`rebase_onto`), and turns the snapshot commit back into uncommitted changes (:func:`unsnapshot`) — the
fixed-date snapshot commit never reaches a pull request. Recovery is best effort: any problem discards the checkpoint
and the run starts from scratch.
"""

from __future__ import annotations

import contextlib
import logging
import shutil
import subprocess
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from . import gitops, run_lease
from .failures import GitError
from .gitops import stage as gitstage
from .i18n import t
from .pushpolicy import DETERMINISTIC_IDENTITY, DIFF_OPTS, LOCAL_IDENTITY, PolicyAction, PushPolicy, git
from .runartifacts import (
    ArtifactKind,
    ArtifactNotFound,
    ArtifactStore,
    ArtifactStoreError,
    ArtifactTooLarge,
    store_for,
)
from .secrets import secret_shapes
from .validation import validate_branch_name

log = logging.getLogger(__name__)

#: Ref family of the run checkpoints (the result-bundle namespace).
RUN_REF_PREFIX = "refs/fabrikant/runs/"
#: Commit message of the snapshot of a run's uncommitted changes (:func:`unsnapshot` recognises it by it).
SNAPSHOT_MESSAGE = "fabrikant: run checkpoint (uncommitted changes)"
#: Run-record fields: the store that holds the run's checkpoint and the commit it must carry ("" = none).
STORE_FIELD = "checkpoint_store"
SHA_FIELD = "checkpoint_sha"
#: Upper bound for the diffs a secret scan reads (a checkpoint beyond it is withheld: the scan must see every added
#: line).
SCAN_MAX_DIFF_BYTES = 50 * 1024 * 1024
#: Run variables that identify a checkpoint target: an issue number for issue loops, a PR head branch for loops
#: whose work is on the pull request branch (``pr_head_ref`` is the ``on_pr`` trigger variable, ``pr_head_branch``
#: the same branch under its PR-branch name).
ISSUE_KEY_VARS = ("issue_number",)
PR_KEY_VARS = ("pr_head_branch", "pr_head_ref")
CHECKPOINT_KEY_VARS = (*ISSUE_KEY_VARS, *PR_KEY_VARS)
#: Context keys the engine sets from a recovered checkpoint only (:meth:`Recovery.ctx_vars`): never from start
#: variables (a manual/API/MCP run must not pick the start commit), never persisted into the run record (a stale value
#: must not override a later git step's start point on resume).
CHECKPOINT_VAR = "checkpoint"  # the recovered commit
CHECKPOINT_SOURCE_VAR = "checkpoint_source"  # the checkpoint's tip before the recovery rebase
CHECKPOINT_ONTO_VAR = "checkpoint_onto"  # the commit the recovery rebased it onto
ENGINE_ONLY_VARS = frozenset({CHECKPOINT_VAR, CHECKPOINT_SOURCE_VAR, CHECKPOINT_ONTO_VAR})
#: What a failing git call raises — a non-zero exit, a timeout, a missing binary (best effort everywhere: a checkpoint
#: error never becomes a run error).
GIT_ERRORS = (GitError, OSError, subprocess.SubprocessError)


def run_ref(run_id: str) -> str:
    """The ref a run's checkpoint bundle carries: ``refs/fabrikant/runs/<run_id>``."""
    return f"{RUN_REF_PREFIX}{run_id}"


def _rev(workdir: Path, rev: str) -> str:
    """The commit ``rev`` names; :class:`GitError` if none."""
    return git(workdir, "rev-parse", "--verify", f"{rev}^{{commit}}").strip()


def _local_tip(workdir: Path, ref: str) -> str | None:
    """The commit ``ref`` names locally, ``None`` if it is missing."""
    try:
        return _rev(workdir, ref)
    except GIT_ERRORS:
        return None


def _snapshot(worktree: Path) -> str:
    """The worktree state as a commit: HEAD if the worktree is clean, else a commit of it on HEAD.

    The tree is built in a temporary index (a copy of the real one, for its stat cache): the run's index, branch and
    merge state (``MERGE_HEAD``, staged changes) are never touched. The commit has fixed dates
    (:data:`~fabrikant.pushpolicy.DETERMINISTIC_IDENTITY`): the same state gives the same commit id, which is what
    :func:`save`'s "unchanged" guard compares. Raises :class:`GitError` without a HEAD."""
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
        plan = gitstage.add_all_plan(worktree)
        for path in plan.skipped:
            log.warning(t("gitstage.nested_repo_skipped", path=path))
        git(worktree, *plan.args, env={**env, **plan.env})
        tree = git(worktree, "write-tree", env=env).strip()
    if tree == head_tree:
        return head
    return git(
        worktree, "commit-tree", tree, "-p", head, stdin=f"{SNAPSHOT_MESSAGE}\n", env=DETERMINISTIC_IDENTITY
    ).strip()


# ── write side ────────────────────────────────────────────────────────────────


class SaveOutcome(StrEnum):
    """What :func:`save` did."""

    SAVED = "saved"
    NO_COMMITS = "no_commits"  # empty repository: nothing to checkpoint
    NO_CHANGES = "no_changes"  # the run has no changes of its own (nothing origin lacks)
    UNCHANGED = "unchanged"  # the same state as the run's last checkpoint
    TOO_LARGE = "too_large"  # the bundle exceeds the store's cap (``detail``)
    FAILED = "failed"  # git or the store failed (``detail``: the error)

    @property
    def notable(self) -> bool:
        """Whether an operator should see it: a checkpoint that could not be stored."""
        return self in (SaveOutcome.TOO_LARGE, SaveOutcome.FAILED)


@dataclass(frozen=True)
class SaveResult:
    """The result of :func:`save`: the outcome, the snapshot commit (if one was made) and why."""

    outcome: SaveOutcome
    sha: str = ""
    detail: str = ""

    @property
    def saved(self) -> bool:
        return self.outcome is SaveOutcome.SAVED


def _bundle(worktree: Path, ref: str, commit: str) -> bytes:
    """A git bundle of ``commit`` under ``ref`` with the commits origin lacks (origin's are its prerequisites)."""
    git(worktree, "update-ref", ref, commit)
    try:
        with tempfile.TemporaryDirectory(prefix="fabrikant-checkpoint-") as tmp:
            path = Path(tmp) / "checkpoint.bundle"
            git(worktree, "bundle", "create", "-q", str(path), ref, "--not", f"--remotes={gitops.ORIGIN}")
            return path.read_bytes()
    finally:
        # The temporary ref only keeps the commit reachable until the bundle is written.
        with contextlib.suppress(*GIT_ERRORS):
            git(worktree, "update-ref", "-d", ref)


def save(worktree: Path, project: str, run_id: str, store: ArtifactStore, last_sha: str = "") -> SaveResult:
    """Store the run's worktree state as its checkpoint in ``store`` (durable checkpoint, ADR 0082).

    Stored only if the snapshot carries changes of the run's own — commits origin has on none of its refs — and if it
    differs from ``last_sha`` (the run's last checkpoint). The caller records the store and the sha on the run record.
    Best effort: never raises; the result says what happened."""
    try:
        if _local_tip(worktree, "HEAD") is None:
            return SaveResult(SaveOutcome.NO_COMMITS)
        commit = _snapshot(worktree)
        if commit == last_sha:
            return SaveResult(SaveOutcome.UNCHANGED, commit)
        if not git(worktree, "rev-list", "-n1", commit, "--not", f"--remotes={gitops.ORIGIN}").strip():
            return SaveResult(SaveOutcome.NO_CHANGES, commit)
        store.put(project, run_id, ArtifactKind.CHECKPOINT, _bundle(worktree, run_ref(run_id), commit))
    except ArtifactTooLarge as e:
        return SaveResult(SaveOutcome.TOO_LARGE, detail=str(e))
    except (*GIT_ERRORS, ArtifactStoreError) as e:
        return SaveResult(SaveOutcome.FAILED, detail=str(e))
    return SaveResult(SaveOutcome.SAVED, commit)


def drop(project: str, run_id: str, store_name: str) -> bool:
    """Delete run ``run_id``'s checkpoint from the store ``store_name``; whether that worked. Best effort."""
    try:
        store_for(store_name).delete(project, run_id, ArtifactKind.CHECKPOINT)
    except Exception:  # noqa: BLE001 - best effort: a store error must not fail the run
        return False
    return True


# ── read side: locate, fetch, verify, rebase ──────────────────────────────────


@dataclass(frozen=True)
class Checkpoint:
    """A located checkpoint, as the source run's record names it: the run, the store that holds it, the commit."""

    run_id: str
    store: str
    sha: str


@dataclass(frozen=True)
class TargetKey:
    """The start variable that identifies a checkpoint target (an issue number or a PR head branch): its name and
    normalized non-empty value."""

    name: str
    value: str

    @property
    def is_pr(self) -> bool:
        """Whether the key names a pull request head branch (``PR_KEY_VARS``) rather than an issue number."""
        return self.name in PR_KEY_VARS


def target_key(variables: Mapping[str, object], *, prefer_pr: bool = True) -> TargetKey | None:
    """The checkpoint target key of a run's start ``variables``; ``None`` when none is set (no resume).

    ``prefer_pr`` chooses the PR head branch over an issue number when both are present. It is true for PR-branch
    loops (two PRs of one issue must not share a target) and false for issue loops; the default prefers the PR
    branch."""
    names = (*PR_KEY_VARS, *ISSUE_KEY_VARS) if prefer_pr else CHECKPOINT_KEY_VARS
    for name in names:
        value = str(variables.get(name) or "").strip()
        if value:
            return TargetKey(name, value)
    return None


@dataclass(frozen=True)
class Recovery:
    """A recovered checkpoint.

    ``sha``: the commit the worktree stands on (the checkpoint rebased onto ``onto``: the worktree's HEAD at the run's
    start, or ``origin/<pr head branch>`` for a PR-branch target); ``source_tip``: the checkpoint's own tip *before*
    the rebase — a pushed remote work branch is an ancestor of that original tip (the rebase rewrote the SHAs), which
    is what the git step's start-point rule compares against; ``run_id``: the run the checkpoint comes from."""

    sha: str
    source_tip: str
    onto: str = ""
    run_id: str = ""

    def ctx_vars(self) -> dict[str, str]:
        """The engine-only context variables the git step reads (:data:`ENGINE_ONLY_VARS`)."""
        return {CHECKPOINT_VAR: self.sha, CHECKPOINT_SOURCE_VAR: self.source_tip, CHECKPOINT_ONTO_VAR: self.onto}


class Discard(StrEnum):
    """Why a located checkpoint was not recovered."""

    MISSING = "missing"  # not (any more) in the store its record names
    SHA_MISMATCH = "sha_mismatch"  # the stored bundle does not carry the recorded commit
    UNRELATED = "unrelated"  # no common history with the base (or a prerequisite is missing)
    ALREADY_IN_BASE = "already_in_base"
    PROTECTED_PATHS = "protected_paths"  # a block/decide path of the push policy
    SECRET_SCAN = "secret_scan"  # nosec B105 # scan status value, not a secret
    CONFLICT = "conflict"  # the rebase onto the base conflicts
    ERROR = "error"


class Discarded(Exception):
    """A checkpoint that is not recovered: the reason and the detail (paths, scan finding, error)."""

    def __init__(self, reason: Discard, detail: str = ""):
        super().__init__(f"{reason}: {detail}" if detail else str(reason))
        self.reason = reason
        self.detail = detail


@dataclass(frozen=True)
class Restore:
    """The result of :func:`restore_previous`: the recovery, the checkpoint it came from, or why it was discarded."""

    recovery: Recovery | None = None
    source: Checkpoint | None = None
    discarded: Discarded | None = None


def consume(ctx: dict) -> dict[str, str]:
    """Take the recovered checkpoint's variables out of ``ctx`` (the first git step that starts a work branch does):
    a later git step must not reset its branch to the checkpoint again."""
    taken = {k: str(ctx.pop(k) or "") for k in ENGINE_ONLY_VARS if k in ctx}
    return {k: v for k, v in taken.items() if v}


def _matches_key(rec: Mapping[str, object], key: TargetKey) -> bool:
    """Whether run record ``rec`` carries ``key`` in its start variables (normalized, PR head names interchangeable:
    ``pr_head_branch`` and ``pr_head_ref`` name the same target)."""
    variables = rec.get("vars")
    value = key.value.strip()
    if not isinstance(variables, Mapping) or not value:
        return False
    names = PR_KEY_VARS if key.is_pr else (key.name,)
    return any(str(variables.get(name) or "").strip() == value for name in names)


def _lookup_keys(key: str | TargetKey, key_var: str | None) -> list[TargetKey]:
    """The normalized :class:`TargetKey` lookups for ``find_checkpoint``'s arguments."""
    if isinstance(key, TargetKey):
        value = key.value.strip()
        return [TargetKey(key.name, value)] if value else []
    value = str(key or "").strip()
    if not value:
        return []
    names = (key_var,) if key_var else CHECKPOINT_KEY_VARS
    return [TargetKey(name, value) for name in names if name]


def _checkpoint_of(project: str, rec: Mapping[str, object], status: str) -> Checkpoint | None:
    """The checkpoint a matching run record names, if it has one and (when running) is not alive elsewhere."""
    from .runmodel import RunStatus

    run_id = str(rec.get("id") or "")
    store, sha = str(rec.get(STORE_FIELD) or ""), str(rec.get(SHA_FIELD) or "")
    if not (store and sha):
        return None  # no durable checkpoint of its own
    if status == RunStatus.RUNNING and _run_alive(project, run_id):
        return None  # still running somewhere: its worktree is the live one
    return Checkpoint(run_id, store, sha)


def find_checkpoint(project: str, loop: str, key: str | TargetKey, key_var: str | None = None) -> Checkpoint | None:
    """The newest failed (or killed) run of the same project/loop/target that recorded a checkpoint; ``None``.

    ``key`` is a :class:`TargetKey` or a plain lookup value matching ``key_var`` (when given) or any key variable
    (:data:`CHECKPOINT_KEY_VARS`). PR head variables ``pr_head_branch`` and ``pr_head_ref`` match each other; an
    issue number never matches a PR head branch. Newer first (run ids are timestamps). The search stops at a run of
    the target that finished without failing (``pass``, ``rejected``): a checkpoint older than it is stale — its work
    shipped, or a human turned it down. A run without the key never matches: a checkpoint of another target must not
    resume into this one. A ``running`` record matches only when its liveness lease is gone (the run died; the reaper
    has not ended it yet) — a run that is still alive keeps its own worktree."""
    from .runmodel import FAILED_RUN_STATUSES, TERMINAL_RUN_STATUSES, RunStatus
    from .runs import list_runs

    keys = _lookup_keys(key, key_var)
    if not keys:
        return None
    # Every run of the project (limit=None): a failed run behind list_runs' default page of the newest runs must
    # still be found.
    for rec in list_runs(project, limit=None):  # newest first
        if rec.get("loop") != loop or not any(_matches_key(rec, k) for k in keys):
            continue
        status = str(rec.get("status") or "")
        if status in TERMINAL_RUN_STATUSES and status not in FAILED_RUN_STATUSES:
            return None  # a later run finished: every older checkpoint is stale
        if status not in FAILED_RUN_STATUSES and status != RunStatus.RUNNING:
            continue  # queued / waiting for approval: no checkpoint of its own
        if (found := _checkpoint_of(project, rec, status)) is not None:
            return found
    return None


def _run_alive(project: str, run_id: str) -> bool:
    """Whether run ``run_id`` is still held by a live process (its liveness lease, as the reaper checks). An unreadable
    lease counts as alive: never recover over a live run."""
    try:
        return run_lease.is_held_elsewhere(project, run_id)
    except Exception:  # noqa: BLE001 - best effort: an unreadable lease must not start a resume
        return True


def _target_commit(worktree: Path, target_branch: str | None) -> str:
    """The commit a recovery rebases onto: ``HEAD`` for an issue loop, or the remote PR head branch
    ``origin/<target_branch>`` for a PR-branch loop. Best effort: a missing/invalid branch or fetch error falls back
    to ``HEAD``."""
    head = _rev(worktree, "HEAD")
    if not target_branch:
        return head
    try:
        branch = validate_branch_name(target_branch)
    except ValueError:
        return head
    ref = f"refs/remotes/{gitops.ORIGIN}/{branch}"
    try:
        with gitops.repo_lock(worktree):
            present = gitops.sync_tracking_ref(worktree, branch)
    except GIT_ERRORS:
        return _local_tip(worktree, ref) or head
    if not present:
        return head
    return _local_tip(worktree, ref) or head


def recover(
    worktree: Path,
    project: str,
    found: Checkpoint,
    policy: PushPolicy | None = None,
    *,
    target_branch: str | None = None,
) -> Recovery:
    """Fetch ``found`` from the store its record names, verify it and rebase it onto the recovery base: the
    worktree HEAD, or ``origin/<target_branch>`` for a PR-branch target so the recovered work stays fast-forward
    pushable to the pull request branch.

    Only the recorded sha is accepted: a bundle whose ref names another commit is refused before anything is fetched.
    Raises :class:`Discarded` with the reason; see :func:`_recover_fetched` for the checks after the fetch."""
    try:
        data = store_for(found.store).get(project, found.run_id, ArtifactKind.CHECKPOINT)
    except ArtifactNotFound:
        raise Discarded(Discard.MISSING, found.store) from None
    except (ArtifactStoreError, OSError) as e:
        raise Discarded(Discard.ERROR, str(e)) from e
    ref = run_ref(found.run_id)
    with tempfile.TemporaryDirectory(prefix="fabrikant-checkpoint-") as tmp:
        path = Path(tmp) / "checkpoint.bundle"
        path.write_bytes(data)
        try:
            heads = _bundle_heads(worktree, path)
        except GIT_ERRORS as e:
            raise Discarded(Discard.ERROR, str(e)) from e
        if heads.get(ref) != found.sha:
            raise Discarded(Discard.SHA_MISMATCH, heads.get(ref, ""))
        _fetch_bundle(worktree, path, ref)
    try:
        if _rev(worktree, ref) != found.sha:
            raise Discarded(Discard.SHA_MISMATCH)
        return _recover_fetched(worktree, ref, found.run_id, policy or PushPolicy(), target_branch)
    except GIT_ERRORS as e:
        raise Discarded(Discard.ERROR, str(e)) from e
    finally:
        with contextlib.suppress(*GIT_ERRORS):
            git(worktree, "update-ref", "-d", ref)


def _bundle_heads(worktree: Path, path: Path) -> dict[str, str]:
    """``ref → sha`` of the refs the bundle at ``path`` carries."""
    heads: dict[str, str] = {}
    for ln in git(worktree, "bundle", "list-heads", str(path)).splitlines():
        sha, _, name = ln.partition(" ")
        heads[name.strip()] = sha.strip()
    return heads


def _fetch_bundle(worktree: Path, path: Path, ref: str) -> None:
    """Fetch ``ref`` from the bundle at ``path``; its prerequisites (origin's commits) are fetched first if missing."""
    try:
        git(worktree, "bundle", "verify", "-q", str(path))
    except GIT_ERRORS:
        with contextlib.suppress(*GIT_ERRORS):
            gitops._git_remote(worktree, "fetch", "-q", gitops.ORIGIN)
    try:
        git(worktree, "fetch", "-q", str(path), f"+{ref}:{ref}")
    except GIT_ERRORS as e:
        raise Discarded(Discard.UNRELATED, str(e)) from e


def _recover_fetched(
    worktree: Path, ref: str, src_run_id: str, policy: PushPolicy, target_branch: str | None = None
) -> Recovery:
    """Verify the fetched checkpoint ``ref``, check and scan it, and rebase it onto the recovery base: the worktree
    HEAD, or ``origin/<target_branch>`` for a PR-branch target.

    Prerequisite: the checkpoint and the base share history — a checkpoint without common history or one already
    contained in the base is discarded. The protected-path policy and the secret scan decide recover vs. discard:
    what a human must decide on, or a secret, never comes back. A conflicting rebase is discarded."""
    tip = _rev(worktree, ref)
    head = _target_commit(worktree, target_branch)
    if tip == head:
        raise Discarded(Discard.ALREADY_IN_BASE)
    try:
        base = git(worktree, "merge-base", head, tip).strip()
    except GIT_ERRORS as e:
        raise Discarded(Discard.UNRELATED) from e
    if base == tip:
        raise Discarded(Discard.ALREADY_IN_BASE)
    commits = git(worktree, "rev-list", "--reverse", f"{base}..{tip}").split()
    if paths := _protected(worktree, base, tip, policy):
        raise Discarded(Discard.PROTECTED_PATHS, ", ".join(paths))
    if finding := _scan(worktree, base, tip, commits):
        raise Discarded(Discard.SECRET_SCAN, str(finding))
    recovered = rebase_onto(worktree, tip, upstream=base, onto=head)
    if recovered is None:
        raise Discarded(Discard.CONFLICT)
    return Recovery(sha=recovered, source_tip=tip, onto=head, run_id=src_run_id)


def _protected(worktree: Path, base: str, tip: str, policy: PushPolicy) -> tuple[str, ...]:
    """The paths of ``base..tip`` — the net change and every commit of the history — that the project's push policy
    protects with ``block`` or ``decide`` (ADR 0078). Recovery has no decision to wait for, so any such path discards
    the checkpoint; ``ship`` would judge it again anyway."""
    if not policy.active:
        return ()
    net = git(worktree, "diff", "--name-only", "--no-renames", base, tip, "--").splitlines()
    history = git(worktree, "log", "--format=", "--name-only", "--no-renames", f"{base}..{tip}", "--").splitlines()
    touched = {p for p in (*net, *history) if p}
    return tuple(sorted({*policy.matched(touched, PolicyAction.BLOCK), *policy.matched(touched, PolicyAction.DECIDE)}))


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
    except GIT_ERRORS:
        with contextlib.suppress(*GIT_ERRORS):
            git(worktree, "rebase", "--abort")
        with contextlib.suppress(*GIT_ERRORS):
            git(worktree, "checkout", "-q", "--detach", previous)
        return None
    return _rev(worktree, "HEAD")


def snapshot_parent(worktree: Path, commit: str = "HEAD") -> str | None:
    """The parent ``commit``'s snapshot commit was built on, or ``None`` if ``commit`` is not a snapshot.

    A snapshot is fabrikant's message and identity with one parent (:data:`SNAPSHOT_MESSAGE`); a rebase may have
    dropped it, leaving a real commit."""
    try:
        subject, email, parents = git(worktree, "log", "-1", "--format=%s%n%ae%n%p", commit).split("\n")[:3]
    except (*GIT_ERRORS, ValueError):
        return None
    if subject != SNAPSHOT_MESSAGE or email != LOCAL_IDENTITY["GIT_AUTHOR_EMAIL"] or len(parents.split()) != 1:
        return None
    return parents.split()[0]


def unsnapshot(worktree: Path) -> bool:
    """Turn a snapshot commit at HEAD back into uncommitted changes (``reset --mixed HEAD^``); whether it did.

    The work branch then carries only the run's real commits, and the snapshot (fixed 1970 dates, fabrikant's
    identity) never reaches a push: the next commit step commits the changes as usual. Only a HEAD that is a snapshot
    — fabrikant's message and identity, one parent — is reset; a rebase may have dropped the snapshot (its change
    already in the base), then HEAD is a real commit and stays."""
    parent = snapshot_parent(worktree)
    if parent is None:
        return False
    try:
        git(worktree, "reset", "-q", "--mixed", parent)
    except GIT_ERRORS:
        return False
    return True


class ScanFinding(StrEnum):
    """Why the secret scan withholds a checkpoint (it can be neither redacted nor recovered in part)."""

    SECRET = "secret"  # a secret shape in an added line or a commit message  # nosec B105 # scan status value, not a secret
    BINARY = "binary"  # a binary addition (the push path refuses binary, too)
    OVERSIZE = "oversize"  # more diff than the scan reads: it must see every added line


def _scan(worktree: Path, base: str, tip: str, commits: Sequence[str]) -> ScanFinding | None:
    """The push path's secret scan over everything a checkpoint carries; ``None``: nothing found.

    Reads the net diff ``base..tip`` (merge results included) and the patch and message of EVERY one of ``commits``
    (of a merge commit: its resolution, ``--remerge-diff``) — a secret added in one commit and removed in a later one
    stays in the history and is replayed on recovery, so it counts too (the net diff alone would miss it). The patches are parsed like the push path
    (:func:`~fabrikant.decisions.git_push.split_patch` over the same diff options): a content line starting with
    ``++`` is an added line, a binary addition is refused. Oversized scans are withheld: the scan must see every added
    line."""
    from .decisions.git_push import split_patch  # lazy: the decisions stack is heavy

    scanned = 0
    added: list[str] = []
    net = git(worktree, "diff", *DIFF_OPTS, base, tip, "--", ":/")
    # --remerge-diff: a merge commit's patch is what its resolution changed against git's automatic merge, as a
    # plain `diff --git` patch (the default combined `diff --cc` is not one split_patch reads) — a secret added only
    # in a merge resolution and removed later is caught, too. Needs git >= 2.36; a git without it fails the scan,
    # which discards the checkpoint (fail closed).
    per_commit = (git(worktree, "show", "--format=", "--remerge-diff", *DIFF_OPTS, sha, "--", ":/") for sha in commits)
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


def restore_previous(
    project: str,
    loop: str,
    key: str | TargetKey,
    worktree: Path,
    policy: PushPolicy | None = None,
    *,
    key_var: str | None = None,
    target_branch: str | None = None,
) -> Restore:
    """Locate + recover the last failed (or killed) run's checkpoint for this target key.

    A PR-branch :class:`TargetKey` recovers onto its remote head branch (``target_branch`` defaults to the key's
    value) so the recovered work descends from ``origin/<pr branch>``. The engine's entry point: best effort, never
    raises — a problem discards the checkpoint (the result says why) and the run starts from scratch."""
    try:
        found = find_checkpoint(project, loop, key, key_var)
    except Exception:  # noqa: BLE001 - best effort: a store error must not fail the run
        return Restore()
    if found is None:
        return Restore()
    if target_branch is None and isinstance(key, TargetKey) and key.is_pr:
        target_branch = key.value.strip()
    try:
        return Restore(recover(worktree, project, found, policy, target_branch=target_branch), found)
    except Discarded as d:
        return Restore(source=found, discarded=d)
    except Exception as e:  # noqa: BLE001 - best effort: recovery problems discard the checkpoint
        return Restore(source=found, discarded=Discarded(Discard.ERROR, str(e)))
