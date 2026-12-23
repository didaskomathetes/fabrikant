"""Git worktree and branch lifecycle, repo locking and remote sync (extracted from ``gitops``).

Implements :func:`ensure_worktree`, branch release/drop, repo-wide locking, fetch/push
sync, worktree removal and local exclude helpers. Collaborators that callers patch on
:mod:`fabrikant.gitops` are resolved through that facade at call time.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType

from . import config, netretry
from .failures import GitError, GitPermissionRefused, SetupError, git_permission_refusal
from .filelock import locked
from .gitenv import hardened_git_env
from .i18n import t
from .safepath import path_below


def _g() -> ModuleType:
    """The :mod:`fabrikant.gitops` facade, resolved lazily (tests patch ``gitops.*``)."""
    from . import gitops

    return gitops


DETACHED_HEAD = "HEAD"  # what `rev-parse --abbrev-ref HEAD` prints for a detached worktree
ORIGIN = "origin"  # the remote every worktree fetches from and pushes to
# `ls-remote --exit-code`: 0 = ref found, 2 = no matching ref (anything else is a failure)
LS_REMOTE_OK_CODES = (0, 2)


def tracking_refspec(branch: str) -> str:
    """Refspec that updates `refs/remotes/origin/<branch>` (without it a fetch lands only in FETCH_HEAD)."""
    return f"+refs/heads/{branch}:refs/remotes/origin/{branch}"


# Lock file in the shared git directory (`<git-common-dir>/fabrikant-repo.lock`): applies to the repo
# and all its worktrees, also across process boundaries (server + CLI).
REPO_LOCK_NAME = "fabrikant-repo"


def _git_common_dir(path: Path) -> Path | None:
    """Shared `.git` directory of `path` (repo or one of its worktrees); None outside git."""
    p = subprocess.run(
        ["git", "-C", str(path), "rev-parse", "--path-format=absolute", "--git-common-dir"],
        capture_output=True,
        text=True,
        timeout=30,
        env=hardened_git_env(),
    )
    return Path(p.stdout.strip()) if p.returncode == 0 and p.stdout.strip() else None


@contextlib.contextmanager
def repo_lock(path: Path) -> Iterator[None]:
    """Serializes `fetch` and `worktree add/remove` of a repo (issue #460).

    `worktree add` creates `.git/worktrees/<id>/HEAD` before the checkout exists; a parallel
    `fetch` runs over the HEADs of all worktrees and then aborts with `bad object …/HEAD`.
    Not reentrant (thread lock + flock). Outside git: no lock."""
    common = _git_common_dir(path)
    if common is None:
        yield
        return
    with locked(common / REPO_LOCK_NAME):
        yield


# Timeout of one git network command (fetch, push) on the host.
GIT_NET_TIMEOUT_S = 300


def _git_remote(repo_root: Path, *args: str, ok_codes: tuple[int, ...] = (0,)) -> subprocess.CompletedProcess[str]:
    """``git <args>`` against origin (authenticated as :mod:`fabrikant.gitauth` says); if that fails and origin is an
    https URL on github.com, retry once with the developer token as an HTTP Basic header.

    The retry runs the same command against ``origin``, so the remote-tracking refs are updated and
    ``--force-with-lease`` checks against them as for the plain command (a URL in place of ``origin`` would
    update neither, and git rejects a lease against it as stale). The token is neither in the URL nor in
    argv. An exit code in ``ok_codes`` counts as success; returns that process. Raises
    :class:`~fabrikant.failures.GitError` with redacted output if no attempt succeeds."""
    from .gitauth import github_token_env, origin_url, remote_env  # gitauth → hosting → gitops

    cmd = ["git", "-C", str(repo_root), *args]
    verb = args[0]
    push = verb == "push"  # a push goes to origin's push URL, which may differ from its fetch URL
    p = netretry.run_git(cmd, timeout=GIT_NET_TIMEOUT_S, env=hardened_git_env(remote_env(repo_root, push=push)))
    if p.returncode in ok_codes:
        return p
    token = _g()._gh_token_safe()
    token_env = github_token_env(os.environ, origin_url(repo_root, push=push), token) if token else None
    if token_env is None:
        raise _g()._remote_git_error(verb, "", p)
    p2 = netretry.run_git(cmd, timeout=GIT_NET_TIMEOUT_S, env=hardened_git_env(token_env))
    if p2.returncode not in ok_codes:
        raise _g()._remote_git_error(verb, " (token)", p2)
    return p2


def _remote_git_error(verb: str, suffix: str, p: subprocess.CompletedProcess[str]) -> GitError:
    """Failed remote git command as :class:`GitError`; a missing-permission push refusal names the path and permission."""
    if p.stderr and (refusal := git_permission_refusal(p.stderr)):
        path, permission = refusal
        msg = t("pushpolicy.missing_permission", permission=permission, path=path)
        return GitPermissionRefused(msg, p.stderr)
    return GitError(f"git {verb}{suffix} failed: {_g()._redact(p.stderr.strip())}", p.stderr)


def _git_fetch(repo_root: Path, ref: str | None = None) -> None:
    """fetch origin, authenticated with the GitHub token fallback of :func:`_git_remote`.

    Explicit refspec for ``ref`` — otherwise the fetch lands only in FETCH_HEAD and
    refs/remotes/origin/<ref> stays stale."""
    _g()._git_remote(repo_root, "fetch", ORIGIN, *([_g().tracking_refspec(ref)] if ref else []))


def _git_push(repo_root: Path, branch: str, *, force: bool = False) -> None:
    """push ``branch`` to origin (``--force-with-lease`` with ``force``), authenticated with the GitHub token
    fallback of :func:`_git_remote`."""
    _g()._git_remote(repo_root, "push", *(["--force-with-lease"] if force else []), ORIGIN, branch)


def remote_branch_head(repo_root: Path, branch: str) -> str | None:
    """The commit of `refs/heads/<branch>` on `origin`, asked through `ls-remote`; None if origin does not have it.

    Only git's "no matching ref" exit code means absent; authentication, network and local failures
    raise `GitError`, so a caller never mistakes them for a missing branch."""
    p = _git_remote(
        repo_root, "ls-remote", "--exit-code", "--heads", ORIGIN, f"refs/heads/{branch}", ok_codes=LS_REMOTE_OK_CODES
    )
    if p.returncode != 0:
        return None
    return p.stdout.split()[0] if p.stdout.strip() else ""


def remote_branch_exists(repo_root: Path, branch: str) -> bool:
    """Whether `origin` has `refs/heads/<branch>` (see :func:`remote_branch_head`)."""
    return _g().remote_branch_head(repo_root, branch) is not None


def sync_tracking_ref(repo_root: Path, branch: str) -> bool:
    """Bring `refs/remotes/origin/<branch>` in line with origin; returns whether origin has the branch.

    Present: fetched, so the local ref is current (a fresh clone or worktree may never have fetched it).
    Absent: a stale local ref (e.g. from a branch deleted on merge) is removed, so nothing continues from it.
    Call under :func:`repo_lock` (it fetches)."""
    if _g().remote_branch_exists(repo_root, branch):
        _g()._git_fetch(repo_root, branch)
        return True
    p = subprocess.run(
        ["git", "-C", str(repo_root), "update-ref", "-d", f"refs/remotes/{ORIGIN}/{branch}"],
        capture_output=True,
        text=True,
        timeout=30,
        env=hardened_git_env(),
    )
    if p.returncode != 0:
        raise GitError(f"git update-ref -d failed: {_g()._redact(p.stderr.strip())}", p.stderr)
    return False


def _git_local(repo_root: Path, *args: str) -> None:
    """A local ``git <args>`` in ``repo_root``; raises :class:`~fabrikant.failures.GitError` (redacted) on failure."""
    p = subprocess.run(
        ["git", "-C", str(repo_root), *args], capture_output=True, text=True, timeout=30, env=hardened_git_env()
    )
    if p.returncode != 0:
        raise GitError(f"git {args[0]} failed: {_g()._redact(p.stderr.strip())}", p.stderr)


def repo_toplevel(path: Path) -> Path | None:
    """Top of the checkout (repo or worktree) containing ``path`` (e.g. above a ``repo.subpath``); None outside git."""
    top = _g()._git_out(path, "rev-parse", "--show-toplevel") if path.is_dir() else None
    return Path(top) if top else None


def _branch_at_top(top: Path) -> str:
    ref = _g()._git_out(top, "symbolic-ref", "--quiet", "HEAD")
    if not ref or not ref.startswith("refs/heads/"):
        return ""
    return ref.removeprefix("refs/heads/")


def worktree_branch(workdir: Path) -> str:
    """The local branch ``workdir`` has checked out (``""`` if detached or not a git checkout)."""
    top = _g().repo_toplevel(workdir)
    return _branch_at_top(top) if top is not None else ""


def release_worktree_branch(workdir: Path, *, branch: str | None = None) -> str:
    """Release the local branch a run worktree holds: detach HEAD at the same commit (working tree unchanged).

    A branch can be checked out in one worktree only. A paused run keeps its worktree, so detaching on pause frees
    the branch for another run; the saved pause workspace records the branch for the resume to re-attach (issue #709).
    ``branch`` may carry an already-read branch name to avoid reading HEAD twice. Returns the released branch name
    (``""`` if ``workdir`` is not a git checkout or already detached)."""
    top = _g().repo_toplevel(workdir)
    if top is None:
        return ""
    if branch is None:
        branch = _g()._branch_at_top(top)
    if not branch:
        return ""
    with _g().repo_lock(top):  # shared repo: not parallel to worktree add/fetch (issue #460)
        _g()._git_local(top, "checkout", "--quiet", "--detach")
    return branch


def drop_merged_branch(repo_root: Path, branch: str) -> None:
    """Remove the local traces of a work branch deleted on origin after its merge (issue #558).

    Prunes `origin/<branch>` (:func:`sync_tracking_ref`) and deletes the shared repo's `refs/heads/<branch>`: the git
    step continues an existing local branch when origin has none (issue #323), so a leftover local ref would make the
    next feed build on the merged branch's stale base. A checkout of the branch in ``repo_root`` itself is detached
    first (the working tree stays as it is); a checkout in another worktree makes the deletion fail. Nothing is
    removed while origin still has the branch. Without an `origin` remote: no-op."""
    from .gitauth import origin_url  # gitauth → hosting → gitops

    if not origin_url(repo_root):
        return
    with _g().repo_lock(repo_root):  # shared repo: not parallel to worktree add (issue #460)
        if _g().sync_tracking_ref(repo_root, branch):
            return
        local = f"refs/heads/{branch}"
        if _g()._git_out(repo_root, "rev-parse", "--verify", "--quiet", local) is None:
            return
        if _g()._git_out(repo_root, "symbolic-ref", "--quiet", "HEAD") == local:
            _g()._git_local(repo_root, "checkout", "--detach")
        _g()._git_local(repo_root, "branch", "-D", branch)


def worktree_roots() -> list[Path]:
    """Worktree roots: current first, then the legacy root in the repo (ADR 0047, addendum)."""
    roots = [config.WORKTREES_DIR]
    if config.LEGACY_WORKTREES_DIR.resolve() != config.WORKTREES_DIR.resolve():
        roots.append(config.LEGACY_WORKTREES_DIR)
    return roots


def run_worktree_path(project: str, run_id: str) -> Path:
    """Worktree path of a run: `<WORKTREES_DIR>/<project>/<run_id>` (ADR 0028).

    An already existing worktree under the legacy root wins: a run paused before the move
    resumes there instead of starting over with an empty checkout.
    Only a real worktree (`.git` file) counts — an empty/orphaned
    legacy folder (e.g. after a crashed `worktree add`) must not
    shadow the new root, otherwise `ensure_worktree` would continue in an empty directory."""
    for root in _g().worktree_roots()[1:]:
        legacy = path_below(root, project, run_id)
        if (legacy / ".git").exists():
            return legacy
    return path_below(config.WORKTREES_DIR, project, run_id)


def ensure_worktree(spec: dict, run_id: str) -> Path:
    """Returns the run's worktree (base incl. `subpath`).

    Every run has its own worktree, detached at origin/<branch> (ADR 0028).
    If it already exists (resume after approval), the existing state stays untouched —
    no fetch/reset, pre-approval work must not be destroyed."""
    repo = spec.get("repo")
    if not repo:
        return Path(spec["root"])
    branch = repo["branch"]
    wt = _g().run_worktree_path(spec["name"], run_id)
    repo_root = Path(spec["root"])
    if not wt.is_dir():
        wt.parent.mkdir(parents=True, exist_ok=True)
        # detached: never collides with the main checkout (e.g. main),
        # tests need no branch, only the state of origin/<branch>
        with _g().repo_lock(repo_root):  # fetch + add atomic against parallel runs of the same repo
            _g()._git_fetch(repo_root, branch)
            p = subprocess.run(
                ["git", "-C", str(repo_root), "worktree", "add", "--detach", str(wt), f"origin/{branch}"],
                capture_output=True,
                text=True,
                timeout=300,
                env=hardened_git_env(),
            )
        if p.returncode != 0:
            output = p.stderr.strip() or p.stdout.strip()
            raise GitError(f"worktree add failed: {_g()._redact(output)}", output)
    sub = repo.get("subpath")
    base = wt / sub if sub else wt
    if not base.is_dir():
        raise SetupError(t("gitops.subpath_does_not_exist_in", sub=sub, wt=wt))
    _g().exclude_harness_dirs_locally(wt)
    return base


def remove_worktree(repo_root: Path, wt: Path) -> bool:
    """Removes a worktree: `git worktree remove`, otherwise rmtree + prune.

    Returns whether the directory is gone afterwards. Subprocess errors
    (timeout, git missing, nonzero exit) are not swallowed. Runs under `repo_lock`
    (serializes `worktree remove` against parallel `fetch`/`worktree add`, issue #460).
    The lease file is removed even on errors — also an expired, foreign or
    corrupt one — provided it did not change in the meantime (otherwise it was
    renewed/taken over and stays)."""
    snapshot = _g()._read_lease_text(wt)
    try:
        if not wt.exists():
            return True
        with _g().repo_lock(repo_root):
            p = subprocess.run(
                ["git", "-C", str(repo_root), "worktree", "remove", "--force", str(wt)],
                capture_output=True,
                text=True,
                timeout=120,
                env=hardened_git_env(),
            )
            if p.returncode != 0:
                shutil.rmtree(wt, ignore_errors=True)
                prune = subprocess.run(
                    ["git", "-C", str(repo_root), "worktree", "prune"],
                    capture_output=True,
                    text=True,
                    timeout=120,
                    env=hardened_git_env(),
                )
                if prune.returncode != 0:
                    raise subprocess.CalledProcessError(
                        prune.returncode,
                        prune.args,
                        output=prune.stdout,
                        stderr=prune.stderr,
                    )
                raise subprocess.CalledProcessError(p.returncode, p.args, output=p.stdout, stderr=p.stderr)
        return not wt.exists()
    finally:
        if snapshot is not None and _g()._read_lease_text(wt) == snapshot:
            _g().lease_path(wt).unlink(missing_ok=True)


def cleanup_run_worktree(project: str, run_id: str) -> bool:
    """Cleans up the worktree of a finished run; True if it is gone afterwards.

    Unknown project, spec without `repo:` or missing worktree = no-op (True)."""
    from .specs import load_projects

    spec = load_projects().get(project)
    if spec and not spec.get("_error") and spec.get("repo"):
        return _g().remove_worktree(Path(spec["root"]), _g().run_worktree_path(project, run_id))
    return True


def _worktree_sync_check(base: Path, configured_branch: str) -> dict:
    """Branch/head info for logs & reports.

    Two separate calls: `--abbrev-ref` applies globally to all refs, so
    `rev-parse --abbrev-ref HEAD HEAD` would return the branch name for BOTH
    (instead of branch + commit SHA). Run worktrees are detached (ADR 0028), so
    `HEAD` is reported as `configured_branch` (the project's `repo.branch`)."""
    branch = _g()._git_out(base, "rev-parse", "--abbrev-ref", "HEAD") or ""
    head = _g()._git_out(base, "rev-parse", "HEAD") or ""
    if branch == DETACHED_HEAD:
        branch = configured_branch
    return {"branch": branch or "?", "head": head or "?"}


def _git_out(workdir: Path, *args: str) -> str | None:
    p = subprocess.run(
        ["git", "-C", str(workdir), *args], capture_output=True, text=True, timeout=30, env=hardened_git_env()
    )
    return p.stdout.strip() if p.returncode == 0 else None


HARNESS_EXCLUDES = (config.HARNESS_DIR, config.HARNESS_PRIVATE_DIR)


def exclude_dirs_locally(workdir: Path, dirnames: tuple[str, ...]) -> None:
    """Locally git-ignore `<dirname>/` entries at ``workdir`` (`info/exclude`; no-op outside git).

    Anchored to the workdir path in the repo (`/<prefix><dirname>/`) so same-named
    project directories (e.g. Terraform `state/`) are not silently ignored."""
    exclude, prefix = (
        _g()._git_out(workdir, "rev-parse", "--git-path", "info/exclude"),
        _g()._git_out(workdir, "rev-parse", "--show-prefix"),
    )
    if exclude is None or prefix is None:
        return
    path = Path(exclude) if Path(exclude).is_absolute() else workdir / exclude
    lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
    existing = set(lines)
    missing = [f"/{prefix}{name}/" for name in dirnames if f"/{prefix}{name}/" not in existing]
    if not missing:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(("\n" if lines and lines[-1] else "") + "".join(f"{pattern}\n" for pattern in missing))


def exclude_dir_locally(workdir: Path, dirname: str) -> None:
    """Locally git-ignore the workdir's `<dirname>/` (`info/exclude`; no-op outside git)."""
    exclude_dirs_locally(workdir, (dirname,))


def exclude_harness_dirs_locally(workdir: Path) -> None:
    """Locally git-ignore `.fabrikant-session/` and `.fabrikant-harness/`, anchored at the repository root.

    Accepts a repository sub-path (e.g. a run worktree's `repo.subpath`); the harness directories
    always live at the worktree/repository root. No-op outside git."""
    root = _g().repo_toplevel(workdir)
    if root is not None:
        exclude_dirs_locally(root, HARNESS_EXCLUDES)
