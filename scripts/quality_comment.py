"""The PR comment carrying the Sonar quality report — one lookup for its writer and its reader.

`scripts/sonar-pr-report.py --post` keeps exactly one such comment per PR, `scripts/sonar-pr-fetch.py`
feeds it to the review prompt as trusted context. Both find it the same way (`find_marker_comment`):
the first comment that carries the marker AND was written by the trusted author. Anyone can comment
on a PR and quote the marker; a foreign comment must neither be overwritten nor read as the report.

The author is resolved as in `scripts/gh-upsert-comment.sh` / `pr-status.py`: an explicit login,
otherwise `FABRIKANT_REVIEWER_LOGIN`, otherwise the token's own account (`gh api user`). GitHub App
tokens may not query `/user`; without a login, any bot account counts (the app is the only bot that
posts the marker). Bot logins are normalized: `app/<name>` (gh JSON) ≡ `<name>[bot]` (REST) ≡ `<name>`.

Standard library only (the reader runs in the server pod with a plain `python3`).
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable
from dataclasses import dataclass

MARKER_PREFIX = "<!-- fabrikant-quality"
MARKER_RE = re.compile(r"<!-- fabrikant-quality sha=([0-9a-f]{7,40}) -->")
REVIEWER_LOGIN_ENV = "FABRIKANT_REVIEWER_LOGIN"
BOT_PREFIX = "app/"
BOT_SUFFIX = "[bot]"
BOT_TYPE = "Bot"
LOGIN_RE = re.compile(r"[A-Za-z0-9_.-]+")  # a plain GitHub login, nothing else
COMMENT_PAGE_SIZE = 100
MAX_COMMENT_PAGES = 10  # upper bound: 1000 comments are enough for a PR

GhGet = Callable[[str], str]  # `gh api <path>` (GET) → response text


def normalize_login(login: str) -> str:
    """Make bot logins comparable: `app/x` and `x[bot]` → `x`."""
    return login.removeprefix(BOT_PREFIX).removesuffix(BOT_SUFFIX)


@dataclass(frozen=True)
class Author:
    """The account whose marker comment counts; `login=None` = any bot account."""

    login: str | None

    def wrote(self, comment: dict) -> bool:
        user = comment.get("user") or {}
        if self.login is None:
            return user.get("type") == BOT_TYPE
        return normalize_login(str(user.get("login") or "")) == self.login

    def describe(self) -> str:
        return self.login or "any bot account"


def resolve_author(explicit: str | None, own_login: Callable[[], str]) -> Author:
    """`explicit`, else `FABRIKANT_REVIEWER_LOGIN`, else `own_login()` (the token's account, "" if it
    can't be queried). Anything but a plain login falls back to "any bot"."""
    login = normalize_login((explicit or os.environ.get(REVIEWER_LOGIN_ENV) or own_login()).strip())
    return Author(login if LOGIN_RE.fullmatch(login) else None)


def list_comments(gh_get: GhGet, repo: str, pr: int) -> list[dict]:
    """All PR comments, oldest first (paginated, at most `MAX_COMMENT_PAGES` pages)."""
    comments: list[dict] = []
    for page in range(1, MAX_COMMENT_PAGES + 1):
        batch = json.loads(gh_get(f"repos/{repo}/issues/{pr}/comments?per_page={COMMENT_PAGE_SIZE}&page={page}"))
        comments.extend(batch)
        if len(batch) < COMMENT_PAGE_SIZE:
            break
    return comments


def find_marker_comment(comments: list[dict], author: Author) -> dict | None:
    """The first comment of `author` that carries the quality marker, otherwise None."""
    return next((c for c in comments if author.wrote(c) and MARKER_PREFIX in str(c.get("body") or "")), None)


def marker_sha(body: str) -> str | None:
    """The head SHA the report was made for (from its marker), None without a valid marker."""
    m = MARKER_RE.search(body)
    return m.group(1) if m else None
