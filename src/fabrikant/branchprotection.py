"""Protected branches: the one resolver every push service asks (ADR proposal 0078, decision 8).

A branch is protected — fabrikant never pushes it, neither as the builder nor through a ``git_push`` request — if
it is a detached ``HEAD`` or matches the effective set:

- the project's ``protected_branches`` (names or globs, :func:`fnmatch.fnmatchcase`: ``*`` also crosses ``/``);
- the repository's default branch, asked from the code host (:meth:`~fabrikant.hosting.Provider.default_branch`);
- the built-in :data:`fabrikant.config.PROTECTED_DEFAULT` (``main``, ``master``);
- a branch the host's rulesets restrict (:meth:`~fabrikant.hosting.Provider.branch_rules`: a rule of
  :data:`RESTRICTING_RULES` applies to it). This matters for a push identity that may bypass rulesets.
- its push-restricting classic branch protection, when the token in use may read it. On GitHub that needs
  ``administration: read`` (a broad permission for a read-only check), so a missing permission (403) is silently
  skipped; the other sources still protect the branch. Classic rules that only forbid force pushes or deletions do
  not block a normal push.

Host answers are cached per repository (and branch) for :data:`CACHE_TTL_S`. A host without these operations
(:class:`~fabrikant.hosting.HostingNotSupported`, a documented gap) or without credentials adds nothing; a host
that has them but fails to answer fails the check closed (:class:`HostCheckFailed`, retryable), so a flaky API
never lets a push to an undetected protected branch through.
"""

from __future__ import annotations

import fnmatch
import logging
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from . import config
from .failures import Failure, GitError, classify_exception
from .i18n import t
from .runmodel import FailureKind

PROTECTED_BRANCHES_KEY = "protected_branches"
REPO_KEY = "github"  # the project's repository on its code host (owner/name, as for every provider step)
DETACHED = "HEAD"
CACHE_TTL_S = 600.0
# Ruleset rule types that stop a direct push: a pull request is required, or updates are restricted.
# `branch_protection` marks classic GitHub branch protection (added by the provider when readable).
RESTRICTING_RULES = frozenset({"pull_request", "update", "branch_protection"})

_log = logging.getLogger(__name__)
_cache: dict[tuple[str, ...], tuple[float, Any]] = {}
_cache_lock = threading.Lock()


class HostCheckFailed(GitError):
    """The code host did not answer a protected-branch question: nothing is pushed now, but the failure is
    ``transient`` (retry chains and the decision recovery try again) — unless the cause itself is classified as an
    ``environment`` failure (missing rights, bad credentials), which a retry does not fix."""

    def __init__(self, message: str, cause: BaseException):
        super().__init__(message, message)
        kind = classify_exception(cause).kind
        self.failure = Failure(kind if kind is FailureKind.ENVIRONMENT else FailureKind.TRANSIENT)


def configured(spec: Mapping[str, object] | None) -> tuple[str, ...]:
    """The project's ``protected_branches`` (malformed entries are skipped: :func:`validate` reports them)."""
    raw = (spec or {}).get(PROTECTED_BRANCHES_KEY)
    return tuple(b.strip() for b in raw if isinstance(b, str) and b.strip()) if isinstance(raw, list) else ()


def validate(spec: Mapping[str, object]) -> list[str]:
    """Errors of ``protected_branches`` (the schema checks the type; here: no empty entries)."""
    raw = spec.get(PROTECTED_BRANCHES_KEY)
    if raw is None:
        return []
    if not isinstance(raw, list) or not all(isinstance(b, str) and b.strip() for b in raw):
        return [t("branchprotection.invalid", key=PROTECTED_BRANCHES_KEY)]
    return []


def clear_cache() -> None:
    """Forget the host answers (tests, or after the repository's settings changed)."""
    with _cache_lock:
        _cache.clear()


def _cached(key: tuple[str, ...], fetch: Callable[[], Any]) -> Any:
    now = time.monotonic()
    with _cache_lock:
        hit = _cache.get(key)
        if hit and now - hit[0] < CACHE_TTL_S:
            return hit[1]
    value = fetch()
    with _cache_lock:
        _cache[key] = (now, value)
    return value


def _ask_host(spec: Mapping[str, object], what: str, call: Callable[[Any, str], Any], *key: str) -> Any:
    """``call(provider, repo)`` for the project's repository; ``None`` if the project names none, the host lacks the
    operation or has no credentials. Other failures raise :class:`HostCheckFailed` (fail closed, retryable)."""
    from .hosting import HostingNotSupported, get_provider

    repo = spec.get(REPO_KEY)
    if not isinstance(repo, str) or not repo.strip():
        return None
    repo = repo.strip()

    def fetch() -> Any:
        try:
            provider = get_provider(repo, dict(spec), role="dev")
            if not provider.has_credentials():
                return None
            return call(provider, repo)
        except HostingNotSupported:
            return None
        except Exception as e:  # noqa: BLE001 — any host failure: refuse rather than push unchecked
            raise HostCheckFailed(t("branchprotection.host_failed", what=what, repo=repo, error=e), e) from e

    return _cached((what, repo, *key), fetch)


def default_branch(spec: Mapping[str, object]) -> str:
    """The repository's default branch from the code host (``""`` if not available)."""
    return str(_ask_host(spec, "default_branch", lambda p, repo: p.default_branch(repo)) or "")


def host_restricted(spec: Mapping[str, object], branch: str) -> bool:
    """Whether the host's rulesets restrict direct pushes to ``branch``."""
    rules = _ask_host(spec, "branch_rules", lambda p, repo: p.branch_rules(repo, branch), branch)
    return bool(set(rules or ()) & RESTRICTING_RULES)


def _matches(branch: str, patterns: Iterable[str]) -> bool:
    return any(fnmatch.fnmatchcase(branch, p) for p in patterns)


def is_protected(branch: str, spec: Mapping[str, object] | None = None) -> bool:
    """Whether fabrikant never pushes ``branch`` in the project ``spec`` (default: the bound run spec)."""
    if spec is None:
        from .hosting import current_spec

        spec = current_spec()
    if branch == DETACHED or _matches(branch, (*config.PROTECTED_DEFAULT, *configured(spec))):
        return True
    default = default_branch(spec)
    if default and branch == default:
        return True
    return host_restricted(spec, branch)


def refuse(branch: str, spec: Mapping[str, object] | None = None) -> None:
    """:class:`GitError` if ``branch`` is protected (:func:`is_protected`)."""
    if is_protected(branch, spec):
        msg = t("apicommit.blocked_push_to_protected_branch", branch=branch)
        raise GitError(msg, msg)
