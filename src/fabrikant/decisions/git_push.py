"""Kind ``git_push``: a patch pushed as the project's push identity (ADR proposal 0078, decisions 3, 4 and 8).

Subject (immutable, the thing itself — what is shown is what is pushed)::

    {"branch": "fix-7", "base_sha": "<40 hex>", "new_branch": false, "message": "...", "patch": "<git diff>"}

``base_sha`` is the push boundary: the remote branch head, or for a new branch the remote commit the pending commits
start from. Either way it must be published on the remote (reachable from one of its branch heads) and, for a
request made from a push, an ancestor of the run's head. The patch is ``git diff`` text from ``base_sha`` to the
run's head: stored and shown whole. Refused, never cut or masked: over ``FABRIKANT_GIT_PUSH_MAX_CHARS`` (patch and
message together, default 200,000 characters), a binary change
(also one that only ``.gitattributes`` makes non-textual), a rename or copy header, a secret-shaped value in an added
line or the message (a removed secret may be removed: that is the fix), or a patch that does not apply on
``base_sha``. Refused by the push policy every push service asks (:func:`check_policy`, at creation and again before
the push): a request that names no run, or a branch other than its run's bound branch, a protected branch, a
``block`` path, a patch that touches no ``decide`` path, and a symlink or submodule change on a protected path. The paths policy,
review and these checks look at are those ``git apply`` changes on ``base_sha`` (:meth:`Project.applied`), never
the names in the patch headers.

Effect of an approval (:meth:`GitPush.apply`): the patch is applied on ``base_sha`` in a temporary index of the
project repository, the resulting tree is compared with the run's own commit where it is available (mismatch →
failed), and ONE commit is created through the code host as the push identity (:class:`~fabrikant.hosting.SignedPush`,
signed by the host), fast-forward only, never forced. The commit carries the trailer ``Fabrikant-Decision: <id>``
(:data:`DECISION_TRAILER`), its idempotency key. Then the run's local branch is moved to the pushed commit.
Stale: the remote branch moved (or a new branch appeared), or the patch no longer applies.

After a restart (:meth:`GitPush.find_applied`): a commit with the request's trailer and ``base_sha`` as parent on
the remote branch means the effect happened; otherwise it is applied again, which is safe because the push only
succeeds while the remote head is still the one the request saw.
"""

from __future__ import annotations

import contextlib
import functools
import os
import re
import tempfile
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Concatenate, ParamSpec, TypeVar

from .. import config, gitops, pushpolicy, pushtarget
from ..failures import GitError
from ..gitops.auth import origin_url
from ..i18n import t
from ..pushpolicy import DIFF_OPTS, LOCAL_IDENTITY, PolicyAction, PushNeedsDecision, PushPolicy, git
from ..secrets import secret_shapes
from ..validation import validate_branch_name
from .kinds import EffectClass, Kind, SubjectStale, register_kind
from .model import Actor, DecisionRequest, RequestInvalid
from .staleness import cached

KIND = "git_push"
MERGED_MAX = 8  # published commits a request's change may have been merged with (an octopus beyond is refused)
MESSAGE_MAX_CHARS = 10_000  # separate cap of the message; patch and message together are capped by the server setting
FILE_VIEW_MAX_BYTES = 2_000_000  # the expanded file view (not part of the request, so not under its cap)
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
SPECIAL_MODES = frozenset({"120000", "160000"})  # symlink, submodule (gitlink)
# Headers of a rename or copy: the git step diffs with --no-renames, so they are never legitimate here, and the
# header paths would differ from what `git apply` changes.
_RENAME_HEADERS = ("rename from ", "rename to ", "copy from ", "copy to ")
_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")
COAUTHOR_TRAILER = "Co-authored-by"
DECISION_TRAILER = "Fabrikant-Decision"  # idempotency key of the effect commit: the request id
#: Server-set context key holding the commit the effect pushed (the resume reconciles the restored workspace to it).
PUSHED_SHA_CONTEXT = "pushed_sha"


# ── the patch as files ───────────────────────────────────────────────────────


def _unquote(path: str) -> str:
    """A path as git prints it in a patch header (C-quoted when it has unusual characters)."""
    if len(path) >= 2 and path[0] == path[-1] == '"':
        raw = path[1:-1].encode("latin-1", "backslashreplace").decode("unicode_escape")
        return raw.encode("latin-1", "replace").decode("utf-8", "replace")
    return path


def _strip_prefix(path: str) -> str:
    path = _unquote(path)
    return path[2:] if path[:2] in ("a/", "b/") else path


@dataclass
class FilePatch:
    """The part of a patch for one file."""

    path: str
    header: list[str] = field(default_factory=list)
    body: list[str] = field(default_factory=list)

    @property
    def text(self) -> str:
        return "\n".join([*self.header, *self.body])

    @property
    def binary(self) -> bool:
        return any(ln.startswith(("Binary files ", "GIT binary patch")) for ln in self.header + self.body[:1])

    def renamed_paths(self) -> list[str]:
        """Old and new paths of a rename or copy header (empty for a plain change)."""
        return [_unquote(ln.split(" ", 2)[2]) for ln in self.header if ln.startswith(_RENAME_HEADERS)]

    @property
    def deleted(self) -> bool:
        return any(ln.startswith("deleted file mode ") for ln in self.header)

    @property
    def additions(self) -> int:
        return sum(1 for ln in self.body if ln.startswith("+"))

    def added_lines(self) -> list[str]:
        """Content of the added lines (``+`` in a hunk; the ``+++`` file header is not part of the body)."""
        return [ln[1:] for ln in self.body if ln.startswith("+")]

    @property
    def deletions(self) -> int:
        return sum(1 for ln in self.body if ln.startswith("-"))

    def changed_lines(self) -> list[int]:
        """Line numbers (1-based) of the added or changed lines in the new file."""
        out, line = [], 0
        for ln in self.body:
            if m := _HUNK_RE.match(ln):
                line = int(m.group(1))
            elif ln.startswith("+"):
                out.append(line)
                line += 1
            elif ln.startswith(" "):
                line += 1
        return out


def split_patch(patch: str) -> list[FilePatch]:
    """The files of a ``git diff`` text, in patch order."""
    files: list[FilePatch] = []
    cur: FilePatch | None = None
    in_body = False
    for ln in patch.split("\n"):
        if ln.startswith("diff --git "):
            cur = FilePatch(path=_path_from_diff_line(ln), header=[ln])
            files.append(cur)
            in_body = False
        elif cur is None:
            continue
        elif in_body or ln.startswith("@@"):
            in_body = True
            cur.body.append(ln)
        else:
            cur.header.append(ln)
            # The new name, or the old one of a deleted file (its `+++` is /dev/null).
            names_file = ln.startswith("+++ ") or (ln.startswith("--- ") and cur.deleted)
            if names_file and ln[4:] != "/dev/null":
                cur.path = _strip_prefix(ln[4:])
    for f in files:  # a trailing empty line belongs to no hunk
        while f.body and f.body[-1] == "":
            f.body.pop()
    return files


def _path_from_diff_line(line: str) -> str:
    rest = line.removeprefix("diff --git ")
    if rest.startswith('"'):
        end = rest.index('"', 1) + 1 if '"' in rest[1:] else len(rest)
        return _strip_prefix(rest[:end])
    half = (len(rest) - 1) // 2  # "a/<p> b/<p>": both halves are equal without a rename
    return _strip_prefix(rest[:half]) if rest[half] == " " else _strip_prefix(rest.split(" b/", 1)[0])


# ── the project repository ───────────────────────────────────────────────────


@dataclass(frozen=True)
class Project:
    """What the effect needs of a project: its spec, repository top level, origin and policy."""

    name: str
    spec: Mapping[str, Any]
    top: Path
    remote: str
    policy: PushPolicy

    @classmethod
    def load(cls, name: str | None) -> Project:
        from ..specs import load_project  # specs imports pushpolicy; load lazily

        spec = load_project(name) if name else None
        if not name or not spec or spec.get("_error"):
            raise RequestInvalid(t("git_push.project_unusable", project=name, error=(spec or {}).get("_error", "")))
        root = Path(str(spec.get("root") or ""))
        try:
            top = Path(git(root, "rev-parse", "--show-toplevel").strip())
        except (GitError, OSError) as e:
            raise RequestInvalid(t("git_push.project_unusable", project=name, error=e)) from e
        return cls(name, spec, top, origin_url(top, push=True), PushPolicy.from_spec(spec))

    @classmethod
    @contextlib.contextmanager
    def active(cls, name: str | None, *, shared: bool = False) -> Iterator[Project]:
        """The project ``name``; the block runs with its own code-host identity (``github_env_file``) and provider.

        The server checks and applies requests outside a run, where nothing else has activated them: git and the host
        API would then be asked without the project's token. The project is read fresh, because its policy may have
        changed; ``shared`` reuses the one of the current reconcile poll (:func:`cached`)."""
        from ..hosting import spec_context  # hosting imports gitops; load lazily

        proj = cached(("git_push.project", name), lambda: cls.load(name)) if shared else cls.load(name)
        spec = dict(proj.spec)
        with gitops.project_github(spec), spec_context(spec):
            yield proj

    def protected(self, paths: Iterable[str]) -> set[str]:
        paths = list(paths)
        return set(self.policy.matched(paths, PolicyAction.DECIDE)) | set(
            self.policy.matched(paths, PolicyAction.BLOCK)
        )

    def has_object(self, sha: str) -> bool:
        try:
            git(self.top, "cat-file", "-e", f"{sha}^{{commit}}")
        except GitError:
            return False
        return True

    def ensure_base(self, branch: str, base: str) -> None:
        """Make ``base`` available locally (it is a remote commit: fetch the branch, else everything)."""
        if self.has_object(base):
            return
        with contextlib.suppress(GitError), gitops.repo_lock(self.top):
            gitops._git_fetch(self.top, branch)
        if not self.has_object(base):
            with gitops.repo_lock(self.top):
                gitops._git_fetch(self.top)

    def remote_head(self, branch: str) -> str | None:
        """Head of ``branch`` on the remote (asked, not taken from a tracking ref); ``None`` if absent."""
        p = gitops._git_remote(
            self.top,
            "ls-remote",
            "--exit-code",
            "--heads",
            gitops.ORIGIN,
            f"refs/heads/{branch}",
            ok_codes=gitops.LS_REMOTE_OK_CODES,
        )
        return p.stdout.split()[0] if p.returncode == 0 and p.stdout.strip() else None

    def _present(self, shas: list[str]) -> list[str]:
        """Those of ``shas`` that are commits in the local object store (one git call)."""
        if not shas:
            return []
        out = git(self.top, "cat-file", "--batch-check=%(objectname) %(objecttype)", stdin="\n".join(shas) + "\n")
        return [ln.split()[0] for ln in out.splitlines() if ln.endswith(" commit")]

    def published(self, sha: str) -> bool:
        """Whether ``sha`` is on the remote: reachable from one of its branch heads (asked with ``ls-remote``, not
        taken from tracking refs a step could have moved). Fetches once if a head is not available locally."""
        p = gitops._git_remote(self.top, "ls-remote", "--heads", gitops.ORIGIN)
        heads = sorted({ln.split()[0] for ln in p.stdout.splitlines() if ln.strip()})
        if sha in heads:
            return True
        for attempt in range(2):
            present = self._present(heads)
            if present and self.has_object(sha):
                stdin = "\n".join([sha, *(f"^{h}" for h in present)]) + "\n"
                if not git(self.top, "rev-list", "-n", "1", "--stdin", stdin=stdin).strip():
                    return True
            if attempt == 0 and len(present) < len(heads):
                with contextlib.suppress(GitError), gitops.repo_lock(self.top):
                    gitops._git_fetch(self.top)
            else:
                break
        return False

    @contextlib.contextmanager
    def temp_index(self) -> Iterator[dict[str, str]]:
        """A throwaway index in the repository's git dir (the shared object store, no worktree touched)."""
        gitdir = Path(git(self.top, "rev-parse", "--absolute-git-dir").strip())
        fd, name = tempfile.mkstemp(prefix="fabrikant-dr-", suffix=".index", dir=gitdir)
        os.close(fd)
        os.unlink(name)  # git creates it; an empty file is not a valid index
        try:
            yield {"GIT_INDEX_FILE": name}
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(name)

    def patch_base(self, subject: Mapping[str, Any]) -> str:
        """The tree the patch applies to: ``base_sha``, merged with the published ``merged`` commits if any
        (:func:`~fabrikant.pushpolicy.own_base_tree` — the patch is the run's own change, not what it merged in)."""
        return pushpolicy.own_base_tree(self.top, str(subject["base_sha"]), merged_of(subject))

    def apply_on_base(self, subject: Mapping[str, Any], env: Mapping[str, str], *, check: bool = False) -> None:
        """Apply the patch on its base (:meth:`patch_base`) into the index ``env`` names; :class:`GitError` if it does
        not apply."""
        git(self.top, "read-tree", self.patch_base(subject), env=env)
        args = ["apply", "--cached", "--whitespace=nowarn", *(["--check"] if check else []), "-"]
        git(self.top, *args, stdin=str(subject["patch"]), env=env)

    def applied(self, subject: Mapping[str, Any]) -> Applied:
        """The patch applied on its base (:class:`GitError` if it does not apply): its tree and what it changes."""
        self.ensure_base(str(subject["branch"]), str(subject["base_sha"]))
        for sha in merged_of(subject):
            self.ensure_base(str(subject["branch"]), sha)
        with self.temp_index() as env:
            self.apply_on_base(subject, env)
            tree = git(self.top, "write-tree", env=env).strip()
            raw = git(self.top, "diff-index", "--cached", "--raw", "-z", *DIFF_OPTS, self.patch_base(subject), env=env)
        return Applied(tree, _raw_changes(raw))

    def touched(self, subject: Mapping[str, Any]) -> set[str]:
        """Every path the patch changes, as ``git apply`` changes it on ``base_sha`` (not as its headers say)."""
        return set(self.applied(subject).changes)


@dataclass(frozen=True)
class Applied:
    """A patch applied on its base: the resulting ``tree`` and the ``changes`` (path → old and new mode)."""

    tree: str
    changes: Mapping[str, frozenset[str]]

    def special(self, paths: Iterable[str]) -> list[str]:
        """Those of ``paths`` that are or become a symlink or submodule."""
        return sorted(p for p in paths if self.changes.get(p, frozenset()) & SPECIAL_MODES)


def _raw_changes(raw: str) -> dict[str, frozenset[str]]:
    """``path → {old mode, new mode}`` from ``git diff-index --raw -z --no-renames`` output."""
    parts = raw.split("\0")
    out: dict[str, frozenset[str]] = {}
    for meta, path in zip(parts[::2], parts[1::2], strict=False):
        if meta.startswith(":"):
            old, new = meta[1:].split(" ")[:2]
            out[path] = frozenset({old, new})
    return out


def merged_of(subject: Mapping[str, Any]) -> list[str]:
    """The published commits a request's change was merged with (``merged``; none for most requests)."""
    merged = subject.get("merged")
    return [str(sha) for sha in merged] if isinstance(merged, list) else []


def push_context(proj: Project, run_id: str | None) -> pushpolicy.PushContext:
    """The push policy's inputs for a request of run ``run_id``: the project's rules and protected branches, the
    run's bound branch (server state). A request must name its run: :class:`RequestInvalid` otherwise."""
    if not run_id:
        raise RequestInvalid(t("git_push.needs_run"))
    return pushpolicy.PushContext(proj.policy, proj.spec, pushtarget.run_branch(proj.name, run_id))


def check_target(proj: Project, branch: str, run_id: str | None) -> None:
    """The branch half of the push policy, before any git work: the run's bound branch, not a protected one."""
    pushpolicy.evaluate(push_context(proj, run_id), pushpolicy.PushSubject(branch))


def check_policy(proj: Project, branch: str, applied: Applied, run_id: str | None) -> None:
    """Refuse what the push identity never pushes (ADR proposal 0078, decision 8), with the policy every push service
    asks (:func:`~fabrikant.pushpolicy.evaluate`, as a decision's push): another branch than the run's, a protected
    branch, a ``block`` path, no ``decide`` path (:class:`GitError`) — and a symlink or submodule on a protected path
    (:class:`RequestInvalid`). Paths are those of the applied tree: the net patch."""
    context = push_context(proj, run_id)
    pushpolicy.evaluate(context, pushpolicy.PushSubject(branch, frozenset(applied.changes)), as_decision=True)
    if special := applied.special(proj.protected(applied.changes)):
        raise RequestInvalid(t("git_push.special_mode", paths=", ".join(special)))


# ── creating a request from a push ───────────────────────────────────────────


def _message(top: Path, head: str) -> str:
    """The run's head commit message, crediting its author (the builder identity) with a ``Co-authored-by``."""
    message = git(top, "log", "-1", "--format=%B", head).strip() or t("git_push.default_message")
    author = git(top, "log", "-1", "--format=%an <%ae>", head).strip()
    trailer = f"{COAUTHOR_TRAILER}: {author}"
    return message if not author or trailer in message else f"{message}\n\n{trailer}"


def subject_from_plan(needs: PushNeedsDecision) -> tuple[dict[str, Any], dict[str, Any]]:
    """``(subject, context)`` of the request for a push stopped at a ``decide`` path."""
    plan = needs.plan
    top = Path(git(plan.root, "rev-parse", "--show-toplevel").strip())
    if plan.base == pushpolicy.EMPTY_TREE:
        raise RequestInvalid(t("git_push.no_remote_base", branch=plan.branch))
    try:
        git(top, "merge-base", "--is-ancestor", plan.base, plan.head)
    except GitError as e:
        raise RequestInvalid(t("git_push.not_fast_forward", branch=plan.branch)) from e
    # The run's own change: from what the remote has (the base merged with the published commits the run merged in).
    patch = git(top, "diff", *DIFF_OPTS, plan.own_base or plan.base, plan.head, "--", ":/")
    subject: dict[str, Any] = {
        "branch": plan.branch,
        "base_sha": plan.base,
        "new_branch": plan.new_branch,
        "message": _message(top, plan.head),
        "patch": patch,
    }
    if plan.merged:
        subject["merged"] = list(plan.merged)
    context = {"head_sha": plan.head, "protected_paths": list(needs.paths), "commits": len(plan.commits)}
    return subject, context


def request_push(
    needs: PushNeedsDecision,
    *,
    project: str,
    actor: Actor,
    source: str,
    run_id: str | None,
    blocks: bool = True,
) -> DecisionRequest:
    """Create the ``git_push`` request for a push the policy stopped (the subject is the patch, not the branch).

    Mint count per push request: the load-time check is cached once per process (:func:`specs._log_identity_warnings`)
    and warning-only; this request-time check is a fresh mint once per request, using the actual changed paths, so
    an inaccessible installation is refused before a human is asked; the approval then mints the scoped credential
    itself, which is the token the push uses and cannot be reused. That is at most two fresh mints per request.

    ``blocks``: the run waits on the request (git step); ``False`` for a request the run does not wait on (the
    pr_review fixer fails its round and an approval still pushes)."""
    from ..hosting.base import push_needs_workflows
    from .service import create  # service imports the kinds

    proj = Project.load(project)
    try:
        pushpolicy.check_push_identity(proj.spec, remote=proj.remote, workflows=push_needs_workflows(needs.plan.net))
    except pushpolicy.PushIdentityError as e:
        raise RequestInvalid(str(e)) from e
    subject, context = subject_from_plan(needs)
    return create(
        KIND, subject, actor=actor, source=source, project=project, run_id=run_id, context=context, blocks=blocks
    )


# ── the kind ─────────────────────────────────────────────────────────────────


def _require_str(subject: Mapping[str, Any], key: str) -> str:
    value = subject.get(key)
    if not isinstance(value, str) or not value.strip():
        raise RequestInvalid(t("git_push.field_required", key=key))
    return value


def _parse_merged(subject: Mapping[str, Any], base: str) -> list[str]:
    merged = subject.get("merged", [])
    if not isinstance(merged, list) or not all(isinstance(m, str) and SHA_RE.match(m) for m in merged):
        raise RequestInvalid(t("git_push.bad_sha", key="merged"))
    if len(merged) > MERGED_MAX or len(set(merged)) != len(merged) or base in merged:
        raise RequestInvalid(t("git_push.bad_merged", limit=MERGED_MAX))
    return merged


def _parse_fields(subject: Mapping[str, Any]) -> tuple[str, str, str, str, bool, list[str]]:
    """Validate and unpack the scalar fields of a subject (``branch``, ``base_sha``, ``message``, ``patch``,
    ``new_branch`` and ``merged``)."""
    branch = _require_str(subject, "branch")
    try:
        validate_branch_name(branch)
    except ValueError as e:
        raise RequestInvalid(str(e)) from e
    base = _require_str(subject, "base_sha")
    if not SHA_RE.match(base):
        raise RequestInvalid(t("git_push.bad_sha", key="base_sha"))
    message, patch = _require_str(subject, "message"), _require_str(subject, "patch")
    new_branch = subject.get("new_branch", False)
    if not isinstance(new_branch, bool):
        raise RequestInvalid(t("git_push.field_required", key="new_branch"))
    merged = _parse_merged(subject, base)
    unknown = sorted(set(subject) - {"branch", "base_sha", "message", "patch", "new_branch", "merged"})
    if unknown:
        raise RequestInvalid(t("git_push.unknown_fields", fields=", ".join(unknown)))
    return branch, base, message, patch, new_branch, merged


def _check_size(message: str, patch: str) -> None:
    """Refuse a message over its own cap, or patch and message together over the server setting."""
    if len(message) > MESSAGE_MAX_CHARS:
        raise RequestInvalid(t("git_push.message_too_large", size=len(message), limit=MESSAGE_MAX_CHARS))
    size, limit = len(patch) + len(message), config.configured_git_push_max_chars()
    if size > limit:
        raise RequestInvalid(t("git_push.too_large", size=size, limit=limit, env=config.GIT_PUSH_MAX_CHARS_ENV))


def _check_patch(patch: str, message: str) -> None:
    """Refuse an empty, renamed, secret-bearing or non-textual patch (never cut or mask it)."""
    files = split_patch(patch)
    if not files:
        raise RequestInvalid(t("git_push.empty_patch"))
    if renamed := sorted({p for f in files for p in f.renamed_paths()}):
        raise RequestInvalid(t("git_push.rename", paths=", ".join(renamed)))
    # Only what the push adds is checked: a removed or unchanged line is already on the remote, and refusing
    # it would refuse the very change that removes a hardcoded secret.
    added = [ln for f in files for ln in f.added_lines()]
    if found := secret_shapes("\n".join([*added, message])):
        raise RequestInvalid(t("git_push.secret", what=", ".join(found)))
    if binary := [f.path for f in files if f.binary]:
        raise RequestInvalid(t("git_push.binary", paths=", ".join(binary)))


Params = ParamSpec("Params")
Result = TypeVar("Result")


def _with_project(
    method: Callable[Concatenate[GitPush, DecisionRequest, Project, Params], Result],
) -> Callable[Concatenate[GitPush, DecisionRequest, Params], Result]:
    """Call ``method`` with the request's :class:`Project`, under its credentials (:meth:`Project.active`)."""

    @functools.wraps(method)
    def call(self: GitPush, req: DecisionRequest, /, *args: Params.args, **kwargs: Params.kwargs) -> Result:
        with Project.active(req.project) as proj:
            return method(self, req, proj, *args, **kwargs)

    return call


class GitPush(Kind):
    """A protected push, reviewed as a patch and pushed as the push identity."""

    name = KIND
    blocks = True  # default: a run that pushes waits; the pr_review fixer makes non-blocking requests
    effect = EffectClass.EXTERNAL  # reconciled by find_applied (the Fabrikant-Decision trailer)
    reconcile_stale = True  # a moved branch makes a pending request stale before anyone opens it (#378)
    server_context = frozenset({PUSHED_SHA_CONTEXT})  # the pushed commit, server-set by the effect

    def validate(self, subject: Mapping[str, Any], *, project: str | None, run_id: str | None = None) -> dict[str, Any]:
        branch, base, message, patch, new_branch, merged = _parse_fields(subject)
        _check_size(message, patch)
        _check_patch(patch, message)
        stored: dict[str, Any] = {
            "branch": branch,
            "base_sha": base,
            "new_branch": new_branch,
            "message": message,
            "patch": patch,
        }
        if merged:
            stored["merged"] = list(merged)
        with Project.active(project) as proj:
            self._check_on_remote(proj, stored, run_id)
        return stored

    @staticmethod
    def _check_on_remote(proj: Project, stored: Mapping[str, Any], run_id: str | None) -> None:
        """Refuse (:class:`RequestInvalid`) a subject whose branch must not be pushed, whose base commits are not
        published, whose patch does not apply on its base, or whose changes the push policy does not allow."""
        branch = str(stored["branch"])
        try:
            check_target(proj, branch, run_id)  # before any git work; asks the host for its protected branches
        except GitError as e:
            raise RequestInvalid(str(e)) from e
        for sha in (str(stored["base_sha"]), *merged_of(stored)):
            proj.ensure_base(branch, sha)
            if not proj.published(sha):
                raise RequestInvalid(t("git_push.base_not_published", base=sha[:12]))
        try:
            applied = proj.applied(stored)
        except GitError as e:
            raise RequestInvalid(t("git_push.does_not_apply", error=e)) from e
        try:
            check_policy(proj, branch, applied, run_id)
        except GitError as e:
            raise RequestInvalid(str(e)) from e

    def summary(self, req: DecisionRequest) -> str:
        s = req.subject
        files = split_patch(str(s.get("patch", "")))
        first = str(s.get("message", "")).splitlines()[0] if s.get("message") else ""
        return t("git_push.summary", branch=s.get("branch"), n=len(files), message=first)

    def review(self, req: DecisionRequest) -> dict[str, Any]:
        s = req.subject
        files = split_patch(str(s["patch"]))
        protected = set(req.context.get("protected_paths") or [])
        # Under the project's credentials: a base commit missing locally is fetched.
        with contextlib.suppress(RequestInvalid, GitError), Project.active(req.project) as proj:
            protected |= proj.protected(proj.touched(s))  # what git apply changes, not what the headers say
        rows = [
            {
                "path": f.path,
                "protected": f.path in protected,
                "deleted": f.deleted,
                "additions": f.additions,
                "deletions": f.deletions,
                "patch": f.text,
            }
            for f in files
        ]
        rows.sort(key=lambda r: (not r["protected"], r["path"]))
        return {
            "branch": s["branch"],
            "base_sha": s["base_sha"],
            "merged": merged_of(s),
            "new_branch": s["new_branch"],
            "message": s["message"],
            "files": rows,
        }

    def stale_reason(self, req: DecisionRequest) -> str:
        with Project.active(req.project, shared=True) as proj:
            return self._stale_reason(req, proj)

    @staticmethod
    def _stale_reason(req: DecisionRequest, proj: Project) -> str:
        """Stale once the remote branch moved off ``base_sha`` (or, for a new branch, exists now), a base commit is
        not published, or the patch no longer applies on its base. The remote is asked, not a tracking ref; an error
        asking it (or fetching the base) raises — unknown, never stale."""
        s = req.subject
        branch, base = str(s["branch"]), str(s["base_sha"])
        # The project is part of the key: the answer (or error) depends on its credentials.
        remote = cached(("git_push.remote_head", proj.name, str(proj.top), branch), lambda: proj.remote_head(branch))
        if s["new_branch"] and remote is not None:
            return t("git_push.stale_branch_exists", branch=branch, remote=remote[:12])
        if not s["new_branch"] and remote != base:
            return t("git_push.stale_moved", branch=branch, base=base[:12], remote=(remote or "-")[:12])
        proj.ensure_base(branch, base)
        if s["new_branch"] and not proj.published(base):
            return t("git_push.base_not_published", base=base[:12])
        for sha in merged_of(s):
            if not proj.published(sha):
                return t("git_push.base_not_published", base=sha[:12])
        try:
            with proj.temp_index() as env:
                proj.apply_on_base(s, env, check=True)
        except GitError as e:  # local: the patch does not apply on the base (a missing base commit included)
            return t("git_push.stale_does_not_apply", error=e)
        return ""

    @_with_project
    def apply(self, req: DecisionRequest, proj: Project) -> str:
        """Push the reviewed patch. The scoped credential minted here is the push's own token (scoped to the
        repository and the permissions the actual change needs), so this mint is necessary and deliberate."""
        from ..hosting import signed_push_host

        s = req.subject
        check_target(proj, str(s["branch"]), req.run_id)  # again: the policy may have changed since creation
        if reason := self.stale_reason(req):
            raise SubjectStale(reason)
        host = signed_push_host(dict(proj.spec), proj.remote or None)
        if host is None:
            raise RuntimeError(t("pushpolicy.decide_needs_capability"))
        if not proj.policy.identity:
            raise RuntimeError(t("pushpolicy.decide_needs_identity", key=pushpolicy.PUSH_IDENTITY_KEY))
        applied = proj.applied(s)
        check_policy(proj, str(s["branch"]), applied, req.run_id)
        tree, local = applied.tree, self._commit(proj, s, applied.tree, req.id)
        head = str(req.context.get("head_sha") or "")
        if head and proj.has_object(head):
            try:
                git(proj.top, "merge-base", "--is-ancestor", str(s["base_sha"]), head)
            except GitError as e:
                raise RuntimeError(t("git_push.base_not_ancestor", base=str(s["base_sha"])[:12], head=head[:12])) from e
            run_tree = git(proj.top, "rev-parse", f"{head}^{{tree}}").strip()
            if run_tree != tree:
                raise RuntimeError(t("git_push.tree_mismatch", tree=tree[:12], run=run_tree[:12], head=head[:12]))
        from ..hosting.base import push_needs_workflows, push_permissions_context

        with push_permissions_context(workflows=push_needs_workflows(applied.changes)):
            credential = host.scoped_push_credential(proj.remote, proj.policy.identity)
        sha = host.push_commit(
            proj.top,
            proj.remote,
            str(s["branch"]),
            local,
            base=str(s["base_sha"]),
            create=bool(s["new_branch"]),
            credential=credential,
        )
        self._align_local(proj, str(s["branch"]), sha, tree)
        self._remember_pushed_sha(req, sha)
        return t("git_push.pushed", sha=sha, branch=s["branch"], identity=proj.policy.identity)

    @_with_project
    def find_applied(self, req: DecisionRequest, proj: Project) -> str | None:
        """After a restart: the result of an effect that already reached the remote, ``None`` if none did.

        Looks for the effect commit on the remote branch: a commit after ``base_sha`` whose parent is ``base_sha``
        and whose ``Fabrikant-Decision`` trailer is this request's id (and whose further parents are the request's
        ``merged`` commits). Raises if the remote cannot be asked."""
        s = req.subject
        branch, base = str(s["branch"]), str(s["base_sha"])
        remote = proj.remote_head(branch)
        if remote is None:
            return None
        with gitops.repo_lock(proj.top):
            gitops._git_fetch(proj.top, branch)
        span = f"{base}..{remote}" if proj.has_object(base) else remote
        fmt = f"%H %P%x00%(trailers:key={DECISION_TRAILER},valueonly,separator=%x2C)%x1e"
        out = git(proj.top, "log", f"--format={fmt}", "-F", f"--grep={DECISION_TRAILER}: {req.id}", span)
        for entry in filter(None, (e.strip("\n") for e in out.split("\x1e"))):
            shas, _, trailers = entry.partition("\0")
            sha, *parents = shas.split()
            if parents == [base, *merged_of(s)] and req.id in {v.strip() for v in trailers.split(",")}:
                tree = git(proj.top, "rev-parse", f"{sha}^{{tree}}").strip()
                self._align_local(proj, branch, sha, tree)
                self._remember_pushed_sha(req, sha)
                return t("git_push.pushed_found", sha=sha, branch=branch)
        return None

    @staticmethod
    def _remember_pushed_sha(req: DecisionRequest, sha: str) -> None:
        """Record the pushed commit in the request's server-set context (ADR 0078: the resume reconciles to it)."""
        from . import store as decision_store

        decision_store.decision_store().add_context(req.id, {PUSHED_SHA_CONTEXT: sha})

    @staticmethod
    def _commit(proj: Project, subject: Mapping[str, Any], tree: str, request_id: str) -> str:
        """The applied ``tree`` on ``base_sha`` as a local commit whose message carries the request id as
        :data:`DECISION_TRAILER`; a request with ``merged`` commits becomes a merge of them (the merged-in content
        stays theirs on the remote)."""
        parents = [arg for sha in (str(subject["base_sha"]), *merged_of(subject)) for arg in ("-p", sha)]
        message = git(
            proj.top,
            "interpret-trailers",
            "--trailer",
            f"{DECISION_TRAILER}: {request_id}",
            stdin=str(subject["message"]).rstrip("\n") + "\n",
        )
        # A local intermediate commit: the host recreates it as the push identity, so this author never reaches it.
        return git(proj.top, "commit-tree", tree, *parents, stdin=message, env=LOCAL_IDENTITY).strip()

    @staticmethod
    def _align_local(proj: Project, branch: str, sha: str, tree: str) -> None:
        """Move the run's local branch to the pushed commit (later runs check out the remote state anyway).

        Where the branch is checked out, only if its tree is the pushed one (a soft reset then keeps index and
        working tree consistent); elsewhere the ref is moved. Best effort: the push already happened."""
        with contextlib.suppress(GitError), gitops.repo_lock(proj.top):
            gitops._git_fetch(proj.top, branch)
        try:
            git(proj.top, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}")
        except GitError:
            return
        checkout = pushpolicy.checkout_dir(proj.top, branch)
        with contextlib.suppress(GitError):
            if checkout is None:
                git(proj.top, "update-ref", f"refs/heads/{branch}", sha)
            elif git(checkout, "rev-parse", "HEAD^{tree}").strip() == tree:
                git(checkout, "reset", "--soft", sha)

    @_with_project
    def file_view(self, req: DecisionRequest, proj: Project, path: str) -> dict[str, Any]:
        """The file ``path`` at ``base_sha`` with the patch applied, and the changed lines (decision 3: context
        beyond the diff). Derived from the remote base and the subject, never from a worktree."""
        s = req.subject
        files = {f.path: f for f in split_patch(str(s["patch"]))}
        proj.ensure_base(str(s["branch"]), str(s["base_sha"]))
        with proj.temp_index() as env:
            proj.apply_on_base(s, env)
            entry = git(proj.top, "ls-files", "--stage", "-z", "--", f":(literal){path}", env=env).split("\0")[0]
        changed = files[path].changed_lines() if path in files else []
        if not entry:
            if path in files and files[path].deleted:
                return {"path": path, "deleted": True, "content": "", "changed_lines": []}
            raise RequestInvalid(t("git_push.no_such_file", path=path))
        mode, blob = entry.split(" ")[0], entry.split(" ")[1]
        if mode in SPECIAL_MODES:
            raise RequestInvalid(t("git_push.file_not_text", path=path))
        size = int(git(proj.top, "cat-file", "-s", blob).strip())
        if size > FILE_VIEW_MAX_BYTES:
            raise RequestInvalid(t("git_push.file_too_large", path=path, size=size, limit=FILE_VIEW_MAX_BYTES))
        content = git(proj.top, "cat-file", "blob", blob)
        if "\0" in content:
            raise RequestInvalid(t("git_push.file_not_text", path=path))
        return {"path": path, "deleted": False, "content": content, "changed_lines": changed}


register_kind(GitPush())
