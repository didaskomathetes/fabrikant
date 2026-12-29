"""Shared lookup for issues carrying a hidden marker in their body.

Walks a repository's issues through the hosting provider page by page, skips pull
requests and yields the remaining candidates in the order the host returns them.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterator

from ..hosting import Provider
from ..hosting.base import Issue


class IssueLookup(Iterator[Issue]):
    """Iterator over non-PR issues of a repository, page by page.

    ``state``, ``labels``, ``per_page`` and ``max_pages`` configure the host calls.
    With ``author`` given, only issues authored by that login are yielded; an issue
    with an unknown author never matches. ``truncated`` becomes true once iteration
    stops at ``max_pages`` with a full last page (more issues may exist).
    """

    def __init__(
        self,
        provider: Provider,
        repo: str,
        *,
        state: str = "open",
        labels: list[str] | None = None,
        per_page: int = 100,
        max_pages: int = 1,
        author: str | None = None,
    ) -> None:
        self._provider = provider
        self._repo = repo
        self._state = state
        self._labels = labels
        self._per_page = per_page
        self._max_pages = max_pages
        self._author = author
        self._page = 1
        self._buffer: deque[Issue] = deque()
        self._done = max_pages < 1
        self.truncated = False

    def __iter__(self) -> IssueLookup:
        return self

    def __next__(self) -> Issue:
        while not self._buffer:
            if self._done:
                raise StopIteration
            self._fetch()
        return self._buffer.popleft()

    def _fetch(self) -> None:
        items = self._provider.list_issues(
            self._repo,
            state=self._state,
            labels=self._labels,
            sort="updated",
            direction="desc",
            page=self._page,
            per_page=self._per_page,
        )
        self._buffer.extend(
            issue for issue in items if not issue.is_pr and (self._author is None or issue.is_authored_by(self._author))
        )
        if len(items) < self._per_page:
            self._done = True
        elif self._page >= self._max_pages:
            self._done = True
            self.truncated = True
        else:
            self._page += 1
