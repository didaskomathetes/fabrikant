"""Step: git (fetch/branch/commit/push, protected branches).

`commit` on a clean tree is a successful no-op
("nothing to commit") — idempotent re-runs/resumes do not abort.

`branch` reuses an existing work branch: with `track` (default) the remote branch is fetched first, so a
re-triggered run continues the previous attempt even in a fresh clone (issue #323); a tracking ref whose
remote branch is gone is dropped. A new branch starts at `origin/<base>` (fetched first) if `base` is set,
else at the workdir's HEAD (the project branch).

`push` goes, depending on the project (`commit_via`), via `git push` or as
GitHub-signed API commits (`apicommit`).

`commit.add` are git pathspecs relative to the workdir (for monorepos the
project subpath!). Default is `:/` = whole repo. If changes remain after
staging (e.g. `.github/` outside `.`), the step fails instead of
silently discarding them (issue #83 / PR #201).
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from .. import config, netretry
from ..apicommit import push_branch
from ..context import _substitute, missing_vars
from ..failures import GitError, failed
from ..gitauth import origin_url, remote_env
from ..gitenv import hardened_git_env
from ..gitops import _git_fetch, repo_lock, sync_tracking_ref
from ..i18n import t
from ..runmodel import FailureKind
from ..secrets import _redact
from ..validation import validate_branch_name

# Pathspec magic for the repo root — independent of cwd (subpath worktrees).
STAGE_ALL = ":/"


# git subcommands with network access: retry on transient errors (netretry).
_NET_SUBCOMMANDS = frozenset({"fetch", "push", "pull"})
# What git (in the C locale) says about a corrupt ref it skips. Other "ignoring …" warnings are about config.
_CORRUPT_REF_WARNINGS = ("warning: ignoring broken ref ", "warning: ignoring dangling symref ")


def _run_git(base: Path, args: tuple[str, ...], env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    cmd = ["git", "-C", str(base), *args]
    if args and args[0] in _NET_SUBCOMMANDS:
        return netretry.run_git(cmd, timeout=300, env=hardened_git_env(remote_env(base)))
    return subprocess.run(cmd, capture_output=True, text=True, timeout=300, env=hardened_git_env(env))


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


def _step_git(ctx: dict, step: dict) -> dict:
    base = Path(ctx["workdir"])
    summary_parts = []
    if step.get("fetch"):
        with repo_lock(base):  # shared repo: not parallel to worktree add (issue #460)
            _git_fetch(base)
        summary_parts.append("fetch")
    if step.get("branch") and (missing := missing_vars(step["branch"], ctx)):
        # Typically a manual run without trigger variables — name it clearly instead of "illegal characters".
        hint = " ".join(f"--var {name}=…" for name in missing)
        raise ValueError(f"Branch {step['branch']!r}: variable(s) missing: {', '.join(missing)} (manual: {hint})")
    branch = _substitute(step["branch"], ctx) if step.get("branch") else None
    if branch:
        validate_branch_name(branch)
        # Start point priority: origin/<branch> (track, remote ref exists)
        # → local branch (exists) → NEW branch: origin/<base> if given (issue #144), else HEAD.
        start_point = "HEAD"
        if _ref_exists(base, f"refs/heads/{branch}"):
            start_point = f"refs/heads/{branch}"
        origin_sha = _origin_head(base, branch) if step.get("track", True) else None
        if origin_sha:
            start_point = _origin_tracking_ref(branch)
        if step.get("detach"):
            # Read-only checkout (review, scan, probe): the commit of the branch on origin, no local branch. A
            # branch can be checked out in one worktree only, so `-B` fails while another run (e.g. one paused at
            # an approval gate) holds it; a detached HEAD never collides and cannot be committed to or pushed.
            # Origin only: a local branch may carry another run's unpushed commits. The SHA, not the ref: it was
            # read under the fetch's lock, the ref may have moved since.
            if not origin_sha:
                raise ValueError(t("steps.git.detach_needs_existing_branch", branch=branch))
            _git(ctx, base, "checkout", "--detach", origin_sha)
            summary_parts.append(f"detached at origin/{branch} ({origin_sha[:12]})")
        else:
            options: list[str] = []
            if start_point == "HEAD" and step.get("base"):
                start_point = _fetched_base(ctx, base, str(step["base"]))
                options = ["--no-track"]  # the base must not become the upstream of the work branch
            _git(ctx, base, "checkout", *options, "-B", branch, start_point)
            summary_parts.append(f"branch {branch}")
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
            # Clean tree (idempotent re-run/resume): no-op, no error.
            summary_parts.append("commit (no-op: nothing to commit)")
        else:
            _git(ctx, base, "commit", "-m", _substitute(commit["message"], ctx))
            summary_parts.append("commit")
    if step.get("push"):
        protected = step.get("protected") or config.PROTECTED_DEFAULT
        cur = _git(ctx, base, "rev-parse", "--abbrev-ref", "HEAD")
        if cur in protected or cur == "HEAD":
            return failed(t("steps.git.blocked_push_to_protected_branch", cur=cur), FailureKind.ENVIRONMENT, output="")
        validate_branch_name(cur)
        summary_parts.append(push_branch(base, cur, protected=protected))
    return {"ok": True, "summary": ", ".join(summary_parts) or t("steps.git.no_op")}
