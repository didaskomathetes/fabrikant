"""Compatibility for adapters that do not declare the :class:`~fabrikant.hosting.base.Provider` contract.

Earlier releases accepted any object with the right methods. :func:`as_provider` wraps such an object, so
the core only ever sees a real ``Provider``; every fallback for those adapters lives here. Deprecated: a
later release drops the wrapper and rejects them.
"""

from __future__ import annotations

import logging
from typing import Any, NoReturn

from .base import BaseProvider, Issue, Provider, PullRequest, RepoRef

_log = logging.getLogger(__name__)

# Every public member of the port; what the wrapped adapter has of these replaces the default.
_PORT_MEMBERS = tuple(name for name in vars(Provider) if not name.startswith("_") and name != "adapter_name")
_warned: set[type] = set()


class CompatProvider(BaseProvider):
    """A ``Provider`` that delegates to the adapter it holds.

    Members the adapter lacks keep the port's default, or raise
    :class:`~fabrikant.hosting.base.HostingNotSupported`.
    """

    def __init__(self, adapter: object):
        self._adapter = adapter
        self.name = type(adapter).__name__
        for member in _PORT_MEMBERS:
            if hasattr(adapter, member):
                setattr(self, member, getattr(adapter, member))

    @property
    def adapter_name(self) -> str:
        return type(self._adapter).__name__

    def __getattr__(self, attribute: str) -> Any:
        """Anything beyond the port comes from the adapter."""
        return getattr(self.__dict__["_adapter"], attribute)

    def _unsupported(self, operation: str) -> NoReturn:
        raise self.not_supported(operation)

    # The operations BaseProvider leaves to its subclasses.
    def parse_repo(self, ref: str) -> RepoRef:
        self._unsupported("parse_repo")

    def create_issue(self, ref: str, title: str, body: str = "", labels: list[str] | None = None) -> Issue:
        self._unsupported("create_issue")

    def get_issue(self, ref: str, number: int) -> Issue:
        self._unsupported("get_issue")

    def edit_issue(self, ref: str, number: int, **changes: Any) -> Issue:
        self._unsupported("edit_issue")

    def create_pr(self, ref: str, *, title: str, head: str, base: str, body: str = "") -> PullRequest:
        self._unsupported("create_pr")

    def get_pr(self, ref: str, number: int) -> PullRequest:
        self._unsupported("get_pr")

    def merge_pr(self, ref: str, number: int, *, method: str = "squash", sha: str | None = None) -> PullRequest:
        self._unsupported("merge_pr")


def as_provider(adapter: object) -> Provider:
    """``adapter`` itself if it is a ``Provider``, else wrapped, with a deprecation warning per class."""
    if isinstance(adapter, Provider):
        return adapter
    if type(adapter) not in _warned:
        _warned.add(type(adapter))
        _log.warning(
            "hosting provider %s does not subclass fabrikant.hosting.BaseProvider. This is deprecated and will "
            "stop working in a later release.",
            type(adapter).__name__,
        )
    return CompatProvider(adapter)
