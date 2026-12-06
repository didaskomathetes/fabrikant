"""Protected-path policy: the check fabrikant's own pushes pass (ADR proposal 0078, decision 8).

A project declares which repository paths an agent's push may not change on its own::

    protected_paths:
      - {paths: [.github/workflows/], action: decide}   # a human reviews the patch, then it is pushed
      - {paths: [deploy/secrets/**], action: block}     # never pushed by fabrikant
    push_identity: workflow_pusher                       # who pushes an approved patch (code-host identity)

A path is protected if it or a parent directory matches a glob (:func:`fabrikant.pathglob.covered`); globs that can
never match a repository path fail validation. ``block`` refuses the push (:class:`PushBlocked`); ``decide`` stops it
with :class:`PushNeedsDecision`, which carries the :class:`PushPlan` from which a ``git_push`` decision request is
made (:mod:`fabrikant.decisions.git_push`). When both match, ``block`` wins.

:func:`enforce` is called by :func:`fabrikant.apicommit.push_branch` (git step, ``pr_review`` fixer,
``python -m fabrikant.push``) and by the relay before its own push. Inside the server process (git step, fixer) the
policy comes from the bound spec: that check is enforced. A subprocess (agent CLI, shell step, relay) gets it through
:data:`POLICY_ENV` (:func:`subprocess_env`), which the subprocess itself can change or drop: there the check is
cooperative — it stops honest mistakes, it is not an enforcement boundary against a step that holds a write-capable
token (one push path for everything: issue #338). Pushes that bypass fabrikant (a shell ``git push`` with the
builder token) stay covered only by the code host: the everyday identity has no right to push workflow files.

What a push sends is what :class:`fabrikant.apicommit.ApiPusher` rebuilds: the branch head ``--not --remotes=origin``.
The check takes every path a pending commit touches (merges against each parent, conservative) plus the net diff.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from . import config, gitops
from .failures import GitError
from .gitauth import origin_url
from .gitenv import hardened_git_env
from .i18n import t
from .pathglob import can_match, covered
from .secrets import _redact

PROTECTED_PATHS_KEY = "protected_paths"
PUSH_IDENTITY_KEY = "push_identity"
POLICY_ENV = "FABRIKANT_PROTECTED_PATHS"
# Identity names: also the key prefix of their configuration (`<NAME>_APP_ID`, …). The everyday identities are
# refused: the policy exists so that they never need the right to push protected paths.
IDENTITY_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
RESERVED_IDENTITIES = frozenset({"builder", "reviewer"})
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"  # git's empty tree: base of a history without a parent
GIT_TIMEOUT_S = 300


class PolicyAction(StrEnum):
    """What happens to a push that touches a rule's paths."""

    BLOCK = "block"
    DECIDE = "decide"


@dataclass(frozen=True)
class PathRule:
    """Globs and the action for pushes that touch them."""

    paths: tuple[str, ...]
    action: PolicyAction


@dataclass(frozen=True)
class PushPolicy:
    """The project's protected-path rules and its push identity."""

    rules: tuple[PathRule, ...] = ()
    identity: str = ""

    @classmethod
    def from_spec(cls, spec: Mapping[str, object] | None) -> PushPolicy:
        """From a validated spec (malformed entries are skipped: :func:`validate` reports them)."""
        spec = spec or {}
        raw = spec.get(PROTECTED_PATHS_KEY)
        rules = []
        for entry in raw if isinstance(raw, list) else []:
            if not isinstance(entry, Mapping) or entry.get("action") not in tuple(PolicyAction):
                continue
            paths = entry.get("paths")
            globs = tuple(p for p in paths if isinstance(p, str) and p.strip()) if isinstance(paths, list) else ()
            if globs:
                rules.append(PathRule(globs, PolicyAction(str(entry["action"]))))
        identity = spec.get(PUSH_IDENTITY_KEY)
        return cls(tuple(rules), identity.strip() if isinstance(identity, str) else "")

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> PushPolicy:
        """The policy a run handed down to its subprocess (:func:`subprocess_env`); none if absent or unreadable.

        Cooperative only: the subprocess controls its own environment (see the module docstring, #338)."""
        raw = (os.environ if environ is None else environ).get(POLICY_ENV, "").strip()
        if not raw:
            return cls()
        try:
            data = json.loads(raw)
        except ValueError:
            return cls()
        return cls.from_spec({PROTECTED_PATHS_KEY: data}) if isinstance(data, list) else cls()

    @property
    def active(self) -> bool:
        return bool(self.rules)

    @property
    def decides(self) -> bool:
        """Whether a rule turns pushes into decision requests (needs a push identity and the host capability)."""
        return any(r.action is PolicyAction.DECIDE for r in self.rules)

    def matched(self, paths: Iterable[str], action: PolicyAction) -> tuple[str, ...]:
        """The ``paths`` covered by a rule with ``action``."""
        globs = [g for r in self.rules if r.action is action for g in r.paths]
        return tuple(sorted(p for p in paths if covered(p, globs))) if globs else ()

    def to_env_value(self) -> str:
        return json.dumps([{"paths": list(r.paths), "action": str(r.action)} for r in self.rules])


def current_policy() -> PushPolicy:
    """The policy of the running project: the bound run spec, else the one a run handed to this subprocess."""
    from .hosting import current_spec  # hosting imports gitops, which this module needs first

    spec = current_spec()
    return PushPolicy.from_spec(spec) if spec else PushPolicy.from_env()


def subprocess_env(spec: Mapping[str, object] | None = None) -> dict[str, str]:
    """Environment addition that hands the policy to a subprocess (agent, shell step); empty without rules."""
    if spec is None:
        from .hosting import current_spec

        spec = current_spec()
    policy = PushPolicy.from_spec(spec)
    return {POLICY_ENV: policy.to_env_value()} if policy.active else {}


# ── validation ───────────────────────────────────────────────────────────────


def identity_name_error(name: object) -> str:
    """Validation message for a ``push_identity`` value ("" if valid)."""
    if not isinstance(name, str) or not IDENTITY_NAME_RE.match(name):
        return t("pushpolicy.identity_name_invalid", name=name, pattern=IDENTITY_NAME_RE.pattern)
    if name in RESERVED_IDENTITIES:
        return t("pushpolicy.identity_reserved", name=name, reserved=", ".join(sorted(RESERVED_IDENTITIES)))
    return ""


def _rule_errors(i: int, entry: object) -> list[str]:
    where = f"{PROTECTED_PATHS_KEY}[{i}]"
    if not isinstance(entry, Mapping):
        return [t("pushpolicy.rule_not_mapping", where=where)]
    errs = []
    unknown = sorted(set(map(str, entry)) - {"paths", "action"})
    if unknown:
        errs.append(t("pushpolicy.rule_unknown_keys", where=where, keys=", ".join(unknown)))
    if entry.get("action") not in tuple(PolicyAction):
        errs.append(t("pushpolicy.rule_action", where=where, actions=", ".join(PolicyAction)))
    paths = entry.get("paths")
    if not (isinstance(paths, list) and paths and all(isinstance(p, str) and p.strip() for p in paths)):
        errs.append(t("pushpolicy.rule_paths", where=where))
    else:
        errs += [t("pushpolicy.glob_never_matches", where=where, pattern=p) for p in paths if not can_match(p)]
    return errs


def validate(spec: Mapping[str, object], *, remote: str | None = None) -> list[str]:
    """Errors of ``protected_paths`` and ``push_identity`` in ``spec``.

    A ``decide`` rule needs a push identity and a code host with the :class:`~fabrikant.hosting.SignedPush`
    capability (decision 9): a project without it fails here, at load, not after a human has reviewed.
    ``remote``: the project's origin URL, which picks the host when ``hosting:`` is unset. Whether the identity is
    configured on this server is checked when an approved push runs."""
    raw = spec.get(PROTECTED_PATHS_KEY)
    identity = spec.get(PUSH_IDENTITY_KEY)
    errs: list[str] = []
    if raw is not None:
        if not isinstance(raw, list):
            return [t("pushpolicy.not_a_list", key=PROTECTED_PATHS_KEY)]
        for i, entry in enumerate(raw):
            errs += _rule_errors(i, entry)
    if identity is not None and (error := identity_name_error(identity)):
        errs.append(error)
    if errs or not PushPolicy.from_spec(spec).decides:
        return errs
    if identity is None:
        return [t("pushpolicy.decide_needs_identity", key=PUSH_IDENTITY_KEY)]
    from .hosting import HostingError, signed_push_host

    try:
        host = signed_push_host(dict(spec), remote)
    except HostingError as e:
        return [t("pushpolicy.decide_host_unknown", error=e)]
    return [] if host is not None else [t("pushpolicy.decide_needs_capability")]


# ── what a push sends ────────────────────────────────────────────────────────


def git(root: Path, *args: str, stdin: str | None = None, env: Mapping[str, str] | None = None) -> str:
    """``git -C root <args>`` → stdout (text); a non-zero exit raises :class:`GitError` with redacted output.

    ``env``: additions to the process environment (e.g. ``GIT_INDEX_FILE``)."""
    p = subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        text=True,
        errors="replace",
        input=stdin,
        timeout=GIT_TIMEOUT_S,
        env=hardened_git_env({**os.environ, **env} if env else None),
    )
    if p.returncode != 0:
        output = _redact((p.stderr or p.stdout).strip())
        raise GitError(f"git {args[0]}: {output}", output)
    return p.stdout


def _names(raw: str) -> set[str]:
    """Paths from ``-z --name-only`` output (``--format=`` may leave newlines between commits)."""
    return {name.strip("\n") for name in raw.split("\0") if name.strip("\n")}


@dataclass(frozen=True)
class PushPlan:
    """What a push of ``branch`` would send: ``commits`` (oldest first) from ``base`` to ``head``.

    ``base`` is a commit the remote has: the remote branch head (which must be an ancestor of ``head`` — otherwise
    the push is not a fast-forward), or for a new branch the commit the pending ones start from. ``touched``: every
    path a pending commit changes, plus the net diff."""

    root: Path
    branch: str
    head: str
    base: str
    new_branch: bool
    commits: tuple[str, ...] = ()
    touched: tuple[str, ...] = ()


def _new_branch_base(root: Path, rev_args: list[str]) -> str:
    boundaries = [ln[1:] for ln in git(root, "rev-list", "--boundary", *rev_args).split() if ln.startswith("-")]
    if not boundaries:
        return EMPTY_TREE
    if len(boundaries) == 1:
        return boundaries[0]
    try:
        return git(root, "merge-base", "--octopus", *boundaries).strip() or EMPTY_TREE
    except GitError:
        return EMPTY_TREE  # unrelated histories


def plan_push(root: Path, branch: str, *, tracked: bool) -> PushPlan:
    """The commits ``branch`` would push (not on any ``origin`` ref) and the paths they touch.

    ``tracked``: ``origin/<branch>`` exists and was just synced with the remote."""
    root = Path(root)
    head = git(root, "rev-parse", "--verify", f"refs/heads/{branch}^{{commit}}").strip()
    rev_args = [head, "--not", f"--remotes={gitops.ORIGIN}"]
    commits = tuple(git(root, "rev-list", "--reverse", "--topo-order", *rev_args).split())
    if tracked:
        base = git(root, "rev-parse", f"refs/remotes/{gitops.ORIGIN}/{branch}^{{commit}}").strip()
    else:
        base = _new_branch_base(root, rev_args) if commits else head
    if not commits:
        return PushPlan(root, branch, head, base, new_branch=not tracked)
    touched = _names(git(root, "log", "-z", "--format=", "--name-only", "-m", "--no-renames", *rev_args))
    if base != EMPTY_TREE:
        touched |= _names(git(root, "diff", "-z", "--name-only", "--no-renames", base, head))
    return PushPlan(root, branch, head, base, not tracked, commits, tuple(sorted(touched)))


def _synced(root: Path, branch: str) -> bool:
    """Whether ``origin/<branch>`` exists, after syncing it with the remote when there is one."""
    if not origin_url(root):
        p = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--verify", "--quiet", f"refs/remotes/{gitops.ORIGIN}/{branch}"],
            capture_output=True,
            timeout=GIT_TIMEOUT_S,
            env=hardened_git_env(),
        )
        return p.returncode == 0
    with gitops.repo_lock(root):
        return gitops.sync_tracking_ref(root, branch)


# ── enforcement ──────────────────────────────────────────────────────────────


class PushBlocked(GitError):
    """The push touches a ``block`` path: refused, nothing pushed."""


class PushNeedsDecision(GitError):
    """The push touches a ``decide`` path: nothing pushed; a ``git_push`` decision request may be made from
    :attr:`plan`. Uncaught, it fails the caller with a clear message (the relay and ``python -m fabrikant.push``
    cannot make one)."""

    def __init__(self, plan: PushPlan, paths: tuple[str, ...], policy: PushPolicy):
        msg = t("pushpolicy.needs_decision", branch=plan.branch, paths=", ".join(paths))
        super().__init__(msg, msg)
        self.plan = plan
        self.paths = paths
        self.policy = policy


def is_protected_branch(branch: str, protected: Iterable[str] | None = None) -> bool:
    """Whether fabrikant never pushes ``branch``: a protected branch (``protected``, default
    :data:`fabrikant.config.PROTECTED_DEFAULT`) or a detached ``HEAD``."""
    return branch == "HEAD" or branch in (list(protected or ()) or config.PROTECTED_DEFAULT)


def refuse_protected_branch(branch: str, protected: Iterable[str] | None = None) -> None:
    """:class:`GitError` if ``branch`` is protected (:func:`is_protected_branch`): the check of every push service
    (:func:`fabrikant.apicommit.push_branch`, the ``git_push`` decision request)."""
    if is_protected_branch(branch, protected):
        msg = t("apicommit.blocked_push_to_protected_branch", branch=branch)
        raise GitError(msg, msg)


def refuse_blocked(policy: PushPolicy, branch: str, paths: Iterable[str]) -> None:
    """:class:`PushBlocked` if one of ``paths`` is a ``block`` path of ``policy`` (block wins over decide)."""
    if blocked := policy.matched(paths, PolicyAction.BLOCK):
        msg = t("pushpolicy.blocked", branch=branch, paths=", ".join(blocked))
        raise PushBlocked(msg, msg)


def enforce(root: Path, branch: str, *, policy: PushPolicy | None = None) -> PushPlan | None:
    """Check a push of ``branch`` against the protected-path policy; returns the plan (``None`` without rules).

    Raises :class:`PushBlocked` or :class:`PushNeedsDecision`."""
    policy = current_policy() if policy is None else policy
    if not policy.active:
        return None
    plan = plan_push(root, branch, tracked=_synced(Path(root), branch))
    refuse_blocked(policy, branch, plan.touched)
    if decide := policy.matched(plan.touched, PolicyAction.DECIDE):
        raise PushNeedsDecision(plan, decide, policy)
    return plan
