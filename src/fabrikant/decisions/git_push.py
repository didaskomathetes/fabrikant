"""Kind ``git_push``: a patch pushed as the project's push identity (ADR proposal 0078, decisions 3, 4 and 8).

Subject (immutable, the thing itself — what is shown is what is pushed)::

    {"branch": "fix-7", "base_sha": "<40 hex>", "new_branch": false, "message": "...", "patch": "<git diff>"}

``base_sha`` is the remote branch head (or, for a new branch, the remote commit the work starts from). The patch is
``git diff`` text from ``base_sha`` to the run's head: stored and shown whole. Refused, never cut or masked: over
:data:`PATCH_MAX_CHARS`, a binary change (also one that only ``.gitattributes`` makes non-textual), a symlink or
submodule change on a protected path, a secret-shaped value, or a patch that does not apply on ``base_sha``.

Effect of an approval (:meth:`GitPush.apply`): the patch is applied on ``base_sha`` in a temporary index of the
project repository, the resulting tree is compared with the run's own commit where it is available (mismatch →
failed), and ONE commit is created through the code host as the push identity (:class:`~fabrikant.hosting.SignedPush`,
signed by the host), fast-forward only, never forced. Then the run's local branch is moved to the pushed commit.
Stale: the remote branch moved (or a new branch appeared), or the patch no longer applies.
"""

from __future__ import annotations

import contextlib
import os
import re
import tempfile
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .. import gitops, pushpolicy
from ..failures import GitError
from ..gitauth import origin_url
from ..i18n import t
from ..pushpolicy import PolicyAction, PushNeedsDecision, PushPolicy, git
from ..secrets import secret_shapes
from ..validation import validate_branch_name
from .kinds import Kind, SubjectStale, register_kind
from .model import Actor, DecisionRequest, RequestInvalid

KIND = "git_push"
PATCH_MAX_CHARS = 200_000  # whole patch and message: larger requests are refused, never shown cut
MESSAGE_MAX_CHARS = 10_000
FILE_VIEW_MAX_BYTES = 2_000_000  # the expanded file view (not part of the request, so not under its cap)
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
SPECIAL_MODES = frozenset({"120000", "160000"})  # symlink, submodule (gitlink)
_DIFF_OPTS = ("--no-color", "--no-ext-diff", "--no-textconv", "--no-renames", "--full-index")
# Author of the local intermediate commit; the host recreates it as the push identity, so it never reaches the remote.
_LOCAL_AUTHOR = {
    "GIT_AUTHOR_NAME": "fabrikant",
    "GIT_AUTHOR_EMAIL": "fabrikant@localhost",
    "GIT_COMMITTER_NAME": "fabrikant",
    "GIT_COMMITTER_EMAIL": "fabrikant@localhost",
}
_MODE_HEADERS = ("new file mode ", "deleted file mode ", "old mode ", "new mode ")
_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")
COAUTHOR_TRAILER = "Co-authored-by"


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

    @property
    def modes(self) -> set[str]:
        modes = {ln.rsplit(" ", 1)[-1] for ln in self.header if ln.startswith(_MODE_HEADERS)}
        modes |= {ln.split(" ")[2] for ln in self.header if ln.startswith("index ") and ln.count(" ") == 2}
        return modes

    @property
    def deleted(self) -> bool:
        return any(ln.startswith("deleted file mode ") for ln in self.header)

    @property
    def additions(self) -> int:
        return sum(1 for ln in self.body if ln.startswith("+"))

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

    def protected(self, paths: list[str]) -> set[str]:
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

    def apply_on_base(self, subject: Mapping[str, Any], env: Mapping[str, str], *, check: bool = False) -> None:
        """Apply the patch on ``base_sha`` into the index ``env`` names; :class:`GitError` if it does not apply."""
        git(self.top, "read-tree", str(subject["base_sha"]), env=env)
        args = ["apply", "--cached", "--whitespace=nowarn", *(["--check"] if check else []), "-"]
        git(self.top, *args, stdin=str(subject["patch"]), env=env)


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
    patch = git(top, "diff", *_DIFF_OPTS, plan.base, plan.head, "--", ":/")
    subject = {
        "branch": plan.branch,
        "base_sha": plan.base,
        "new_branch": plan.new_branch,
        "message": _message(top, plan.head),
        "patch": patch,
    }
    context = {"head_sha": plan.head, "protected_paths": list(needs.paths), "commits": len(plan.commits)}
    return subject, context


def request_push(
    needs: PushNeedsDecision, *, project: str, actor: Actor, source: str, run_id: str | None
) -> DecisionRequest:
    """Create the ``git_push`` request for a push the policy stopped (the subject is the patch, not the branch)."""
    from .service import create  # service imports the kinds

    subject, context = subject_from_plan(needs)
    return create(KIND, subject, actor=actor, source=source, project=project, run_id=run_id, context=context)


# ── the kind ─────────────────────────────────────────────────────────────────


def _require_str(subject: Mapping[str, Any], key: str) -> str:
    value = subject.get(key)
    if not isinstance(value, str) or not value.strip():
        raise RequestInvalid(t("git_push.field_required", key=key))
    return value


class GitPush(Kind):
    """A protected push, reviewed as a patch and pushed as the push identity."""

    name = KIND
    blocks = True

    def validate(self, subject: Mapping[str, Any], *, project: str | None) -> dict[str, Any]:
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
        unknown = sorted(set(subject) - {"branch", "base_sha", "message", "patch", "new_branch"})
        if unknown:
            raise RequestInvalid(t("git_push.unknown_fields", fields=", ".join(unknown)))
        size = len(patch) + len(message)
        if size > PATCH_MAX_CHARS or len(message) > MESSAGE_MAX_CHARS:
            raise RequestInvalid(t("git_push.too_large", size=size, limit=PATCH_MAX_CHARS))
        if found := secret_shapes(patch + "\n" + message):
            raise RequestInvalid(t("git_push.secret", what=", ".join(found)))
        files = split_patch(patch)
        if not files:
            raise RequestInvalid(t("git_push.empty_patch"))
        if binary := [f.path for f in files if f.binary]:
            raise RequestInvalid(t("git_push.binary", paths=", ".join(binary)))
        proj = Project.load(project)
        protected = proj.protected([f.path for f in files])
        if special := [f.path for f in files if f.path in protected and f.modes & SPECIAL_MODES]:
            raise RequestInvalid(t("git_push.special_mode", paths=", ".join(special)))
        stored = {"branch": branch, "base_sha": base, "new_branch": new_branch, "message": message, "patch": patch}
        proj.ensure_base(branch, base)
        with proj.temp_index() as env:
            try:
                proj.apply_on_base(stored, env, check=True)
            except GitError as e:
                raise RequestInvalid(t("git_push.does_not_apply", error=e)) from e
        return stored

    def summary(self, req: DecisionRequest) -> str:
        s = req.subject
        files = split_patch(str(s.get("patch", "")))
        first = str(s.get("message", "")).splitlines()[0] if s.get("message") else ""
        return t("git_push.summary", branch=s.get("branch"), n=len(files), message=first)

    def review(self, req: DecisionRequest) -> dict[str, Any]:
        s = req.subject
        files = split_patch(str(s["patch"]))
        protected = set(req.context.get("protected_paths") or [])
        with contextlib.suppress(RequestInvalid, GitError):
            protected |= Project.load(req.project).protected([f.path for f in files])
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
            "new_branch": s["new_branch"],
            "message": s["message"],
            "files": rows,
        }

    def stale_reason(self, req: DecisionRequest) -> str:
        s = req.subject
        proj = Project.load(req.project)
        remote = proj.remote_head(str(s["branch"]))
        if s["new_branch"] and remote is not None:
            return t("git_push.stale_branch_exists", branch=s["branch"], remote=remote[:12])
        if not s["new_branch"] and remote != s["base_sha"]:
            return t(
                "git_push.stale_moved", branch=s["branch"], base=str(s["base_sha"])[:12], remote=(remote or "-")[:12]
            )
        try:
            proj.ensure_base(str(s["branch"]), str(s["base_sha"]))
            with proj.temp_index() as env:
                proj.apply_on_base(s, env, check=True)
        except GitError as e:
            return t("git_push.stale_does_not_apply", error=e)
        return ""

    def apply(self, req: DecisionRequest) -> str:
        from ..hosting import signed_push_host

        s = req.subject
        proj = Project.load(req.project)
        if reason := self.stale_reason(req):
            raise SubjectStale(reason)
        host = signed_push_host(dict(proj.spec), proj.remote or None)
        if host is None:
            raise RuntimeError(t("pushpolicy.decide_needs_capability"))
        if not proj.policy.identity:
            raise RuntimeError(t("pushpolicy.decide_needs_identity", key=pushpolicy.PUSH_IDENTITY_KEY))
        tree, local = self._commit(proj, s)
        head = str(req.context.get("head_sha") or "")
        if head and proj.has_object(head):
            run_tree = git(proj.top, "rev-parse", f"{head}^{{tree}}").strip()
            if run_tree != tree:
                raise RuntimeError(t("git_push.tree_mismatch", tree=tree[:12], run=run_tree[:12], head=head[:12]))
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
        return t("git_push.pushed", sha=sha, branch=s["branch"], identity=proj.policy.identity)

    @staticmethod
    def _commit(proj: Project, subject: Mapping[str, Any]) -> tuple[str, str]:
        """``(tree, commit)``: the patch applied on ``base_sha`` as a local single-parent commit."""
        proj.ensure_base(str(subject["branch"]), str(subject["base_sha"]))
        with proj.temp_index() as env:
            proj.apply_on_base(subject, env)
            tree = git(proj.top, "write-tree", env=env).strip()
        base = str(subject["base_sha"])
        commit = git(proj.top, "commit-tree", tree, "-p", base, stdin=str(subject["message"]), env=_LOCAL_AUTHOR)
        return tree, commit.strip()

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
        checkout = _checkout_dir(proj.top, branch)
        with contextlib.suppress(GitError):
            if checkout is None:
                git(proj.top, "update-ref", f"refs/heads/{branch}", sha)
            elif git(checkout, "rev-parse", "HEAD^{tree}").strip() == tree:
                git(checkout, "reset", "--soft", sha)

    def file_view(self, req: DecisionRequest, path: str) -> dict[str, Any]:
        """The file ``path`` at ``base_sha`` with the patch applied, and the changed lines (decision 3: context
        beyond the diff). Derived from the remote base and the subject, never from a worktree."""
        s = req.subject
        proj = Project.load(req.project)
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


def _checkout_dir(top: Path, branch: str) -> Path | None:
    """Worktree directory in which ``branch`` is checked out (``None``: nowhere)."""
    current: Path | None = None
    for line in git(top, "worktree", "list", "--porcelain").splitlines():
        if line.startswith("worktree "):
            current = Path(line.removeprefix("worktree "))
        elif line == f"branch refs/heads/{branch}":
            return current
    return None


register_kind(GitPush())
