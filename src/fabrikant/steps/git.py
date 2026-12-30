"""Step: git (fetch/branch/commit/push; the push policy applies).

`commit` on a clean tree is a successful no-op
("nothing to commit") — idempotent re-runs/resumes do not abort.

`branch` reuses an existing work branch: with `track` (default) the remote branch is fetched first, so a
re-triggered run continues the previous attempt even in a fresh clone (issue #323); a tracking ref whose
remote branch is gone is dropped, and a same-named local-only branch is stale (issue #808) and reset from the
base instead of continued — unless another worktree has it checked out, which fails clearly. A new branch
starts at `origin/<base>` (fetched first) if `base` is set,
else at the workdir's HEAD (the project branch). A checkpoint the engine recovered (ADR 0082) is the start point of
the first work branch instead — rebased onto `origin/<base>` for a new branch with `base` — unless the remote branch
diverged from it. When a moved base rewrote the checkpoint commits, the branch merges the remote work branch so the
push stays a fast-forward. That step consumes the checkpoint and turns its snapshot commit back into uncommitted
changes.

`push` goes, depending on the project (`commit_via`), via `git push` or as
GitHub-signed API commits (`apicommit`). The push policy applies (ADR proposal 0078, `pushpolicy.evaluate`): only to
the run's bound branch, never to a protected branch; a net patch touching a `block` path fails; one touching a
`decide` path becomes a `git_push` decision request and the run waits on it; protected paths only in the pending
history (changed, then reverted) squash the pending commits into one, pushed as usual. The response wakes the run and re-executes this step, which then reports what the request's effect did (the
approved patch is pushed by the request, as the push identity, not by the step).

`commit.add` are git pathspecs relative to the workdir (for monorepos the
project subpath!). Default is `:/` = whole repo. If changes remain after
staging (e.g. `.github/` outside `.`), the step fails instead of
silently discarding them (issue #83 / PR #201).
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Mapping
from pathlib import Path

from .. import checkpoint, netretry, procs, sandbox
from ..apicommit import push_branch
from ..branchprotection import DETACHED
from ..context import _substitute, missing_vars
from ..decisions.model import Actor, DecisionError, DecisionRequest
from ..decisions.runlink import DECISION_CTX
from ..failures import GitError, GitPermissionRefused, failed
from ..gitops import _git_fetch, repo_lock, sync_tracking_ref
from ..gitops.auth import origin_url, remote_env
from ..gitops.env import hardened_git_env
from ..i18n import t
from ..pushpolicy import LOCAL_IDENTITY, PushNeedsDecision, PushRefused
from ..pushpolicy import git as policy_git
from ..runmodel import DecisionStatus, FailureKind
from ..secrets import _redact
from ..validation import validate_branch_name

# Pathspec magic for the repo root — independent of cwd (subpath worktrees).
STAGE_ALL = ":/"

# Parts of the step summary that readers rely on (the dashboard counts shipped commits by them).
SUMMARY_SEPARATOR = ", "
COMMIT_SUMMARY = "commit"
PUSH_SUMMARY_PREFIX = "push "
CHECKPOINT_SUMMARY = "from checkpoint"  # the work branch starts at a recovered checkpoint (ADR 0082)
CHECKPOINT_DISCARDED_SUMMARY = "checkpoint discarded (conflicts with the base)"
CHECKPOINT_UNCOMMITTED_SUMMARY = "uncommitted changes restored"


# git subcommands with network access: retry on transient errors (netretry).
_NET_SUBCOMMANDS = frozenset({"fetch", "push", "pull"})
# Subcommands that write commits and so need an author and committer identity (issue #888).
_COMMITTING_SUBCOMMANDS = frozenset({"commit", "merge", "rebase", "cherry-pick", "revert", "am"})
# What git (in the C locale) says about a corrupt ref it skips. Other "ignoring …" warnings are about config.
_CORRUPT_REF_WARNINGS = ("warning: ignoring broken ref ", "warning: ignoring dangling symref ")


def _configured(base: Path, key: str, env: Mapping[str, str]) -> bool:
    """Whether git config (repository, global or system) sets ``key`` for ``base``."""
    p = procs.run_group(
        ["git", "-C", str(base), "config", "--get", key],
        timeout=60,
        env=hardened_git_env(env),
    )
    return p.returncode == 0 and bool(p.stdout.strip())


def _identity_env(base: Path, env: Mapping[str, str]) -> dict[str, str]:
    """``env`` plus fabrikant's local identity for each part git would not find otherwise (issue #888).

    Order: the operator's ``GIT_AUTHOR_*`` / ``GIT_COMMITTER_*``, then git config (``user.name`` / ``user.email``),
    then :data:`~fabrikant.pushpolicy.LOCAL_IDENTITY`. A fresh installation, e.g. a run Job pod on Kubernetes, has
    neither, and ``git commit`` would fail with "Author identity unknown"."""
    out = dict(env)
    for part in ("name", "email"):
        keys = (f"GIT_AUTHOR_{part.upper()}", f"GIT_COMMITTER_{part.upper()}")
        missing = [k for k in keys if not out.get(k)]
        if not missing or _configured(base, f"user.{part}", out):
            continue
        for k in missing:
            out[k] = LOCAL_IDENTITY[k]
    return out


def _run_git(base: Path, args: tuple[str, ...], env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    cmd = ["git", "-C", str(base), *args]
    if args and args[0] in _NET_SUBCOMMANDS:
        return netretry.run_git(cmd, timeout=300, env=hardened_git_env(remote_env(base)))
    run_env: Mapping[str, str] = os.environ if env is None else env
    if args and args[0] in _COMMITTING_SUBCOMMANDS:
        run_env = _identity_env(base, run_env)
    return procs.run_group(cmd, timeout=300, env=hardened_git_env(run_env))


def _git_error(args: tuple[str, ...], p: subprocess.CompletedProcess[str]) -> GitError:
    output = p.stderr.strip() or p.stdout.strip()
    return GitError(f"git {' '.join(args)}: {_redact(output)}", output)


def _git(ctx: dict, base: Path, *args: str) -> str:
    """Run git and return stripped stdout; a non-zero exit raises ``GitError``.

    stderr is never returned: warnings on a successful command are not data (issue #156)."""
    p = _run_git(base, args)
    if p.returncode != 0:
        raise _git_error(args, p)
    return p.stdout.strip()


def _resolve_ref(base: Path, ref: str) -> str | None:
    """The commit SHA ``ref`` names, or None if it is missing: exit 1 = missing, anything else but 0 is a git
    failure (issue #156).

    A corrupt ref also exits 1, with a warning: that is a failure too, or a new branch would silently replace it."""
    args = ("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    p = _run_git(base, args, env={**os.environ, "LC_ALL": "C"})  # the warning is matched by its text
    if p.returncode not in (0, 1) or (p.returncode == 1 and any(w in p.stderr for w in _CORRUPT_REF_WARNINGS)):
        raise _git_error(args, p)
    return p.stdout.strip() if p.returncode == 0 else None


def _ref_exists(base: Path, ref: str) -> bool:
    """Whether ``ref`` exists (see :func:`_resolve_ref`)."""
    return _resolve_ref(base, ref) is not None


def _is_ancestor(base: Path, ancestor: str, descendant: str) -> bool:
    """Whether ``ancestor`` is an ancestor of ``descendant`` (False if either is missing)."""
    for sha in (ancestor, descendant):
        if _resolve_ref(base, sha) is None:
            return False
    return _run_git(base, ("merge-base", "--is-ancestor", ancestor, descendant)).returncode == 0


REMOTE_MERGE_MESSAGE = "Merge remote work branch"  # merges the new base into the checkpoint lineage


def _checkpoint_start(
    ctx: dict, base: Path, recovered: dict[str, str], origin_sha: str | None
) -> tuple[str | None, str, bool]:
    """``(start commit, summary note, whether the snapshot was restored)`` for a recovered checkpoint;
    ``(None, "", False)``: none, or the remote branch diverged.

    The checkpoint wins over a fresh base and over a local branch — and over the remote work branch while that branch
    is an ancestor of the checkpoint (it carries the pushed work plus the unpushed rounds). A diverged remote branch
    wins: the checkpoint is stale. The recovery rebase rewrote the checkpoint's SHAs, so a pushed remote branch is an
    ancestor of the checkpoint's ORIGINAL tip (:data:`~fabrikant.checkpoint.CHECKPOINT_SOURCE_VAR`), not of the rebased
    one — comparing against the rebase result would discard the unpushed rounds. When the base moved, the rebased
    checkpoint no longer descends from the remote branch: merge the new base into the original lineage so the later
    push is a fast-forward and the remote commits stay unchanged."""
    sha = _resolve_ref(base, recovered[checkpoint.CHECKPOINT_VAR]) if checkpoint.CHECKPOINT_VAR in recovered else None
    if not sha:
        return None, "", False
    if not origin_sha:
        return sha, CHECKPOINT_SUMMARY, False
    source = recovered.get(checkpoint.CHECKPOINT_SOURCE_VAR)
    source_sha = _resolve_ref(base, source) if source else None
    if not _is_ancestor(base, origin_sha, source_sha or sha):
        return None, "", False
    if _is_ancestor(base, origin_sha, sha):
        return sha, CHECKPOINT_SUMMARY, False
    return _merge_remote(ctx, base, sha, recovered, origin_sha)


def _merge_remote(ctx: dict, base: Path, sha: str, recovered: dict[str, str], origin_sha: str) -> tuple[str, str, bool]:
    """Merge the new base into the checkpoint's ORIGINAL lineage while keeping its rebased tree.

    ``source`` is merged rather than the rebased tip, so the remote work branch stays an ancestor and its commits are
    not replayed twice (a second recovery would otherwise replay both copies and conflict). A snapshot commit is left
    out of the merge: the original snapshot's parent is merged and, when the rebase kept the snapshot, its changes
    become uncommitted changes again before the branch checkout. Returns ``(merge commit, summary note, snapshot
    restored)``."""
    source = recovered.get(checkpoint.CHECKPOINT_SOURCE_VAR)
    source_sha = (_resolve_ref(base, source) if source else None) or sha
    onto_ref = recovered.get(checkpoint.CHECKPOINT_ONTO_VAR)
    onto = (_resolve_ref(base, onto_ref) if onto_ref else None) or origin_sha
    source_snapshot = checkpoint.snapshot_parent(base, source_sha)
    rebased_snapshot = checkpoint.snapshot_parent(base, sha)
    first_parent = source_snapshot or source_sha
    tree_ref = rebased_snapshot if source_snapshot and rebased_snapshot else sha
    restored = False
    if source_snapshot and rebased_snapshot:
        # Restore from the snapshot commit itself: an earlier step may have moved HEAD away from it.
        _git(ctx, base, "checkout", "--detach", sha)
        restored = checkpoint.unsnapshot(base)
        if not restored:
            raise GitError("checkpoint snapshot could not be restored", "")
    merge = policy_git(
        base,
        "commit-tree",
        f"{tree_ref}^{{tree}}",
        "-p",
        first_parent,
        "-p",
        onto,
        "-m",
        REMOTE_MERGE_MESSAGE,
        env=LOCAL_IDENTITY,
    ).strip()
    return merge, CHECKPOINT_SUMMARY, restored


def _checkpoint_on_base(ctx: dict, base: Path, sha: str, recovered: dict[str, str], name: str) -> tuple[str, str]:
    """``(start point, summary note)`` of a new work branch from the loop's base ``name`` with a recovered checkpoint:
    the checkpoint's own commits (since the commit the recovery rebased them onto) replayed onto the fetched base. A
    conflict discards the checkpoint: the branch starts at the base."""
    fetched = _fetched_base(ctx, base, name)
    onto = recovered.get(checkpoint.CHECKPOINT_ONTO_VAR)
    if not onto:
        return sha, CHECKPOINT_SUMMARY  # no recovery base known: the checkpoint as recovered
    try:
        rebased = checkpoint.rebase_onto(base, sha, upstream=onto, onto=fetched)
    except checkpoint.GIT_ERRORS:  # best effort (ADR 0082): a git failure or timeout discards the checkpoint
        rebased = None
    if rebased is None:
        return fetched, CHECKPOINT_DISCARDED_SUMMARY
    return rebased, CHECKPOINT_SUMMARY


def _nothing_staged(base: Path) -> bool:
    """True if the index has nothing to commit (exit code, locale-independent)."""
    return _run_git(base, ("diff", "--cached", "--quiet")).returncode == 0


def _unstaged_paths(ctx: dict, base: Path) -> list[str]:
    """Repo-relative paths with unstaged or untracked changes (without ignored)."""
    changed = _git(ctx, base, "diff", "--name-only", "--", STAGE_ALL)
    untracked = _git(ctx, base, "ls-files", "--others", "--exclude-standard", "--full-name", "--", STAGE_ALL)
    return sorted({p for p in (changed + "\n" + untracked).splitlines() if p})


def _fetched_base(ctx: dict, base: Path, name: str) -> str:
    """Fetch the base branch a new work branch starts from; returns its tracking ref."""
    name = validate_branch_name(_substitute(name, ctx))
    with repo_lock(base):  # shared repo: not parallel to worktree add (issue #460)
        _git_fetch(base, name)
    return _origin_tracking_ref(name)


def _origin_tracking_ref(branch: str) -> str:
    """Fully qualified: a short `origin/<branch>` would resolve a same-named tag first (gitrevisions)."""
    return f"refs/remotes/origin/{branch}"


def _worktree_holding(ctx: dict, base: Path, branch: str) -> str | None:
    """Path of another worktree that has ``branch`` checked out, or None (also when this worktree holds it).

    A branch can be checked out in one worktree only: resetting a stale local branch another (e.g. paused) run
    holds would fail on new git and silently reset it under that run on older git (issue #709/#808)."""
    ref = f"refs/heads/{branch}"
    current = Path(_git(ctx, base, "rev-parse", "--show-toplevel")).resolve()
    holder: str | None = None
    for line in _git(ctx, base, "worktree", "list", "--porcelain").splitlines():
        if line.startswith("worktree "):
            holder = line.removeprefix("worktree ")
        elif (
            line.startswith("branch ")
            and holder is not None
            and line.removeprefix("branch ") == ref
            and Path(holder).resolve() != current
        ):
            return holder
    return None


def _origin_head(base: Path, branch: str) -> str | None:
    """The commit of `<branch>` on origin after syncing its tracking ref with the remote (issue #323); None if
    origin does not have it.

    A fresh worktree only fetched the base: without the sync a re-trigger would start the work branch
    at the base again and its push would be rejected as non-fast-forward. Without an `origin` remote
    (local project) the local tracking ref is all there is. The SHA is read under the lock that fetched it:
    another run in the shared repo may move the tracking ref as soon as the lock is released."""
    ref = _origin_tracking_ref(branch)
    tracked_locally = _resolve_ref(base, ref)  # first: a corrupt ref fails here (issue #156)
    if not origin_url(base):
        return tracked_locally
    with repo_lock(base):  # shared repo: not parallel to worktree add (issue #460)
        return _resolve_ref(base, ref) if sync_tracking_ref(base, branch) else None


def request_push_decision(ctx: dict, needs: PushNeedsDecision, *, wait: bool) -> dict:
    """Step result for a push the policy stopped at a `decide` path: a `git_push` decision request is made.

    ``wait``: the run pauses on it (git step; a blocking request); otherwise the request does not block (pr_review
    fixer): the step fails naming it, the run goes on, and an approval still pushes the patch, through the request. A request that cannot be made fails the step."""
    from ..decisions.git_push import request_push  # loads the kind registry only when a request is made

    run_id = str(ctx.get("run_id") or "")
    actor = Actor.agent(f"run:{run_id}")
    try:
        req = request_push(
            needs, project=str(ctx["project"]), actor=actor, source=actor.name, run_id=run_id or None, blocks=wait
        )
    except DecisionError as e:
        return failed(t("steps.git.push_decision_refused", reason=e), FailureKind.ENVIRONMENT, output="")
    if not wait:
        return failed(t("steps.git.push_held", id=req.id, branch=needs.plan.branch), FailureKind.OUTCOME, output="")
    return {
        "ok": True,
        "needs_approval": True,
        "approval": {"decision_request": req.id, "what": t("steps.git.push_waits", branch=needs.plan.branch)},
        "summary": t("steps.git.push_waits_summary", id=req.id, n=len(needs.paths)),
    }


def _decided_push(decided: DecisionRequest) -> dict:
    """Result of the resumed step: what the `git_push` request's response and effect did."""
    if decided.status is DecisionStatus.APPLIED:
        return {"ok": True, "summary": t("steps.git.push_applied", id=decided.id, result=decided.result or "")}
    if decided.status is DecisionStatus.REJECTED:
        msg = t("steps.git.push_rejected", id=decided.id, note=decided.note or "")
        return failed(msg, FailureKind.OUTCOME, output="")
    msg = t("steps.git.push_not_applied", id=decided.id, status=decided.status, reason=decided.result or "")
    return failed(msg, FailureKind.ENVIRONMENT, output="")


def _resolve_branch(ctx: dict, step: dict) -> str | None:
    """The step's validated branch name, or ``None`` without one."""
    if step.get("branch") and (missing := missing_vars(step["branch"], ctx)):
        # Typically a manual run without trigger variables — name it clearly instead of "illegal characters".
        hint = " ".join(f"--var {name}=…" for name in missing)
        raise ValueError(f"Branch {step['branch']!r}: variable(s) missing: {', '.join(missing)} (manual: {hint})")
    branch = _substitute(step["branch"], ctx) if step.get("branch") else None
    if not branch:
        return None
    validate_branch_name(branch)
    return branch


def _branch_start(base: Path, branch: str, step: dict) -> tuple[str, str | None, bool]:
    """``(default start point, remote branch commit, whether the local branch is stale)`` for ``branch``.

    Start point priority: origin/<branch> (track, remote ref exists) → local branch (tracking disabled or no
    origin remote) → NEW branch: HEAD (the caller applies a loop base). A local-only branch with an origin remote
    is stale (its remote branch was deleted, issue #808): reset it from the base."""
    local_ref = f"refs/heads/{branch}"
    local_exists = _ref_exists(base, local_ref)
    track = step.get("track", True) is not False
    origin_sha = _origin_head(base, branch) if track else None
    stale_local = local_exists and track and origin_sha is None and bool(origin_url(base))
    if origin_sha:
        return _origin_tracking_ref(branch), origin_sha, False
    if local_exists and not stale_local:
        return local_ref, None, False
    return "HEAD", None, stale_local


def _detach_origin(ctx: dict, base: Path, branch: str, origin_sha: str | None, summary_parts: list[str]) -> None:
    """Check out the commit of ``origin/<branch>`` detached for a read-only step."""
    # Read-only checkout (review, scan, probe): the commit of the branch on origin, no local branch. A branch
    # can be checked out in one worktree only, so `-B` fails while another run (e.g. one paused at an approval
    # gate) holds it; a detached HEAD never collides and cannot be committed to or pushed. Origin only: a local
    # branch may carry another run's unpushed commits. The SHA, not the ref: it was read under the fetch's lock,
    # the ref may have moved since.
    if not origin_sha:
        raise ValueError(t("steps.git.detach_needs_existing_branch", branch=branch))
    _git(ctx, base, "checkout", "--detach", origin_sha)
    summary_parts.append(f"detached at origin/{branch} ({origin_sha[:12]})")


def _branch_with_base(
    ctx: dict,
    base: Path,
    step: dict,
    start_point: str,
    checkpoint_sha: str | None,
    recovered: dict[str, str],
    note: str,
    origin_sha: str | None,
) -> tuple[str, str, list[str]]:
    """Apply the step's loop ``base`` to the branch start point: ``(start point, summary note, checkout options)``."""
    if not step.get("base"):
        return start_point, note, []
    if start_point == "HEAD":
        # The base must not become the upstream of the work branch.
        return _fetched_base(ctx, base, str(step["base"])), note, ["--no-track"]
    if checkpoint_sha and not origin_sha:
        # A new branch from the loop's base: the recovered work moves onto it (the engine rebased it onto
        # the worktree's HEAD, which need not be the base).
        rebased, note = _checkpoint_on_base(ctx, base, checkpoint_sha, recovered, str(step["base"]))
        return rebased, note, ["--no-track"]
    return start_point, note, []


def _setup_git_branch(ctx: dict, base: Path, step: dict, summary_parts: list[str]) -> dict | None:
    """Check out/create the step's branch; the failure result if a worktree holds it."""
    branch = _resolve_branch(ctx, step)
    if not branch:
        return None
    start_point, origin_sha, stale_local = _branch_start(base, branch, step)
    # Durable checkpoint (engine-recovered, ADR 0082): the first work-branch checkout consumes it, so a later
    # git step with `branch:` never resets to it again.
    recovered = {} if step.get("detach") else checkpoint.consume(ctx)
    checkpoint_sha, note, restored_snapshot = _checkpoint_start(ctx, base, recovered, origin_sha)
    if checkpoint_sha:
        start_point = checkpoint_sha
    if step.get("detach"):
        _detach_origin(ctx, base, branch, origin_sha, summary_parts)
        return None
    if stale_local and (holder := _worktree_holding(ctx, base, branch)):
        return failed(
            t("steps.git.branch_held_by_worktree", branch=branch, worktree=holder),
            FailureKind.ENVIRONMENT,
            output="",
        )
    start_point, note, options = _branch_with_base(
        ctx, base, step, start_point, checkpoint_sha, recovered, note, origin_sha
    )
    if note:
        summary_parts.append(note)
    _git(ctx, base, "checkout", *options, "-B", branch, start_point)
    if note == CHECKPOINT_SUMMARY and (restored_snapshot or checkpoint.unsnapshot(base)):
        # The checkpoint's snapshot commit becomes uncommitted changes again: only the run's real commits
        # stay on the branch, the commit step commits the rest as usual.
        summary_parts.append(CHECKPOINT_UNCOMMITTED_SUMMARY)
    summary_parts.append(f"branch {branch}")
    return None


def _step_git(ctx: dict, step: dict) -> dict:
    base = Path(ctx["workdir"])
    decided = ctx.get(DECISION_CTX)
    if step.get("push") and isinstance(decided, DecisionRequest):
        # Resumed by the response to its git_push request: fetch/branch/commit ran before the pause, and the push
        # is the request's effect — the step reports it.
        return _decided_push(decided)
    summary_parts = []
    if step.get("fetch"):
        with repo_lock(base):  # shared repo: not parallel to worktree add (issue #460)
            _git_fetch(base)
        summary_parts.append("fetch")
    if (failure := _setup_git_branch(ctx, base, step, summary_parts)) is not None:
        return failure
    commit = step.get("commit")
    if commit:
        for target in commit.get("add", [STAGE_ALL]):
            _git(ctx, base, "add", target)
        leftover = _unstaged_paths(ctx, base)
        if leftover:
            return failed(
                t("steps.git.blocked_change_s_outside_commit", v1=len(leftover), v2=", ".join(leftover[:5])),
                FailureKind.ENVIRONMENT,  # the spec's commit.add does not cover the changes
                output="\n".join(leftover),
            )
        if _nothing_staged(base):
            # Clean tree (idempotent re-run/resume): no-op, no error; a pending merge state is not consumed.
            sandbox.clear_merge_state(base)
            summary_parts.append("commit (no-op: nothing to commit)")
        else:
            _git(ctx, base, "commit", "-m", _substitute(commit["message"], ctx))
            summary_parts.append(COMMIT_SUMMARY)
    if step.get("push"):
        cur = _git(ctx, base, "rev-parse", "--abbrev-ref", "HEAD")
        if cur != DETACHED:
            validate_branch_name(cur)
        try:
            summary_parts.append(push_branch(base, cur))
        except PushRefused as e:  # another branch than the run's, or a protected one
            return failed(str(e), FailureKind.ENVIRONMENT, output="")
        except PushNeedsDecision as needs:
            res = request_push_decision(ctx, needs, wait=True)
            res["summary"] = SUMMARY_SEPARATOR.join([*summary_parts, res["summary"]])
            return res
        except GitPermissionRefused as e:  # host refusal (e.g. missing `workflows` permission)
            return failed(str(e), e.failure, output="")
    return {"ok": True, "summary": SUMMARY_SEPARATOR.join(summary_parts) or t("steps.git.no_op")}
