"""Authentication of git's network commands (fetch, push) against the code host (ADR 0062).

GitHub: git uses its own credential setup (e.g. ``gh`` as credential helper); a failed fetch or push is retried with the
developer token as an HTTP header (:func:`github_token_env`, :func:`fabrikant.gitops._git_remote`). A host whose
provider supplies HTTP headers for the remote (GitLab: the GitLab token, :meth:`~fabrikant.hosting.Provider.git_http_headers`) gets them per command through
git's environment configuration (``GIT_CONFIG_COUNT``): the token appears neither in the remote URL, nor in the
process list, nor in git's output.
"""

from __future__ import annotations

import os
import subprocess
import urllib.parse
from collections.abc import Mapping
from pathlib import Path

from .. import config
from ..hosting import HostingError
from ..hosting.select import provider_for_remote
from .env import append_config, basic_auth_headers, hardened_git_env


def origin_url(repo_root: Path, *, push: bool = False) -> str:
    """URL of the ``origin`` remote ("" without one); with ``push`` the URL ``git push origin`` goes to
    (``remote.origin.pushurl`` if set)."""
    p = subprocess.run(
        ["git", "-C", str(repo_root), "remote", "get-url", *(["--push"] if push else []), "origin"],
        capture_output=True,
        text=True,
        timeout=30,
        env=hardened_git_env(),
    )
    return p.stdout.strip() if p.returncode == 0 else ""


def project_remote(spec: Mapping[str, object]) -> str | None:
    """The origin URL of the project's ``root``; ``None`` without such a directory or without an origin."""
    root = spec.get("root")
    return (origin_url(Path(root)) or None) if isinstance(root, str) and Path(root).is_dir() else None


def with_http_headers(base: Mapping[str, str], remote: str, headers: Mapping[str, str]) -> dict[str, str]:
    """``base`` plus git config entries that send ``headers`` to the remote's host (``http.<url>.extraHeader``).

    Appends to config entries ``base`` already carries."""
    url = urllib.parse.urlsplit(remote)
    key = f"http.{url.scheme}://{url.netloc}/.extraHeader"
    return append_config(base, ((key, f"{name}: {value}") for name, value in headers.items()))


# User name GitHub expects with an installation or personal access token over HTTP Basic.
GITHUB_TOKEN_USER = "x-access-token"  # nosec B105 # HTTP Basic user name, not a password


def github_token_env(base: Mapping[str, str], remote: str, token: str) -> dict[str, str] | None:
    """``base`` plus git config that sends ``token`` to github.com as HTTP Basic credentials.

    ``None`` unless ``remote`` is an https URL on github.com (the parsed host is compared, not the URL text), so
    the token never goes to another host or over plain http."""
    url = urllib.parse.urlsplit(remote)
    if url.scheme != "https" or url.hostname != config.GITHUB_HOST:
        return None
    return with_http_headers(base, f"https://{config.GITHUB_HOST}/", basic_auth_headers(GITHUB_TOKEN_USER, token))


def remote_env(repo_root: Path, *, push: bool = False) -> dict[str, str] | None:
    """Environment for a git network command on ``repo_root``'s origin that authenticates it (``push``: for the
    push URL, see :func:`origin_url`).

    ``None`` if the host's provider sends no headers for it (GitHub, unconfigured hosts, SSH remotes): git then
    runs with the inherited environment as before."""
    remote = origin_url(repo_root, push=push)
    if not remote:
        return None
    try:
        headers = provider_for_remote(remote).git_http_headers(remote)
    except HostingError:
        return None
    return with_http_headers(os.environ, remote, headers) if headers else None
