"""GitHub REST/diff helpers and generic HTTP POST (extracted from ``gitops``).

Implements retrying :func:`_gh_request`, :func:`_gh_api`, issue dependencies and PR diffs,
plus the generic :func:`_http_post` helper. Patchable collaborators are resolved through
the :mod:`fabrikant.gitops` facade at call time.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from types import ModuleType
from typing import cast

from .. import httpsafe, netretry


def _g() -> ModuleType:
    """The :mod:`fabrikant.gitops` facade, resolved lazily (tests patch ``gitops.*``)."""
    from .. import gitops

    return gitops


def _gh_request(req: urllib.request.Request) -> bytes:
    """urlopen with retry on transient network errors (DNS flakes,
    connection reset) — for writes only if replay-safe (`netretry.may_replay`).
    HTTPError (4xx/5xx) is an answer, not a flake — NOT retried."""
    waits = netretry.delays()
    for attempt in range(len(waits) + 1):
        try:
            with httpsafe.urlopen(req, timeout=60) as r:
                return r.read()
        except urllib.error.HTTPError:
            raise
        except (urllib.error.URLError, ConnectionError, TimeoutError) as e:
            if attempt == len(waits) or not netretry.may_replay(req.get_method(), e, req.full_url, req.data):
                raise
            time.sleep(waits[attempt])
    raise AssertionError("unreachable")  # pragma: no cover


def _gh_api(
    method: str,
    url: str,
    token: str,
    payload: dict | None = None,
    accept: str | None = None,
    *,
    scheme: str = "token",
    api_version: str | None = None,
) -> dict:
    """GitHub REST call. `accept` overrides the JSON Accept header
    (e.g. "application/vnd.github.diff" for PR diffs); `scheme` is the Authorization scheme
    (`Bearer` for a GitHub App JWT); `api_version` pins `X-GitHub-Api-Version` (default: GitHub's default)."""
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode() if payload is not None else None,
        method=method,
        headers={
            "Authorization": f"{scheme} {token}",
            "Accept": accept or "application/vnd.github+json",
            "User-Agent": "fabrikant",
            "Content-Type": "application/json",
            **({"X-GitHub-Api-Version": api_version} if api_version else {}),
        },
    )
    body = _g()._gh_request(req).decode()
    return json.loads(body) if body else {}


GH_DEPENDENCIES_PER_PAGE = 100  # GitHub maximum; more blockers per issue are unrealistic
GH_DEPENDENCY_KINDS = ("blocked_by", "blocking")


def _gh_dependencies(repo: str, number: int | str, token: str, kind: str = "blocked_by") -> list[dict]:
    """Native issue dependencies (ADR 0031): `blocked_by` = issues that block
    `number`; `blocking` = issues that `number` blocks. Issue objects incl.
    `id`, `number`, `state`, `state_reason`."""
    if kind not in GH_DEPENDENCY_KINDS:
        raise ValueError(f"unknown dependency kind: {kind!r} (allowed: {GH_DEPENDENCY_KINDS})")
    url = f"https://api.github.com/repos/{repo}/issues/{number}/dependencies/{kind}?per_page={GH_DEPENDENCIES_PER_PAGE}"
    return cast(list[dict], _g()._gh_api("GET", url, token) or [])


def _gh_diff(repo: str, pr_number: int, token: str) -> str:
    """PR diff as text (Accept: application/vnd.github.diff)."""
    req = urllib.request.Request(
        f"https://api.github.com/repos/{repo}/pulls/{pr_number}",
        method="GET",
        headers={
            "Authorization": f"token {token}",
            "Accept": "application/vnd.github.diff",
            "User-Agent": "fabrikant",
        },
    )
    return _g()._gh_request(req).decode()


def _http_post(url: str, payload: dict, timeout: int = 30) -> tuple[int, str]:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "User-Agent": "fabrikant"},
        method="POST",
    )
    try:
        with httpsafe.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode()[:500]
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()[:500]
    except Exception as e:
        return 0, str(e)
