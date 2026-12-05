"""Protected-path push gate of the ``git`` step (ADR proposal 0078, decision 4 — stage 1, without a proposal store).

A ``git`` step with ``push: true`` and ``approval_paths`` (globs, :mod:`fabrikant.pathglob`) checks the commits it
is about to push. If one of them touches a matching path, the step does not push: it returns ``needs_approval``
(approval reason ``gate``, ADR 0010) with a unified diff of the push, the branch, the head commit and the base the
diff was computed against. The engine pauses the run; the approval page shows the diff.

After the approval the engine executes the step again and hands it an :class:`ApprovedPush` (built from the run
record, never from run variables: trigger or step output cannot forge it). The step then

1. recomputes the push and refuses it if branch, head or base differ from what was approved (stale check — nothing
   is pushed that the human did not see),
2. mints an installation token for ``push_identity`` (a separate GitHub App with ``contents`` + ``workflows`` on
   the target repository, :mod:`fabrikant.ghapp`), narrowed to that repository and :data:`PUSH_PERMISSIONS`; the
   token stays in memory of the host process and is never passed to a sandboxed step or an agent,
3. pushes with it — through the API path (``commit_via: api``, commits signed by GitHub) or ``git push``.

Without ``push_identity`` the gate still pauses; the approval then fails with "no push identity configured".
``push_identity`` is GitHub-specific: on other hosts the approved push fails as unsupported (declared gap,
ADR proposal 0078 decision 5).

What counts as "the commits to push" is what :class:`fabrikant.apicommit.ApiPusher` rebuilds: the branch head
``--not --remotes=origin``. The protected-path check takes every path a pending commit touches (merges against each
parent, conservative) plus the net diff; the diff shown is the net diff from the base (the remote branch, else the
commit the pending ones start from), protected paths first, redacted and capped with a stated cut.
"""

from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

from . import gitops, netretry
from .apicommit import ApiPusher, repo_from_remote
from .failures import GitError, failed
from .ghapp import AppIdentity, mint_installation_token
from .gitauth import github_token_env, origin_url
from .gitenv import hardened_git_env
from .hosting import GITHUB_HOST, HostingNotSupported, repo_host
from .i18n import t
from .pathglob import matches_any
from .runmodel import ApprovalReason, FailureKind
from .secrets import _redact, register_secret

APPROVAL_PATHS_KEY = "approval_paths"
PUSH_IDENTITY_KEY = "push_identity"
# ctx key of the engine-made approval token; its value is only ever an ApprovedPush (never persisted: not a str).
APPROVED_PUSH_CTX = "_approved_push"
# The diff stored in the run record and shown on the approval page; longer diffs are cut with a note.
DIFF_MAX_CHARS = 60_000
MAX_LISTED_COMMITS = 50
SHA_SHORT = 12
# What the push identity's token may do: write contents and workflow files of the one repository.
PUSH_PERMISSIONS: Mapping[str, str] = {"contents": "write", "workflows": "write", "metadata": "read"}
# Identity names: also the key prefix of their config (`<NAME>_APP_ID`, …). The everyday identities are refused:
# the gate exists so that they never need `workflows`.
IDENTITY_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
RESERVED_IDENTITIES = frozenset({"builder", "reviewer"})
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"  # git's empty tree: base of a push without a parent
GIT_TIMEOUT_S = 300
_DIFF_OPTS = ("--no-color", "--no-ext-diff", "--no-textconv", "--no-renames")


@dataclass(frozen=True)
class PushGate:
    """The gate settings of a ``git`` step: protected globs and the identity that pushes after approval."""

    paths: tuple[str, ...] = ()
    identity: str = ""

    @classmethod
    def from_step(cls, step: Mapping[str, object]) -> PushGate:
        raw = step.get(APPROVAL_PATHS_KEY) or ()
        paths = tuple(str(p) for p in raw if str(p).strip()) if isinstance(raw, (list, tuple)) else ()
        return cls(paths=paths, identity=str(step.get(PUSH_IDENTITY_KEY) or "").strip())

    @property
    def active(self) -> bool:
        return bool(self.paths)


@dataclass(frozen=True)
class PushPlan:
    """What a push would send: ``commits`` (oldest first) from ``base`` to ``head`` and the paths they touch."""

    branch: str
    head: str
    base: str
    commits: tuple[str, ...] = ()
    touched: tuple[str, ...] = ()
    protected: tuple[str, ...] = ()


@dataclass(frozen=True)
class ApprovedPush:
    """A push a human approved: the waiting step and the pinned branch, head and base."""

    step: str
    branch: str
    head: str
    base: str

    @classmethod
    def from_record(cls, record: Mapping[str, object], step_name: str) -> ApprovedPush | None:
        """The approved push of ``record`` if the run waited at ``step_name`` for a push gate, else ``None``."""
        approval = record.get("approval")
        if record.get("waiting_step") != step_name or not isinstance(approval, Mapping):
            return None
        if approval.get("reason") != ApprovalReason.GATE.value:
            return None
        fields = [approval.get(k) for k in ("push_branch", "push_sha", "push_base")]
        if not all(isinstance(v, str) and v for v in fields):
            return None
        branch, head, base = (str(v) for v in fields)
        return cls(step=step_name, branch=branch, head=head, base=base)


# ── git ──────────────────────────────────────────────────────────────────────


def _git(root: Path, *args: str) -> str:
    p = subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        text=True,
        errors="replace",
        timeout=GIT_TIMEOUT_S,
        env=hardened_git_env(),
    )
    if p.returncode != 0:
        output = _redact((p.stderr or p.stdout).strip())
        raise GitError(f"git {args[0]}: {output}", output)
    return p.stdout


def _names(raw: str) -> set[str]:
    """Paths from ``-z --name-only`` output (``--format=`` may leave newlines between commits)."""
    return {name.strip("\n") for name in raw.split("\0") if name.strip("\n")}


def _base(root: Path, head: str, rev_args: list[str], tracked: bool, branch: str) -> str:
    """The commit the diff of the push starts from."""
    if tracked:
        return _git(root, "merge-base", head, f"refs/remotes/{gitops.ORIGIN}/{branch}").strip()
    boundaries = [ln[1:] for ln in _git(root, "rev-list", "--boundary", *rev_args).split() if ln.startswith("-")]
    if not boundaries:
        return EMPTY_TREE
    if len(boundaries) == 1:
        return boundaries[0]
    try:
        return _git(root, "merge-base", "--octopus", *boundaries).strip() or EMPTY_TREE
    except GitError:
        return EMPTY_TREE  # unrelated histories: show everything


def is_protected(path: str, patterns: Iterable[str]) -> bool:
    """Whether ``path`` or one of its parent directories matches a glob of ``patterns``.

    The parents make the gate fail closed: ``.github/workflows`` (no trailing ``/``) covers the files below it,
    as a human writing it means, not only a file of that name."""
    patterns = tuple(patterns)
    parts = path.split("/")
    return any(matches_any("/".join(parts[:i]), patterns) for i in range(len(parts), 0, -1))


def approval_path_error(pattern: str) -> str:
    """Validation message for an ``approval_paths`` glob that can never match a git path ("" if it can).

    git paths are relative to the repository root: no leading ``/``, no ``.``/``..`` segments, ``/`` as the
    separator. A glob outside that form would protect nothing, silently."""
    segments = pattern.split("/")
    if pattern.startswith("/") or "\\" in pattern or any(s in (".", "..") for s in segments):
        return t("pushgate.approval_path_invalid", pattern=pattern)
    return ""


def plan_push(root: Path, branch: str, patterns: Iterable[str], *, tracked: bool) -> PushPlan:
    """The commits ``branch`` would push (not on any ``origin`` ref) and which of their paths match ``patterns``.

    ``tracked``: ``origin/<branch>`` exists (and was just synced with the remote)."""
    root = Path(root)
    head = _git(root, "rev-parse", "--verify", f"refs/heads/{branch}^{{commit}}").strip()
    rev_args = [head, "--not", f"--remotes={gitops.ORIGIN}"]
    commits = tuple(_git(root, "rev-list", "--reverse", "--topo-order", *rev_args).split())
    if not commits:
        return PushPlan(branch=branch, head=head, base=head)
    base = _base(root, head, rev_args, tracked, branch)
    touched = _names(_git(root, "log", "-z", "--format=", "--name-only", "-m", "--no-renames", *rev_args))
    touched |= _names(_git(root, "diff", "-z", "--name-only", "--no-renames", base, head))
    patterns = tuple(patterns)
    protected = tuple(sorted(p for p in touched if is_protected(p, patterns)))
    return PushPlan(branch, head, base, commits, tuple(sorted(touched)), protected)


def _literal(paths: Iterable[str], *, exclude: bool = False) -> list[str]:
    magic = "exclude,top,literal" if exclude else "top,literal"
    return [f":({magic}){p}" for p in paths]


def cap_diff(text: str, limit: int = DIFF_MAX_CHARS) -> str:
    """``text`` cut at a line end before ``limit`` characters, with a note how much is shown."""
    if len(text) <= limit:
        return text
    cut = text.rfind("\n", 0, limit)
    cut = cut if cut > 0 else limit
    return text[:cut] + "\n" + t("pushgate.diff_cut", shown=cut, total=len(text)) + "\n"


class UnreviewablePush(Exception):
    """The protected part of a push cannot be shown to the approver in full; the push is refused, not paused."""


def _binary_paths(numstat: str) -> list[str]:
    """Paths git reports as binary in ``--numstat -z`` output (``-<TAB>-<TAB>path``).

    git also reports a text file as binary when ``.gitattributes`` marks it ``-diff``: its content would not be
    shown either."""
    return sorted({rec.split("\t", 2)[2] for rec in numstat.split("\0") if rec.startswith("-\t-\t")})


def _check_reviewable(
    root: Path, plan: PushPlan, in_net: list[str], history_only: list[str], patches: str, size: int, limit: int
) -> None:
    """Refuse a protected part the human would not see in full (ADR proposal 0078, decisions 4 and 7).

    ``patches``: the protected patches as they would be shown; ``size``: length of the protected part with its
    header. Refused: content git shows only as "Binary files differ", a known secret value (masking it would hide
    part of what is approved, pushing it would publish it) and a protected part longer than ``limit`` (the cut
    would hide the rest)."""
    numstat = ("--numstat", "-z", "--no-renames", "--no-textconv", "--no-ext-diff")
    raw = ""
    if in_net:
        raw += _git(root, "diff", *numstat, plan.base, plan.head, "--", *_literal(in_net))
    if history_only:
        pending = [plan.head, "--not", f"--remotes={gitops.ORIGIN}"]
        raw += "\0" + _git(root, "log", *numstat, "-m", "--format=", *pending, "--", *_literal(history_only))
    if binary := _binary_paths(raw):
        raise UnreviewablePush(t("pushgate.unreviewable_binary", paths=", ".join(binary)))
    if _redact(patches) != patches:
        raise UnreviewablePush(t("pushgate.unreviewable_secret"))
    if size > limit:
        raise UnreviewablePush(t("pushgate.unreviewable_size", size=size, limit=limit))


def render_diff(root: Path, plan: PushPlan, limit: int | None = None) -> str:
    """Unified diff of the push for the approval page: header, protected paths first, then the rest.

    Protected paths that only intermediate commits touch (the net diff no longer shows them) follow as per-commit
    patches. The protected part must be shown in full (:func:`_check_reviewable`, else :class:`UnreviewablePush`);
    in the rest, secret values are redacted and the whole is capped at ``limit`` (default :data:`DIFF_MAX_CHARS`)
    characters with a stated cut. The text is agent-made data: the UI renders it escaped."""
    root = Path(root)
    limit = DIFF_MAX_CHARS if limit is None else limit
    net = _names(_git(root, "diff", "-z", "--name-only", "--no-renames", plan.base, plan.head))
    in_net = [p for p in plan.protected if p in net]
    history_only = [p for p in plan.protected if p not in net]
    pending = [plan.head, "--not", f"--remotes={gitops.ORIGIN}"]
    oneline = _git(root, "log", "--no-color", "--format=%h %s", f"-{MAX_LISTED_COMMITS}", *pending)
    header = [
        t(
            "pushgate.diff_header",
            branch=plan.branch,
            n=len(plan.commits),
            base=plan.base[:SHA_SHORT],
            head=plan.head[:SHA_SHORT],
        ),
        t("pushgate.diff_protected", paths=", ".join(plan.protected)),
        *("  " + line for line in oneline.splitlines()),
        "",
    ]
    patches = []
    if in_net:
        patches.append(_git(root, "diff", *_DIFF_OPTS, plan.base, plan.head, "--", *_literal(in_net)))
    if history_only:
        patches.append(t("pushgate.diff_history_only", paths=", ".join(history_only)))
        log_args = ("log", "-p", "-m", *_DIFF_OPTS, "--format=commit %H%n%s%n", *pending)
        patches.append(_git(root, *log_args, "--", *_literal(history_only)))
    protected = "\n".join([_redact("\n".join(header)), *patches])
    _check_reviewable(root, plan, in_net, history_only, "\n".join(patches), len(protected), limit)
    # `:/` = the repository root, also when the workdir is a monorepo subpath.
    rest = _git(root, "diff", *_DIFF_OPTS, plan.base, plan.head, "--", ":/", *_literal(plan.protected, exclude=True))
    if not rest.strip():
        return protected
    return cap_diff(protected + "\n" + _redact(rest), limit)


def pause_result(root: Path, plan: PushPlan, gate: PushGate) -> dict:
    """Step result that pauses the run before the push (dynamic gate, ADR 0010), or a failure if the protected
    part of the push cannot be shown in full (:class:`UnreviewablePush`): nothing is pushed either way."""
    try:
        diff = render_diff(root, plan)
    except UnreviewablePush as e:
        return failed(t("pushgate.unreviewable", branch=plan.branch, reason=e), FailureKind.ENVIRONMENT)
    what = t("pushgate.what", branch=plan.branch, n=len(plan.commits), paths=", ".join(plan.protected[:10]))
    if not gate.identity:
        what += " " + t("pushgate.what_no_identity")
    return {
        "ok": True,
        "needs_approval": True,
        "approval": {
            "what": what,
            "push_branch": plan.branch,
            "push_sha": plan.head,
            "push_base": plan.base,
            "diff": diff,
        },
        "summary": t("pushgate.paused", branch=plan.branch, n=len(plan.protected)),
    }


def stale_reason(approved: ApprovedPush, plan: PushPlan) -> str:
    """Why ``plan`` is not the push that was approved ("" if it is)."""
    if approved.branch != plan.branch:
        return f"branch {approved.branch} → {plan.branch}"
    for what, then, now in (("head", approved.head, plan.head), ("base", approved.base, plan.base)):
        if then != now:
            return f"{what} {then[:SHA_SHORT]} → {now[:SHA_SHORT]}"
    return ""


# ── push with the identity ───────────────────────────────────────────────────


def identity_name_error(name: object) -> str:
    """Validation message for a ``push_identity`` value ("" if valid)."""
    if not isinstance(name, str) or not IDENTITY_NAME_RE.match(name):
        return t("pushgate.identity_name_invalid", name=name, pattern=IDENTITY_NAME_RE.pattern)
    if name in RESERVED_IDENTITIES:
        return t("pushgate.identity_reserved", name=name, reserved=", ".join(sorted(RESERVED_IDENTITIES)))
    return ""


def _jwt_http(method: str, url: str, jwt: str, payload: dict | None) -> dict:
    return gitops._gh_api(method, url, jwt, payload, scheme="Bearer")


def _github_repo(root: Path) -> tuple[str, str]:
    """``(push URL, owner/name)`` of origin; refuses a host other than GitHub (push_identity is a GitHub App)."""
    remote = origin_url(root, push=True)
    host = repo_host(remote)
    if host not in (None, GITHUB_HOST):
        raise HostingNotSupported(t("pushgate.not_github", host=host))
    try:
        return remote, repo_from_remote(remote)
    except ValueError as e:
        raise HostingNotSupported(t("pushgate.not_github", host=_redact(remote) or "?")) from e


def mint_push_token(identity: AppIdentity, repo: str) -> str:
    """Installation token of ``identity`` narrowed to ``repo`` (owner/name) and :data:`PUSH_PERMISSIONS`.

    Registered for masking; never written to a file or an environment."""
    token = mint_installation_token(
        identity, _jwt_http, repositories=[repo.split("/", 1)[1]], permissions=PUSH_PERMISSIONS
    )
    register_secret(token)
    return token


def _git_push_with_token(root: Path, remote: str, branch: str, token: str, head: str) -> str:
    """``git push`` of the commit ``head`` (not whatever ``branch`` points to by then) to ``branch``."""
    env = github_token_env(os.environ, remote, token)
    if env is None:
        raise HostingNotSupported(t("pushgate.https_remote_needed"))
    cmd = ["git", "-C", str(root), "push", gitops.ORIGIN, f"{head}:refs/heads/{branch}"]
    p = netretry.run_git(cmd, timeout=GIT_TIMEOUT_S, env=hardened_git_env(env))
    if p.returncode != 0:
        output = _redact((p.stderr or "").strip())
        raise GitError(f"git push: {output}", output)
    return f"push {branch}"


def _branch_head(root: Path, branch: str) -> str:
    return _git(root, "rev-parse", "--verify", f"refs/heads/{branch}^{{commit}}").strip()


def push_with_identity(root: Path, branch: str, identity_name: str, head: str) -> str:
    """Push ``branch`` at the approved commit ``head`` as ``identity_name``; the path (API or ``git push``)
    follows the project's ``commit_via``. Raises :class:`GitError` if ``branch`` no longer points to ``head``
    (checked before a token is minted)."""
    remote, repo = _github_repo(root)
    if (current := _branch_head(root, branch)) != head:
        reason = f"head {head[:SHA_SHORT]} → {current[:SHA_SHORT]}"
        raise GitError(t("pushgate.stale", reason=reason), reason)
    identity = AppIdentity.from_env(identity_name)
    token = mint_push_token(identity, repo)
    if gitops.commit_via() == gitops.COMMIT_VIA_API:
        return ApiPusher(root, repo, token).push(branch).summary
    return _git_push_with_token(root, remote, branch, token, head)


def push_approved(root: Path, approved: ApprovedPush, plan: PushPlan, gate: PushGate) -> dict:
    """Step result of the resumed step: the approved push, or a failure (no identity, stale, config missing)."""
    if not gate.identity:
        return failed(t("pushgate.no_identity", step=approved.step), FailureKind.ENVIRONMENT)
    if reason := stale_reason(approved, plan):
        return failed(t("pushgate.stale", reason=reason), FailureKind.ENVIRONMENT)
    try:
        summary = push_with_identity(root, plan.branch, gate.identity, plan.head)
    except LookupError as e:
        return failed(t("pushgate.identity_not_configured", name=gate.identity, missing=e), FailureKind.ENVIRONMENT)
    return {"ok": True, "summary": t("pushgate.pushed", summary=summary, identity=gate.identity)}
