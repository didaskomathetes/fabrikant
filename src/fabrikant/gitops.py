"""Git worktrees + GitHub API + generic HTTP POST (fetch, worktree, token, REST)."""

from __future__ import annotations

import contextlib
import json
import logging
import math
import os
import re
import shlex
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TypeGuard, cast

from . import config, httpsafe, netretry
from .failures import GitError, GitPermissionRefused, SetupError, git_permission_refusal
from .filelock import locked
from .gitenv import hardened_git_env
from .i18n import t
from .safepath import path_below
from .secrets import _redact

# Dual identity (ADR 0010): "dev" = builder app (creates/merges PRs),
# "reviewer" = reviewer app (approves PRs). GitHub forbids self-approval —
# so the roles must always be different identities.
DEFAULT_ENV_FILE = config.DEFAULT_ENV_FILE
GH_TOKEN_ENV = {"dev": "GITHUB_TOKEN", "reviewer": "GITHUB_REVIEWER_TOKEN"}
GITHUB_API = "https://api.github.com"
GH_CLI_TOKEN_VAR = "GH_TOKEN"  # `gh` prefers GH_TOKEN over GITHUB_TOKEN  # nosec B105 # env var name, not a secret
ENV_FILE_VAR = "FABRIKANT_ENV_FILE"
# Set by `github_env`: the identity of the agent env, so an isolated runtime can keep the token fresh (#573).
GH_IDENTITY_VAR = "FABRIKANT_GH_IDENTITY"
# Project token file for subprocesses: marks FABRIKANT_ENV_FILE as a project override so that
# fabrikant code in the subprocess (`fabrikant.push`, relay CLI) ignores inherited global token env values.
PROJECT_ENV_FILE_VAR = "FABRIKANT_PROJECT_ENV_FILE"
COMMIT_VIA_VAR = "FABRIKANT_COMMIT_VIA"
# GitHub-specific spec fields (project level): token file only for this project (other
# installation/org, PAT as reviewer) and commit path (`api` = commits signed by GitHub, see
# `apicommit`). Implementation detail of the GitHub integration: belongs with the provider ports
# (PR #437) in the GitHub adapter's config.
SPEC_ENV_FILE_KEY = "github_env_file"
SPEC_COMMIT_VIA_KEY = "commit_via"
COMMIT_VIA_GIT = "git"
COMMIT_VIA_API = "api"
COMMIT_VIA_MODES = (COMMIT_VIA_GIT, COMMIT_VIA_API)
DETACHED_HEAD = "HEAD"  # what `rev-parse --abbrev-ref HEAD` prints for a detached worktree
ORIGIN = "origin"  # the remote every worktree fetches from and pushes to
# `ls-remote --exit-code`: 0 = ref found, 2 = no matching ref (anything else is a failure)
LS_REMOTE_OK_CODES = (0, 2)
_logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ProjectGitHub:
    """GitHub-specific settings of a project that apply to all steps of a run."""

    env_file: Path | None = None
    commit_via: str | None = None

    @classmethod
    def from_spec(cls, spec: dict | None) -> ProjectGitHub:
        spec = spec or {}
        raw = spec.get(SPEC_ENV_FILE_KEY)
        env_file = Path(os.path.expandvars(str(raw))).expanduser() if raw else None
        return cls(env_file=env_file, commit_via=spec.get(SPEC_COMMIT_VIA_KEY) or None)

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> ProjectGitHub:
        """Counterpart to :meth:`env`: settings a run has handed down to its subprocess."""
        environ = os.environ if environ is None else environ
        raw = environ.get(PROJECT_ENV_FILE_VAR, "").strip()
        return cls(env_file=Path(raw) if raw else None, commit_via=environ.get(COMMIT_VIA_VAR, "").strip() or None)

    def env(self) -> dict[str, str]:
        """Env addition for subprocesses (shell steps, agent, relay CLI)."""
        env = {ENV_FILE_VAR: str(self.env_file), PROJECT_ENV_FILE_VAR: str(self.env_file)} if self.env_file else {}
        if self.commit_via:
            env[COMMIT_VIA_VAR] = self.commit_via
        return env


_project: ContextVar[ProjectGitHub | None] = ContextVar("fabrikant_project_github", default=None)


def _current() -> ProjectGitHub:
    """Active context (`project_github`), otherwise the env inherited from the run (subprocess)."""
    return _project.get() or ProjectGitHub.from_env()


@contextmanager
def project_github(spec: dict | None) -> Iterator[None]:
    """Activate the spec's GitHub settings (`github_env_file`, `commit_via`) within the block.

    Applies per thread/context: runs, trigger polls and subprocesses started from them
    (`subprocess_env`) of a project see only its identities and commit path."""
    token = _project.set(ProjectGitHub.from_spec(spec))
    try:
        yield
    finally:
        _project.reset(token)


def token_env_file() -> Path:
    """Current token file: project override → FABRIKANT_ENV_FILE → default."""
    return _current().env_file or Path(os.environ.get(ENV_FILE_VAR, DEFAULT_ENV_FILE))


def commit_via() -> str:
    """Commit path: project (`commit_via`) → env FABRIKANT_COMMIT_VIA (subprocesses) → `git`."""
    return _current().commit_via or os.environ.get(COMMIT_VIA_VAR, "").strip() or COMMIT_VIA_GIT


def subprocess_env() -> dict[str, str]:
    """Env addition for subprocesses so they use the same token file and the same commit path."""
    return _current().env()


def cleared_tokens() -> dict[str, str]:
    """All GitHub token variables empty — subprocess without GitHub identity (`gh` ignores empty values)."""
    return dict.fromkeys((GH_CLI_TOKEN_VAR, *GH_TOKEN_ENV.values()), "")


def token_overrides() -> dict[str, str]:
    """Token variables a subprocess with a project token file gets (empty value: remove/clear).

    Empty without `github_env_file`. Otherwise: GH_TOKEN/GITHUB_TOKEN = the project's builder token, the rest
    (GITHUB_REVIEWER_TOKEN) empty — inherited global values belong to a different identity."""
    if not _current().env_file:
        return {}
    overrides = cleared_tokens()
    dev = _gh_token_safe("dev")
    if dev:
        overrides[GH_CLI_TOKEN_VAR] = overrides[GH_TOKEN_ENV["dev"]] = dev
    else:
        _logger.warning("%s", t("gitops.fabrikant_warning_missing_in", v1=GH_TOKEN_ENV["dev"], v2=token_env_file()))
    return overrides


def process_env(base: Mapping[str, str] | None = None) -> dict[str, str]:
    """Complete env for a run's subprocess: `base` (default `os.environ`) + project.

    With a project token file, inherited token variables are replaced: GH_TOKEN/GITHUB_TOKEN by
    the project's builder token (for `gh` and scripts), GITHUB_REVIEWER_TOKEN is dropped
    (fabrikant then reads it from the file) — global values belong to a different identity."""
    env = dict(os.environ if base is None else base)
    for key, value in token_overrides().items():
        if value:
            env[key] = value
        else:
            env.pop(key, None)
    env.update(_current().env())
    return env


def _gh_token_safe(role: str = "dev") -> str:
    """Token for a GitHub identity (fresh per call: env → token file).

    The file is re-read on EVERY call so the external gh-token-refresh
    (1h installation token) takes effect without a restart. With a project override (`project_github`)
    only its file counts: global GITHUB_TOKEN env values belong to a different identity."""
    env_key = GH_TOKEN_ENV.get(role)
    if env_key is None:
        raise ValueError(f"unknown GitHub role: {role!r} (allowed: {list(GH_TOKEN_ENV)})")
    tok = "" if _current().env_file else os.environ.get(env_key, "").strip()
    if tok:
        return tok
    return token_from_env_file(token_env_file(), env_key)


def _env_file_value(env_file: Path, key: str) -> str:
    """The value of ``key`` in an env file; empty if the file or the key is missing."""
    if env_file.is_file():
        for line in env_file.read_text().splitlines():
            m = re.match(rf'^{re.escape(key)}=["\']?([^"\']+)', line)
            if m:
                return m.group(1)
    return ""


def token_from_env_file(env_file: Path, env_key: str) -> str:
    """The value of ``env_key`` in the token file ``env_file``; empty if the file or the key is missing."""
    return _env_file_value(env_file, env_key)


# Safety margin before a sandbox step starts: a token this close to expiry would otherwise fail mid-run (#534).
TOKEN_EXPIRY_MARGIN_S = 300.0
# GitHub App installation tokens (`ghs_…`) live one hour from minting. Without `<KEY>_EXPIRES_AT` metadata (older
# refresher versions) the token file's mtime gives the latest possible expiry: every write to the file bumps it, also
# one of another role's token, so it can prove a token stale but never fresh.
_INSTALLATION_TOKEN_LIFETIME_S = 3600.0


def parse_token_expiry(value: object) -> float | None:
    """Token expiry metadata → UTC epoch seconds; ISO-8601 (``Z``, offset or naive UTC) and epoch numbers."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) if math.isfinite(value) else None
    text = str(value).strip()
    if not text:
        return None
    try:
        number = float(text)
    except ValueError:
        pass
    else:
        return number if math.isfinite(number) else None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.timestamp()


def token_expiry_from_env_file(env_file: Path, env_key: str, token: str) -> float | None:
    """Expiry of a file-sourced token: its own ``<KEY>_EXPIRES_AT``, else for ``ghs_`` tokens the latest possible
    one (file mtime + 1h)."""
    explicit = parse_token_expiry(_env_file_value(env_file, f"{env_key}_EXPIRES_AT"))
    if explicit is not None:
        return explicit
    if token.startswith("ghs_") and env_file.is_file():
        try:
            return env_file.stat().st_mtime + _INSTALLATION_TOKEN_LIFETIME_S
        except OSError:
            return None
    return None


def _token_and_expiry(role: str = "dev") -> tuple[str, float | None]:
    """Token and its expiry, following the same precedence as :func:`_gh_token_safe`."""
    env_key = GH_TOKEN_ENV.get(role)
    if env_key is None:
        raise ValueError(f"unknown GitHub role: {role!r} (allowed: {list(GH_TOKEN_ENV)})")
    project = _current().env_file
    env_tok = "" if project else os.environ.get(env_key, "").strip()
    if env_tok:
        expiry = parse_token_expiry(os.environ.get(f"{env_key}_EXPIRES_AT"))
        if expiry is None:
            file = token_env_file()
            if token_from_env_file(file, env_key) == env_tok:
                expiry = token_expiry_from_env_file(file, env_key, env_tok)
        return env_tok, expiry
    file = token_env_file()
    tok = token_from_env_file(file, env_key)
    if not tok:
        return "", None
    return tok, token_expiry_from_env_file(file, env_key, tok)


def token_expiry(role: str = "dev") -> float | None:
    """Expiry (UTC epoch seconds) of the role's current token, or ``None`` when unknown."""
    return _token_and_expiry(role)[1]


def token_expiry_problem(
    role: str = "dev",
    *,
    timeout_s: float = 0.0,
    margin_s: float = TOKEN_EXPIRY_MARGIN_S,
    now: float | None = None,
) -> str | None:
    """Why a sandbox step of ``timeout_s`` must not start with this role's token, or ``None`` if fresh/unknown.

    The token must outlive the step by ``margin_s``, so finished work never meets an expired one (#534). A token the
    token file carries only needs the margin: the sandbox runtimes deliver its rotations while the step runs (#573),
    and a 1h installation token could never cover a longer step."""
    tok, expiry = _token_and_expiry(role)
    if not tok or expiry is None:
        return None
    remaining = expiry - (time.time() if now is None else now)
    refreshed_in_step = bool(token_from_env_file(token_env_file(), GH_TOKEN_ENV[role]))
    if remaining > margin_s + (0.0 if refreshed_in_step else timeout_s):
        return None
    seconds = int(max(0.0, math.ceil(remaining)))
    return t("gitops.github_token_expiring", role=role, seconds=seconds)


def token_source(env: Mapping[str, str]) -> tuple[str, str]:
    """Where a fresh token of ``env``'s identity (`GH_IDENTITY_VAR`) is read: (token file, key); empty without one.

    The token file carried by the env mapping (``PROJECT_ENV_FILE_VAR``/``ENV_FILE_VAR``) wins over the ambient
    context: a runtime may be called outside the project's ``project_github`` block and must still read the
    project's ``github_env_file``, not the global default."""
    env_key = GH_TOKEN_ENV.get(env.get(GH_IDENTITY_VAR, ""))
    if not env_key:
        return "", ""
    raw = env.get(PROJECT_ENV_FILE_VAR, "").strip() or env.get(ENV_FILE_VAR, "").strip()
    return (str(Path(raw)) if raw else str(token_env_file()), env_key)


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
    token = _gh_token_safe()
    token_env = github_token_env(os.environ, origin_url(repo_root, push=push), token) if token else None
    if token_env is None:
        raise _remote_git_error(verb, "", p)
    p2 = netretry.run_git(cmd, timeout=GIT_NET_TIMEOUT_S, env=hardened_git_env(token_env))
    if p2.returncode not in ok_codes:
        raise _remote_git_error(verb, " (token)", p2)
    return p2


def _remote_git_error(verb: str, suffix: str, p: subprocess.CompletedProcess[str]) -> GitError:
    """Failed remote git command as :class:`GitError`; a missing-permission push refusal names the path and permission."""
    if p.stderr and (refusal := git_permission_refusal(p.stderr)):
        path, permission = refusal
        msg = t("pushpolicy.missing_permission", permission=permission, path=path)
        return GitPermissionRefused(msg, p.stderr)
    return GitError(f"git {verb}{suffix} failed: {_redact(p.stderr.strip())}", p.stderr)


def _git_fetch(repo_root: Path, ref: str | None = None) -> None:
    """fetch origin, authenticated with the GitHub token fallback of :func:`_git_remote`.

    Explicit refspec for ``ref`` — otherwise the fetch lands only in FETCH_HEAD and
    refs/remotes/origin/<ref> stays stale."""
    _git_remote(repo_root, "fetch", ORIGIN, *([tracking_refspec(ref)] if ref else []))


def _git_push(repo_root: Path, branch: str, *, force: bool = False) -> None:
    """push ``branch`` to origin (``--force-with-lease`` with ``force``), authenticated with the GitHub token
    fallback of :func:`_git_remote`."""
    _git_remote(repo_root, "push", *(["--force-with-lease"] if force else []), ORIGIN, branch)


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
    return remote_branch_head(repo_root, branch) is not None


def sync_tracking_ref(repo_root: Path, branch: str) -> bool:
    """Bring `refs/remotes/origin/<branch>` in line with origin; returns whether origin has the branch.

    Present: fetched, so the local ref is current (a fresh clone or worktree may never have fetched it).
    Absent: a stale local ref (e.g. from a branch deleted on merge) is removed, so nothing continues from it.
    Call under :func:`repo_lock` (it fetches)."""
    if remote_branch_exists(repo_root, branch):
        _git_fetch(repo_root, branch)
        return True
    p = subprocess.run(
        ["git", "-C", str(repo_root), "update-ref", "-d", f"refs/remotes/{ORIGIN}/{branch}"],
        capture_output=True,
        text=True,
        timeout=30,
        env=hardened_git_env(),
    )
    if p.returncode != 0:
        raise GitError(f"git update-ref -d failed: {_redact(p.stderr.strip())}", p.stderr)
    return False


def _git_local(repo_root: Path, *args: str) -> None:
    """A local ``git <args>`` in ``repo_root``; raises :class:`~fabrikant.failures.GitError` (redacted) on failure."""
    p = subprocess.run(
        ["git", "-C", str(repo_root), *args], capture_output=True, text=True, timeout=30, env=hardened_git_env()
    )
    if p.returncode != 0:
        raise GitError(f"git {args[0]} failed: {_redact(p.stderr.strip())}", p.stderr)


def repo_toplevel(path: Path) -> Path | None:
    """Top of the checkout (repo or worktree) containing ``path`` (e.g. above a ``repo.subpath``); None outside git."""
    top = _git_out(path, "rev-parse", "--show-toplevel") if path.is_dir() else None
    return Path(top) if top else None


def _branch_at_top(top: Path) -> str:
    ref = _git_out(top, "symbolic-ref", "--quiet", "HEAD")
    if not ref or not ref.startswith("refs/heads/"):
        return ""
    return ref.removeprefix("refs/heads/")


def worktree_branch(workdir: Path) -> str:
    """The local branch ``workdir`` has checked out (``""`` if detached or not a git checkout)."""
    top = repo_toplevel(workdir)
    return _branch_at_top(top) if top is not None else ""


def release_worktree_branch(workdir: Path, *, branch: str | None = None) -> str:
    """Release the local branch a run worktree holds: detach HEAD at the same commit (working tree unchanged).

    A branch can be checked out in one worktree only. A paused run keeps its worktree, so detaching on pause frees
    the branch for another run; the saved pause workspace records the branch for the resume to re-attach (issue #709).
    ``branch`` may carry an already-read branch name to avoid reading HEAD twice. Returns the released branch name
    (``""`` if ``workdir`` is not a git checkout or already detached)."""
    top = repo_toplevel(workdir)
    if top is None:
        return ""
    if branch is None:
        branch = _branch_at_top(top)
    if not branch:
        return ""
    with repo_lock(top):  # shared repo: not parallel to worktree add/fetch (issue #460)
        _git_local(top, "checkout", "--quiet", "--detach")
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
    with repo_lock(repo_root):  # shared repo: not parallel to worktree add (issue #460)
        if sync_tracking_ref(repo_root, branch):
            return
        local = f"refs/heads/{branch}"
        if _git_out(repo_root, "rev-parse", "--verify", "--quiet", local) is None:
            return
        if _git_out(repo_root, "symbolic-ref", "--quiet", "HEAD") == local:
            _git_local(repo_root, "checkout", "--detach")
        _git_local(repo_root, "branch", "-D", branch)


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
    for root in worktree_roots()[1:]:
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
    wt = run_worktree_path(spec["name"], run_id)
    repo_root = Path(spec["root"])
    if not wt.is_dir():
        wt.parent.mkdir(parents=True, exist_ok=True)
        # detached: never collides with the main checkout (e.g. main),
        # tests need no branch, only the state of origin/<branch>
        with repo_lock(repo_root):  # fetch + add atomic against parallel runs of the same repo
            _git_fetch(repo_root, branch)
            p = subprocess.run(
                ["git", "-C", str(repo_root), "worktree", "add", "--detach", str(wt), f"origin/{branch}"],
                capture_output=True,
                text=True,
                timeout=300,
                env=hardened_git_env(),
            )
        if p.returncode != 0:
            output = p.stderr.strip() or p.stdout.strip()
            raise GitError(f"worktree add failed: {_redact(output)}", output)
    sub = repo.get("subpath")
    base = wt / sub if sub else wt
    if not base.is_dir():
        raise SetupError(t("gitops.subpath_does_not_exist_in", sub=sub, wt=wt))
    exclude_harness_dirs_locally(wt)
    return base


def lease_path(wt: Path) -> Path:
    """Lease file of a run worktree: sibling file `<run_id>.lease` (not in the git tree)."""
    return wt.parent / f"{wt.name}{config.WORKTREE_LEASE_SUFFIX}"


def lease_lock(wt: Path) -> contextlib.AbstractContextManager[None]:
    """Project-wide lock (`<project>.lock`) around lease writing/removal and cleanup check.

    Makes "check lease → claim (remove lease)" atomic with respect to creating/renewing a
    lease. The removal of the worktree itself runs outside (under `repo_lock`) so
    this lock is never held across the `repo_lock` acquisition (ADR 0028).
    Host-local (flock); multiple hosts/instances: issue #86, design in ADR 0084. Not reentrant."""
    return locked(wt.parent)


@dataclass(frozen=True)
class LeaseInfo:
    """Contents of a lease file (ADR 0028): owner PID, last heartbeat, ownership token."""

    pid: int
    heartbeat: float
    token: str = ""

    @classmethod
    def parse(cls, raw: str) -> LeaseInfo | None:
        """Validated lease from JSON; None on corrupt content (not an object, PID ≤ 0,
        heartbeat not finite/≤ 0, wrong types) — a corrupt lease never protects."""
        try:
            data = json.loads(raw)
        except ValueError:
            return None
        if not isinstance(data, dict):
            return None
        pid, heartbeat, token = data.get("pid"), data.get("heartbeat"), data.get("token", "")
        if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
            return None
        if not _is_number(heartbeat) or not math.isfinite(heartbeat) or heartbeat <= 0:
            return None
        if not isinstance(token, str):
            return None
        return cls(pid, float(heartbeat), token)

    def to_json(self) -> str:
        return json.dumps({"pid": self.pid, "heartbeat": self.heartbeat, "token": self.token})

    def is_fresh(self, now: float) -> bool:
        """Heartbeat is at most `WORKTREE_LEASE_TIMEOUT_S` away from `now`.

        Symmetric: a heartbeat slightly in the future (clock set back, NTP)
        counts as fresh; one far in the future is corrupt and does not protect."""
        return math.isfinite(now) and abs(now - self.heartbeat) <= config.WORKTREE_LEASE_TIMEOUT_S


def _is_number(value: object) -> TypeGuard[int | float]:
    """int/float, but not bool (JSON `true` is an int in Python)."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _read_lease_text(wt: Path) -> str | None:
    try:
        return lease_path(wt).read_text(encoding="utf-8")
    except OSError:
        return None


def read_lease(wt: Path) -> LeaseInfo | None:
    """Lease of the worktree; None if missing or corrupt."""
    raw = _read_lease_text(wt)
    return None if raw is None else LeaseInfo.parse(raw)


def write_lease(wt: Path, token: str | None = None) -> str:
    """Writes/renews the worktree's lease (PID + heartbeat) atomically (ADR 0028)."""
    path = lease_path(wt)
    path.parent.mkdir(parents=True, exist_ok=True)
    lease = LeaseInfo(os.getpid(), time.time(), token or uuid.uuid4().hex)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(lease.to_json(), encoding="utf-8")
    tmp.replace(path)
    return lease.token


def release_lease(wt: Path, token: str | None = None) -> None:
    """Removes the own lease: with `token` only on the same ownership token, otherwise only on own PID."""
    lease = read_lease(wt)
    if lease is None:
        return
    owned = lease.token == token if token is not None else lease.pid == os.getpid()
    if owned:
        lease_path(wt).unlink(missing_ok=True)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # Process exists, but belongs to another user only
    return True


def lease_held_by_other(wt: Path, now: float | None = None) -> bool:
    """True if *another* live process holds the worktree via a fresh lease.

    Missing/corrupt lease, own PID, dead PID or expired heartbeat = not held."""
    lease = read_lease(wt)
    if lease is None or lease.pid == os.getpid():
        return False
    if not lease.is_fresh(time.time() if now is None else now):
        return False
    return _pid_alive(lease.pid)


class LeaseHeldError(RuntimeError):
    """`HeartbeatLease.start(exclusive=True)`: another live process already holds the lease."""


# In-process registries of active `HeartbeatLease` tokens per anchor path, so a resume can wait for a pausing
# run to finish releasing its worktree branch before it restores and re-attaches the same worktree (#709).
_active_leases: dict[str, set[str]] = {}
_active_leases_cond = threading.Condition()


def _lease_key(wt: Path) -> str:
    return str(Path(wt).absolute())


def _register_active_lease(wt: Path, token: str) -> None:
    with _active_leases_cond:
        _active_leases.setdefault(_lease_key(wt), set()).add(token)


def _unregister_active_lease(wt: Path, token: str) -> None:
    key = _lease_key(wt)
    with _active_leases_cond:
        tokens = _active_leases.get(key)
        if tokens is not None:
            tokens.discard(token)
            if not tokens:
                _active_leases.pop(key, None)
        _active_leases_cond.notify_all()


def wait_for_lease_release(wt: Path, timeout: float | None = None) -> bool:
    """Wait until no `HeartbeatLease` in this process holds ``wt`` (``timeout`` None: no limit).

    A pause writes ``needs_approval`` before it releases the branch and the worktree lease; a resume in the same
    process must wait for that transition instead of racing its branch release (#709)."""
    key = _lease_key(wt)
    with _active_leases_cond:
        return _active_leases_cond.wait_for(lambda: not _active_leases.get(key), timeout)


class HeartbeatLease:
    """Holds a lease file next to ``anchor`` via heartbeat thread until `release()` (ADR 0028).

    Used for run worktrees (call `start()` before creating the worktree: that way a foreign
    cleanup never sees a run's worktree without a lease) and for run liveness
    (:mod:`fabrikant.run_lease`). All write accesses run under `lease_lock`."""

    def __init__(self, wt: Path):
        self._wt = wt
        self._token = uuid.uuid4().hex
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._beat, daemon=True, name=f"fabrikant-lease-{wt.name}")

    def start(self, *, exclusive: bool = False) -> None:
        """Writes the lease and starts the heartbeat.

        exclusive: raise :class:`LeaseHeldError` instead of taking over a lease another live
        process holds (check and write are atomic under `lease_lock`). Otherwise the loser
        would overwrite the owner's lease and remove it on release, leaving the owner without one."""
        with lease_lock(self._wt):
            if exclusive and lease_held_by_other(self._wt):
                raise LeaseHeldError(t("gitops.lease_held_by_other", path=lease_path(self._wt)))
            write_lease(self._wt, self._token)
        _register_active_lease(self._wt, self._token)
        try:
            self._thread.start()
        except BaseException:
            _unregister_active_lease(self._wt, self._token)
            raise

    def _renew(self) -> bool:
        """Renews the lease as long as it belongs to us; False if it was removed or taken over.

        A corrupt (existing, unreadable) lease belongs to nobody and is overwritten."""
        with lease_lock(self._wt):
            lease = read_lease(self._wt)
            lost = lease.token != self._token if lease is not None else not lease_path(self._wt).exists()
            if lost:
                return False
            write_lease(self._wt, self._token)
        return True

    def _beat(self) -> None:
        while not self._stop.wait(config.WORKTREE_LEASE_HEARTBEAT_S):
            # Ignore write errors: the next tick tries again, expiry after timeout is the fallback
            with contextlib.suppress(OSError, TypeError):
                if not self._renew():
                    return  # lost (expired and cleaned up): do not recreate

    def release(self) -> None:
        """Stops the heartbeat and removes the lease file (idempotent)."""
        self._stop.set()
        if self._thread.is_alive():
            # Wait in case a file-system access is still running; otherwise
            # the heartbeat could write the lease again after removal.
            self._thread.join()
        try:
            with lease_lock(self._wt):
                release_lease(self._wt, self._token)
        finally:
            _unregister_active_lease(self._wt, self._token)


# Name of the worktree use (ADR 0028); same class as the run-liveness lease.
WorktreeLease = HeartbeatLease


def remove_worktree(repo_root: Path, wt: Path) -> bool:
    """Removes a worktree: `git worktree remove`, otherwise rmtree + prune.

    Returns whether the directory is gone afterwards. Subprocess errors
    (timeout, git missing, nonzero exit) are not swallowed. Runs under `repo_lock`
    (serializes `worktree remove` against parallel `fetch`/`worktree add`, issue #460).
    The lease file is removed even on errors — also an expired, foreign or
    corrupt one — provided it did not change in the meantime (otherwise it was
    renewed/taken over and stays)."""
    snapshot = _read_lease_text(wt)
    try:
        if not wt.exists():
            return True
        with repo_lock(repo_root):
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
        if snapshot is not None and _read_lease_text(wt) == snapshot:
            lease_path(wt).unlink(missing_ok=True)


def cleanup_run_worktree(project: str, run_id: str) -> bool:
    """Cleans up the worktree of a finished run; True if it is gone afterwards.

    Unknown project, spec without `repo:` or missing worktree = no-op (True)."""
    from .specs import load_projects

    spec = load_projects().get(project)
    if spec and not spec.get("_error") and spec.get("repo"):
        return remove_worktree(Path(spec["root"]), run_worktree_path(project, run_id))
    return True


def _run_lease_held_elsewhere(project: str, run_id: str) -> bool:
    """Whether another live process (e.g. a run Job in another Pod/host) holds the run's store lease.

    Called outside `lease_lock`: this reads the shared run store, while the lock must stay short
    so live worktree heartbeats cannot expire behind database I/O (ADR 0028)."""
    from . import run_lease

    return run_lease.is_held_elsewhere(project, run_id)


def _worktree_protected_from_cleanup(proj_dir: Path, wt: Path) -> bool:
    """Whether ``wt`` belongs to a run that must survive startup cleanup (ADR 0028).

    A paused run stays, as does a run whose shared run-liveness lease is held elsewhere
    (a run Job in another Pod/container has a different PID namespace, so its worktree-lease
    PID is not visible here; ADR 0075 / ADR 0084). The store read runs outside `lease_lock`."""
    from .runs import get_run

    record = get_run(wt.name, proj_dir.name)
    if record and record.get("status") == "needs_approval":
        return True
    return _run_lease_held_elsewhere(proj_dir.name, wt.name)


def _worktree_project_dirs() -> list[Path]:
    """Existing project worktree directories below every worktree root."""
    return [
        proj_dir
        for root in worktree_roots()
        if root.is_dir()
        for proj_dir in sorted(root.iterdir())
        if proj_dir.is_dir()
    ]


def _worktree_subdirs(proj_dir: Path) -> list[Path]:
    """Sorted worktree run directories of one project."""
    return sorted(p for p in proj_dir.iterdir() if p.is_dir())


def _claim_worktree(wt: Path) -> bool:
    """Claims `wt` for cleanup; True if its lease was unheld and is now removed.

    Check + lease removal are atomic under `lease_lock`, so a concurrent create/renew
    either wins before the check or sees the removed lease (ADR 0028)."""
    with lease_lock(wt):
        if lease_held_by_other(wt):
            return False
        lease_path(wt).unlink(missing_ok=True)
    return True


def _cleanup_project_worktrees(proj_dir: Path, repo_root: Path, keep: set[str]) -> list[Path]:
    """Clean up one project's orphaned worktrees and lease files, returning the removed worktrees."""
    removed: list[Path] = []
    for wt in _worktree_subdirs(proj_dir):
        if wt.name in keep or _worktree_protected_from_cleanup(proj_dir, wt):
            continue
        if not _claim_worktree(wt):
            continue
        # Remove outside `lease_lock`: `remove_worktree` itself holds `repo_lock`
        # (can block up to ~600 s) — `lease_lock` must never be held across it (ADR 0028).
        remove_worktree(repo_root, wt)
        removed.append(wt)
    _remove_orphaned_leases(proj_dir, keep)
    return removed


def _project_repo_root(proj_dir: Path, specs: Mapping[str, dict]) -> Path | None:
    """Repo root of a configured project, or None if the project has no usable `repo:` spec."""
    spec = specs.get(proj_dir.name)
    if not spec or spec.get("_error") or not spec.get("repo"):
        return None
    return Path(spec["root"])


def _remove_legacy_project_worktree(proj_dir: Path, repo_root: Path) -> bool:
    """Remove a legacy shared `<project>/` worktree; True if `proj_dir` was one."""
    if not (proj_dir / ".git").exists():
        return False
    remove_worktree(repo_root, proj_dir)
    return True


def _cleanup_project(proj_dir: Path, specs: Mapping[str, dict], keep: set[str]) -> list[Path]:
    """Remove orphaned worktrees of one configured project, returning the removed paths."""
    repo_root = _project_repo_root(proj_dir, specs)
    if repo_root is None:
        return []
    if _remove_legacy_project_worktree(proj_dir, repo_root):
        return [proj_dir]
    return _cleanup_project_worktrees(proj_dir, repo_root, keep)


def cleanup_orphaned_worktrees(active_run_ids: set[str] | None = None) -> list[Path]:
    """Removes worktrees of orphaned runs (crash/kill) — call at startup (ADR 0028).

    Worktrees of paused runs (`needs_approval`) and `active_run_ids` are kept;
    a `running` record without an active process counts as crashed. Worktrees with a fresh
    lease of another live process also stay (multi-process, ADR 0028), as do worktrees whose
    run-liveness lease is still held elsewhere (a run Job in another Pod/container, ADR 0075/0084).
    The lease check + the claim (lease removal) run under `lease_lock`; the shared store
    read and the removal of the worktree (`remove_worktree`, under `repo_lock`) happen
    outside, so `lease_lock` is never held across a database read or `repo_lock` acquisition.
    Legacy worktrees (`<project>/` itself is a worktree) are removed as well,
    as are unheld lease files without a worktree. Searches all `worktree_roots()`.
    Returns the removed worktree paths."""
    from .specs import load_projects

    removed: list[Path] = []
    keep = active_run_ids or set()
    proj_dirs = _worktree_project_dirs()
    if not proj_dirs:
        return removed
    specs = load_projects()
    for proj_dir in proj_dirs:
        removed.extend(_cleanup_project(proj_dir, specs, keep))
    return removed


def _remove_orphaned_leases(proj_dir: Path, keep: set[str]) -> None:
    """Remove lease files without a worktree (e.g. crash between lease and `ensure_worktree`).

    A fresh lease of another live process stays: its run may just be
    creating the worktree. A live run-liveness lease (possibly in another Pod/host)
    protects it as well; the store read runs outside `lease_lock`."""
    for path in sorted(proj_dir.glob(f"*{config.WORKTREE_LEASE_SUFFIX}")):
        wt = path.with_name(path.name.removesuffix(config.WORKTREE_LEASE_SUFFIX))
        if wt.name in keep or wt.exists() or _run_lease_held_elsewhere(proj_dir.name, wt.name):
            continue
        with lease_lock(wt):
            if not wt.exists() and not lease_held_by_other(wt):
                path.unlink(missing_ok=True)


def _worktree_sync_check(base: Path, configured_branch: str) -> dict:
    """Branch/head info for logs & reports.

    Two separate calls: `--abbrev-ref` applies globally to all refs, so
    `rev-parse --abbrev-ref HEAD HEAD` would return the branch name for BOTH
    (instead of branch + commit SHA). Run worktrees are detached (ADR 0028), so
    `HEAD` is reported as `configured_branch` (the project's `repo.branch`)."""
    branch = _git_out(base, "rev-parse", "--abbrev-ref", "HEAD") or ""
    head = _git_out(base, "rev-parse", "HEAD") or ""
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
        _git_out(workdir, "rev-parse", "--git-path", "info/exclude"),
        _git_out(workdir, "rev-parse", "--show-prefix"),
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
    root = repo_toplevel(workdir)
    if root is not None:
        exclude_dirs_locally(root, HARNESS_EXCLUDES)


GH_WRAPPER_DIR = config.STATE_DIR / "gh-wrapper"
_GH_WRAPPER_TEMPLATE = """#!/bin/sh
# fabrikant: gh with a fresh identity token from FABRIKANT_ENV_FILE (the token lives only 1h, ADR 0010).
f="${{FABRIKANT_ENV_FILE:-{default_env_file}}}"
tok=$(sed -n -E "s/^{env_key}=[\\"']?([^\\"']+).*/\\1/p" "$f" 2>/dev/null | head -n 1)
if [ -n "$tok" ]; then GH_TOKEN=$tok; GITHUB_TOKEN=$tok; export GH_TOKEN GITHUB_TOKEN; fi
PATH={real_path}
export PATH
exec {real_gh} "$@"
"""


def _gh_wrapper_dir(role: str, path: str) -> Path | None:
    """Directory with a `gh` wrapper that reads the token fresh per call from FABRIKANT_ENV_FILE.

    The env of a running agent process is fixed; runs with `timeout` > 1h would otherwise outlive
    their 1h token. If the env file or the key is missing, the token from the process env applies.
    None if no real `gh` is in the PATH."""
    wrapper_dir = GH_WRAPPER_DIR / role
    clean_path = os.pathsep.join(p for p in path.split(os.pathsep) if p and Path(p) != wrapper_dir)
    real_gh = shutil.which("gh", path=clean_path)
    if not real_gh:
        return None
    script = _GH_WRAPPER_TEMPLATE.format(
        default_env_file=DEFAULT_ENV_FILE,
        env_key=GH_TOKEN_ENV[role],
        real_path=shlex.quote(clean_path),
        real_gh=shlex.quote(real_gh),
    )
    wrapper_dir.mkdir(parents=True, exist_ok=True)
    target = wrapper_dir / "gh"
    if not target.is_file() or target.read_text() != script:
        tmp = wrapper_dir / f".gh.{os.getpid()}"
        tmp.write_text(script)
        tmp.chmod(0o755)
        tmp.replace(target)  # atomic: parallel runs never see a half-written script
    return wrapper_dir


def github_env(role: str) -> dict[str, str]:
    """Process env under which `gh`/`git` (credential helper `gh`) run as identity `role`.

    For agent subprocesses (`github_identity:`): without these variables `gh` uses the
    OS user's local login. RuntimeError if the role's token is missing.
    In addition a `gh` wrapper is put at the front of the PATH that reads the token fresh per call from
    FABRIKANT_ENV_FILE — so the agent process also survives runtimes > 1h. In the sandboxes that file is not
    visible: the Kubernetes client process keeps a token file in the pod's memory volume fresh and a `gh`
    wrapper there reads it per call (`GH_IDENTITY_VAR`); the Docker adapter refreshes a mounted role token
    file from the host the same way."""
    tok = _gh_token(role)
    env = {"GH_TOKEN": tok, "GITHUB_TOKEN": tok, GH_IDENTITY_VAR: role, **subprocess_env()}
    path = os.environ.get("PATH", os.defpath)
    wrapper_dir = _gh_wrapper_dir(role, path)
    if wrapper_dir:
        env["PATH"] = f"{wrapper_dir}{os.pathsep}{path}"
    return env


def _gh_token(role: str = "dev") -> str:
    tok = _gh_token_safe(role)
    if not tok:
        env_key = GH_TOKEN_ENV[role]
        raise SetupError(t("gitops.not_available_env_or", env_key=env_key, v2=token_env_file()))
    return tok


def _gh_request(req: urllib.request.Request) -> bytes:
    """urlopen with retry on transient network errors (DNS flakes,
    connection reset) — for writes only if replay-safe (`netretry.may_replay`).
    HTTPError (4xx/5xx) is an answer, not a flake — NOT retried."""
    waits = netretry.delays()
    for attempt in range(len(waits) + 1):
        try:
            with httpsafe.urlopen(req, timeout=60) as r:
                return r.read()
        except urllib.error.HTTPError:
            raise
        except (urllib.error.URLError, ConnectionError, TimeoutError) as e:
            if attempt == len(waits) or not netretry.may_replay(req.get_method(), e, req.full_url, req.data):
                raise
            time.sleep(waits[attempt])
    raise AssertionError("unreachable")  # pragma: no cover


def _gh_api(
    method: str,
    url: str,
    token: str,
    payload: dict | None = None,
    accept: str | None = None,
    *,
    scheme: str = "token",
) -> dict:
    """GitHub REST call. `accept` overrides the JSON Accept header
    (e.g. "application/vnd.github.diff" for PR diffs); `scheme` is the Authorization scheme
    (`Bearer` for a GitHub App JWT)."""
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode() if payload is not None else None,
        method=method,
        headers={
            "Authorization": f"{scheme} {token}",
            "Accept": accept or "application/vnd.github+json",
            "User-Agent": "fabrikant",
            "Content-Type": "application/json",
        },
    )
    body = _gh_request(req).decode()
    return json.loads(body) if body else {}


GH_DEPENDENCIES_PER_PAGE = 100  # GitHub maximum; more blockers per issue are unrealistic
GH_DEPENDENCY_KINDS = ("blocked_by", "blocking")


def _gh_dependencies(repo: str, number: int | str, token: str, kind: str = "blocked_by") -> list[dict]:
    """Native issue dependencies (ADR 0031): `blocked_by` = issues that block
    `number`; `blocking` = issues that `number` blocks. Issue objects incl.
    `id`, `number`, `state`, `state_reason`."""
    if kind not in GH_DEPENDENCY_KINDS:
        raise ValueError(f"unknown dependency kind: {kind!r} (allowed: {GH_DEPENDENCY_KINDS})")
    url = f"https://api.github.com/repos/{repo}/issues/{number}/dependencies/{kind}?per_page={GH_DEPENDENCIES_PER_PAGE}"
    return cast(list[dict], _gh_api("GET", url, token) or [])


def _gh_diff(repo: str, pr_number: int, token: str) -> str:
    """PR diff as text (Accept: application/vnd.github.diff)."""
    req = urllib.request.Request(
        f"https://api.github.com/repos/{repo}/pulls/{pr_number}",
        method="GET",
        headers={
            "Authorization": f"token {token}",
            "Accept": "application/vnd.github.diff",
            "User-Agent": "fabrikant",
        },
    )
    return _gh_request(req).decode()


def _http_post(url: str, payload: dict, timeout: int = 30) -> tuple[int, str]:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "User-Agent": "fabrikant"},
        method="POST",
    )
    try:
        with httpsafe.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode()[:500]
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()[:500]
    except Exception as e:
        return 0, str(e)
