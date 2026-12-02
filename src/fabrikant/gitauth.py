"""Authentication of git's network commands (fetch, push) against the code host (ADR 0062).

GitHub: git uses its own credential setup (e.g. ``gh`` as credential helper); a failed fetch is retried with the
token in the URL (:func:`fabrikant.gitops._git_fetch`). A host whose provider supplies HTTP headers for the remote
(GitLab: the GitLab token, :meth:`~fabrikant.hosting.Provider.git_http_headers`) gets them per command through
git's environment configuration (``GIT_CONFIG_COUNT``): the token appears neither in the remote URL, nor in the
process list, nor in git's output.
"""

from __future__ import annotations

import os
import subprocess
import urllib.parse
from collections.abc import Mapping
from pathlib import Path

from .hosting import HostingError
from .hosting.select import provider_for_remote

GIT_CONFIG_COUNT = "GIT_CONFIG_COUNT"


def origin_url(repo_root: Path) -> str:
    """URL of the ``origin`` remote ("" without one)."""
    p = subprocess.run(
        ["git", "-C", str(repo_root), "remote", "get-url", "origin"], capture_output=True, text=True, timeout=30
    )
    return p.stdout.strip() if p.returncode == 0 else ""


def with_http_headers(base: Mapping[str, str], remote: str, headers: Mapping[str, str]) -> dict[str, str]:
    """``base`` plus git config entries that send ``headers`` to the remote's host (``http.<url>.extraHeader``).

    Appends to config entries ``base`` already carries."""
    url = urllib.parse.urlsplit(remote)
    key = f"http.{url.scheme}://{url.netloc}/.extraHeader"
    env = dict(base)
    count = int(env.get(GIT_CONFIG_COUNT) or 0)
    for index, (name, value) in enumerate(headers.items(), start=count):
        env[f"GIT_CONFIG_KEY_{index}"] = key
        env[f"GIT_CONFIG_VALUE_{index}"] = f"{name}: {value}"
    env[GIT_CONFIG_COUNT] = str(count + len(headers))
    return env


def git_env(base: Mapping[str, str] | None = None) -> dict[str, str]:
    """``base`` (default: the process env) plus git config that disables the repository's hooks.

    A tracked ``core.hooksPath`` (or the default ``.git/hooks``) that an agent edited would otherwise run with
    fabrikant's rights on ``commit``/``push``. ``GIT_CONFIG_*`` has command-line precedence, so it overrides the
    repo's own config. Pre-existing ``GIT_CONFIG_*`` entries are preserved (the key is appended, not clobbered).
    """
    env = dict(base if base is not None else os.environ)
    count = int(env.get(GIT_CONFIG_COUNT) or 0)
    env[f"GIT_CONFIG_KEY_{count}"] = "core.hooksPath"
    env[f"GIT_CONFIG_VALUE_{count}"] = "/dev/null"
    env[GIT_CONFIG_COUNT] = str(count + 1)
    return env


def remote_env(repo_root: Path) -> dict[str, str] | None:
    """Environment for a git network command on ``repo_root``'s origin that authenticates it.

    ``None`` if the host's provider sends no headers for it (GitHub, unconfigured hosts, SSH remotes): git then
    runs with the inherited environment as before."""
    remote = origin_url(repo_root)
    if not remote:
        return None
    try:
        headers = provider_for_remote(remote).git_http_headers(remote)
    except HostingError:
        return None
    return with_http_headers(os.environ, remote, headers) if headers else None
