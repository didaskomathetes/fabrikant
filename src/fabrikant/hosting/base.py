"""Hosting-provider abstraction (ADR 0062): the port that steps and triggers call.

fabrikant talks to a code-hosting service (GitHub today, self-hosted GitLab as well).
Historically every step and trigger spoke the GitHub REST API directly (raw
``api.github.com`` URLs, ``_gh_api``). This module introduces a provider port so the
same steps/triggers work against any supported host.

The :class:`Provider` ABC is the union of the operations the steps and triggers need
(create/get/list PRs and issues, labels, comments, merge, diff, compare, reviews,
native issue dependencies, API commits, webhook parsing). Concrete adapters live in
:mod:`fabrikant.hosting.github` and :mod:`fabrikant.hosting.gitlab`; selection and
credential resolution in :mod:`fabrikant.hosting.select`.

The normalized dataclasses below are the *contract* between steps/triggers and a
provider: a step never sees provider-specific JSON, only these types. Each type keeps
the raw provider payload in :attr:`raw` for the rare field that has no common name.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ..config import GITHUB_HOST as GITHUB_HOST  # re-export
from ..config import GITHUB_SSH_HOST
from ..failures import FailureKind

# --------------------------------------------------------------------------- errors


class HostingError(Exception):
    """Base class for hosting-provider errors (a step can catch this to fail cleanly)."""


class HostingConfigError(HostingError, ValueError):
    """The repo/provider configuration is unknown or unsupported (e.g. an unparseable repo ref)."""


class HostingRefused(HostingError):
    """The host refused the request because it rejected the credentials (HTTP 401/403).

    ADR 0076's "refused" port error (naming aligned; the error set's final shape is
    settled in stage 2 before it is exported in ``fabrikant.sdk``). The adapters
    translate the host's answer into this error, so callers classify an
    authentication/authorization failure without reading an HTTP status or a host
    payload. ``status`` and ``detail`` are for diagnostics only; callers use the type.

    :class:`CiRunner` also raises it for the other definite refusals its methods name (e.g. HTTP 404).
    """

    failure_kind = FailureKind.ENVIRONMENT  # the error carries its class (no hosting import in failures)

    def __init__(self, status: int, message: str = "", detail: str = "") -> None:
        super().__init__(message or f"credentials rejected (HTTP {status})")
        self.status = status
        self.detail = detail or message


class HostingNotSupported(HostingError, NotImplementedError):
    """The operation has no equivalent on this provider.

    Example: native issue dependencies (``blocked_by``) are a GitHub feature; GitLab has
    no equivalent, so :meth:`Provider.issue_dependencies` raises this there.
    """


class EnqueueRejected(HostingError):
    """The host refused to add a pull request to the merge queue (:meth:`Provider.enqueue_pr`).

    A result, not a credential problem: e.g. the head moved away from ``expected_head_sha``, the pull request is
    not mergeable, or a required review is missing. ``detail`` is the host's message."""

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


# --------------------------------------------------------------------------- data types


@dataclass(frozen=True)
class RepoRef:
    """A parsed repository reference: host + ``owner/name``.

    ``slug`` is the provider-agnostic ``owner/name`` form used by the steps.
    """

    host: str
    owner: str
    name: str

    @property
    def slug(self) -> str:
        return f"{self.owner}/{self.name}"


@dataclass
class Issue:
    """A normalized issue (pull requests are issues on both providers)."""

    number: int
    title: str
    body: str
    state: str
    labels: list[str]
    url: str
    is_pr: bool = False
    author: str = field(default="", kw_only=True)  # login of the writer; "": not reported (never trusted)
    milestone: int | None = field(default=None, kw_only=True)
    id: int | None = field(default=None, kw_only=True)
    raw: dict = field(default_factory=dict, repr=False)

    def is_authored_by(self, login: str) -> bool:
        """True only if the issue author and ``login`` are both known and name the same account."""
        return same_login(self.author, login)


def normalize_login(login: str) -> str:
    """Comparable form of a login: case-insensitive, keeping the ``[bot]`` marker.

    GitHub reports an App as ``app/<slug>`` in some payloads and ``<slug>[bot]`` in others; both normalize to
    ``<slug>[bot]``. A user and an App bot with the same name stay different accounts (``alice`` ≠ ``alice[bot]``).
    """
    name = (login or "").strip().casefold()
    is_bot = name.startswith("app/") or name.endswith("[bot]")
    name = name.removeprefix("app/").removesuffix("[bot]").strip()
    if not name:
        return ""
    return f"{name}[bot]" if is_bot else name


def same_login(first: str, second: str) -> bool:
    """Whether two logins are known and name the same account; unknown never equals unknown (or anything)."""
    left, right = normalize_login(first), normalize_login(second)
    return bool(left) and left == right


def change_key(updated_at: str, head_sha: str) -> str:
    """What tells two snapshots of a pull request apart (:attr:`PullRequest.change_key`)."""
    return updated_at or head_sha


@dataclass
class PullRequest:
    """A normalized pull request / merge request.

    Fields added after the first release default to "unknown", never to a value that grants trust, so
    adapters written before them keep working. Read them through the properties.
    """

    number: int
    title: str
    body: str
    state: str
    labels: list[str]
    url: str
    head_ref: str
    head_sha: str
    base_ref: str
    mergeable: bool | None = None
    raw: dict = field(default_factory=dict, repr=False)
    # Whether the source branch lives in another repository; None: the provider does not say.
    from_fork: bool | None = None
    updated_at: str = ""  # host timestamp of the last change (ISO 8601); "": not reported
    author: str = ""  # login of the author; "": not reported (unknown is not trusted as "not own")

    @property
    def same_repository(self) -> bool:
        """True only if the source branch is known to be in this repository; unknown is not trusted."""
        return self.from_fork is False

    @property
    def merged(self) -> bool:
        """True only if the host reports the request as merged: GitHub's ``merged``/``merged_at``, GitLab's state
        ``merged``. A closed request, or a host that does not say, is not merged."""
        return self.state == "merged" or self.raw.get("merged") is True or bool(self.raw.get("merged_at"))

    @property
    def change_key(self) -> str:
        """Changes when the request changes: ``updated_at``, else the head SHA (new commits only)."""
        return change_key(self.updated_at, self.head_sha)


@dataclass
class Comment:
    """A normalized issue/PR comment."""

    id: int
    author: str
    body: str
    created_at: str
    url: str
    raw: dict = field(default_factory=dict, repr=False)


@dataclass
class Review:
    """A normalized pull/merge request review (the host's review object, not a comment).

    ``state`` is the host review state (``APPROVED``/``CHANGES_REQUESTED``/``COMMENTED``/
    ``DISMISSED``/``PENDING``); ``""`` when the host does not report one.
    """

    author: str
    body: str
    state: str = ""
    submitted_at: str = ""
    raw: dict = field(default_factory=dict, repr=False)


@dataclass
class Commit:
    """A normalized commit of a pull/merge request."""

    sha: str
    message: str
    parents: list[str]
    committed_at: str  # committer time, ISO 8601 as the host sends it
    raw: dict = field(default_factory=dict, repr=False)


@dataclass
class FileChange:
    """One changed file of a PR/MR diff (enough for the human_gate heuristics)."""

    path: str
    status: str
    additions: int
    deletions: int
    patch: str
    raw: dict = field(default_factory=dict, repr=False)


@dataclass
class CompareResult:
    """Result of comparing two refs (how far ``head`` is ahead/behind ``base``).

    ``ahead_by``/``behind_by`` are ``None`` when the host did not report a count
    (e.g. an empty/unknown compare response) — callers must treat that as "unknown",
    not "zero".
    """

    ahead_by: int | None
    behind_by: int | None
    diff: str = ""
    files: list[FileChange] = field(default_factory=list)


@dataclass(frozen=True)
class MergeQueue:
    """The merge queue a branch requires (GitHub: ``Repository.mergeQueue``, from a ruleset or classic branch protection).

    ``merge_method`` (``squash``/``merge``/``rebase``) is how the queue merges, whatever the caller asks for;
    ``""`` when the host does not say."""

    merge_method: str = ""
    check_timeout_minutes: int | None = None


@dataclass(frozen=True)
class MergeQueueEntry:
    """A pull request's place in a merge queue.

    ``state`` is the host's entry state (GitHub ``MergeQueueEntryState``: ``QUEUED``, ``AWAITING_CHECKS``,
    ``MERGEABLE``, ``UNMERGEABLE``, ``LOCKED``); ``position`` counts from 1, ``None`` when not reported;
    ``head_sha`` is the commit the queue holds for the entry (``""`` when the host does not report it)."""

    state: str
    position: int | None = None
    head_sha: str = ""


@dataclass(frozen=True)
class MergeQueueStatus:
    """Where a pull request stands with the merge queue of its base (:meth:`Provider.merge_queue_status`).

    ``entry``: its place while it is queued, else ``None``. ``merged``: the pull request is merged.
    ``removed_reason``: the queue removed the pull request and its head has not changed since (the host's reason,
    e.g. failed checks in the merge group); ``""`` when it was not removed, or a push came after the removal."""

    entry: MergeQueueEntry | None = None
    merged: bool = False
    removed_reason: str = ""


@dataclass(frozen=True)
class RequiredChecks:
    """The required checks on a pull request's head commit (:meth:`Provider.required_checks`).

    ``head_sha``: the commit the checks belong to (the head when the host was asked). ``passed``: names of required
    checks that finished green (success); ``neutral``: names of required checks that completed with a neutral
    conclusion (neutral/skipped/cancelled/stale) — non-blocking for the merge, but not green; ``failed``: names of
    required checks that finished red and are not running again; ``pending``: names of required checks still
    running; ``missing``: names of required checks (from the base branch's protection/rulesets) that have no run on
    the head yet — right after e.g. an update-branch the new head may have no check runs registered at all, so a
    required check that has not started yet is in ``missing`` (when the host can list the required contexts; a host
    that cannot reports neither, as before). Each name appears in at most one of the five tuples: a check that ran
    again is reported by its newest run only.

    Optional structured merge signals of the same head (empty/``None`` when the host does not report them):
    ``review_decision`` is the host's review verdict (GitHub: ``APPROVED``, ``CHANGES_REQUESTED``,
    ``REVIEW_REQUIRED``); ``unresolved_threads`` is the count of unresolved review threads (``None``: not reported);
    ``requires_conversation_resolution`` says whether the base branch requires all review threads resolved
    (``None``: unknown — no readable source reported it; ``False``: a readable source reported it is not required)."""

    head_sha: str
    passed: tuple[str, ...] = ()
    neutral: tuple[str, ...] = ()
    failed: tuple[str, ...] = ()
    pending: tuple[str, ...] = ()
    missing: tuple[str, ...] = ()
    review_decision: str = ""
    unresolved_threads: int | None = None
    requires_conversation_resolution: bool | None = None

    def check_states(self) -> dict[str, str]:
        """Required checks and their latest state: ``green``, ``red``, ``pending``, ``not_started`` or ``neutral``."""
        states = dict.fromkeys(self.passed, "green")
        states.update(dict.fromkeys(self.neutral, "neutral"))
        states.update(dict.fromkeys(self.failed, "red"))
        states.update(dict.fromkeys(self.pending, "pending"))
        states.update(dict.fromkeys(self.missing, "not_started"))
        return dict(sorted(states.items()))


@dataclass
class WebhookEvent:
    """A parsed inbound webhook payload (``on_webhook`` trigger, ADR 0027).

    ``action`` is the provider event action (e.g. ``opened``/``closed``); ``kind`` is
    ``issue`` or ``pr``; ``number`` the item number; ``repo`` the ``owner/name`` slug.
    """

    kind: str
    action: str
    number: int
    repo: str
    title: str = ""
    url: str = ""
    raw: dict = field(default_factory=dict, repr=False)


_DEFAULT_PORTS = {"https": 443, "http": 80}


def _url_host(url: str) -> str:
    """The host (and port, unless it is the scheme's default or an ssh port) of a URL; raises when it is unreadable."""
    unreadable = HostingConfigError("repo reference has no readable host")  # never with a part of the URL
    try:
        parts = urlsplit(url)
        host, port = parts.hostname, parts.port
    except ValueError:  # its text quotes a part of the URL, possibly of a password: not chained
        raise unreadable from None
    if not host or "@" in parts.path:  # an `@` in the path: a `/` in the password cut the host off
        raise unreadable
    if parts.scheme == "ssh" or port == _DEFAULT_PORTS.get(parts.scheme):
        port = None
    if ":" in host:  # IPv6: ``hostname`` drops the brackets an address needs
        host = f"[{host}]"
    return f"{host}:{port}" if port is not None else host


def repo_host(ref: str | None) -> str | None:
    """The host (and port, if any) of a repo reference, or ``None`` for a bare ``owner/name`` slug.

    Understands ``http(s)://`` and ``ssh://`` URLs as well as ``git@host:owner/name`` SSH refs.
    User name and password embedded in a URL are never part of the returned host. Local paths
    and ``file://`` remotes name no host (``None``). A value containing ``://`` whose host
    cannot be read raises :class:`HostingConfigError` without echoing the value. Shared by
    provider selection and the adapters' own host resolution (so a factory can resolve its
    host without importing :mod:`fabrikant.hosting.select`).
    """
    if not ref:
        return None
    ref = ref.strip()
    if not ref:
        return None
    if ref.lower().startswith("file://") or ref.startswith(("/", "./", "../", "~/")):
        return None
    if "://" in ref:
        return _url_host(ref)
    if ref.startswith("git@"):
        return ref.partition("@")[2].partition(":")[0].lower() or None
    return None


def is_github_host(host: str | None) -> bool:
    """Whether ``host`` (as :func:`repo_host` returns it, with an optional port) names GitHub."""
    if not host:
        return False
    return host.split(":", 1)[0].lower() in (GITHUB_HOST, GITHUB_SSH_HOST)


# --------------------------------------------------------------------------- the port


class Provider(ABC):
    """The code-hosting port: the union of operations steps and triggers need.

    The ABC documents the contract and gives a single place to add operations. New
    adapters should subclass :class:`BaseProvider` (which defaults the optional
    operations to :class:`HostingNotSupported`) and register via
    :func:`fabrikant.hosting.registry.register_provider` (ADR 0063). Adapters that don't subclass
    it are wrapped (:mod:`fabrikant.hosting.compat`), which is deprecated.

    All methods take ``ref`` — an ``owner/name`` slug or a full clone/API URL — and
    resolve it via :meth:`parse_repo`. Tokens are resolved per call by the adapter
    (fresh, so a rotated token is picked up without a restart).
    """

    #: provider name (``github`` / ``gitlab``)
    name: str = "abstract"

    @property
    def adapter_name(self) -> str:
        """Class name of the adapter, for messages to its owner."""
        return type(self).__name__

    def has_credentials(self) -> bool:
        """Whether credentials are available (pollers skip silently when not). Default: True."""
        return True

    # -- repo / urls ---------------------------------------------------------
    # True where issue listings say how many blockers an issue has (GitHub): no summary then means none.
    sends_dependency_summary: bool = False

    @abstractmethod
    def parse_repo(self, ref: str) -> RepoRef:
        """Parse ``ref`` (``owner/name`` or a URL) into a :class:`RepoRef`."""

    def repo_url(self, ref: str) -> str:
        """Web URL of the repository."""
        r = self.parse_repo(ref)
        return f"https://{r.host}/{r.slug}"

    def issue_url(self, ref: str, number: int) -> str:
        """Web URL of an issue."""
        return f"{self.repo_url(ref)}/issues/{number}"

    def pr_url(self, ref: str, number: int) -> str:
        """Web URL of a pull/merge request."""
        return f"{self.repo_url(ref)}/pull/{number}"

    # -- issues --------------------------------------------------------------
    @abstractmethod
    def create_issue(
        self,
        ref: str,
        title: str,
        body: str = "",
        labels: list[str] | None = None,
        milestone: int | None = None,
    ) -> Issue:
        """Create an issue. ``milestone`` is the host's milestone number; ``None`` creates it without one."""

    @abstractmethod
    def get_issue(self, ref: str, number: int) -> Issue: ...

    @abstractmethod
    def edit_issue(
        self,
        ref: str,
        number: int,
        *,
        title: str | None = None,
        body: str | None = None,
        state: str | None = None,
        state_reason: str | None = None,
        duplicate_issue_id: int | None = None,
    ) -> Issue:
        """Edit an issue. ``state_reason`` (``completed``/``not_planned``/``duplicate``) and
        ``duplicate_issue_id`` are GitHub close semantics; providers without the concept
        ignore them (documented gap, ADR 0062)."""

    @abstractmethod
    def add_labels(self, ref: str, number: int, labels: list[str]) -> None: ...

    # Pull/merge request variants of the issue calls. Default: the issue call, right where both share one number
    # space (GitHub); a host with separate numbers must override them.
    def add_pr_labels(self, ref: str, number: int, labels: list[str]) -> None:
        """Label a pull/merge request."""
        self.add_labels(ref, number, labels)

    def remove_pr_label(self, ref: str, number: int, label: str) -> bool:
        """Remove a label from a pull/merge request; ``False`` if it was already gone."""
        return self.remove_label(ref, number, label)

    def create_pr_comment(self, ref: str, number: int, body: str) -> Comment:
        """Comment on a pull/merge request."""
        return self.create_comment(ref, number, body)

    def list_pr_comments(self, ref: str, number: int, *, page: int = 1, per_page: int = 100) -> list[Comment]:
        """Comments of a pull/merge request, oldest first."""
        return self.list_comments(ref, number, page=page, per_page=per_page)

    def edit_pr(
        self,
        ref: str,
        number: int,
        *,
        title: str | None = None,
        body: str | None = None,
        state: str | None = None,
        state_reason: str | None = None,
        duplicate_issue_id: int | None = None,
    ) -> None:
        """Edit a pull/merge request (title, body, ``open``/``closed``); arguments as :meth:`edit_issue`."""
        self.edit_issue(
            ref,
            number,
            title=title,
            body=body,
            state=state,
            state_reason=state_reason,
            duplicate_issue_id=duplicate_issue_id,
        )

    def pr_commits(self, ref: str, number: int) -> list[Commit]:
        """All commits of a pull/merge request, oldest first. Default: not supported."""
        raise HostingNotSupported(f"{self.name}: pr_commits")

    def commit_parents(self, ref: str, sha: str) -> list[str]:
        """Parent SHAs of commit ``sha``, first parent first. Default: not supported."""
        raise HostingNotSupported(f"{self.name}: commit_parents")

    def authenticated_login(self) -> str:
        """Login of the account the credentials belong to; ``""`` when it cannot be determined.

        Default: not supported (a provider without credentials cannot tell)."""
        raise HostingNotSupported(f"{self.name}: authenticated_login")

    def default_branch(self, ref: str) -> str:
        """The repository's default branch, a protected branch of every project (ADR proposal 0078, decision 8).

        Default: not supported (a documented gap for some hosts; fabrikant then protects the configured and the
        built-in branches)."""
        raise HostingNotSupported(f"{self.name}: default_branch")

    def branch_rules(self, ref: str, branch: str) -> frozenset[str]:
        """Types of the host's rules that restrict pushes to ``branch`` (e.g. GitHub ruleset rules
        ``pull_request``, ``update``, or ``branch_protection`` for push-restricting classic branch protection
        when the token may read it). Default: not supported (a documented gap: GitHub only so far)."""
        raise HostingNotSupported(f"{self.name}: branch_rules")

    @abstractmethod
    def remove_label(self, ref: str, number: int, label: str) -> bool:
        """Remove ``label``; return ``False`` if it was already gone (idempotent)."""

    @abstractmethod
    def list_issues(
        self,
        ref: str,
        *,
        state: str = "open",
        labels: list[str] | None = None,
        sort: str = "updated",
        direction: str = "desc",
        page: int = 1,
        per_page: int = 100,
    ) -> list[Issue]: ...

    @abstractmethod
    def create_comment(self, ref: str, number: int, body: str) -> Comment: ...

    @abstractmethod
    def list_comments(self, ref: str, number: int, *, page: int = 1, per_page: int = 100) -> list[Comment]: ...

    # -- pull / merge requests ----------------------------------------------
    @abstractmethod
    def create_pr(self, ref: str, *, title: str, head: str, base: str, body: str = "") -> PullRequest: ...

    @abstractmethod
    def get_pr(self, ref: str, number: int) -> PullRequest: ...

    @abstractmethod
    def list_prs(
        self,
        ref: str,
        *,
        state: str = "open",
        labels: list[str] | None = None,
        head: str | None = None,
        page: int = 1,
        per_page: int = 100,
    ) -> list[PullRequest]: ...

    @abstractmethod
    def merge_pr(
        self,
        ref: str,
        number: int,
        *,
        method: str = "squash",
        sha: str | None = None,
        commit_title: str | None = None,
        commit_message: str | None = None,
    ) -> PullRequest:
        """Merge a pull/merge request. ``commit_title``/``commit_message`` set the squash commit's title
        and message when the host can (direct squash merges); adapters without support ignore the gap and
        the step calls them without these keywords."""

    @abstractmethod
    def update_branch(self, ref: str, number: int, *, expected_head_sha: str | None = None) -> None: ...

    # -- merge queue (optional; GitHub only so far) ----------------------------
    def merge_queue(self, ref: str, branch: str) -> MergeQueue | None:
        """The merge queue ``branch`` requires, or ``None`` when merges into it go directly.

        Default: not supported (GitLab merge trains are a documented gap)."""
        raise HostingNotSupported(f"{self.name}: merge_queue")

    def merge_queue_status(self, ref: str, number: int) -> MergeQueueStatus:
        """Where pull request ``number`` stands with its base's merge queue. Default: not supported."""
        raise HostingNotSupported(f"{self.name}: merge_queue_status")

    def enqueue_pr(self, ref: str, number: int, *, expected_head_sha: str) -> MergeQueueEntry:
        """Add pull request ``number`` to its base's merge queue; the host merges it once the queue's checks pass.

        The host refuses (:class:`EnqueueRejected`) when the head is no longer ``expected_head_sha``, so a head
        nobody approved is never queued. Default: not supported."""
        raise HostingNotSupported(f"{self.name}: enqueue_pr")

    def required_checks(self, ref: str, number: int) -> RequiredChecks:
        """The required checks and optional merge signals of pull request ``number``'s current head.

        Default: not supported (GitLab: pipelines are a documented gap; callers then rely on what the host
        reports in the PR itself, e.g. ``mergeable_state``). A host that can read checks but reports no review
        signals leaves the review fields of :class:`RequiredChecks` at their defaults (unknown)."""
        raise HostingNotSupported(f"{self.name}: required_checks")

    @abstractmethod
    def pr_files(self, ref: str, number: int) -> list[FileChange]: ...

    @abstractmethod
    def pr_diff(self, ref: str, number: int) -> str:
        """The PR/MR diff as unified-diff text."""

    @abstractmethod
    def post_review(
        self,
        ref: str,
        number: int,
        *,
        event: str,
        body: str = "",
        commit_id: str = "",
        comments: list[dict] | None = None,
    ) -> None:
        """Post a review. ``event`` is ``APPROVE``, ``REQUEST_CHANGES`` or ``COMMENT``.

        ``commit_id`` binds the review to the reviewed commit (head binding): a host that supports it
        ties the review to that commit, so a push during the review does not receive a verdict for code
        nobody reviewed. Empty: the host posts without a binding. ``comments`` are inline review
        comments (``{"path", "line", "side", "body"}``); a host without inline anchoring folds them
        into the body."""

    def list_reviews(self, ref: str, number: int) -> list[Review]:
        """Reviews of a pull/merge request, oldest first. Default: none (no idempotency check)."""
        return []

    @abstractmethod
    def compare(self, ref: str, base: str, head: str) -> CompareResult: ...

    # -- native issue dependencies (GitHub-only) ----------------------------
    @abstractmethod
    def issue_dependencies(self, ref: str, number: int, *, kind: str = "blocked_by") -> list[Issue]:
        """Native issue dependencies (ADR 0031). ``kind``: ``blocked_by`` | ``blocking``."""

    def add_issue_dependency(self, ref: str, number: int, *, blocker_id: int) -> None:
        """Make ``number`` blocked by the issue with ``blocker_id`` (GitHub-only)."""
        raise HostingNotSupported(f"{self.name}: add_issue_dependency")

    def remove_issue_dependency(self, ref: str, number: int, *, blocker_id: int) -> None:
        """Remove a ``blocked_by`` relation (GitHub-only)."""
        raise HostingNotSupported(f"{self.name}: remove_issue_dependency")

    # -- sub-issues and milestones (GitHub-only) -----------------------------
    def add_sub_issue(self, ref: str, number: int, sub_issue_id: int) -> None:
        """Attach the issue with ``sub_issue_id`` as a sub-issue of ``number`` (GitHub-only)."""
        raise HostingNotSupported(f"{self.name}: add_sub_issue")

    def issue_milestone(self, ref: str, number: int) -> int | None:
        """The milestone number of issue ``number``, or ``None`` when it has none (GitHub-only)."""
        raise HostingNotSupported(f"{self.name}: issue_milestone")

    def set_issue_milestone(self, ref: str, number: int, milestone: int | None) -> None:
        """Set (or clear) issue ``number``'s milestone by number (GitHub-only)."""
        raise HostingNotSupported(f"{self.name}: set_issue_milestone")

    # -- API commits (commit_via: api) --------------------------------------
    @abstractmethod
    def commit_files(
        self,
        ref: str,
        branch: str,
        message: str,
        files: list[dict[str, Any]],
        *,
        author: dict[str, str] | None = None,
        start_branch: str | None = None,
        start_sha: str | None = None,
    ) -> str:
        """Commit ``files`` to ``branch`` via the host API; return the new commit SHA.

        ``files`` is a list of ``{"path": str, "content": str, "deleted": bool}``.
        If ``branch`` does not exist, the new branch is created based on the commit ``start_sha``, else on
        ``start_branch``; without either a new (orphan) branch results. A pull request from a branch based on
        ``start_sha`` lets the host merge three ways against what moved on since.
        """

    def delete_branch(self, ref: str, branch: str) -> None:
        """Delete ``branch`` (cleaning up after a failed step); a branch that is already gone is no error."""
        raise HostingNotSupported(f"{self.name}: delete_branch")

    # -- git over HTTP ---------------------------------------------------------
    def git_http_headers(self, remote: str) -> dict[str, str]:
        """HTTP headers that authenticate ``git fetch``/``git push`` against ``remote`` (an origin URL) on this host.

        Empty (the default): git uses its own credential setup. An adapter returns headers only for remotes on the
        host it is configured for, never for an arbitrary remote."""
        return {}

    # -- webhook parsing -----------------------------------------------------
    def parse_webhook(self, headers: dict[str, str], body: bytes) -> WebhookEvent | None:
        """Parse an inbound webhook payload into a :class:`WebhookEvent`, or ``None``.

        The default returns ``None`` (provider does not emit fabrikant webhooks).
        """
        return None


@dataclass(frozen=True)
class PushCredential:
    """A short-lived credential of a push identity, narrowed to one repository (ADR proposal 0078, decision 9).

    It lives in the server process only: never in a file, an environment variable, a sandboxed step or an agent.
    ``token`` is left out of ``repr`` so that a log line cannot print it."""

    identity: str
    repo: str
    token: str = field(repr=False)


_PUSH_WORKFLOWS: ContextVar[bool | None] = ContextVar("fabrikant_push_workflows", default=None)


@contextmanager
def push_permissions_context(*, workflows: bool) -> Iterator[None]:
    """Within the block, a push credential asks only for the permissions the push needs (``contents: write``,
    plus ``workflows: write`` when the patch touches workflow files)."""
    token = _PUSH_WORKFLOWS.set(workflows)
    try:
        yield
    finally:
        _PUSH_WORKFLOWS.reset(token)


def push_needs_workflows(paths: Iterable[str]) -> bool:
    """Whether any changed path lies under ``.github/workflows/``."""
    return any(p.startswith(".github/workflows/") for p in paths)


def current_push_workflows() -> bool | None:
    """The workflow flag set by :func:`push_permissions_context` in this context, or ``None`` outside it."""
    return _PUSH_WORKFLOWS.get()


class SignedPush(ABC):
    """Code-host capability: push one reviewed commit as a separate push identity (ADR proposal 0078).

    An optional interface (ADR 0076, decision 3): an adapter that implements it inherits from it. A project whose
    ``protected_paths`` contain a ``decide`` rule needs it; without it the spec fails when it is loaded, not after
    a human has reviewed."""

    @abstractmethod
    def scoped_push_credential(self, repo: str, identity: str) -> PushCredential:
        """Mint a credential for the configured push ``identity`` that may write the contents of ``repo`` (CI
        configuration included) and nothing else. Raises :class:`HostingConfigError` naming what is missing when
        the identity is not configured."""

    def check_push_identity(self, repo: str, identity: str, *, workflows: bool = False) -> None:
        """Check that the push ``identity``'s installation reaches ``repo`` with ``contents: write`` and, when
        ``workflows``, ``workflows: write``. Raises :class:`HostingConfigError`/`:class:`HostingError` naming what
        is missing. Default: mint a credential and discard it."""
        with push_permissions_context(workflows=workflows):
            self.scoped_push_credential(repo, identity)

    @abstractmethod
    def push_commit(
        self, root: Path, repo: str, branch: str, commit: str, *, base: str, create: bool, credential: PushCredential
    ) -> str:
        """Recreate the local ``commit`` (first parent ``base``; further parents are published commits it merges) on
        the host as the credential's identity, so that the host signs it, and move ``branch`` to it: fast-forward
        only, never forced. ``create``: the branch must not exist yet; otherwise its remote head must still be
        ``base``. Returns the new commit sha;
        raises :class:`HostingRefused` or :class:`HostingError` if the host refuses (the branch moved)."""


class CiConclusion(StrEnum):
    """Result of a completed CI run, the same on every host; each adapter maps its own values to these."""

    SUCCESS = "success"
    FAILURE = "failure"  # the run's own verdict: it ran and is red
    CANCELED = "canceled"
    OTHER = "other"  # no verdict: timed out on the host, skipped, or a value the adapter does not know


@dataclass(frozen=True)
class CiRun:
    """One CI run. ``conclusion`` is set once it is ``completed``; ``raw_conclusion`` is the host's own word for it,
    for people to read, never to compare."""

    id: str
    url: str
    completed: bool = False
    conclusion: CiConclusion | None = None
    raw_conclusion: str = ""


class CiRunner(ABC):
    """Code-host capability: start a CI run as a separate CI identity and read its state.

    Optional like :class:`SignedPush`. The credential is minted on demand, narrowed to the repository and the one
    permission needed, and stays in the process that executes the run: the server or the run job (ADR 0078, decision 9).
    The identity is not the push identity: whoever can change CI definitions must not hold the right to run them or
    delete their logs too."""

    @abstractmethod
    def workflow_error(self, workflow: str | None) -> str | None:
        """Why this host cannot start ``workflow`` (``None``: the spec names none), or ``None`` if it can.

        The host decides whether a workflow is required and what names one. Called at spec load: no network."""

    @abstractmethod
    def start_ci_run(
        self, repo: str, identity: str, workflow: str | None, ref: str, inputs: Mapping[str, str]
    ) -> CiRun:
        """Start ``workflow`` (valid per :meth:`workflow_error`) at ``ref`` and return the run it started.

        :class:`HostingRefused` or :class:`HostingConfigError`: certainly no run was started, so the caller may try
        again later. Any other :class:`HostingError` or an ``OSError``: a run may exist."""

    @abstractmethod
    def ci_run(self, repo: str, identity: str, run_id: str) -> CiRun:
        """The current state of run ``run_id``.

        :class:`HostingRefused` or :class:`HostingConfigError`: asking again gives the same answer (rejected
        credentials, no such run). Any other :class:`HostingError` or an ``OSError`` may pass."""


class BaseProvider(Provider):
    """Base class for hosting adapters (ADR 0063) — the recommended starting point.

    Subclass this (rather than :class:`Provider` directly) to implement a new host. It
    provides :class:`HostingNotSupported` defaults for every operation that is *optional*
    for a host, so you implement only the **core** operations your host supports:

    - :meth:`parse_repo`
    - issues: :meth:`create_issue`, :meth:`get_issue`, :meth:`edit_issue`
    - pull/merge requests: :meth:`create_pr`, :meth:`get_pr`, :meth:`merge_pr`

    Everything else (labels, comments, listing, reviews, diffs, compare, native issue
    dependencies, API commits, ``update_branch``) raises :class:`HostingNotSupported` by
    default — override a method to enable that operation on your host.

    After implementing the core operations, register the adapter so it can be selected:
    ``register_provider("myhost", my_factory)`` (or via the ``fabrikant.hosting_provider``
    entry point). See ADR 0063.
    """

    # -- issues (optional) ---------------------------------------------------
    def add_labels(self, ref: str, number: int, labels: list[str]) -> None:
        """No label support on this host (default); override to support it."""
        raise HostingNotSupported(f"{self.name}: add_labels")

    def remove_label(self, ref: str, number: int, label: str) -> bool:
        """No label support on this host (default); override to support it."""
        raise HostingNotSupported(f"{self.name}: remove_label")

    def list_issues(
        self,
        ref: str,
        *,
        state: str = "open",
        labels: list[str] | None = None,
        sort: str = "updated",
        direction: str = "desc",
        page: int = 1,
        per_page: int = 100,
    ) -> list[Issue]:
        """No issue listing on this host (default); override to support it."""
        raise HostingNotSupported(f"{self.name}: list_issues")

    def create_comment(self, ref: str, number: int, body: str) -> Comment:
        """No comments on this host (default); override to support it."""
        raise HostingNotSupported(f"{self.name}: create_comment")

    def list_comments(self, ref: str, number: int, *, page: int = 1, per_page: int = 100) -> list[Comment]:
        """No comments on this host (default); override to support it."""
        raise HostingNotSupported(f"{self.name}: list_comments")

    # -- pull / merge requests (optional) ------------------------------------
    def list_prs(
        self,
        ref: str,
        *,
        state: str = "open",
        labels: list[str] | None = None,
        head: str | None = None,
        page: int = 1,
        per_page: int = 100,
    ) -> list[PullRequest]:
        """No PR listing on this host (default); override to support it."""
        raise HostingNotSupported(f"{self.name}: list_prs")

    def update_branch(self, ref: str, number: int, *, expected_head_sha: str | None = None) -> None:
        """No equivalent on this host (default); override to support it."""
        raise HostingNotSupported(f"{self.name}: update_branch")

    def pr_files(self, ref: str, number: int) -> list[FileChange]:
        """No per-file diff on this host (default); override to support it."""
        raise HostingNotSupported(f"{self.name}: pr_files")

    def pr_diff(self, ref: str, number: int) -> str:
        """No diff on this host (default); override to support it."""
        raise HostingNotSupported(f"{self.name}: pr_diff")

    def post_review(
        self,
        ref: str,
        number: int,
        *,
        event: str,
        body: str = "",
        commit_id: str = "",
        comments: list[dict] | None = None,
    ) -> None:
        """No reviews on this host (default); override to support it."""
        raise HostingNotSupported(f"{self.name}: post_review")

    def compare(self, ref: str, base: str, head: str) -> CompareResult:
        """No compare on this host (default); override to support it."""
        raise HostingNotSupported(f"{self.name}: compare")

    # -- native issue dependencies (optional) --------------------------------
    def issue_dependencies(self, ref: str, number: int, *, kind: str = "blocked_by") -> list[Issue]:
        """No native issue dependencies on this host (default); override to support it."""
        raise HostingNotSupported(f"{self.name}: issue_dependencies")

    # -- sub-issues and milestones (optional) --------------------------------
    def add_sub_issue(self, ref: str, number: int, sub_issue_id: int) -> None:
        """No sub-issues on this host (default); override to support it."""
        raise HostingNotSupported(f"{self.name}: add_sub_issue")

    def issue_milestone(self, ref: str, number: int) -> int | None:
        """No milestones on this host (default); override to support it."""
        raise HostingNotSupported(f"{self.name}: issue_milestone")

    def set_issue_milestone(self, ref: str, number: int, milestone: int | None) -> None:
        """No milestones on this host (default); override to support it."""
        raise HostingNotSupported(f"{self.name}: set_issue_milestone")

    # -- API commits (optional) ----------------------------------------------
    def commit_files(
        self,
        ref: str,
        branch: str,
        message: str,
        files: list[dict[str, Any]],
        *,
        author: dict[str, str] | None = None,
        start_branch: str | None = None,
        start_sha: str | None = None,
    ) -> str:
        """No API commits on this host (default); override to support it."""
        raise HostingNotSupported(f"{self.name}: commit_files")
