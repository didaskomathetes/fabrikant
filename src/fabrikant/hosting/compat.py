"""Compatibility for adapters that do not declare the :class:`~fabrikant.hosting.base.Provider` contract.

Earlier releases accepted any object with the right methods. :func:`as_provider` wraps such an object, so
the core only ever sees a real ``Provider``; every fallback for those adapters lives here. Deprecated: a
later release drops the wrapper and rejects them.
"""

from __future__ import annotations

import contextlib
import functools
import inspect
import logging
import threading
import urllib.error
from typing import Any, NoReturn

from ..failures import is_auth_rejection
from .base import BaseProvider, HostingNotSupported, HostingRefused, Issue, Provider, PullRequest, RepoRef

_log = logging.getLogger(__name__)


def _with_auth_translation(method: Any) -> Any:
    """Wrap a plugin adapter's port call: a rejected credential (401/403) becomes the
    port error :class:`HostingRefused`; other errors pass through unchanged."""

    @functools.wraps(method)
    def call(*args: Any, **kwargs: Any) -> Any:
        try:
            return method(*args, **kwargs)
        except urllib.error.HTTPError as e:
            if is_auth_rejection(e.code, e.headers):
                with contextlib.suppress(Exception):  # body read is best-effort
                    detail = e.read().decode(errors="replace")[:300]
                raise HostingRefused(int(e.code), str(e), detail) from e
            raise

    return call


def _accepts_keyword(method: Any, name: str) -> bool:
    """Whether ``method`` accepts the keyword argument ``name`` (explicitly or through ``**kwargs``)."""
    try:
        parameters = inspect.signature(method).parameters.values()
    except (TypeError, ValueError):  # builtins without an introspectable signature
        return False
    return any(
        p.kind is inspect.Parameter.VAR_KEYWORD
        or (p.name == name and p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY))
        for p in parameters
    )


# Every public member of the port; what the wrapped adapter has of these replaces the default.
# `has_credentials` and `sends_dependency_summary` are read through :meth:`CompatProvider._answer`.
_ANSWERED = frozenset({"has_credentials", "sends_dependency_summary"})
_PORT_MEMBERS = frozenset(
    name for name in vars(Provider) if not name.startswith("_") and name != "adapter_name" and name not in _ANSWERED
)
_warned: set[type] = set()
_warned_lock = threading.Lock()


class CompatProvider(BaseProvider):
    """A ``Provider`` that delegates to the adapter it holds.

    Members the adapter lacks keep the port's default, or raise
    :class:`~fabrikant.hosting.base.HostingNotSupported`.
    """

    def __init__(self, adapter: object):
        self._adapter = adapter

    def __getattribute__(self, attribute: str) -> Any:
        """Port members the adapter has are the adapter's, read on every access; the rest keep the default.

        A wrapped callable is wrapped again: plugin providers raise raw HTTP errors —
        a rejected credential (401/403) is translated into the port error here, so the
        core sees only normalized errors (ADR 0076, decision 2)."""
        if attribute in _PORT_MEMBERS:
            adapter = object.__getattribute__(self, "_adapter")
            if attribute == "name":
                return getattr(adapter, "name", type(adapter).__name__)
            if hasattr(adapter, attribute):
                value = getattr(adapter, attribute)
                if callable(value):
                    wrapped = _with_auth_translation(value)
                    if attribute == "create_issue" and not _accepts_keyword(value, "milestone"):
                        return self._legacy_create_issue(wrapped)
                    return wrapped
                return value
        return object.__getattribute__(self, attribute)

    @property
    def adapter_name(self) -> str:
        return type(self._adapter).__name__

    def _answer(self, member: str, default: bool) -> bool:
        """What the adapter says for ``member``: its value, or the result of calling it (method or property alike)."""
        value = getattr(self._adapter, member, default)
        return bool(value() if callable(value) else value)

    def has_credentials(self) -> bool:
        return self._answer("has_credentials", True)

    @property
    def sends_dependency_summary(self) -> bool:  # pyright: ignore[reportIncompatibleVariableOverride]
        return self._answer("sends_dependency_summary", False)

    def __getattr__(self, attribute: str) -> Any:
        """Anything beyond the port comes from the adapter."""
        try:
            adapter = self.__dict__["_adapter"]
        except KeyError:  # not initialised (copy, pickle): behave like a missing attribute
            raise AttributeError(attribute) from None
        return getattr(adapter, attribute)

    def _unsupported(self, operation: str) -> NoReturn:
        raise HostingNotSupported(f"{self.name}: {operation}")

    def _legacy_create_issue(self, legacy_create_issue: Any) -> Any:
        """Adapt an old adapter's ``create_issue`` that has no ``milestone`` parameter.

        Without a milestone the old call is unchanged; with one the feature is a declared gap
        (:class:`HostingNotSupported`), not a ``TypeError``.
        """

        @functools.wraps(legacy_create_issue)
        def create_issue(
            ref: str, title: str, body: str = "", labels: list[str] | None = None, milestone: int | None = None
        ) -> Issue:
            if milestone is not None:
                self._unsupported("create_issue with milestone")
            return legacy_create_issue(ref, title, body, labels)

        return create_issue

    # The operations BaseProvider leaves to its subclasses.
    def parse_repo(self, ref: str) -> RepoRef:
        self._unsupported("parse_repo")

    def create_issue(
        self, ref: str, title: str, body: str = "", labels: list[str] | None = None, milestone: int | None = None
    ) -> Issue:
        self._unsupported("create_issue")

    def get_issue(self, ref: str, number: int) -> Issue:
        self._unsupported("get_issue")

    def edit_issue(self, ref: str, number: int, **changes: Any) -> Issue:
        self._unsupported("edit_issue")

    def create_pr(self, ref: str, *, title: str, head: str, base: str, body: str = "") -> PullRequest:
        self._unsupported("create_pr")

    def get_pr(self, ref: str, number: int) -> PullRequest:
        self._unsupported("get_pr")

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
        self._unsupported("merge_pr")


def as_provider(adapter: object) -> Provider:
    """``adapter`` itself if it is a ``Provider``, else wrapped, with a deprecation warning per class."""
    if isinstance(adapter, Provider):
        return adapter
    with _warned_lock:
        first = type(adapter) not in _warned
        _warned.add(type(adapter))
    if first:
        _log.warning(
            "hosting provider %s does not subclass fabrikant.hosting.BaseProvider. This is deprecated and will "
            "stop working in a later release.",
            type(adapter).__name__,
        )
    return CompatProvider(adapter)
