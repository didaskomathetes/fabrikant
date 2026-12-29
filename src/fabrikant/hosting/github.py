"""GitHub adapter for the hosting port (ADR 0062).

A thin wrapper over the existing ``gitops`` GitHub helpers (``_gh_api``,
``_gh_token``, ``_gh_diff``, ``_gh_dependencies``), so the GitHub code path is
byte-for-byte the one fabrikant has always used — no behavioural regression. The
adapter only *normalizes* the provider-specific JSON into the common dataclasses
from :mod:`fabrikant.hosting.base`.

Tokens are resolved per call via :func:`fabrikant.gitops._gh_token` (fresh, so a
rotated 1h installation token is picked up without a restart). The ``role``
selects the dual-identity (ADR 0010): ``dev`` (builder) by default, ``reviewer``
for reviews.
"""

from __future__ import annotations

import base64
import contextlib
import re
import urllib.error
import urllib.parse
from collections.abc import Callable, Mapping
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, NoReturn

from .. import gitops
from ..failures import classify_http, is_auth_rejection
from ..i18n import t
from ..runmodel import FailureKind
from .base import (
    CiConclusion,
    CiRun,
    CiRunner,
    Comment,
    Commit,
    CompareResult,
    EnqueueRejected,
    FileChange,
    HostingConfigError,
    HostingError,
    HostingRefused,
    Issue,
    MergeQueue,
    MergeQueueEntry,
    MergeQueueStatus,
    Provider,
    PullRequest,
    PushCredential,
    RepoRef,
    RequiredChecks,
    Review,
    SignedPush,
    is_github_host,
    repo_host,
)
from .registry import register_provider

if TYPE_CHECKING:
    from .. import ghapp

# ``[^/:@]`` rejects URLs/SSH refs (``git@host:owner/name``) so they are parsed separately.
_GITHUB_SLUG = re.compile(r"^(?P<owner>[^/:@]+)/(?P<name>[^/:@]+?)(?:\.git)?/?$")
# Role → configured GitHub App identity prefix (the token-refresh script uses the same names).
_ROLE_APP_IDENTITY = {"dev": "builder", "reviewer": "reviewer"}

_BAD_REF = "unparseable GitHub repo ref"


def _normalize_http_error(error: urllib.error.HTTPError) -> NoReturn:
    """Translate a rejected credential into the port error; other HTTP errors pass through.

    A rate-limited 403 is not a rejected credential and keeps its HTTP error, so the retry
    classification still treats it as transient. The host's diagnostic body travels on the
    port error (``detail``): core callers never read the raw response."""
    if is_auth_rejection(error.code, error.headers):
        with contextlib.suppress(Exception):  # body read is best-effort
            detail = error.read().decode(errors="replace")[:300]
        raise HostingRefused(int(error.code), str(error), detail) from error
    raise error


def _label_names(raw: dict) -> list[str]:
    return [str(lbl.get("name", "")) for lbl in raw.get("labels") or [] if isinstance(lbl, dict)]


def _parse_list(items: Any, parse) -> list:
    """Parse a list endpoint response into normalized objects.

    Lenient: a non-list response (error body, rate-limit page) yields ``[]`` and
    malformed (non-dict) elements are skipped, so a shape change never crashes a
    step that is merely *reading* a list (e.g. the alert dedup lookup).
    """
    if not isinstance(items, list):
        return []
    return [parse(it) for it in items if isinstance(it, dict)]


def _labels_param(labels: list[str]) -> str:
    """The ``labels=`` query value: each label quoted, joined by literal commas.

    Quoting per label (not the joined string) keeps a comma *inside* a label
    (``%2C``) distinct from the join separator, which a whole-string ``urlencode``
    would collapse.
    """
    return ",".join(urllib.parse.quote(x, safe="") for x in labels)


def _milestone_number(raw: dict) -> int | None:
    """The milestone number from a GitHub issue payload; ``None`` when unset or malformed."""
    milestone = raw.get("milestone")
    if isinstance(milestone, dict):
        milestone = milestone.get("number")
    if milestone is None or isinstance(milestone, bool):
        return None
    try:
        return int(milestone)
    except (TypeError, ValueError):
        return None


def _issue_id(raw: dict) -> int | None:
    """The host's database id from a GitHub issue payload; ``None`` when unset or malformed."""
    value = raw.get("id")
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _issue_from(raw: dict) -> Issue:
    # Lenient: partial responses (e.g. a body-only GET) must not crash the parse.
    return Issue(
        number=int(raw.get("number", 0)),
        title=str(raw.get("title", "")),
        body=str(raw.get("body") or ""),
        state=str(raw.get("state", "")),
        labels=_label_names(raw),
        url=str(raw.get("html_url", "")),
        is_pr="pull_request" in raw,
        milestone=_milestone_number(raw),
        id=_issue_id(raw),
        raw=raw,
        author=str((raw.get("user") or {}).get("login", "")),
    )


def _is_from_fork(head: dict, base: dict) -> bool:
    """True unless head and base are known to be the same repository (a deleted fork has no head repo)."""
    source = str((head.get("repo") or {}).get("full_name") or "")
    target = str((base.get("repo") or {}).get("full_name") or "")
    return not source or source.lower() != target.lower()


def _pr_from(raw: dict) -> PullRequest:
    head = raw.get("head") or {}
    base = raw.get("base") or {}
    return PullRequest(
        number=int(raw.get("number", 0)),
        title=str(raw.get("title", "")),
        body=str(raw.get("body") or ""),
        state=str(raw.get("state", "")),
        labels=_label_names(raw),
        url=str(raw.get("html_url", "")),
        head_ref=str(head.get("ref", "")),
        head_sha=str(head.get("sha", "")),
        base_ref=str(base.get("ref", "")),
        mergeable=raw.get("mergeable"),
        raw=raw,
        from_fork=_is_from_fork(head, base),
        updated_at=str(raw.get("updated_at") or ""),
        author=str((raw.get("user") or {}).get("login", "")),
    )


def _commit_from(raw: dict) -> Commit:
    """Normalize one GitHub pull-request commit payload."""
    commit = raw.get("commit") or {}
    committer = commit.get("committer") or {}
    parents = [str(p["sha"]) for p in raw.get("parents") or [] if isinstance(p, dict) and p.get("sha")]
    return Commit(
        sha=str(raw.get("sha", "")),
        message=str(commit.get("message") or ""),
        parents=parents,
        committed_at=str(committer.get("date") or ""),
        raw=raw,
    )


def _comment_from(raw: dict) -> Comment:
    user = raw.get("user") or {}
    return Comment(
        id=int(raw.get("id", 0)),
        author=str(user.get("login", "")),
        body=str(raw.get("body") or ""),
        created_at=str(raw.get("created_at", "")),
        url=str(raw.get("html_url", "")),
        raw=raw,
    )


def _file_from(raw: dict) -> FileChange:
    return FileChange(
        path=str(raw.get("filename", "")),
        status=str(raw.get("status", "")),
        additions=int(raw.get("additions", 0) or 0),
        deletions=int(raw.get("deletions", 0) or 0),
        patch=str(raw.get("patch", "") or ""),
        raw=raw,
    )


def _review_from(raw: dict) -> Review:
    user = raw.get("user") or {}
    return Review(
        author=str(user.get("login", "")),
        body=str(raw.get("body") or ""),
        state=str(raw.get("state", "") or ""),
        submitted_at=str(raw.get("submitted_at", "") or ""),
        raw=raw,
    )


# -- merge queue (GraphQL; field names from docs.github.com/en/graphql/reference) ----------------------------------
REMOVED_REASON_MERGED = "merged"  # GitHub also logs a removal when the queue merged the pull request
_REMOVED_EVENT = "RemovedFromMergeQueueEvent"
_ADDED_EVENT = "AddedToMergeQueueEvent"
_HEAD_CHANGE_EVENTS = frozenset({"PullRequestCommit", "HeadRefForcePushedEvent"})
_NO_REASON = "no reason given"

# The recent queue events and head changes of the pull request (oldest first). A removal is "for the current head"
# only when no commit or force push lies between the pull request's last addition to the queue and the removal:
# GitHub also dequeues a queued pull request *because* someone pushed to it, and that removal is not a verdict on
# the new head.
_TIMELINE_WINDOW = 20
_MERGE_QUEUE_STATUS_QUERY = f"""
query($owner: String!, $name: String!, $number: Int!) {{
  repository(owner: $owner, name: $name) {{
    pullRequest(number: $number) {{
      merged
      mergeQueueEntry {{ state position headCommit {{ oid }} }}
      timelineItems(last: {_TIMELINE_WINDOW}, itemTypes: [ADDED_TO_MERGE_QUEUE_EVENT, REMOVED_FROM_MERGE_QUEUE_EVENT,
                                               PULL_REQUEST_COMMIT, HEAD_REF_FORCE_PUSHED_EVENT]) {{
        nodes {{ __typename ... on RemovedFromMergeQueueEvent {{ reason }} }}
      }}
    }}
  }}
}}
"""
# The queue a branch requires, from either source (a ruleset's `merge_queue` rule or classic branch protection's
# "Require merge queue"): `null` when merges into the branch go directly. The rules API only sees rulesets.
_MERGE_QUEUE_QUERY = """
query($owner: String!, $name: String!, $branch: String!) {
  repository(owner: $owner, name: $name) {
    mergeQueue(branch: $branch) { configuration { mergeMethod checkResponseTimeout } }
  }
}
"""
_PR_ID_QUERY = """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) { pullRequest(number: $number) { id } }
}
"""
# No `jump`: fabrikant never puts a pull request in front of others.
_ENQUEUE_MUTATION = """
mutation($id: ID!, $head: GitObjectID!) {
  enqueuePullRequest(input: {pullRequestId: $id, expectedHeadOid: $head}) {
    mergeQueueEntry { state position headCommit { oid } }
  }
}
"""


# -- required checks (GraphQL `statusCheckRollup` of the head; `isRequired` needs no admin permission) -----------
# The first `_CHECKS_WINDOW` check runs and statuses of the head: a repository with more checks on one commit is
# read partially (a red required check beyond the window is then found by the merge API instead).
_CHECKS_WINDOW = 100
_REVIEW_THREADS_WINDOW = 100  # unresolved review threads are counted over this window
_REQUIRED_CHECKS_QUERY = f"""
query($owner: String!, $name: String!, $number: Int!) {{
  repository(owner: $owner, name: $name) {{
    pullRequest(number: $number) {{
      baseRefName
      reviewDecision
      reviewThreads(first: {_REVIEW_THREADS_WINDOW}) {{ nodes {{ isResolved }} }}
      commits(last: 1) {{ nodes {{ commit {{ oid statusCheckRollup {{ contexts(first: {_CHECKS_WINDOW}) {{ nodes {{
        __typename
        ... on CheckRun {{ name status conclusion startedAt completedAt isRequired(pullRequestNumber: $number) }}
        ... on StatusContext {{ context state createdAt isRequired(pullRequestNumber: $number) }}
      }} }} }} }} }} }}
    }}
  }}
}}
"""
_CHECK_RUN_COMPLETED = "COMPLETED"  # CheckStatusState: any other status is still running
# CheckConclusionState values that are a red result. CANCELLED is not: a superseded run (a concurrency group) is
# cancelled while its successor runs; STALE/NEUTRAL/SKIPPED are not red either. They are neutral, not green.
_CHECK_RUN_FAILED = frozenset({"FAILURE", "TIMED_OUT", "STARTUP_FAILURE", "ACTION_REQUIRED"})
_STATUS_FAILED = frozenset({"FAILURE", "ERROR"})  # StatusState
_STATUS_PENDING = frozenset({"PENDING", "EXPECTED"})
_CHECK_RUN_SUCCEEDED = "SUCCESS"
_STATUS_SUCCEEDED = "SUCCESS"


def _check_state(node: dict) -> tuple[str, str]:
    """(name, state) of one ``statusCheckRollup`` context: ``passed``, ``neutral``, ``failed`` or ``pending``.

    ``neutral`` is a completed run that neither succeeded nor failed (CANCELLED, SKIPPED, NEUTRAL, STALE): it does
    not block the merge, but it is not reported as green."""
    if node.get("__typename") == "StatusContext":
        name = str(node.get("context") or "")
        state = str(node.get("state") or "")
        if state in _STATUS_FAILED:
            return name, "failed"
        if state in _STATUS_PENDING:
            return name, "pending"
        return name, "passed" if state == _STATUS_SUCCEEDED else "neutral"
    name = str(node.get("name") or "")
    if str(node.get("status") or "") != _CHECK_RUN_COMPLETED:
        return name, "pending"
    conclusion = str(node.get("conclusion") or "")
    if conclusion in _CHECK_RUN_FAILED:
        return name, "failed"
    return name, "passed" if conclusion == _CHECK_RUN_SUCCEEDED else "neutral"


def _check_stamp(node: dict) -> str:
    """Host timestamp of one ``statusCheckRollup`` context (ISO 8601; ``""`` when not reported)."""
    if node.get("__typename") == "StatusContext":
        return str(node.get("createdAt") or "")
    return str(node.get("startedAt") or node.get("completedAt") or "")


def _unresolved_threads_from(review_threads: Any) -> int | None:
    """Unresolved ``reviewThreads`` count; ``None`` when the host did not report the connection.

    Counts ``nodes`` with ``isResolved`` not true. A reply that only reports ``totalCount`` (older/lean
    test answers) is taken at face value."""
    if not isinstance(review_threads, dict):
        return None
    nodes = review_threads.get("nodes")
    if isinstance(nodes, list):
        return sum(1 for node in nodes if isinstance(node, dict) and node.get("isResolved") is not True)
    total = review_threads.get("totalCount")
    return total if type(total) is int else None


def _required_checks_from(
    pr: dict, required_names: Any = (), requires_conversation_resolution: bool | None = None
) -> RequiredChecks:
    """``PullRequest.commits(last: 1)`` with its ``statusCheckRollup`` → :class:`RequiredChecks`.

    A check that runs again (a re-run) is pending, not failed, even when an earlier run of it is red.
    ``required_names`` are the required contexts the base branch's protection/rulesets name: those with no
    context on the head at all (not started yet, e.g. right after an update-branch) are ``missing``.
    ``reviewDecision``, the unresolved ``reviewThreads`` count and the base's conversation-resolution
    requirement travel in the same result."""
    nodes = ((pr.get("commits") or {}).get("nodes") or [{}])[-1] or {}
    commit = nodes.get("commit") or {}
    contexts = ((commit.get("statusCheckRollup") or {}).get("contexts") or {}).get("nodes") or []
    states: dict[str, str] = {}
    ranks: dict[str, tuple[bool, str]] = {}
    present: set[str] = set()
    for node in contexts:
        if not isinstance(node, dict):
            continue
        name, state = _check_state(node)
        if name:
            present.add(name)
        if not name or node.get("isRequired") is not True:
            continue
        # A re-run check is decided by its newest run: by host timestamp when both report one; a run without a
        # timestamp (e.g. a queued re-run) counts as newest, otherwise later in the rollup wins.
        stamp = _check_stamp(node)
        rank = (not stamp, stamp)
        previous = ranks.get(name)
        if previous is not None and rank < previous:
            continue
        ranks[name] = rank
        states[name] = state
    missing = {str(name) for name in required_names or () if name} - present
    return RequiredChecks(
        head_sha=str(commit.get("oid") or ""),
        passed=tuple(sorted(name for name, state in states.items() if state == "passed")),
        neutral=tuple(sorted(name for name, state in states.items() if state == "neutral")),
        failed=tuple(sorted(name for name, state in states.items() if state == "failed")),
        pending=tuple(sorted(name for name, state in states.items() if state == "pending")),
        missing=tuple(sorted(missing)),
        review_decision=str(pr.get("reviewDecision") or "").upper(),
        unresolved_threads=_unresolved_threads_from(pr.get("reviewThreads")),
        requires_conversation_resolution=requires_conversation_resolution,
    )


def _required_names_from_rules(rules: Any) -> set[str]:
    """Required status-check contexts of a ruleset ``required_status_checks`` rule list (branch rules API)."""
    return _requirements_from_rules(rules)[0]


def _requirements_from_rules(rules: Any) -> tuple[set[str], bool]:
    """(required status-check contexts, required conversation resolution) of a branch ruleset rule list."""
    names: set[str] = set()
    requires_resolution = False
    if not isinstance(rules, list):
        return names, requires_resolution
    for rule in rules:
        if not isinstance(rule, dict):
            continue
        kind = rule.get("type")
        params = rule.get("parameters")
        if kind in ("required_status_checks", "status_checks"):
            entries = []
            if isinstance(params, dict):
                entries = params.get("required_status_checks") or params.get("checks") or []
            elif isinstance(params, list):
                entries = params
            if not entries:
                entries = rule.get("required_status_checks") or []
            for entry in entries or []:
                name = entry.get("context") if isinstance(entry, dict) else entry
                if isinstance(name, str) and name:
                    names.add(name)
        elif kind == "required_review_thread_resolution" or (
            kind == "pull_request"
            and isinstance(params, dict)
            and params.get("required_review_thread_resolution") is True
        ):
            requires_resolution = True
    return names, requires_resolution


def _required_names_from_protection(payload: Any) -> set[str]:
    """Required status-check contexts of classic branch protection (``required_status_checks`` of the payload)."""
    return _requirements_from_protection(payload)[0]


def _conversation_resolution(raw: Any) -> bool:
    """Whether a classic branch-protection ``required_conversation_resolution`` flag is set."""
    return raw is True or (isinstance(raw, dict) and raw.get("enabled") is True)


def _requirements_from_protection(payload: Any) -> tuple[set[str], bool]:
    """(required status-check contexts, required conversation resolution) of classic branch protection."""
    names: set[str] = set()
    if not isinstance(payload, dict):
        return names, False
    required = payload.get("required_status_checks")
    if isinstance(required, dict):
        for name in required.get("contexts") or []:
            if isinstance(name, str) and name:
                names.add(name)
        for check in required.get("checks") or []:
            if isinstance(check, dict) and isinstance(check.get("context"), str) and check["context"]:
                names.add(check["context"])
    requires_resolution = _conversation_resolution(payload.get("required_conversation_resolution"))
    return names, requires_resolution


def _graphql_errors(res: Any) -> str:
    """The GraphQL ``errors`` of a response as one line ("" when there are none)."""
    errors = res.get("errors") if isinstance(res, dict) else None
    if not errors:
        return ""
    return "; ".join(str(e.get("message", e)) if isinstance(e, dict) else str(e) for e in errors)


def _entry_from(raw: Any) -> MergeQueueEntry | None:
    if not isinstance(raw, dict) or not raw.get("state"):
        return None
    position = raw.get("position")
    commit = raw.get("headCommit")
    head_sha = str(commit.get("oid") or "") if isinstance(commit, dict) else ""
    return MergeQueueEntry(
        state=str(raw["state"]),
        position=position if type(position) is int else None,
        head_sha=head_sha,
    )


def _merge_queue_from(raw: Any) -> MergeQueue | None:
    """``Repository.mergeQueue`` → :class:`MergeQueue` (``None``: the branch has no queue)."""
    if not isinstance(raw, dict):
        return None
    config = raw.get("configuration") or {}
    timeout = config.get("checkResponseTimeout")
    return MergeQueue(
        merge_method=str(config.get("mergeMethod") or "").lower(),
        check_timeout_minutes=timeout if type(timeout) is int else None,
    )


def _removal_reason(nodes: list) -> str:
    """The reason of a removal that applies to the current head ("" = none): the last timeline item is a removal
    and, going back, the pull request's addition to the queue comes before any commit or force push."""
    items = [n for n in nodes if isinstance(n, dict)]
    if not items or items[-1].get("__typename") != _REMOVED_EVENT:
        return ""
    for item in reversed(items[:-1]):
        kind = item.get("__typename")
        if kind == _ADDED_EVENT:
            break
        if kind in _HEAD_CHANGE_EVENTS:
            return ""  # the push dequeued it: a new head, not a verdict on it
    reason = str(items[-1].get("reason") or "").strip()
    return "" if reason.lower() == REMOVED_REASON_MERGED else reason or _NO_REASON


def _status_from(pr: dict) -> MergeQueueStatus:
    entry = _entry_from(pr.get("mergeQueueEntry"))
    merged = pr.get("merged") is True
    nodes = (pr.get("timelineItems") or {}).get("nodes") or []
    reason = "" if entry is not None or merged else _removal_reason(nodes)
    return MergeQueueStatus(entry=entry, merged=merged, removed_reason=reason)


# Marker in ``branch_rules`` when a branch has classic branch protection (readable only with
# `administration: read`, unlike rulesets).
CLASSIC_PROTECTION_RULE = "branch_protection"
# Fields of a classic branch-protection payload (a 200 response is not a bare unrelated object).
_CLASSIC_PROTECTION_FIELDS = frozenset(
    {
        "url",
        "required_status_checks",
        "enforce_admins",
        "required_pull_request_reviews",
        "restrictions",
        "required_linear_history",
        "allow_force_pushes",
        "allow_deletions",
        "block_creations",
        "required_conversation_resolution",
        "lock_branch",
        "allow_fork_syncing",
        "required_signatures",
    }
)
# What a push identity's token may do (ADR proposal 0078): write contents and workflow files of one repository.
PUSH_PERMISSIONS = {"contents": "write", "workflows": "write", "metadata": "read"}
PUSH_PERMISSIONS_NO_WORKFLOWS = {"contents": "write", "metadata": "read"}


def push_permissions(workflows: bool) -> dict[str, str]:
    """The installation-token permissions of a push identity: contents write, plus workflows write for workflow
    paths."""
    return dict(PUSH_PERMISSIONS if workflows else PUSH_PERMISSIONS_NO_WORKFLOWS)


# What a CI identity's token may do: start workflows, or only read their runs while waiting.
DISPATCH_PERMISSIONS = {"actions": "write", "metadata": "read"}
RUN_READ_PERMISSIONS = {"actions": "read", "metadata": "read"}
# Answers to a dispatch (or to minting its token) after which certainly no run exists.
DISPATCH_REFUSED_STATUSES = frozenset({401, 403, 404, 422})
# The version whose dispatch response names the started run; GitHub's default version may answer without a body.
DISPATCH_API_VERSION = "2026-03-10"
RUN_COMPLETED = "completed"
# Every other conclusion (timed_out, startup_failure, action_required, skipped, neutral, stale) is OTHER.
RUN_CONCLUSIONS = {
    "success": CiConclusion.SUCCESS,
    "failure": CiConclusion.FAILURE,
    "cancelled": CiConclusion.CANCELED,
}
# A workflow file name, not a path; GitHub resolves it below .github/workflows/.
WORKFLOW_FILE_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*\.ya?ml")


def _app_jwt_api(method: str, url: str, jwt: str, payload: dict | None) -> dict:
    """GitHub REST call authenticated as the app itself (JWT, ``Bearer`` scheme)."""
    return gitops._gh_api(method, url, jwt, payload, scheme="Bearer")


def _is_definite_refusal(method: str, error: urllib.error.HTTPError) -> bool:
    """Whether a failed Actions call certainly had no effect (a dispatch) or will never succeed (a read).

    They differ for a rate-limited 403: it started nothing, but a later read may work."""
    if method == "GET":
        return error.code == HTTPStatus.NOT_FOUND or is_auth_rejection(error.code, error.headers)
    return error.code in DISPATCH_REFUSED_STATUSES


def _actions_error(method: str, cause: BaseException | None, message: str) -> HostingError:
    """The port error for a failed Actions call: :class:`HostingRefused` if ``cause`` is a definite refusal."""
    if isinstance(cause, urllib.error.HTTPError) and _is_definite_refusal(method, cause):
        return HostingRefused(cause.code, message)
    return HostingError(message)


class GitHubProvider(Provider, SignedPush, CiRunner):
    """GitHub adapter (default provider). Wraps the existing ``gitops`` helpers.

    :class:`SignedPush`: the push identity is a GitHub App (:mod:`fabrikant.ghapp`) whose installation token is
    minted per push, narrowed to the repository and :data:`PUSH_PERMISSIONS`; the commit is rebuilt through the
    Git Data API, so GitHub signs it."""

    sends_dependency_summary = True

    name = "github"
    HOST = "github.com"
    API = "https://api.github.com"

    def __init__(self, role: str = "dev"):
        self._role = role
        # Configured required contexts per (repo, base branch): a step holds one provider and polls
        # `required_checks` for up to its checks timeout, but the names rarely change during one step.
        self._configured_required_cache: dict[tuple[str, str], tuple[frozenset[str], bool | None]] = {}
        # Installation permission for classic branch protection (None: not probed yet).
        self._classic_admin_permission: bool | None = None

    def has_credentials(self) -> bool:
        return bool(gitops._gh_token_safe(self._role))

    # -- plumbing ------------------------------------------------------------
    def _token(self) -> str:
        return gitops._gh_token(self._role)

    def _api(self, method: str, path: str, payload: dict | None = None) -> Any:
        # 4-arg call (no ``accept``): the diff endpoint uses ``accept`` and goes through
        # ``gitops._gh_diff`` directly, so the common path keeps the historical signature.
        try:
            return gitops._gh_api(method, f"{self.API}{path}", self._token(), payload)
        except urllib.error.HTTPError as e:
            _normalize_http_error(e)

    # -- repo / urls ---------------------------------------------------------
    def parse_repo(self, ref: str) -> RepoRef:
        ref = (ref or "").strip()
        m = _GITHUB_SLUG.match(ref)
        if m:
            return RepoRef(self.HOST, m.group("owner"), m.group("name"))
        if ref.startswith("git@"):
            rest = ref[len("git@") :]
            host, sep, path = rest.partition(":")
            if not sep:
                host, sep, path = rest.partition("/")
            owner, _, name = path.strip("/").partition("/")
            if sep and is_github_host(host) and owner and name:
                return RepoRef(self.HOST, owner, name.removesuffix(".git"))
            raise HostingConfigError(_BAD_REF)
        if "://" in ref:
            host = repo_host(ref)
            if not is_github_host(host):
                raise HostingConfigError(_BAD_REF)
            owner, _, name = urllib.parse.urlsplit(ref).path.strip("/").partition("/")
            if not owner or not name:
                raise HostingConfigError(_BAD_REF)
            return RepoRef(self.HOST, owner, name.removesuffix(".git"))
        shown = "" if "@" in ref else f": {ref!r}"  # never a part of a password
        raise HostingConfigError(f"{_BAD_REF}{shown}")

    # -- issues --------------------------------------------------------------
    def create_issue(self, ref, title, body="", labels=None, milestone=None):
        payload: dict[str, Any] = {"title": title, "body": body}
        if labels:
            payload["labels"] = list(labels)
        if milestone is not None:
            payload["milestone"] = milestone
        return _issue_from(self._api("POST", f"/repos/{ref}/issues", payload))

    def get_issue(self, ref, number):
        return _issue_from(self._api("GET", f"/repos/{ref}/issues/{number}"))

    def edit_issue(self, ref, number, *, title=None, body=None, state=None, state_reason=None, duplicate_issue_id=None):
        payload: dict[str, Any] = {}
        if title is not None:
            payload["title"] = title
        if body is not None:
            payload["body"] = body
        if state is not None:
            payload["state"] = state
        if state_reason is not None:
            payload["state_reason"] = state_reason
        if duplicate_issue_id is not None:
            payload["duplicate_issue_id"] = duplicate_issue_id
        return _issue_from(self._api("PATCH", f"/repos/{ref}/issues/{number}", payload))

    def add_labels(self, ref, number, labels):
        if labels:
            self._api("POST", f"/repos/{ref}/issues/{number}/labels", {"labels": list(labels)})

    def remove_label(self, ref, number, label):
        try:
            self._api("DELETE", f"/repos/{ref}/issues/{number}/labels/{urllib.parse.quote(label, safe='')}")
        except urllib.error.HTTPError as e:
            if e.code != 404:  # label not (anymore) on the issue → idempotent
                raise
            return False
        return True

    def list_issues(self, ref, *, state="open", labels=None, sort="updated", direction="desc", page=1, per_page=100):
        query = {"state": state, "sort": sort, "direction": direction, "per_page": per_page, "page": page}
        qs = urllib.parse.urlencode(query)
        if labels:
            qs += "&labels=" + _labels_param(labels)
        items = self._api("GET", f"/repos/{ref}/issues?{qs}")
        return _parse_list(items, _issue_from)

    def create_comment(self, ref, number, body):
        return _comment_from(self._api("POST", f"/repos/{ref}/issues/{number}/comments", {"body": body}))

    def list_comments(self, ref, number, *, page=1, per_page=100):
        items = self._api("GET", f"/repos/{ref}/issues/{number}/comments?per_page={per_page}&page={page}")
        return _parse_list(items, _comment_from)

    # -- pull / merge requests -----------------------------------------------
    def create_pr(self, ref, *, title, head, base, body=""):
        payload = {"title": title, "head": head, "base": base, "body": body}
        return _pr_from(self._api("POST", f"/repos/{ref}/pulls", payload))

    def get_pr(self, ref, number):
        return _pr_from(self._api("GET", f"/repos/{ref}/pulls/{number}"))

    def list_prs(self, ref, *, state="open", labels=None, head=None, page=1, per_page=100):
        query: dict[str, Any] = {"state": state, "per_page": per_page, "page": page}
        if head:
            query["head"] = head
        qs = urllib.parse.urlencode(query)
        if labels:
            qs += "&labels=" + _labels_param(labels)
        items = self._api("GET", f"/repos/{ref}/pulls?{qs}")
        return _parse_list(items, _pr_from)

    def merge_pr(self, ref, number, *, method="squash", sha=None, commit_title=None, commit_message=None):
        payload: dict[str, Any] = {"merge_method": method}
        if sha:
            payload["sha"] = sha
        if commit_title:
            payload["commit_title"] = commit_title
        if commit_message:
            payload["commit_message"] = commit_message
        return _pr_from(self._api("PUT", f"/repos/{ref}/pulls/{number}/merge", payload))

    def pr_commits(self, ref, number):
        """All commits of a pull request, oldest first, with their full messages."""
        commits: list[Commit] = []
        page = 1
        while True:
            items = self._api("GET", f"/repos/{ref}/pulls/{number}/commits?per_page=100&page={page}")
            if not isinstance(items, list) or not items:
                break
            commits.extend(_commit_from(item) for item in items if isinstance(item, dict))
            if len(items) < 100:
                break
            page += 1
        return commits

    def update_branch(self, ref, number, *, expected_head_sha=None):
        payload = {"expected_head_sha": expected_head_sha} if expected_head_sha else {}
        self._api("PUT", f"/repos/{ref}/pulls/{number}/update-branch", payload)

    def commit_parents(self, ref, sha):
        res = self._api("GET", f"/repos/{ref}/commits/{urllib.parse.quote(sha, safe='')}")
        parents = res.get("parents") if isinstance(res, dict) else None
        return [str(p["sha"]) for p in parents or [] if isinstance(p, dict) and p.get("sha")]

    # -- merge queue -----------------------------------------------------------
    def merge_queue(self, ref, branch):
        repo = self._graphql(_MERGE_QUEUE_QUERY, self._repo_vars(ref) | {"branch": branch}).get("repository")
        if not isinstance(repo, dict):
            raise HostingError(f"{ref}: repository not found")
        return _merge_queue_from(repo.get("mergeQueue"))

    def merge_queue_status(self, ref, number):
        pr = self._pull_request_node(ref, number, _MERGE_QUEUE_STATUS_QUERY)
        return _status_from(pr)

    def enqueue_pr(self, ref, number, *, expected_head_sha):
        pr_id = str(self._pull_request_node(ref, number, _PR_ID_QUERY).get("id") or "")
        if not pr_id:
            raise HostingError(f"{ref}#{number}: pull request not found")
        res = self._api(
            "POST", "/graphql", {"query": _ENQUEUE_MUTATION, "variables": {"id": pr_id, "head": expected_head_sha}}
        )
        errors = _graphql_errors(res)
        if errors:  # moved head, not mergeable, missing review, ...: GitHub answers 200 with `errors`
            raise EnqueueRejected(errors)
        payload = ((res or {}).get("data") or {}).get("enqueuePullRequest") or {}
        return _entry_from(payload.get("mergeQueueEntry")) or MergeQueueEntry(state="QUEUED")

    def required_checks(self, ref, number):
        pr = self._pull_request_node(ref, number, _REQUIRED_CHECKS_QUERY)
        required_names, requires_resolution = self._configured_branch_requirements(
            ref, str(pr.get("baseRefName") or "")
        )
        return _required_checks_from(pr, required_names, requires_resolution)

    def _configured_required_checks(self, ref: str, branch: str) -> frozenset[str]:
        """The required check contexts the base ``branch`` names (see :meth:`_configured_branch_requirements`)."""
        return self._configured_branch_requirements(ref, branch)[0]

    def _configured_branch_requirements(self, ref: str, branch: str) -> tuple[frozenset[str], bool | None]:
        """The required check contexts and conversation-resolution flag the base ``branch`` names — from its
        rulesets (branch rules API) and its classic branch protection, unioned. Best effort per source: a source
        the token cannot read (classic protection needs administration rights; no protection at all answers 404)
        contributes nothing, so the caller falls back to the rollup plus ``mergeable_state``. The resolution flag
        is ``None`` (unknown) when no source requires resolution and a source could not be read; a 404 protection
        means the branch has no classic protection, so with readable rules it leaves nothing unknown.

        Cached per (repo, branch) on this provider instance: a step builds one provider and polls
        :meth:`required_checks` every few seconds, but the configured requirements do not change during a step —
        the rollup is re-read each poll, only these two config reads are spared. A read that fails transiently
        (a hosting error other than a credential rejection, an HTTP 429/5xx, or a rate-limited answer) leaves
        the union incomplete, so its result is returned but not cached: the next poll retries the reads instead
        of pinning a possibly empty ``missing`` set for the whole wait. Permanent answers — a credential
        rejection (401/403, :class:`HostingRefused`) or e.g. 404 "no protection" — are cached as before."""
        if not branch:
            return frozenset(), None
        cache = self._configured_required_cache
        key = (ref, branch)
        if key in cache:
            return cache[key]
        quoted = urllib.parse.quote(branch, safe="")
        names: set[str] = set()
        requires_resolution = False
        all_readable = True
        cacheable = True
        loads = (
            lambda: _requirements_from_rules(self._branch_rules(ref, branch)),
            lambda: _requirements_from_protection(self._api("GET", f"/repos/{ref}/branches/{quoted}/protection")),
        )
        for load in loads:
            source_names, source_resolution, readable, source_cacheable = self._read_branch_requirement_source(load)
            names |= source_names
            requires_resolution = requires_resolution or source_resolution
            all_readable = all_readable and readable
            cacheable = cacheable and source_cacheable
        resolution: bool | None = True if requires_resolution else (None if not all_readable else False)
        result = (frozenset(names), resolution)
        if cacheable:
            cache[key] = result
        return result

    def _read_branch_requirement_source(
        self, load: Callable[[], tuple[set[str], bool]]
    ) -> tuple[set[str], bool, bool, bool]:
        """Read one configured-requirement source of a base branch → ``(names, requires_resolution,
        readable, cacheable)``. A 404 on classic protection means no protection (readable, nothing required);
        a transient failure (5xx, rate limit, non-credential hosting error) is not cached so the next poll
        retries. A credential rejection is permanent and cached."""
        try:
            names, resolution = load()
        except HostingError as e:
            return set(), False, False, isinstance(e, HostingRefused)
        except urllib.error.HTTPError as e:
            readable = e.code == 404  # no classic protection: nothing to require from this source
            cacheable = not (e.code >= 500 or classify_http(e.code, e.headers).kind is FailureKind.TRANSIENT)
            return set(), False, readable, cacheable
        return names, resolution, True, True

    def _branch_rules(self, ref: str, branch: str) -> list[Any]:
        """The raw entries of ``GET /repos/{ref}/rules/branches/{branch}`` (``[]`` for a non-list answer);
        shared by :meth:`branch_rules` and the configured-required-checks read."""
        rules = self._api("GET", f"/repos/{ref}/rules/branches/{urllib.parse.quote(branch, safe='')}")
        return list(rules) if isinstance(rules, list) else []

    def _repo_vars(self, ref: str) -> dict[str, Any]:
        r = self.parse_repo(ref)
        return {"owner": r.owner, "name": r.name}

    def _graphql(self, query: str, variables: dict[str, Any]) -> dict:
        """The ``data`` of a GraphQL query; GraphQL ``errors`` (GitHub answers them with 200) → :class:`HostingError`."""
        res = self._api("POST", "/graphql", {"query": query, "variables": variables})
        errors = _graphql_errors(res)
        if errors:
            raise HostingError(f"GraphQL: {errors}")
        data = res.get("data") if isinstance(res, dict) else None
        return data if isinstance(data, dict) else {}

    def _pull_request_node(self, ref: str, number: int, query: str) -> dict:
        repo = self._graphql(query, self._repo_vars(ref) | {"number": int(number)}).get("repository") or {}
        pr = repo.get("pullRequest") if isinstance(repo, dict) else None
        if not isinstance(pr, dict):
            raise HostingError(f"{ref}#{number}: pull request not found")
        return pr

    def pr_files(self, ref, number):
        items = self._api("GET", f"/repos/{ref}/pulls/{number}/files")
        return _parse_list(items, _file_from)

    def pr_diff(self, ref, number):
        try:
            return gitops._gh_diff(ref, number, self._token())
        except urllib.error.HTTPError as e:
            _normalize_http_error(e)

    def post_review(self, ref, number, *, event, body="", commit_id="", comments=None):
        payload: dict[str, Any] = {"event": event, "body": body}
        if commit_id:  # head binding: tie the review to the reviewed commit
            payload["commit_id"] = commit_id
        if comments:
            payload["comments"] = comments
        self._api("POST", f"/repos/{ref}/pulls/{number}/reviews", payload)

    def list_reviews(self, ref, number):
        items = self._api("GET", f"/repos/{ref}/pulls/{number}/reviews")
        return _parse_list(items, _review_from)

    def authenticated_login(self) -> str:
        """Login of the account the credentials belong to; ``""`` when it cannot be determined.

        A user token asks ``GET /user``; a GitHub App installation token (``ghs_``) uses the role's configured App
        identity (``GET /app`` with its JWT). The App login is only reported when the token in use is the role's
        refreshed token file value, not a project token-file override or an unrelated environment token.
        """
        try:
            if self._token().startswith("ghs_"):
                return self._app_bot_login()
            res = self._api("GET", "/user")
        except Exception:  # noqa: BLE001 - any failure to determine the login is unknown, never guessed
            return ""
        return str(res.get("login") or "").strip() if isinstance(res, dict) else ""

    def _app_bot_login(self) -> str:
        """``<slug>[bot]`` of the role's configured GitHub App when it minted the token in use, else ``""``."""
        from .. import ghapp

        identity = _ROLE_APP_IDENTITY.get(self._role)
        env_key = gitops.GH_TOKEN_ENV.get(self._role)
        if not identity or not env_key or gitops._current().env_file:
            return ""
        file_token = gitops.token_from_env_file(gitops.token_env_file(), env_key)
        if not file_token or self._token() != file_token:
            return ""
        try:
            app = ghapp.AppIdentity.from_env(identity)
            jwt = ghapp.make_jwt(app.app_id, app.key_file)
            res = _app_jwt_api("GET", f"{self.API}/app", jwt, None)
        except Exception:  # noqa: BLE001 - including signing timeout and non-JSON answers: unknown
            return ""
        slug = str(res.get("slug") or "").strip() if isinstance(res, dict) else ""
        return f"{slug}[bot]" if slug else ""

    def default_branch(self, ref: str) -> str:
        return str((self._api("GET", f"/repos/{ref}") or {}).get("default_branch") or "")

    def branch_rules(self, ref: str, branch: str) -> frozenset[str]:
        # Rulesets are readable with `metadata: read`; classic branch protection needs `administration: read`,
        # so it is read only when the token may read it and silently skipped otherwise.
        rules = {str(r.get("type")) for r in self._branch_rules(ref, branch) if isinstance(r, dict) and r.get("type")}
        if self._has_classic_protection(ref, branch):
            rules.add(CLASSIC_PROTECTION_RULE)
        return frozenset(rules)

    def _installation_has_classic_protection_permission(self) -> bool:
        """Whether the role's App installation has ``administration: read`` (or the token is not an app token).

        Probes the installation metadata once; if the identity cannot be read or the answer is malformed, the
        direct protection read still decides (a 403 stays silent)."""
        if self._classic_admin_permission is not None:
            return self._classic_admin_permission
        allowed = True
        token = self._token()
        identity = _ROLE_APP_IDENTITY.get(self._role)
        if token.startswith("ghs_") and identity:
            from .. import ghapp

            try:
                app = ghapp.AppIdentity.from_env(identity)
                jwt = ghapp.make_jwt(app.app_id, app.key_file)
                res = _app_jwt_api("GET", f"{self.API}/app/installations/{app.installation_id}", jwt, None)
                permissions = res.get("permissions") if isinstance(res, dict) else None
                if isinstance(permissions, dict):
                    allowed = permissions.get("administration") in ("read", "write")
            except Exception:  # noqa: BLE001 — permission detection is best effort; the read itself stays silent on 403
                allowed = True
        self._classic_admin_permission = allowed
        return allowed

    def _has_classic_protection(self, ref: str, branch: str) -> bool:
        """Whether classic branch protection applies to ``branch`` and the token may read it.

        A missing ``administration: read`` permission (403) or no protection at all (404) is a silent
        ``False``. Other failures propagate, so a flaky API fails the protected-branch check closed."""
        if not self._installation_has_classic_protection_permission():
            return False
        quoted = urllib.parse.quote(branch, safe="")
        try:
            payload = self._api("GET", f"/repos/{ref}/branches/{quoted}/protection")
        except HostingRefused as e:
            if e.status == HTTPStatus.FORBIDDEN:
                return False
            raise
        except urllib.error.HTTPError as e:
            if e.code == HTTPStatus.NOT_FOUND:
                return False
            raise
        if not isinstance(payload, dict):
            return False
        return not payload or bool(payload.keys() & _CLASSIC_PROTECTION_FIELDS)

    def compare(self, ref, base, head):
        res = self._api(
            "GET",
            f"/repos/{ref}/compare/{urllib.parse.quote(base, safe='')}...{urllib.parse.quote(head, safe='')}",
        )
        res = res if isinstance(res, dict) else {}
        ahead = res.get("ahead_by")
        behind = res.get("behind_by")
        # Missing/non-int count → None ("unknown"), not 0 — the pr-step relies on this
        # to fall through to the Create path (which gives the clearer host error).
        return CompareResult(
            ahead_by=ahead if type(ahead) is int else None,
            behind_by=behind if type(behind) is int else None,
        )

    # -- native issue dependencies (GitHub-only) -----------------------------
    def issue_dependencies(self, ref, number, *, kind="blocked_by"):
        try:
            items = gitops._gh_dependencies(ref, number, self._token(), kind)
        except urllib.error.HTTPError as e:
            _normalize_http_error(e)
        return [_issue_from(it) for it in (items or [])]

    def add_issue_dependency(self, ref, number, *, blocker_id):
        self._api("POST", f"/repos/{ref}/issues/{number}/dependencies/blocked_by", {"issue_id": blocker_id})

    def remove_issue_dependency(self, ref, number, *, blocker_id):
        self._api("DELETE", f"/repos/{ref}/issues/{number}/dependencies/blocked_by/{blocker_id}")

    # -- sub-issues and milestones (GitHub-only) -----------------------------
    def add_sub_issue(self, ref, number, sub_issue_id):
        self._api("POST", f"/repos/{ref}/issues/{number}/sub_issues", {"sub_issue_id": sub_issue_id})

    def issue_milestone(self, ref, number):
        return self.get_issue(ref, number).milestone

    def set_issue_milestone(self, ref, number, milestone):
        self._api("PATCH", f"/repos/{ref}/issues/{number}", {"milestone": milestone})

    # -- API commits (commit_via: api) ---------------------------------------
    def commit_files(self, ref, branch, message, files, *, author=None, start_branch=None, start_sha=None):
        """Commit ``files`` to ``branch`` via the Git Data API (blobs → tree → commit → ref).

        Returns the new commit SHA. GitHub signs commits created by an app this way
        (``commit_via: api``, ADR 0010). If ``branch`` does not exist, the new branch is
        based on the commit ``start_sha``, else on ``start_branch``.
        """
        head = self._branch_head(ref, branch)
        exists = head is not None
        if not exists and start_sha:
            head = start_sha
        elif not exists and start_branch:
            head = self._branch_head(ref, start_branch)
        base_tree = self._commit_tree(ref, head) if head else ""
        entries: list[dict[str, Any]] = []
        for f in files:
            path = f["path"]
            if f.get("deleted"):
                entries.append({"path": path, "mode": "100644", "type": "blob", "sha": None})
                continue
            blob = self._api(
                "POST",
                "/git/blobs",
                {"content": base64.b64encode(f["content"].encode()).decode(), "encoding": "base64"},
            )
            entries.append({"path": path, "mode": "100644", "type": "blob", "sha": blob["sha"]})
        tree = self._api("POST", "/git/trees", {"base_tree": base_tree, "tree": entries})
        payload: dict[str, Any] = {"message": message, "tree": tree["sha"]}
        if head:
            payload["parents"] = [head]
        if author:
            payload["author"] = author
        commit = self._api("POST", "/git/commits", payload)
        self._set_ref(ref, branch, commit["sha"], exists=exists)  # a new branch: created, not moved
        return str(commit["sha"])

    def delete_branch(self, ref, branch):
        try:
            self._api("DELETE", f"/repos/{ref}/git/refs/heads/{urllib.parse.quote(branch, safe='/')}")
        except urllib.error.HTTPError as e:
            if e.code not in (404, 422):  # already gone
                raise

    def _branch_head(self, ref: str, branch: str) -> str | None:
        try:
            ref_obj = self._api("GET", f"/repos/{ref}/git/ref/heads/{urllib.parse.quote(branch, safe='/')}")
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            raise
        return str(ref_obj["object"]["sha"])

    def _commit_tree(self, ref: str, sha: str) -> str:
        return str(self._api("GET", f"/repos/{ref}/git/commits/{sha}")["tree"]["sha"])

    def _set_ref(self, ref: str, branch: str, sha: str, *, exists: bool) -> None:
        path = f"/repos/{ref}/git/refs/heads/{urllib.parse.quote(branch, safe='/')}"
        if exists:
            self._api("PATCH", path, {"sha": sha, "force": False})
        else:
            self._api("POST", f"/repos/{ref}/git/refs", {"ref": f"refs/heads/{branch}", "sha": sha})

    # -- separate identities: GitHub Apps with their own tokens (ADR 0078, decision 9) ----
    def _app_identity(self, identity: str) -> ghapp.AppIdentity:
        """The configured GitHub App of ``identity``; :class:`HostingConfigError` names missing settings."""
        from .. import ghapp  # stdlib-only module, imported where used

        try:
            return ghapp.AppIdentity.from_env(identity)
        except LookupError as e:
            raise HostingConfigError(f"identity {identity!r} is not configured: missing {e}") from e

    def _mint_identity_token(self, identity: str, repo: str, permissions: Mapping[str, str]) -> str:
        """A fresh token of ``identity``, narrowed to ``repo`` and ``permissions`` and masked in every log line.

        :class:`HostingConfigError`: the identity is not configured; :class:`RuntimeError`: GitHub refused."""
        from .. import ghapp
        from ..secrets import register_secret

        app = self._app_identity(identity)
        repositories = [self.parse_repo(repo).name]
        token = ghapp.mint_installation_token(app, _app_jwt_api, repositories=repositories, permissions=permissions)
        register_secret(token)
        return token

    # -- signed push as a separate identity ----------------------------------
    def check_push_identity(self, repo: str, identity: str, *, workflows: bool = False) -> None:
        try:
            self._mint_identity_token(identity, repo, push_permissions(workflows))
        except RuntimeError as e:
            raise HostingError(str(e)) from e

    def scoped_push_credential(self, repo: str, identity: str) -> PushCredential:
        from .base import current_push_workflows

        workflows = current_push_workflows()
        permissions = PUSH_PERMISSIONS if workflows is None else push_permissions(workflows)
        token = self._mint_identity_token(identity, repo, permissions)
        return PushCredential(identity=identity, repo=self.parse_repo(repo).slug, token=token)

    # -- CI runs (workflow_dispatch) as a separate identity ------------------
    def _actions_api(self, method: str, repo: str, identity: str, path: str, payload: dict | None = None) -> dict:
        """An Actions REST call with a token of ``identity`` minted for it (a wait can outlast one token).

        Every HTTP failure is a :class:`HostingError` with GitHub's message, never the request; a definite refusal, of
        the token or of the call, is a :class:`HostingRefused`."""
        from .. import ghapp

        permissions = RUN_READ_PERMISSIONS if method == "GET" else DISPATCH_PERMISSIONS
        try:
            token = self._mint_identity_token(identity, repo, permissions)
            url = f"{self.API}/repos/{self.parse_repo(repo).slug}/actions/{path}"
            return gitops._gh_api(method, url, token, payload, api_version=DISPATCH_API_VERSION)
        except urllib.error.HTTPError as e:
            raise _actions_error(method, e, f"HTTP {e.code}: {ghapp.http_error_message(e)}") from e
        except RuntimeError as e:  # no token; the cause is GitHub's answer, if it gave one
            raise _actions_error(method, e.__cause__, str(e)) from e

    def workflow_error(self, workflow):
        """GitHub starts one workflow file, so the name is required."""
        return None if workflow and WORKFLOW_FILE_RE.fullmatch(workflow) else t("hosting.github.workflow_file")

    def start_ci_run(self, repo, identity, workflow, ref, inputs):
        if error := self.workflow_error(workflow):
            raise HostingConfigError(error)
        path = f"workflows/{urllib.parse.quote(str(workflow), safe='')}/dispatches"
        raw = self._actions_api("POST", repo, identity, path, {"ref": ref, "inputs": dict(inputs)})
        if not raw.get("workflow_run_id"):
            raise HostingError("GitHub accepted the dispatch but named no run; look for it in the Actions tab")
        return CiRun(id=str(raw["workflow_run_id"]), url=str(raw.get("html_url") or ""))

    def ci_run(self, repo, identity, run_id):
        raw = self._actions_api("GET", repo, identity, f"runs/{urllib.parse.quote(run_id, safe='')}")
        url = str(raw.get("html_url") or "")
        if raw.get("status") != RUN_COMPLETED:
            return CiRun(id=run_id, url=url)
        conclusion = str(raw.get("conclusion") or "")
        return CiRun(
            id=run_id,
            url=url,
            completed=True,
            conclusion=RUN_CONCLUSIONS.get(conclusion, CiConclusion.OTHER),
            raw_conclusion=conclusion,
        )

    def push_commit(self, root, repo, branch, commit, *, base, create, credential):
        from ..apicommit import ApiPusher  # apicommit imports the hosting package

        if credential.repo != self.parse_repo(repo).slug:
            raise HostingConfigError(f"credential for {credential.repo} used for {repo}")
        pusher = ApiPusher(root, credential.repo, credential.token)
        return pusher.push_commit(branch, commit, base=base, create=create).sha


def _github_factory(repo: str | None, spec: dict, role: str) -> Provider:
    """Build a :class:`GitHubProvider` (``role`` selects the dual-identity, ADR 0010)."""
    return GitHubProvider(role=role)


# Self-register so ``get_provider`` can select "github" via the registry (ADR 0063).
register_provider("github", _github_factory)
