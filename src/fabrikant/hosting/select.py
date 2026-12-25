"""Provider selection and credential resolution (ADR 0062, ADR 0063).

Decides *which* provider a repo/spec talks to and builds the adapter instance.

Selection order (first match wins):

1. an explicit ``hosting:`` spec field — the name of any *registered* provider
   (``github``, ``gitlab``, or a third-party one, ADR 0063);
2. the repo reference itself — a URL whose host is ``github.com`` → GitHub, any
   other host → GitLab;
3. a project-level ``github:`` URL field → its host (``github.com`` → GitHub, any
   other host → GitLab);
4. default → GitHub (backwards compatible: existing specs are GitHub).

Outside a run (no spec at all) ``FABRIKANT_HOSTING`` names the provider. It never
overrides a project's host inside a run.

The name is resolved to a factory via the :mod:`fabrikant.hosting.registry`; the factory
builds the adapter. Credential resolution lives in the adapters: GitHub reads
``GITHUB_TOKEN`` / ``GITHUB_REVIEWER_TOKEN`` (env or token file, ADR 0010); GitLab
resolves a per-role project access token (``FABRIKANT_GITLAB_BUILDER_TOKEN`` /
``FABRIKANT_GITLAB_REVIEWER_TOKEN``) and falls back to ``FABRIKANT_GITLAB_TOKEN``
(env) or ``~/.config/gitlab/token`` (see
:func:`fabrikant.hosting.gitlab.gitlab_token`).
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from urllib.parse import urlsplit

from .base import GITHUB_HOST, CiRunner, Provider, SignedPush, repo_host
from .compat import as_provider
from .gitlab import GITLAB_BASE_URL_KEY, GITLAB_HOST_ENV, GITLAB_HOST_KEY
from .registry import get_factory

HOSTING_KEY = "hosting"
HOSTING_ENV = "FABRIKANT_HOSTING"
GITLAB_BASE_URL_ENV = "FABRIKANT_GITLAB_BASE_URL"
# Spec keys of the provider selection → the variables that hand them to subprocesses (`subprocess_env`).
_SUBPROCESS_VARS = {
    HOSTING_KEY: HOSTING_ENV,
    GITLAB_HOST_KEY: GITLAB_HOST_ENV,
    GITLAB_BASE_URL_KEY: GITLAB_BASE_URL_ENV,
}

# Active run spec, set by the engine for the duration of a run (like ``gitops.project_github``).
# Steps resolve the provider from it without the spec being threaded through every call.
# NOTE: ContextVars are per-thread. ``engine.run_loop`` binds it inside the worker thread
# that executes the run, so steps see it; any code that hands step work to *another*
# thread must propagate it (``contextvars.copy_context().run``) or pass ``spec=`` explicitly.
_spec: ContextVar[dict | None] = ContextVar("fabrikant_hosting_spec", default=None)


@contextmanager
def spec_context(spec: dict | None) -> Iterator[None]:
    """Bind the active run spec for provider selection (entered by the engine per run)."""
    token = _spec.set(spec)
    try:
        yield
    finally:
        _spec.reset(token)


def current_spec() -> dict:
    """The active run spec (``{}`` outside a run)."""
    return _spec.get() or {}


def _ref_host(ref: str | None) -> str | None:
    """Host (and port, if any) of a repo reference or URL; ``None`` for a bare ``owner/name``.

    User name and password embedded in a URL are never part of the returned host.
    """
    if not ref:
        return None
    ref = ref.strip()
    if ref.startswith(("http://", "https://")):  # NOSONAR # scheme check for user-supplied repo URL
        return urlsplit(ref).netloc.rsplit("@", 1)[-1].lower() or None
    if ref.startswith("git@"):
        return ref.partition("@")[2].partition(":")[0].lower() or None
    return None


def _infer_kind(repo: str | None, spec: dict) -> str:
    """Infer the provider name from the repo host (or default to GitHub)."""
    host = repo_host(repo)
    if host is not None:
        return "github" if host == GITHUB_HOST else "gitlab"
    return "github"


def resolve_kind(repo: str | None = None, spec: dict | None = None) -> str:
    """Provider name for ``repo``/``spec`` (ADR 0062 amendment decision 4).

    First match wins: the spec's ``hosting:``; the host of ``repo`` if it is a URL;
    the host of the spec's ``github`` field if that is a URL; otherwise ``github``.
    ``FABRIKANT_HOSTING`` counts only when there is no spec at all (outside a run);
    it never overrides a project's host inside a run.
    """
    if spec is None:
        spec = _spec.get()
    has_spec = spec is not None
    spec = spec or {}
    explicit = str(spec.get(HOSTING_KEY) or "").strip().lower()
    if explicit:
        return explicit
    if not has_spec:
        env_kind = os.environ.get(HOSTING_ENV, "").strip().lower()
        if env_kind:
            return env_kind
    for ref in (repo, spec.get("github")):
        host = _ref_host(str(ref) if ref is not None else None)
        if host is not None:
            return "github" if host == GITHUB_HOST else "gitlab"
    return "github"


def get_provider(repo: str | None = None, spec: dict | None = None, role: str = "dev") -> Provider:
    """Build the :class:`Provider` for ``repo``/``spec``.

    The provider name comes from :func:`resolve_kind`: the ``hosting:`` spec field
    (any *registered* provider, ADR 0063), else the repo (or ``github:``) URL host,
    else GitHub. An explicit but unregistered ``hosting:`` value raises
    :class:`HostingConfigError` (no silent fallback). The name is resolved to a
    factory via the registry, which builds the adapter.

    ``role`` selects the code-host identity (ADR 0010): GitHub's dual identity or
    GitLab's per-role project access tokens. ``spec`` may be ``None`` — then the
    active run spec (bound by the engine via :func:`spec_context`) is used.
    """
    resolved = spec if spec is not None else current_spec()
    kind = resolve_kind(repo, spec)
    return as_provider(get_factory(kind)(repo, resolved, role))  # unknown explicit name -> HostingConfigError


def provider_for_remote(remote: str, spec: dict | None = None) -> Provider:
    """The project's provider for a git remote: its kind from ``hosting:`` or the remote's host, its host from the
    configuration alone (``repo`` is not passed), so that credentials go only to a host the project names."""
    spec = spec if spec is not None else current_spec()
    kind = str(spec.get(HOSTING_KEY) or "").strip().lower() or _infer_kind(remote, spec)
    return as_provider(get_factory(kind)(None, spec, "dev"))


def _project_provider(spec: dict | None, remote: str | None) -> Provider:
    """The project's provider, from ``remote`` if there is one, else from ``spec`` alone."""
    return provider_for_remote(remote, spec) if remote else get_provider(spec=spec)


def signed_push_host(spec: dict | None = None, remote: str | None = None) -> SignedPush | None:
    """The project's code host as :class:`SignedPush` (ADR proposal 0078, decision 9), ``None`` if its adapter
    lacks the capability. ``remote``: the project's origin URL, which picks the host when ``hosting:`` is unset."""
    provider = _project_provider(spec, remote)
    return provider if isinstance(provider, SignedPush) else None


def ci_runner_host(spec: dict | None = None, remote: str | None = None) -> CiRunner | None:
    """The project's code host as :class:`CiRunner`, ``None`` if its adapter lacks the capability. ``remote``: the
    repository's URL, which picks the host when ``hosting:`` is unset."""
    provider = _project_provider(spec, remote)
    return provider if isinstance(provider, CiRunner) else None


def subprocess_env(spec: dict | None = None) -> dict[str, str]:
    """The spec's provider selection (``hosting``, ``gitlab_host``, ``gitlab_base_url``) as environment variables.

    For helper scripts a shell step runs (``pr-status.py``): they choose the same provider as the run. When the
    host is not set explicitly but follows from a non-GitHub URL in the spec's ``github`` field, the resolved kind
    and host (name and port only, never URL credentials) are exported as well. Empty for a GitHub project without
    these keys, so its subprocesses see no change."""
    spec = spec if spec is not None else current_spec()
    env = {var: str(spec[key]).strip() for key, var in _SUBPROCESS_VARS.items() if str(spec.get(key) or "").strip()}
    if HOSTING_ENV not in env:
        host = _ref_host(str(spec.get("github") or ""))
        if host is not None and host != GITHUB_HOST:
            env[HOSTING_ENV] = "gitlab"
            env.setdefault(GITLAB_HOST_ENV, host)
    return env
