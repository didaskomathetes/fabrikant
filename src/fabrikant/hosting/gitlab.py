"""GitLab adapter for the hosting port (ADR 0062).

Implements the :class:`~fabrikant.hosting.base.Provider` contract over the GitLab
REST API v4 (``https://<host>/api/v4``). Auth is a ``PRIVATE-TOKEN`` header; the
token is resolved per call by role (ADR 0010, ADR 0062 amendment 2026-12-24, see
``GITLAB_ROLE_TOKEN_ENV``): a role-specific project access token env var
(``FABRIKANT_GITLAB_BUILDER_TOKEN`` for ``dev``, ``FABRIKANT_GITLAB_REVIEWER_TOKEN``
for ``reviewer``) wins, then the single ``FABRIKANT_GITLAB_TOKEN`` (env) or the token
file ``~/.config/gitlab/token`` (overridable via ``FABRIKANT_GITLAB_TOKEN_FILE``).

The host's version and capabilities are registered once from ``GET /version``
(see :meth:`GitLabProvider.capabilities` / :class:`GitLabCapabilities`). Endpoints
that vary by version or are disabled on restricted instances (e.g. the modern
per-file diffs endpoint, the issue ``.../labels`` sub-endpoint) are handled with
supported fallbacks.

Differences from GitHub that are documented gaps (see ADR 0062):

- ``update_branch`` has no GitLab equivalent → :class:`HostingNotSupported`.
- ``post_review`` maps ``APPROVE`` to the approve endpoint (its text follows as a note)
  and ``REQUEST_CHANGES`` to a note (GitLab has no "request changes" review state).
- ``merge_pr`` ignores ``method`` (squash/merge/rebase is a branch setting, not a
  per-merge parameter on GitLab).
- native issue dependencies are GitHub-only → :class:`HostingNotSupported`; issue links are used for related issues.
- ``branch_rules`` (protected-branch detection, ADR proposal 0078) is not implemented
  yet → :class:`HostingNotSupported`; the default branch (``GET /projects/:id``), the configured
  ``protected_branches`` and the built-in ones still apply.
- merge queues (``merge_queue``, ``merge_queue_status``, ``enqueue_pr``): merge trains are not driven yet →
  :class:`HostingNotSupported`; ``pr_merge`` with ``queue: always`` fails with that message, ``queue: auto`` merges
  directly as before.
- ``required_checks`` (pipeline state of the head) is not implemented yet → :class:`HostingNotSupported`; ``pr_merge``
  does not run update-branch on GitLab, so nothing waits for it.
"""

from __future__ import annotations

import io
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .. import httpsafe, netretry, secrets
from ..failures import is_auth_rejection
from ..gitops.env import basic_auth_headers
from .base import (
    Comment,
    Commit,
    CompareResult,
    FileChange,
    HostingConfigError,
    HostingError,
    HostingNotSupported,
    HostingRefused,
    Issue,
    Provider,
    PullRequest,
    RepoRef,
    Review,
    WebhookEvent,
    is_github_host,
    repo_host,
)
from .registry import register_provider

DEFAULT_TOKEN_FILE = "~/.config/gitlab/token"  # nosec B105 # token path or env var name, not a secret
TOKEN_ENV = "FABRIKANT_GITLAB_TOKEN"  # nosec B105 # token path or env var name, not a secret
TOKEN_FILE_ENV = "FABRIKANT_GITLAB_TOKEN_FILE"  # nosec B105 # token path or env var name, not a secret
# Role -> env var holding that role's project access token. GitLab has no GitHub Apps;
# per-project access tokens (selectable role + scopes, one bot user each) are the
# scoped analogue. `dev` is the builder (Developer, pushes), `reviewer` posts reviews
# without `write_repository` (Developer). Every write still needs the indivisible
# `api` scope. Only roles with an actual caller have a token here (ADR 0062 amendment
# 2026-12-24, decision 3).
GITLAB_ROLE_TOKEN_ENV = {  # nosec B105 # env var names, not secrets
    "dev": "FABRIKANT_GITLAB_BUILDER_TOKEN",
    "reviewer": "FABRIKANT_GITLAB_REVIEWER_TOKEN",
}
GITLAB_ROLES = tuple(GITLAB_ROLE_TOKEN_ENV)

_BAD_REF = "unparseable GitLab repo ref"

# Host / base-URL resolution for the registry factory (ADR 0063).
GITLAB_HOST_ENV = "FABRIKANT_GITLAB_HOST"
DEFAULT_GITLAB_HOST = "gitlab.com"
GITLAB_HOST_KEY = "gitlab_host"
GITLAB_BASE_URL_KEY = "gitlab_base_url"

# GitLab MR state values (the steps speak GitHub's ``open``/``closed``).
_MR_STATE_MAP = {"open": "opened", "closed": "closed", "merged": "merged", "all": "all"}
# What GitHub's ``closed`` means for merge requests: closed without merging, or merged.
_CLOSED_MR_STATES = ("closed", "merged")
# ``detailed_merge_status`` values while GitLab still computes whether a merge request can be merged (also the
# pending values of the older ``merge_status``, read where ``detailed_merge_status`` is missing).
_MERGE_STATUS_PENDING = frozenset({"checking", "unchecked", "preparing", "approvals_syncing"})
_MERGE_STATUS_WAIT_S = 60.0
_MERGE_STATUS_POLL_S = 2.0
_STATE_FROM_GITLAB = {"opened": "open"}  # the normalized state is GitHub's vocabulary

# The MR diff is computed asynchronously after the MR is created; poll briefly for it.
_DIFF_POLL_TIMEOUT_S = 10.0
_DIFF_POLL_INTERVAL_S = 1.0

# ``ship`` pushes the branch and ``pr`` creates the merge request right after; GitLab processes the push
# asynchronously, so for a short time it rejects the MR with 400 ``source_branch does not exist``. Only
# that response is retried (the rejected POST created nothing), with a bounded backoff — ~7 s in total.
_CREATE_PR_BRANCH_WAITS_S = (1.0, 2.0, 4.0)

# Git over HTTP takes the token as the password of any non-empty user name; GitLab recommends this one.
_GIT_USER = "oauth2"
_GIT_SCHEMES = ("https", "http")

# Notes come newest first by default; the port promises the oldest first.
_NOTES_ORDER = "order_by=created_at&sort=asc"
_PAGE_SIZE = 100  # GitLab's maximum ``per_page``
ERROR_DETAIL_CHARS = 300  # of an error response body, for diagnostics

# Oldest GitLab with the modern per-file diffs endpoint (``/merge_request_diffs/:id``).
_MIN_MR_DIFFS_VERSION = (14, 0)


def gitlab_token(role: str = "dev") -> str:
    """Resolve the GitLab token for ``role``: the role's env var, else the single
    ``FABRIKANT_GITLAB_TOKEN`` env, else the token file.

    Raises:
        HostingConfigError: unknown ``role``.
        HostingError: no token available for the role.
    """
    env_key = GITLAB_ROLE_TOKEN_ENV.get(role)
    if env_key is None:
        raise HostingConfigError(f"unknown GitLab role: {role!r} (allowed: {list(GITLAB_ROLES)})")
    for key in (env_key, TOKEN_ENV):
        tok = os.environ.get(key, "").strip()
        if tok:
            secrets.register_secret(tok)
            return tok
    path = Path(os.environ.get(TOKEN_FILE_ENV, DEFAULT_TOKEN_FILE)).expanduser()
    if path.is_file():
        tok = path.read_text().strip()
        if tok:
            secrets.register_secret(tok)
            return tok
    raise HostingError(f"no GitLab token for role {role!r} (set {env_key} or {TOKEN_ENV}, or write {path})")


def _parse_version(raw: str) -> tuple[int, ...]:
    """Parse a GitLab version string into a comparable tuple (``"19.5.8-ee"`` → ``(19, 5, 8)``)."""
    core = raw.split("-", 1)[0]
    parts = [int(p) for p in ("".join(ch for ch in seg if ch.isdigit()) or "0" for seg in core.split("."))]
    return tuple(parts)


@dataclass(frozen=True)
class GitLabCapabilities:
    """Version- and instance-specific capabilities of a GitLab host (ADR 0062).

    Registered once per provider from ``GET /version``. ``mr_diffs_endpoint`` reflects
    the version gate for the modern per-file diffs endpoint; restricted instances may
    still disable it, so callers fall back to the deprecated ``/changes`` endpoint on
    404/405.
    """

    version: str
    version_tuple: tuple[int, ...]
    enterprise: bool
    mr_diffs_endpoint: bool


def _label_names(raw: dict) -> list[str]:
    labels = raw.get("labels") or []
    if isinstance(labels, list):
        return [str(x) for x in labels]
    return [s.strip() for s in str(labels).split(",") if s.strip()]


def _merge_status(raw: dict) -> str:
    """Merge status of a merge request; ``merge_status`` where ``detailed_merge_status`` is missing (GitLab < 15.6)."""
    return str(raw.get("detailed_merge_status") or raw.get("merge_status") or "")


def _milestone_id(raw: dict) -> int | None:
    """The GitLab milestone id of an issue payload; ``None`` when unset or malformed."""
    milestone = raw.get("milestone")
    if not isinstance(milestone, dict):
        return None
    value = milestone.get("id", milestone.get("iid"))
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _issue_from(raw: dict) -> Issue:
    number = int(raw["iid"])
    raw_id = raw.get("id")
    issue_id = int(raw_id) if raw_id is not None and not isinstance(raw_id, bool) else number
    author = raw.get("author") or {}
    return Issue(
        number=number,
        title=str(raw.get("title", "")),
        body=str(raw.get("description") or ""),
        state=_STATE_FROM_GITLAB.get(str(raw.get("state", "")), str(raw.get("state", ""))),
        labels=_label_names(raw),
        url=str(raw.get("web_url", "")),
        is_pr=False,
        milestone=_milestone_id(raw),
        id=issue_id,
        raw=raw,
        author=str(author.get("username", "")),
    )


def _pr_from(raw: dict) -> PullRequest:
    source, target = raw.get("source_project_id"), raw.get("target_project_id")
    state = str(raw.get("state", ""))
    author = raw.get("author") or {}
    return PullRequest(
        number=int(raw["iid"]),
        title=str(raw.get("title", "")),
        body=str(raw.get("description") or ""),
        state=_STATE_FROM_GITLAB.get(state, state),
        labels=_label_names(raw),
        url=str(raw.get("web_url", "")),
        head_ref=str(raw.get("source_branch", "")),
        head_sha=str(raw.get("sha", "") or (raw.get("head_sha", ""))),
        base_ref=str(raw.get("target_branch", "")),
        mergeable=None,
        raw=raw,
        from_fork=source is None or source != target,
        updated_at=str(raw.get("updated_at") or ""),
        author=str(author.get("username", "")),
    )


def _comment_from(raw: dict) -> Comment:
    author = raw.get("author") or {}
    return Comment(
        id=int(raw.get("id", 0)),
        author=str(author.get("username", "")),
        body=str(raw.get("body") or ""),
        created_at=str(raw.get("created_at", "")),
        url=str(raw.get("web_url", "")),
        raw=raw,
    )


def _review_from_note(raw: dict) -> Review:
    """A merge-request note as a review. GitLab has no review object (state is always ``""``).

    The engine's reviews are notes carrying its verdict marker; mapping notes keeps the
    idempotency rule ("at most one review per SHA") working on GitLab.
    """
    author = raw.get("author") or {}
    return Review(
        author=str(author.get("username", "")),
        body=str(raw.get("body") or ""),
        state="",
        submitted_at=str(raw.get("created_at", "")),
        raw=raw,
    )


def _edit_payload(title: str | None, body: str | None, state: str | None) -> dict[str, Any]:
    """Update payload of an issue or merge request (GitLab: ``description``, ``state_event``)."""
    payload: dict[str, Any] = {}
    if title is not None:
        payload["title"] = title
    if body is not None:
        payload["description"] = body
    if state is not None:
        payload["state_event"] = "close" if state == "closed" else "reopen"
    return payload


def _commit_from(raw: dict) -> Commit:
    return Commit(
        sha=str(raw.get("id", "")),
        message=str(raw.get("message") or raw.get("title") or ""),
        parents=[str(p) for p in raw.get("parent_ids") or []],
        committed_at=str(raw.get("committed_date") or raw.get("created_at") or ""),
        raw=raw,
    )


def _unified_diff(change: dict) -> str:
    """One changed file as a git diff: GitLab sends the hunks without the file headers."""
    old, new = str(change.get("old_path", "")), str(change.get("new_path", ""))
    old = old or new
    source = "/dev/null" if change.get("new_file") else f"a/{old}"
    target = "/dev/null" if change.get("deleted_file") else f"b/{new}"
    hunks = str(change.get("diff", ""))
    if hunks and not hunks.endswith("\n"):
        hunks += "\n"
    return f"diff --git a/{old} b/{new}\n--- {source}\n+++ {target}\n{hunks}"


def _file_from(raw: dict) -> FileChange:
    diff = str(raw.get("diff", "") or "")
    additions = sum(1 for line in diff.splitlines() if line.startswith("+") and not line.startswith("+++"))
    deletions = sum(1 for line in diff.splitlines() if line.startswith("-") and not line.startswith("---"))
    if raw.get("new_file"):
        status = "added"
    elif raw.get("deleted_file"):
        status = "removed"
    elif raw.get("renamed_file"):
        status = "renamed"
    else:
        status = "modified"
    return FileChange(
        path=str(raw.get("new_path", "")),
        status=status,
        additions=additions,
        deletions=deletions,
        patch=diff,
        raw=raw,
    )


def _with_detail(error: urllib.error.HTTPError) -> urllib.error.HTTPError:
    """``error`` with the start of GitLab's response body in its message ("HTTP Error 400: Bad Request"
    alone does not say what was rejected). The body stays readable for callers that inspect it."""
    body = error.read()
    detail = body.decode(errors="replace").strip()[:ERROR_DETAIL_CHARS]
    message = f"{error.reason}: {detail}" if detail else str(error.reason)
    return urllib.error.HTTPError(error.filename, error.code, message, error.headers, io.BytesIO(body))


def _is_missing_source_branch(error: urllib.error.HTTPError) -> bool:
    """True only for the 400 that says the MR's source branch is unknown — GitLab's async push handling.

    The response body is parsed as JSON (``{"message": {"source_branch": ["does not exist"]}}``), never
    matched as free text. The stream position is restored so the error stays readable when it is raised.
    """
    if error.code != 400:
        return False
    body = error.read()
    fp = getattr(error, "fp", None)
    if fp is not None:
        fp.seek(0)  # keep the body readable for the caller when the error is raised
    try:
        payload = json.loads(body)
    except ValueError:  # not JSON (empty body, html error page, ...) → not the push race
        return False
    message = payload.get("message") if isinstance(payload, dict) else None
    if not isinstance(message, dict):
        return False
    branch = message.get("source_branch")
    details = branch if isinstance(branch, list) else (branch,)
    return any(isinstance(d, str) and "does not exist" in d for d in details)


class GitLabProvider(Provider):
    """GitLab adapter (REST API v4)."""

    name = "gitlab"

    def __init__(self, host: str = "gitlab.com", base_url: str | None = None, role: str = "dev"):
        if role not in GITLAB_ROLES:
            raise HostingConfigError(f"unknown GitLab role: {role!r} (allowed: {list(GITLAB_ROLES)})")
        self._role = role
        self._host = host
        # ``base_url`` overrides the default ``https://<host>/api/v4`` — useful for
        # local/dev or self-hosted instances served over plain http (e.g. a container).
        self._base = (base_url or f"https://{host}/api/v4").rstrip("/")
        self._version_cache: dict | None = None
        self._capabilities: GitLabCapabilities | None = None
        self._project_ids: dict[str, int | str] = {}
        self._issue_iids: dict[int, int] = {}

    # -- version / capabilities (ADR 0062) -----------------------------------
    def _version_info(self) -> dict:
        """The ``GET /version`` payload, fetched once and cached."""
        cache = self._version_cache
        if cache is None:
            cache = self._request("GET", "/version") or {}
            self._version_cache = cache
        return cache

    def capabilities(self) -> GitLabCapabilities:
        """The registered :class:`GitLabCapabilities` for this host (fetched once)."""
        if self._capabilities is None:
            info = self._version_info()
            version = str(info.get("version", ""))
            vt = _parse_version(version)
            self._capabilities = GitLabCapabilities(
                version=version,
                version_tuple=vt,
                enterprise=bool(info.get("enterprise", False)),
                mr_diffs_endpoint=vt >= _MIN_MR_DIFFS_VERSION,
            )
        return self._capabilities

    @property
    def version(self) -> str:
        """The GitLab instance version string (e.g. ``"19.5.8-ee"``)."""
        return self.capabilities().version

    def has_credentials(self) -> bool:
        try:
            return bool(gitlab_token(self._role))
        except HostingError:
            return False

    # -- plumbing ------------------------------------------------------------
    def _pid(self, ref: str) -> str:
        """URL-encoded project path (``owner/name`` → ``owner%2Fname``)."""
        r = self.parse_repo(ref)
        return urllib.parse.quote(r.slug, safe="")

    def _request(self, method: str, path: str, payload: dict | None = None, *, raw: bool = False) -> Any:
        """A GitLab REST call with retry on transient network errors (like ``gitops._gh_request``; writes
        only if replay-safe, ``netretry.may_replay``).

        ``raw=True`` returns the decoded body text (for diff endpoints); otherwise the
        parsed JSON. HTTP errors (4xx/5xx) propagate as :class:`urllib.error.HTTPError`, with the start of
        GitLab's error body in the message.
        """
        url = f"{self._base}{path}"
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(
            url,
            data=data,
            method=method,
            headers={
                "PRIVATE-TOKEN": gitlab_token(self._role),
                "Content-Type": "application/json",
                "User-Agent": "fabrikant",
            },
        )
        waits = netretry.delays()
        for attempt in range(len(waits) + 1):
            try:
                with httpsafe.urlopen(req, timeout=60) as r:
                    body = r.read()
                    break
            except urllib.error.HTTPError as e:
                if is_auth_rejection(e.code, e.headers):
                    detail = e.read().decode(errors="replace")[:ERROR_DETAIL_CHARS]  # diagnostics on the port error
                    raise HostingRefused(int(e.code), str(e), detail) from e
                raise _with_detail(e) from e
            except (urllib.error.URLError, ConnectionError, TimeoutError) as e:
                if attempt == len(waits) or not netretry.may_replay(method, e):
                    raise
                time.sleep(waits[attempt])
        else:  # pragma: no cover
            raise AssertionError("unreachable")
        if raw:
            return body.decode()
        return json.loads(body) if body else {}

    # -- repo / urls ---------------------------------------------------------
    def parse_repo(self, ref: str) -> RepoRef:
        ref = (ref or "").strip()
        if ref.startswith("git@"):
            host, _, path = ref[len("git@") :].partition(":")
            owner, _, name = path.partition("/")
            if not host or not owner or not name:
                raise HostingConfigError(_BAD_REF)
            return RepoRef(host, owner, name.removesuffix(".git"))
        if "://" in ref:
            host = repo_host(ref)
            if not host:
                raise HostingConfigError(_BAD_REF)
            owner, _, name = urllib.parse.urlsplit(ref).path.strip("/").partition("/")
            if not owner or not name:
                raise HostingConfigError(_BAD_REF)
            return RepoRef(host, owner, name.removesuffix(".git"))
        owner, _, name = ref.partition("/")
        if not owner or not name:
            shown = "" if "@" in ref else f": {ref!r}"  # never a part of a password
            raise HostingConfigError(f"{_BAD_REF}{shown}")
        return RepoRef(self._host, owner, name.removesuffix(".git"))

    # -- issues --------------------------------------------------------------
    def _remember_issue(self, ref: str, raw: dict) -> Issue:
        """Cache the project id and global-id → iid mapping of a GitLab issue payload."""
        issue = _issue_from(raw)
        project_id = raw.get("project_id")
        if isinstance(project_id, (int, str)) and not isinstance(project_id, bool):
            self._project_ids[self._pid(ref)] = project_id
        if raw.get("id") is not None and issue.id is not None:
            self._issue_iids[issue.id] = issue.number
        return issue

    def _project_id(self, ref: str) -> int | str:
        """Numeric project id for issue-link payloads (falls back to the URL-encoded path)."""
        pid = self._pid(ref)
        cached = self._project_ids.get(pid)
        if cached is not None:
            return cached
        info = self._request("GET", f"/projects/{pid}") or {}
        project_id = info.get("id") if isinstance(info, dict) else None
        value: int | str = project_id if isinstance(project_id, int) and not isinstance(project_id, bool) else pid
        self._project_ids[pid] = value
        return value

    def create_issue(self, ref, title, body="", labels=None, milestone=None):
        payload: dict[str, Any] = {"title": title, "description": body}
        if labels:
            payload["labels"] = ",".join(labels)
        if milestone is not None:
            payload["milestone_id"] = milestone
        return self._remember_issue(ref, self._request("POST", f"/projects/{self._pid(ref)}/issues", payload))

    def get_issue(self, ref, number):
        return self._remember_issue(ref, self._request("GET", f"/projects/{self._pid(ref)}/issues/{number}"))

    def edit_issue(self, ref, number, *, title=None, body=None, state=None, state_reason=None, duplicate_issue_id=None):
        # ``state_reason``/``duplicate_issue_id`` have no GitLab equivalent → ignored (ADR 0062).
        payload = _edit_payload(title, body, state)
        return self._remember_issue(ref, self._request("PUT", f"/projects/{self._pid(ref)}/issues/{number}", payload))

    def add_labels(self, ref, number, labels):
        if not labels:
            return
        # The ``.../labels`` sub-endpoint is disabled on some instances; the issue
        # update's ``add_labels`` param is the supported, idempotent way to add.
        self._request("PUT", f"/projects/{self._pid(ref)}/issues/{number}", {"add_labels": ",".join(labels)})

    def add_pr_labels(self, ref, number, labels):
        # Merge request numbers are their own sequence: the issue call would label an unrelated issue.
        if labels:
            self._request(
                "PUT", f"/projects/{self._pid(ref)}/merge_requests/{number}", {"add_labels": ",".join(labels)}
            )

    def remove_pr_label(self, ref, number, label):
        path = f"/projects/{self._pid(ref)}/merge_requests/{number}"
        try:
            current = _label_names(self._request("GET", path))
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return False  # merge request gone → label gone (idempotent)
            raise
        if label not in current:
            return False
        self._request("PUT", path, {"remove_labels": label})
        return True

    def create_pr_comment(self, ref, number, body):
        path = f"/projects/{self._pid(ref)}/merge_requests/{number}/notes"
        return _comment_from(self._request("POST", path, {"body": body}))

    def list_pr_comments(self, ref, number, *, page=1, per_page=100):
        path = (
            f"/projects/{self._pid(ref)}/merge_requests/{number}/notes?{_NOTES_ORDER}&page={page}&per_page={per_page}"
        )
        return [_comment_from(it) for it in (self._request("GET", path) or [])]

    def edit_pr(self, ref, number, *, title=None, body=None, state=None, state_reason=None, duplicate_issue_id=None):
        # ``state_reason``/``duplicate_issue_id`` have no GitLab equivalent → ignored (ADR 0062).
        self._request("PUT", f"/projects/{self._pid(ref)}/merge_requests/{number}", _edit_payload(title, body, state))

    def pr_commits(self, ref, number):
        pid = self._pid(ref)
        raws: list[dict] = []
        page = 1
        while True:
            batch = self._request(
                "GET", f"/projects/{pid}/merge_requests/{number}/commits?page={page}&per_page={_PAGE_SIZE}"
            )
            raws.extend(batch or [])
            if len(batch or []) < _PAGE_SIZE:
                break
            page += 1
        # GitLab lists the newest commit first; some versions leave out the parents, which the commit itself names.
        return [_commit_from(raw if raw.get("parent_ids") else self._commit(pid, raw)) for raw in reversed(raws)]

    def _commit(self, pid: str, raw: dict) -> dict:
        return self._request("GET", f"/projects/{pid}/repository/commits/{raw['id']}") or raw

    def commit_parents(self, ref, sha):
        pid = self._pid(ref)
        path = f"/projects/{pid}/repository/commits/{urllib.parse.quote(sha, safe='')}"
        raw = self._request("GET", path) or {}
        return [str(p) for p in raw.get("parent_ids") or []]

    def authenticated_login(self) -> str:
        """Login of the token's account; ``""`` when it cannot be determined."""
        try:
            res = self._request("GET", "/user")
        except Exception:  # noqa: BLE001 - any failure to determine the login is unknown
            return ""
        return str(res.get("username") or "").strip() if isinstance(res, dict) else ""

    def default_branch(self, ref: str) -> str:
        """The repository's default branch, a protected branch of every project."""
        return str((self._request("GET", f"/projects/{self._pid(ref)}") or {}).get("default_branch") or "")

    def remove_label(self, ref, number, label):
        path = f"/projects/{self._pid(ref)}/issues/{number}"
        try:
            current = _label_names(self._request("GET", path))
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return False  # issue gone → label gone (idempotent)
            raise
        if label not in current:
            return False  # already gone (idempotent)
        self._request("PUT", path, {"remove_labels": label})
        return True

    def list_issues(self, ref, *, state="open", labels=None, sort="updated", direction="desc", page=1, per_page=100):
        query: dict[str, Any] = {
            "state": _MR_STATE_MAP.get(state, state),
            "order_by": "updated_at" if sort == "updated" else "created_at",
            "sort": direction,
            "page": page,
            "per_page": per_page,
        }
        if labels:
            query["labels"] = ",".join(labels)
        items = self._request("GET", f"/projects/{self._pid(ref)}/issues?{urllib.parse.urlencode(query)}")
        return [self._remember_issue(ref, it) for it in (items or [])]

    def create_comment(self, ref, number, body):
        return _comment_from(self._request("POST", f"/projects/{self._pid(ref)}/issues/{number}/notes", {"body": body}))

    def list_comments(self, ref, number, *, page=1, per_page=100):
        items = self._request(
            "GET", f"/projects/{self._pid(ref)}/issues/{number}/notes?{_NOTES_ORDER}&page={page}&per_page={per_page}"
        )
        return [_comment_from(it) for it in (items or [])]

    # -- pull / merge requests -----------------------------------------------
    def create_pr(self, ref, *, title, head, base, body=""):
        """Create a merge request.

        Retries only the 400 that says the source branch "does not exist" (GitLab processes the branch
        push asynchronously, so the ``pr`` step right after ``ship`` can race it; the rejected POST
        created nothing, so retrying is safe). Every other 400 — and any other error — fails at once.
        """
        payload = {"title": title, "source_branch": head, "target_branch": base, "description": body}
        path = f"/projects/{self._pid(ref)}/merge_requests"
        waits = (0.0, *_CREATE_PR_BRANCH_WAITS_S)
        for attempt, wait in enumerate(waits):
            if wait:
                time.sleep(wait)
            try:
                return _pr_from(self._request("POST", path, payload))
            except urllib.error.HTTPError as e:
                if not _is_missing_source_branch(e):
                    raise
                if attempt == len(waits) - 1:
                    raise  # the branch never appeared within the budget → report the rejection

    def get_pr(self, ref, number):
        return _pr_from(self._request("GET", f"/projects/{self._pid(ref)}/merge_requests/{number}"))

    def list_prs(self, ref, *, state="open", labels=None, head=None, page=1, per_page=100):
        if state == "closed":
            # GitHub's closed pull requests include the merged ones; GitLab keeps ``merged`` apart. Both lists are paged
            # alike, so a page is short only once both are exhausted (the caller's end-of-list test still holds).
            return [
                pr
                for gitlab_state in _CLOSED_MR_STATES
                for pr in self._list_mrs(ref, gitlab_state, labels=labels, head=head, page=page, per_page=per_page)
            ]
        return self._list_mrs(
            ref, _MR_STATE_MAP.get(state, state), labels=labels, head=head, page=page, per_page=per_page
        )

    def _list_mrs(self, ref, state, *, labels, head, page, per_page):
        query: dict[str, Any] = {"state": state, "page": page, "per_page": per_page}
        if labels:
            query["labels"] = ",".join(labels)
        if head:
            # Callers pass GitHub's ``owner:branch``; a branch name cannot contain a colon.
            query["source_branch"] = head.rsplit(":", 1)[-1]
        items = self._request("GET", f"/projects/{self._pid(ref)}/merge_requests?{urllib.parse.urlencode(query)}")
        return [_pr_from(it) for it in (items or [])]

    def merge_pr(self, ref, number, *, method="squash", sha=None, commit_title=None, commit_message=None):
        # GitLab: merge method is a branch setting, not a per-merge parameter (gap). ``sha`` makes the host refuse
        # the merge if the source branch moved on, like GitHub's ``sha``.
        payload = {"sha": sha} if sha else {}
        message = "\n\n".join(part for part in (commit_title, commit_message) if part)
        if message:
            payload["squash_commit_message"] = message
        self._wait_for_merge_status(ref, number)
        self._request("PUT", f"/projects/{self._pid(ref)}/merge_requests/{number}/merge", payload)
        return self.get_pr(ref, number)

    def _wait_for_merge_status(self, ref: str, number: int) -> None:
        """GitLab answers a merge with 405 until it has computed the merge status of a new merge request.

        Waits a bounded time while it is computing; any other status (approval missing, conflict, ...) is left to
        the merge call, whose refusal the caller reports."""
        path = f"/projects/{self._pid(ref)}/merge_requests/{number}"
        deadline = time.monotonic() + _MERGE_STATUS_WAIT_S
        while _merge_status(self._request("GET", path) or {}) in _MERGE_STATUS_PENDING:
            if time.monotonic() >= deadline:
                return
            time.sleep(_MERGE_STATUS_POLL_S)

    def update_branch(self, ref, number, *, expected_head_sha=None):
        raise HostingNotSupported("gitlab: update_branch (no equivalent API; merge the target into the source via git)")

    # Merge trains are GitLab's merge queue; the adapter does not drive them yet (documented gap): a spec that needs
    # a queue (`pr_merge` with `queue: always`) fails with this message instead of merging directly.
    _NO_MERGE_QUEUE = "gitlab: merge queue (merge trains are not supported by the GitLab adapter)"

    def merge_queue(self, ref, branch):
        raise HostingNotSupported(self._NO_MERGE_QUEUE)

    def merge_queue_status(self, ref, number):
        raise HostingNotSupported(self._NO_MERGE_QUEUE)

    def enqueue_pr(self, ref, number, *, expected_head_sha):
        raise HostingNotSupported(self._NO_MERGE_QUEUE)

    def _mr_changes(self, ref: str, number: int) -> list[dict]:
        """Per-file changes for an MR (newest diff).

        Uses the modern ``/merge_request_diffs/:id`` endpoint when the instance
        supports it (GitLab >= 14), falling back to the deprecated ``/changes``
        endpoint (restricted instances disable the former). The diff is computed
        asynchronously, so poll briefly until it is collected.
        """
        pid = self._pid(ref)
        use_modern = self.capabilities().mr_diffs_endpoint

        def fetch() -> list[dict]:
            nonlocal use_modern
            if use_modern:
                try:
                    versions = self._request("GET", f"/projects/{pid}/merge_requests/{number}/versions")
                    if versions:
                        diff_id = max(int(v["id"]) for v in versions)
                        res = self._request("GET", f"/projects/{pid}/merge_request_diffs/{diff_id}")
                        return res.get("diffs") or []
                except urllib.error.HTTPError as e:
                    if e.code not in (404, 405):
                        raise
                    use_modern = False  # restricted instance → stop re-trying the modern endpoint
            res = self._request("GET", f"/projects/{pid}/merge_requests/{number}/changes")
            return (res or {}).get("changes") or []

        deadline = time.monotonic() + _DIFF_POLL_TIMEOUT_S
        changes: list[dict] = []
        while True:
            changes = fetch()
            if changes or time.monotonic() >= deadline:
                return changes
            time.sleep(_DIFF_POLL_INTERVAL_S)

    def pr_files(self, ref, number):
        return [_file_from(c) for c in self._mr_changes(ref, number)]

    def pr_diff(self, ref, number):
        return "".join(_unified_diff(c) for c in self._mr_changes(ref, number))

    def post_review(self, ref, number, *, event, body="", commit_id="", comments=None):
        """Post a review as an approval and/or a note.

        ``APPROVE`` binds the approval to ``commit_id`` (the ``sha`` parameter), so GitLab refuses it
        when the head moved. A note has no commit binding in the GitLab API: the caller's head check
        remains the only guarantee for the note itself (documented gap).
        """
        mr = f"/projects/{self._pid(ref)}/merge_requests/{number}"
        # GitLab notes have no per-line anchoring: fold inline comments into the note body.
        if comments:
            notes = "\n\n".join(f"**`{c.get('path')}:{c.get('line')}`**\n{c.get('body', '')}" for c in comments)
            body = f"{body}\n\n{notes}".strip() if body else notes
        # Approve first: a refused approval (e.g. 401 for the author's own merge request) then leaves no note
        # behind, like GitHub's review, which is posted with its text or not at all.
        if event == "APPROVE":
            self._request("POST", f"{mr}/approve", {"sha": commit_id} if commit_id else {})
        if body:  # an approval carries no text on GitLab: keep the review text (and its marker) as a note
            self._request("POST", f"{mr}/notes", {"body": body})

    def list_reviews(self, ref, number):
        """MR notes as reviews, oldest first (GitLab has no review object; see ``_review_from_note``)."""
        path = f"/projects/{self._pid(ref)}/merge_requests/{number}/notes"
        reviews: list[Review] = []
        page = 1
        while True:
            items = self._request("GET", f"{path}?{_NOTES_ORDER}&page={page}&per_page={_PAGE_SIZE}")
            items = items or []
            # System notes ("approved this merge request", label changes) are not reviews.
            reviews.extend(_review_from_note(it) for it in items if not it.get("system"))
            if len(items) < _PAGE_SIZE:
                return reviews
            page += 1

    def compare(self, ref, base, head):
        pid = self._pid(ref)

        def commits_only_in(source: str, target: str) -> int:
            query = urllib.parse.urlencode({"from": source, "to": target})
            result = self._request("GET", f"/projects/{pid}/repository/compare?{query}")
            return len((result or {}).get("commits") or [])  # GitLab lists the commits, it sends no count

        return CompareResult(ahead_by=commits_only_in(base, head), behind_by=commits_only_in(head, base))

    # -- native issue dependencies (GitHub-only) -----------------------------
    def issue_dependencies(self, ref, number, *, kind="blocked_by"):
        raise HostingNotSupported("gitlab: native issue dependencies (GitHub-only, ADR 0031)")

    # -- related issues and milestones ---------------------------------------
    def add_sub_issue(self, ref, number, sub_issue_id):
        """Link the issue as a related issue of ``number`` (GitLab has no child-issue REST relation)."""
        target_iid = self._issue_iids.get(sub_issue_id, sub_issue_id)
        payload = {
            "target_project_id": self._project_id(ref),
            "target_issue_iid": target_iid,
            "link_type": "relates_to",
        }
        self._request("POST", f"/projects/{self._pid(ref)}/issues/{number}/links", payload)

    def issue_milestone(self, ref, number):
        return self.get_issue(ref, number).milestone

    def set_issue_milestone(self, ref, number, milestone):
        value = milestone if milestone is not None else 0
        self._remember_issue(
            ref, self._request("PUT", f"/projects/{self._pid(ref)}/issues/{number}", {"milestone_id": value})
        )

    # -- API commits (commit_via: api) ---------------------------------------
    def _file_exists(self, ref: str, path: str, revision: str) -> bool:
        """Whether ``path`` exists at ``revision`` (GitLab returns 404 for a missing file or revision)."""
        query = urllib.parse.urlencode({"ref": revision})
        encoded = urllib.parse.quote(path, safe="")
        try:
            self._request("GET", f"/projects/{self._pid(ref)}/repository/files/{encoded}?{query}")
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return False
            raise
        return True

    def commit_files(self, ref, branch, message, files, *, author=None, start_branch=None, start_sha=None):
        actions = []
        revision = start_sha or start_branch or branch
        for f in files:
            if f.get("deleted"):
                actions.append({"action": "delete", "file_path": f["path"]})
            else:
                action = "update" if self._file_exists(ref, f["path"], revision) else "create"
                actions.append({"action": action, "file_path": f["path"], "content": f["content"]})
        payload: dict[str, Any] = {"branch": branch, "commit_message": message, "actions": actions}
        if start_sha:
            # branch does not exist yet — base it on the commit ``start_sha`` (GitLab creates it)
            payload["start_sha"] = start_sha
        elif start_branch:
            # branch does not exist yet — base it on ``start_branch`` (GitLab creates it)
            payload["start_branch"] = start_branch
        if author:
            payload["author_name"] = author.get("name", "")
            payload["author_email"] = author.get("email", "")
        res = self._request("POST", f"/projects/{self._pid(ref)}/repository/commits", payload)
        return str(res["id"])

    def delete_branch(self, ref, branch):
        try:
            self._request(
                "DELETE", f"/projects/{self._pid(ref)}/repository/branches/{urllib.parse.quote(branch, safe='')}"
            )
        except urllib.error.HTTPError as e:
            if e.code != 404:  # already gone
                raise

    # -- git over HTTP ---------------------------------------------------------
    def git_http_headers(self, remote: str) -> dict[str, str]:
        """Basic auth with the GitLab token, for an http(s) remote on this provider's API host only.

        A remote with its own credentials keeps them, and the token never goes over plain http to a host whose API
        speaks https."""
        url, api = urllib.parse.urlsplit(remote), urllib.parse.urlsplit(self._base)
        same_host = url.netloc.lower() == api.netloc.lower() and url.scheme in _GIT_SCHEMES
        if not same_host or url.username or (url.scheme == "http" and api.scheme != "http"):
            return {}
        try:
            token = gitlab_token(self._role)
        except HostingError:
            return {}
        return basic_auth_headers(_GIT_USER, token)

    # -- webhook parsing -----------------------------------------------------
    def parse_webhook(self, headers: dict[str, str], body: bytes) -> WebhookEvent | None:
        event = (headers.get("X-Gitlab-Event") or "").strip()
        if event not in ("Merge Request Hook", "Issue Hook"):
            return None
        try:
            data = json.loads(body)
        except (ValueError, UnicodeDecodeError):
            return None
        attrs = data.get("object_attributes") or {}
        project = data.get("project") or {}
        repo = str(project.get("path_with_namespace", ""))
        if not repo:
            return None
        kind = "pr" if event == "Merge Request Hook" else "issue"
        return WebhookEvent(
            kind=kind,
            action=str(attrs.get("action", "")),
            number=int(attrs.get("iid", 0)),
            repo=repo,
            title=str(attrs.get("title", "")),
            url=str(attrs.get("url", "")),
            raw=data,
        )


def gitlab_host(repo: str | None, spec: dict | None = None) -> str:
    """Resolve the GitLab host (first match): ``repo``'s URL host if not GitHub; the
    ``gitlab_host`` spec field; the spec's ``github`` URL host if not GitHub;
    ``FABRIKANT_GITLAB_HOST``; ``gitlab.com``. URL credentials never become the host."""
    spec = spec or {}
    host = repo_host(repo)
    if host and not is_github_host(host):
        return host
    configured = str(spec.get(GITLAB_HOST_KEY) or "").strip()
    if configured:
        return configured
    host = repo_host(str(spec.get("github") or ""))
    if host and not is_github_host(host):
        return host
    return str(os.environ.get(GITLAB_HOST_ENV) or "").strip() or DEFAULT_GITLAB_HOST


def _gitlab_factory(repo: str | None, spec: dict, role: str) -> Provider:
    """Build a :class:`GitLabProvider` for ``role`` (its project access token)."""
    host = gitlab_host(repo, spec)
    base_url = str(spec.get(GITLAB_BASE_URL_KEY) or "").strip() or None
    return GitLabProvider(host=host, base_url=base_url, role=role)


# Self-register so ``get_provider`` can select "gitlab" via the registry (ADR 0063).
register_provider("gitlab", _gitlab_factory)
