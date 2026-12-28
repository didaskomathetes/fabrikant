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

:func:`evaluate` is THE push policy, one function every push path asks (a pure decision on server-owned inputs, so
that it moves unchanged into the one push service of issue #338):

1. **One branch per run:** the push must go to the run's bound branch (:mod:`fabrikant.pushtarget`), if in a run.
2. **Protected branches:** never to one (:mod:`fabrikant.branchprotection`: configured ∪ default branch ∪
   ``main``/``master`` ∪ host rulesets).
3. **The subject decides, not the history:** a ``block`` path in the *net patch* refuses the push; a ``decide`` path in
   it needs a ``git_push`` decision; a protected path only in the pending *history* (changed, then reverted) squashes
   the pending commits into one (:data:`Verdict.SQUASH`), so it never reaches the remote. A push as the push identity
   (an approved request) must touch a ``decide`` path: that identity is used only where the policy asks for a decision.

:func:`authorize` applies it to a local branch (:func:`fabrikant.apicommit.push_branch`: git step, ``pr_review`` fixer,
``python -m fabrikant.push``; the relay); the ``git_push`` kind applies it to its patch at creation and approval.
Inside the server process (git step, fixer, decision effect) the inputs come from server state: the project spec
and the run record (:class:`PushContext`). A subprocess (agent CLI, shell step, relay) gets them through
:data:`POLICY_ENV` (:func:`subprocess_env`), which it can change or drop: there the check is cooperative — it stops
honest mistakes, it is not an enforcement boundary against a step that holds a write-capable token (TODO(#338): one
push path, steps without ref-write credentials). Pushes that bypass fabrikant (a shell ``git push`` with the builder
token) stay covered only by the code host: the everyday identity has no right to push workflow files.

What a push sends is what :class:`fabrikant.apicommit.ApiPusher` rebuilds: the branch head ``--not --remotes=origin``.
Only the run's own change is judged, never content the run merged in from published commits (a ``pr-conflict`` loop
merges the base branch into its PR branch, and a human's workflow change on ``main`` is not the run's): the net patch
is the diff from the *own base* — the push base merged with every published commit the pending commits merge in
(:attr:`PushPlan.merged`) — to the head; the history is every path a pending commit changes, a merge only with what
differs from the automatic re-merge of its parents (its conflict resolution, ``git log --remerge-diff``).
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import subprocess
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

from . import branchprotection, gitops
from .failures import GitError
from .gitops.auth import origin_url
from .gitops.env import hardened_git_env
from .i18n import t
from .pathglob import can_match, covered
from .secrets import _redact, redact_text, secret_shapes

PROTECTED_PATHS_KEY = "protected_paths"
PUSH_IDENTITY_KEY = "push_identity"
POLICY_ENV = "FABRIKANT_PROTECTED_PATHS"
#: GitHub workflow files need the App permission ``workflows``; the everyday builder identity lacks it.
GITHUB_WORKFLOWS_GLOB = ".github/workflows/"
WORKFLOWS_PERMISSION = "workflows"
# Identity names: also the key prefix of their configuration (`<NAME>_APP_ID`, …). The everyday identities are
# refused: the policy exists so that they never need the right to push protected paths.
IDENTITY_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
RESERVED_IDENTITIES = frozenset({"builder", "reviewer"})
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"  # git's empty tree: base of a history without a parent
#: A workflow path probed against the decide globs: any rule covering it needs `workflows: write` on the push app.
WORKFLOWS_PROBE = ".github/workflows/ci.yml"
#: Conservative load-time scope: any decide glob under it may cover a workflow file the probe path does not.
GITHUB_DIR = ".github/"
GIT_TIMEOUT_S = 300
#: Diff options of every patch a push decision or secret scan reads: no colour, no external diff or textconv driver,
#: no rename detection (the header paths must be the paths that change), full blob ids.
DIFF_OPTS = ("--no-color", "--no-ext-diff", "--no-textconv", "--no-renames", "--full-index")
#: Identity of fabrikant's own local commits (a worktree or project repository need not carry one).
LOCAL_IDENTITY = {
    "GIT_AUTHOR_NAME": "fabrikant",
    "GIT_AUTHOR_EMAIL": "fabrikant@localhost",
    "GIT_COMMITTER_NAME": "fabrikant",
    "GIT_COMMITTER_EMAIL": "fabrikant@localhost",
}
#: :data:`LOCAL_IDENTITY` with fixed dates, for content-addressed local commits: the same tree and parents give the
#: same commit id every time (an intermediate own base, a run checkpoint). Only for commits fabrikant creates itself
#: (``commit-tree``) — never for a rebase, whose replayed commits would get the fixed committer date.
DETERMINISTIC_IDENTITY = {**LOCAL_IDENTITY, "GIT_AUTHOR_DATE": "@0 +0000", "GIT_COMMITTER_DATE": "@0 +0000"}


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

    @property
    def active(self) -> bool:
        return bool(self.rules)

    @property
    def decides(self) -> bool:
        """Whether a rule turns pushes into decision requests (needs a push identity and the host capability)."""
        return any(r.action is PolicyAction.DECIDE for r in self.rules)

    @property
    def needs_workflows(self) -> bool:
        """Whether a ``decide`` rule can cover workflow files (then the push identity needs ``workflows: write``).

        Conservative for load-time warnings: any decide glob under ``.github/`` counts, so a rule naming a workflow
        file other than the probe is not missed. A request checks its actual paths instead."""
        globs = [g for r in self.rules if r.action is PolicyAction.DECIDE for g in r.paths]
        return bool(globs) and (covered(WORKFLOWS_PROBE, globs) or any(g.startswith(GITHUB_DIR) for g in globs))

    def matched(self, paths: Iterable[str], action: PolicyAction) -> tuple[str, ...]:
        """The ``paths`` covered by a rule with ``action``."""
        globs = [g for r in self.rules if r.action is action for g in r.paths]
        return tuple(sorted(p for p in paths if covered(p, globs))) if globs else ()

    def unwritable_workflow_paths(self, paths: Iterable[str]) -> tuple[str, ...]:
        """GitHub workflow ``paths`` the everyday push identity cannot write (missing ``workflows`` permission).

        A workflow path is writable when a ``decide`` rule routes it through a configured ``push_identity`` (that
        identity is the one configured with the ``workflows`` permission, ADR proposal 0078) and no ``block`` rule
        also matches it: :func:`evaluate` gives ``block`` precedence."""
        candidates = sorted(p for p in paths if covered(p, (GITHUB_WORKFLOWS_GLOB,)))
        if not candidates:
            return ()
        if self.identity and self.decides:
            blocked = set(self.matched(candidates, PolicyAction.BLOCK))
            routed = set(self.matched(candidates, PolicyAction.DECIDE)) - blocked
            candidates = [p for p in candidates if p not in routed]
        return tuple(candidates)

    def to_json(self) -> list[dict[str, object]]:
        return [{"paths": list(r.paths), "action": str(r.action)} for r in self.rules]


def current_policy() -> PushPolicy:
    """The policy of the running project: the bound run spec, else the one a run handed to this subprocess."""
    from .hosting import current_spec  # hosting imports gitops, which this module needs first

    spec = current_spec()
    return PushPolicy.from_spec(spec) if spec else PushContext.from_env().policy


@dataclass(frozen=True)
class PushContext:
    """The inputs of :func:`evaluate` besides the push itself — state the server owns.

    ``policy`` and ``spec`` (protected branches) come from the project, ``run_branch`` from the run record: the run's
    bound push branch, ``""`` for a run without one, ``None`` outside a run (nothing to bind)."""

    policy: PushPolicy = PushPolicy()
    spec: Mapping[str, object] = field(default_factory=dict)
    run_branch: str | None = None

    @classmethod
    def current(cls) -> PushContext:
        """In the server process: the bound run spec and the running run's record; in a subprocess of a run: what the
        run handed down (:func:`subprocess_env`, cooperative); otherwise no policy and no binding."""
        from . import pushtarget
        from .hosting import current_spec

        spec = current_spec()
        if not spec:
            handed = cls.from_env()
            return cls(current_policy(), handed.spec, handed.run_branch)
        return cls(current_policy(), spec, pushtarget.bound_branch())

    def to_env_value(self) -> str:
        payload: dict[str, object] = {"rules": self.policy.to_json(), "spec": dict(self.spec)}
        if self.run_branch is not None:
            payload["run_branch"] = self.run_branch
        return json.dumps(payload)

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> PushContext:
        """What a run handed to this subprocess (:data:`POLICY_ENV`); none if absent or unreadable.

        Cooperative only: the subprocess controls its own environment (module docstring; TODO(#338))."""
        raw = (os.environ if environ is None else environ).get(POLICY_ENV, "").strip()
        try:
            data = json.loads(raw) if raw else {}
        except ValueError:
            data = {}
        if isinstance(data, list):  # the earlier form: the rules alone
            data = {"rules": data}
        if not isinstance(data, dict):
            return cls()
        raw_spec = data.get("spec")
        spec: dict[str, object] = raw_spec if isinstance(raw_spec, dict) else {}
        branch = data.get("run_branch")
        return cls(
            PushPolicy.from_spec({PROTECTED_PATHS_KEY: data.get("rules")}),
            {k: v for k, v in spec.items() if k in _HANDED_DOWN},
            branch if isinstance(branch, str) else None,
        )


# Spec keys a subprocess needs for the protected-branch check (branchprotection reads them).
_HANDED_DOWN = ("protected_branches", "github", "hosting")


def subprocess_env(spec: Mapping[str, object] | None = None) -> dict[str, str]:
    """Environment addition that hands the push policy to a subprocess (agent, shell step) of a run: the rules, the
    keys the protected-branch check needs, and the run's bound branch. Empty outside a run without rules."""
    from . import pushtarget

    if spec is None:
        from .hosting import current_spec

        spec = current_spec()
    in_run = pushtarget.current() is not None
    policy = PushPolicy.from_spec(spec)
    if not policy.active and not in_run:
        return {}
    handed = {k: spec[k] for k in _HANDED_DOWN if k in spec}
    context = PushContext(policy, handed, pushtarget.bound_branch() if in_run else None)
    return {POLICY_ENV: context.to_env_value()}


# ── validation ───────────────────────────────────────────────────────────────


def identity_name_error(name: object, *, key: str = PUSH_IDENTITY_KEY) -> str:
    """Validation message for the identity name in spec key ``key`` ("" if valid)."""
    if not isinstance(name, str) or not IDENTITY_NAME_RE.match(name):
        return t("pushpolicy.identity_name_invalid", key=key, name=name, pattern=IDENTITY_NAME_RE.pattern)
    if name in RESERVED_IDENTITIES:
        return t("pushpolicy.identity_reserved", key=key, name=name, reserved=", ".join(sorted(RESERVED_IDENTITIES)))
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


class PushIdentityError(RuntimeError):
    """The push identity's installation cannot reach the project repository with the permissions it needs."""


def _push_identity_problem(
    spec: Mapping[str, object], *, remote: str | None = None, workflows: bool | None = None
) -> str | None:
    """The push-identity installation problem for ``spec``/``remote``, or ``None`` when all is well.

    ``workflows``: whether the actual change touches workflow files; ``None`` uses the policy's conservative
    load-time probe."""
    policy = PushPolicy.from_spec(spec)
    if not policy.decides or not policy.identity or not remote:
        return None
    from .hosting import HostingError, signed_push_host

    needs_workflows = policy.needs_workflows if workflows is None else workflows
    needed = "contents: write, workflows: write" if needs_workflows else "contents: write"
    repo = redact_text(remote)
    try:
        host = signed_push_host(dict(spec), remote)
    except HostingError as e:
        return t(
            "pushpolicy.identity_installation_problem",
            identity=policy.identity,
            repo=repo,
            error=redact_text(str(e)),
            needs=needed,
        )
    if host is None:
        return None
    try:
        host.check_push_identity(remote, policy.identity, workflows=needs_workflows)
    except (HostingError, RuntimeError, OSError, ValueError, subprocess.TimeoutExpired) as e:
        return t(
            "pushpolicy.identity_installation_problem",
            identity=policy.identity,
            repo=repo,
            error=redact_text(str(e)),
            needs=needed,
        )
    return None


def check_push_identity(
    spec: Mapping[str, object], *, remote: str | None = None, workflows: bool | None = None
) -> None:
    """Raise :class:`PushIdentityError` if the push identity's installation does not reach ``remote`` with
    ``contents: write`` (and ``workflows: write`` when the push touches workflow files).

    This is the request-path check: it refuses a request clearly before a human is asked. Load and startup paths
    use the warning-only :func:`push_identity_warnings` wrapper instead."""
    problem = _push_identity_problem(spec, remote=remote, workflows=workflows)
    if problem is not None:
        raise PushIdentityError(problem)


def push_identity_warnings(
    spec: Mapping[str, object], *, remote: str | None = None, workflows: bool | None = None
) -> list[str]:
    """Warning-only wrapper around :func:`check_push_identity`: the installation problems as messages, never
    raising. Loading a spec reports a missing installation/permission so the operator sees it before a run."""
    try:
        problem = _push_identity_problem(spec, remote=remote, workflows=workflows)
    except Exception as e:  # fail open: a warning-only check must never abort spec loading or startup
        identity = PushPolicy.from_spec(spec).identity
        return [t("pushpolicy.identity_check_failed", identity=identity, error=redact_text(str(e)))]
    return [] if problem is None else [problem]


# ── what a push sends ────────────────────────────────────────────────────────


def git(
    root: Path,
    *args: str,
    stdin: str | None = None,
    env: Mapping[str, str] | None = None,
    ok_codes: tuple[int, ...] = (0,),
) -> str:
    """``git -C root <args>`` → stdout (text); an exit code outside ``ok_codes`` raises :class:`GitError` with
    redacted output.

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
    if p.returncode not in ok_codes:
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
    the push is not a fast-forward), or for a new branch the published commit the head's first-parent chain starts
    from. ``merged``: further published commits the pending commits merge in (e.g. ``origin/main`` merged into a PR
    branch), not reachable from ``base``. ``own_base``: the tree of ``base`` merged with ``merged`` — what the remote
    already has, so the diff from it to the head is the run's own change. ``history``: every path a pending commit
    changes (a merge: its conflict resolution); ``net``: the paths of the own change; ``touched``: both."""

    root: Path
    branch: str
    head: str
    base: str
    new_branch: bool
    commits: tuple[str, ...] = ()
    history: tuple[str, ...] = ()
    net: tuple[str, ...] = ()
    merged: tuple[str, ...] = ()
    own_base: str = ""

    @property
    def touched(self) -> tuple[str, ...]:
        return tuple(sorted({*self.history, *self.net}))

    @property
    def parents(self) -> tuple[str, ...]:
        """The parents a single commit replacing the pending ones gets: the push base, then the merged commits."""
        return (self.base, *self.merged)


def _new_branch_base(root: Path, head: str) -> str:
    """The published commit the first-parent chain of ``head`` starts from (:data:`EMPTY_TREE`: none, a root)."""
    chain = git(root, "rev-list", "--first-parent", head, "--not", f"--remotes={gitops.ORIGIN}").split()
    if not chain:
        return head
    try:
        return git(root, "rev-parse", "--verify", "--quiet", f"{chain[-1]}^1").strip() or EMPTY_TREE
    except GitError:
        return EMPTY_TREE  # the chain starts at a root commit


def _merged_published(root: Path, rev_args: list[str], base: str) -> tuple[str, ...]:
    """The published commits the pending commits merge in besides ``base``: the boundary commits of the pending range
    that ``base`` does not contain, without those another of them contains (oldest first in topological order)."""
    if base == EMPTY_TREE:
        return ()
    boundaries = [
        ln[1:] for ln in git(root, "rev-list", "--boundary", "--topo-order", *rev_args).split() if ln[:1] == "-"
    ]
    others = [b for b in dict.fromkeys(boundaries) if b != base]
    if not others:
        return ()
    independent = set(git(root, "merge-base", "--independent", base, *others).split())
    return tuple(b for b in reversed(others) if b in independent)


def own_base_tree(root: Path, base: str, merged: Iterable[str] = ()) -> str:
    """The tree of ``base`` merged with the published ``merged`` commits (``git merge-tree``; a conflict leaves its
    markers in the tree, so the run's resolution counts as its own change). Deterministic: the same inputs give the
    same tree, so a ``git_push`` request can name its base as ``base_sha`` plus ``merged``."""
    merged = list(merged)
    if base == EMPTY_TREE:
        return EMPTY_TREE
    tree = git(root, "rev-parse", f"{base}^{{tree}}").strip()
    current = base
    for i, other in enumerate(merged):
        out = git(root, "merge-tree", "--write-tree", "--no-messages", current, other, ok_codes=(0, 1))
        tree = out.split()[0]
        if i < len(merged) - 1:  # chain: merge-tree merges commits, so the intermediate result becomes one
            current = git(
                root, "commit-tree", tree, "-p", current, "-p", other, stdin="own base\n", env=DETERMINISTIC_IDENTITY
            )
            current = current.strip()
    return tree


def plan_push(root: Path, branch: str, *, tracked: bool) -> PushPlan:
    """The commits ``branch`` would push (not on any ``origin`` ref) and the paths of the run's own change.

    ``tracked``: ``origin/<branch>`` exists and was just synced with the remote."""
    root = Path(root)
    head = git(root, "rev-parse", "--verify", f"refs/heads/{branch}^{{commit}}").strip()
    rev_args = [head, "--not", f"--remotes={gitops.ORIGIN}"]
    commits = tuple(git(root, "rev-list", "--reverse", "--topo-order", *rev_args).split())
    if tracked:
        base = git(root, "rev-parse", f"refs/remotes/{gitops.ORIGIN}/{branch}^{{commit}}").strip()
    else:
        base = _new_branch_base(root, head) if commits else head
    if not commits:
        return PushPlan(root, branch, head, base, new_branch=not tracked)
    merged = _merged_published(root, rev_args, base)
    own = own_base_tree(root, base, merged)
    log_args = ("log", "-z", "--format=", "--name-only", "--remerge-diff", "--no-renames", *rev_args)
    history = _names(git(root, *log_args))
    net = _names(git(root, "diff", "-z", "--name-only", "--no-renames", own, head))  # git knows the empty tree
    return PushPlan(
        root, branch, head, base, not tracked, commits, tuple(sorted(history)), tuple(sorted(net)), merged, own
    )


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


# ── early check of the agent's change ────────────────────────────────────────


def _git_output(root: Path, *args: str) -> str | None:
    """``git -C root <args>`` stdout, or ``None`` if it fails; the early agent check must not fail a step when git
    is unavailable or the command fails."""
    try:
        return git(root, *args)
    except (GitError, OSError, subprocess.TimeoutExpired):
        return None


def worktree_head(root: Path) -> str | None:
    """The worktree's ``HEAD`` commit, or ``None`` outside a git worktree (or on an unborn branch)."""
    # A path without a `.git` marker (directory or linked-worktree file) in itself or an ancestor is outside
    # git: skip spawning git, e.g. for scratch workdirs and fake subprocesses in tests.
    if not any((p / ".git").exists() for p in (root, *root.parents)):
        return None
    head = _git_output(root, "rev-parse", "--verify", "--quiet", "HEAD^{commit}")
    if head is None:
        return None
    return head.strip() or None


def _published_in_head(root: Path, base: str, head: str) -> tuple[str, ...]:
    """The maximal published commits (reachable from ``origin`` refs) in ``base..head``, order-agnostic."""
    added = git(root, "rev-list", f"{base}..{head}").split()
    if not added:
        return ()
    published = set(git(root, "rev-list", f"--remotes={gitops.ORIGIN}", "--not", base).split())
    common = [c for c in added if c in published]
    if not common:
        return ()
    independent = set(git(root, "merge-base", "--independent", *common).split())
    return tuple(c for c in common if c in independent)


def changed_paths(root: Path, base: str | None) -> tuple[str, ...]:
    """Paths changed in ``root`` since commit ``base`` (working tree and commits after it) plus untracked files.

    Published commits the run merged in (or fast-forwarded/replayed onto) are not its change: they are part of
    the own base tree, like :func:`plan_push` models it. The listing is repo-root-relative, also from a subpath
    workdir (``-- :/``). It compares the worktree with ``base``, so uncommitted changes that predate ``base`` are
    attributed to the caller's change (callers run on a clean worktree)."""
    if not base:
        return ()
    resolved = _git_output(root, "rev-parse", "--verify", "--quiet", f"{base}^{{commit}}")
    if resolved is None:
        return ()
    base_commit = resolved.strip()
    own = base_commit
    head = worktree_head(root)
    if head and head != base_commit:
        try:
            merged = _published_in_head(root, base_commit, head)
            own = own_base_tree(root, base_commit, merged)
        except (GitError, subprocess.TimeoutExpired):
            own = base_commit
    tracked = _git_output(root, "diff", "-z", "--name-only", "--no-renames", own, "--", ":/")
    untracked = _git_output(root, "ls-files", "-z", "--others", "--exclude-standard", "--full-name", "--", ":/")
    if tracked is None or untracked is None:
        return ()
    return tuple(sorted({*_names(tracked), *_names(untracked)}))


def unwritable_change(root: Path, base: str | None) -> tuple[tuple[str, ...], str] | None:
    """A change in ``root`` since ``base`` that the project's push identity cannot write: ``(paths, permission)``.

    A project hosted elsewhere (explicit ``hosting:`` or the origin remote's host) has no GitHub workflow
    permission check. Only paths the policy routes through a ``push_identity`` with the permission are allowed."""
    paths = changed_paths(root, base)
    if not paths:
        return None
    from .hosting import HostingConfigError, current_spec, is_github_host, repo_host
    from .hosting.select import HOSTING_KEY

    spec = current_spec()
    hosting = str(spec.get(HOSTING_KEY) or "").strip().lower()
    if not hosting:
        try:
            host = repo_host(_git_output(root, "remote", "get-url", gitops.ORIGIN) or "")
        except HostingConfigError:  # a remote helper's URL, for example: not GitHub
            return None
        hosting = "github" if host is None or is_github_host(host) else host
    if hosting != "github":
        return None
    missing = PushPolicy.from_spec(spec).unwritable_workflow_paths(paths)
    return (missing, WORKFLOWS_PERMISSION) if missing else None


# ── the policy ───────────────────────────────────────────────────────────────


class PushBlocked(GitError):
    """The push touches a ``block`` path: refused, nothing pushed."""


class PushRefused(GitError):
    """The push goes to another branch than the run's, to a protected branch, or is a push identity's push that
    touches no ``decide`` path: refused, nothing pushed."""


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


class PushNeedsSquash(GitError):
    """The pending history touches protected paths the net patch does not, and the caller may not squash (the relay,
    whose commits are its session chain): nothing pushed."""


class Verdict(StrEnum):
    """What :func:`evaluate` decides for a push it does not refuse."""

    PUSH = "push"  # push as it is
    SQUASH = "squash"  # squash the pending commits into one first: the history touches what the net patch does not
    DECIDE = "decide"  # a human decides: a git_push request (the net patch touches a decide path)


@dataclass(frozen=True)
class PushSubject:
    """What a push changes: ``branch``, the ``net`` patch's paths and the paths of the pending ``history``."""

    branch: str
    net: frozenset[str] = frozenset()
    history: frozenset[str] = frozenset()


def _refuse(msg: str) -> PushRefused:
    return PushRefused(msg, msg)


def evaluate(context: PushContext, subject: PushSubject, *, as_decision: bool = False) -> Verdict:
    """THE push policy (ADR proposal 0078, decision 8): every push path asks it, with server-owned inputs.

    Raises :class:`PushRefused` (another branch than the run's, a protected branch, a push identity's push without a
    ``decide`` path) or :class:`PushBlocked` (a ``block`` path in the net patch). ``as_decision``: the push of an
    approved ``git_push`` request, as the push identity (its ``decide`` paths are what the human approved)."""
    branch, bound = subject.branch, context.run_branch
    if bound is not None and branch != bound:
        raise (
            _refuse(t("pushtarget.other_branch", branch=branch, bound=bound))
            if bound
            else _refuse(t("pushtarget.unbound", branch=branch))
        )
    if branchprotection.is_protected(branch, context.spec):
        raise _refuse(t("apicommit.blocked_push_to_protected_branch", branch=branch))
    policy = context.policy
    if blocked := policy.matched(subject.net, PolicyAction.BLOCK):
        msg = t("pushpolicy.blocked", branch=branch, paths=", ".join(blocked))
        raise PushBlocked(msg, msg)
    decide = policy.matched(subject.net, PolicyAction.DECIDE)
    if as_decision:
        if not decide:
            raise _refuse(t("pushpolicy.decision_without_decide_path", branch=branch))
        return Verdict.PUSH  # one commit, the net patch: no history reaches the remote
    if decide:
        return Verdict.DECIDE
    protected_history = set(policy.matched(subject.history, PolicyAction.BLOCK)) | set(
        policy.matched(subject.history, PolicyAction.DECIDE)
    )
    return Verdict.SQUASH if protected_history else Verdict.PUSH


def protected_in_history(policy: PushPolicy, plan: PushPlan) -> tuple[str, ...]:
    """The protected paths the pending history touches and the net patch does not (for messages)."""
    paths = set(plan.history) - set(plan.net)
    return tuple(sorted({*policy.matched(paths, PolicyAction.BLOCK), *policy.matched(paths, PolicyAction.DECIDE)}))


# ── applying it to a local branch ────────────────────────────────────────────


def checkout_dir(top: Path, branch: str) -> Path | None:
    """Worktree directory in which ``branch`` is checked out (``None``: nowhere)."""
    current: Path | None = None
    for line in git(top, "worktree", "list", "--porcelain").splitlines():
        if line.startswith("worktree "):
            current = Path(line.removeprefix("worktree "))
        elif line == f"branch refs/heads/{branch}":
            return current
    return None


def squash(plan: PushPlan) -> str:
    """Replace the pending commits of ``plan.branch`` by ONE commit: the head's tree on the push base and the
    published commits the pending ones merged in (:attr:`PushPlan.parents` — a merge stays a merge, so the remote
    branch never presents the merged-in content as the run's own), the messages of the squashed commits (oldest
    first) with their trailers deduplicated at the end (:func:`squash_message`), the head's author. Returns the new
    head.

    The branch moves by compare-and-set from ``plan.head`` (a commit made since the plan is never lost: the squash is
    refused instead); where it is checked out, index and working tree already hold the same tree."""
    root = Path(plan.root)
    if plan.base == EMPTY_TREE:
        raise _refuse(t("pushpolicy.squash_without_base", branch=plan.branch))
    try:
        git(root, "merge-base", "--is-ancestor", plan.base, plan.head)
    except GitError as e:
        # Name the divergence (local head, remote head, merge-base): a pause/reset artifact reads like a real
        # conflict otherwise (issue #850).
        merge_base = _git_output(root, "merge-base", plan.base, plan.head) or "-"
        raise _refuse(
            t(
                "pushpolicy.squash_not_fast_forward",
                branch=plan.branch,
                head=plan.head[:12],
                base=plan.base[:12],
                merge_base=merge_base[:12],
            )
        ) from e
    message = squash_message(root, plan.commits)
    if found := secret_shapes(message):
        raise _refuse(t("pushpolicy.squash_secret", branch=plan.branch, what=", ".join(found)))
    author = git(root, "log", "-1", "--format=%an%x00%ae%x00%ad", "--date=raw", plan.head).strip().split("\0")
    env: dict[str, str] = dict(zip(("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_AUTHOR_DATE"), author, strict=False))
    tree = git(root, "rev-parse", f"{plan.head}^{{tree}}").strip()
    parents = [arg for parent in plan.parents for arg in ("-p", parent)]
    new = git(root, "commit-tree", tree, *parents, stdin=message, env=env).strip()
    try:
        git(root, "update-ref", f"refs/heads/{plan.branch}", new, plan.head)  # CAS: only from the planned head
    except GitError as e:
        raise _refuse(t("pushpolicy.squash_branch_moved", branch=plan.branch, head=plan.head[:12])) from e
    if (checkout := checkout_dir(root, plan.branch)) is not None:
        with contextlib.suppress(GitError):  # same tree: only the index's stat data may be stale
            git(checkout, "update-index", "-q", "--refresh")
    return new


def _split_trailers(root: Path, commit: str) -> tuple[str, list[str]]:
    """``(message without its trailer block, trailers)`` of ``commit``."""
    message = git(root, "log", "-1", "--format=%B", commit).strip()
    raw = git(root, "log", "-1", "--format=%(trailers:only,unfold)", commit)
    trailers = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    if trailers:
        head, sep, last = message.rpartition("\n\n")
        last_lines = [ln.strip() for ln in last.replace("\n ", " ").splitlines() if ln.strip()]
        if sep and set(last_lines) <= set(trailers):
            message = head.rstrip()
    return message, trailers


def squash_message(root: Path, commits: Iterable[str]) -> str:
    """The message of a commit that replaces ``commits``: each one's message without trailers (oldest first,
    separated by a blank line), then the trailers of all of them once each (``Co-authored-by`` keys compare
    case-insensitively, as git does)."""
    bodies: list[str] = []
    trailers: dict[tuple[str, str], str] = {}
    for commit in commits:
        body, found = _split_trailers(Path(root), commit)
        if body and body not in bodies:
            bodies.append(body)
        for line in found:
            key, _, value = line.partition(":")
            trailers.setdefault((key.strip().lower(), value.strip()), line)
    parts = [*bodies, "\n".join(trailers.values())] if trailers else bodies
    return "\n\n".join(p for p in parts if p) + "\n"


def authorize(
    root: Path, branch: str, *, context: PushContext | None = None, may_squash: bool = True
) -> PushPlan | None:
    """Apply :func:`evaluate` to a push of the local ``branch``; returns the plan (``None`` without path rules).

    :data:`Verdict.DECIDE` raises :class:`PushNeedsDecision`; :data:`Verdict.SQUASH` squashes the pending commits
    (:func:`squash`) — or, with ``may_squash=False``, raises :class:`PushNeedsSquash`. Refusals raise as
    :func:`evaluate` does. ``context`` defaults to :meth:`PushContext.current`."""
    context = PushContext.current() if context is None else context
    if not context.policy.active:
        evaluate(context, PushSubject(branch))
        return None
    plan = plan_push(root, branch, tracked=_synced(Path(root), branch))
    verdict = evaluate(context, PushSubject(branch, frozenset(plan.net), frozenset(plan.history)))
    if verdict is Verdict.DECIDE:
        raise PushNeedsDecision(plan, context.policy.matched(plan.net, PolicyAction.DECIDE), context.policy)
    if verdict is Verdict.SQUASH:
        paths = ", ".join(protected_in_history(context.policy, plan))
        if not may_squash:
            msg = t("pushpolicy.needs_squash", branch=branch, paths=paths)
            raise PushNeedsSquash(msg, msg)
        squash(plan)
        plan = plan_push(root, branch, tracked=_synced(Path(root), branch))
        evaluate(context, PushSubject(branch, frozenset(plan.net), frozenset(plan.history)))
    return plan
