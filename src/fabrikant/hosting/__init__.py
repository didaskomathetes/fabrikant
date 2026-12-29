"""Hosting-provider abstraction (ADR 0062, ADR 0063).

The port steps and triggers call to talk to a code-hosting service (GitHub or
self-hosted GitLab, or a third-party host registered via the provider registry).
Public API:

- :class:`Provider` — the port (union of the operations steps/triggers need).
- :class:`BaseProvider` — the recommended base class for new adapters (defaults the
  optional operations to :class:`HostingNotSupported`).
- :class:`GitHubProvider` / :class:`GitLabProvider` — the built-in adapters.
- :func:`get_provider` — selection + credential resolution.
- :func:`register_provider` / :func:`get_factory` / :func:`registered_providers` —
  the provider registry (ADR 0063) for adding custom hosts.
- the normalized dataclasses (:class:`Issue`, :class:`PullRequest`, …).
"""

from __future__ import annotations

from .base import (
    GITHUB_HOST,
    BaseProvider,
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
    HostingNotSupported,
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
    SignedPush,
    WebhookEvent,
    change_key,
    is_github_host,
    normalize_login,
    repo_host,
    same_login,
)
from .github import GitHubProvider
from .gitlab import GitLabProvider, gitlab_host, gitlab_token
from .registry import ENTRY_POINT_GROUP, get_factory, load_entry_points, register_provider, registered_providers
from .select import (
    ci_runner_host,
    current_spec,
    get_provider,
    resolve_kind,
    signed_push_host,
    spec_context,
    subprocess_env,
)

# Discover third-party providers (``fabrikant.hosting_provider`` entry point). Built-ins
# already self-registered at import above; this adds any installed plugins.
load_entry_points()

__all__ = [
    "ENTRY_POINT_GROUP",
    "GITHUB_HOST",
    "BaseProvider",
    "Comment",
    "Commit",
    "CompareResult",
    "EnqueueRejected",
    "FileChange",
    "GitHubProvider",
    "GitLabProvider",
    "HostingRefused",
    "HostingConfigError",
    "HostingError",
    "HostingNotSupported",
    "Issue",
    "MergeQueue",
    "MergeQueueEntry",
    "MergeQueueStatus",
    "Provider",
    "PullRequest",
    "PushCredential",
    "RepoRef",
    "RequiredChecks",
    "SignedPush",
    "CiRunner",
    "CiRun",
    "CiConclusion",
    "ci_runner_host",
    "WebhookEvent",
    "change_key",
    "current_spec",
    "get_factory",
    "get_provider",
    "is_github_host",
    "signed_push_host",
    "gitlab_host",
    "gitlab_token",
    "load_entry_points",
    "normalize_login",
    "register_provider",
    "registered_providers",
    "repo_host",
    "resolve_kind",
    "same_login",
    "spec_context",
    "subprocess_env",
]
