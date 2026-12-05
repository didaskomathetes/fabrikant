"""Kinds of decision requests, registered like steps (ADR proposal 0078, decision 2).

A kind module defines what a request of its kind is: the subject's validation, the rendered review, the stale
check, the effect of an approval and whether the request blocks its run. New kinds add a module, not a mechanism.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping
from typing import Any, ClassVar

from ..i18n import t
from .model import DecisionRequest, RequestInvalid


class SubjectStale(Exception):
    """The subject no longer applies (raised by an effect that finds the world moved): the request becomes stale."""


class Kind(ABC):
    """One kind of decision request."""

    #: Name stored with each request (``git_push``).
    name: ClassVar[str]
    #: A request created by a run pauses that run until the response (decision 6).
    blocks: ClassVar[bool] = False

    @abstractmethod
    def validate(self, subject: Mapping[str, Any], *, project: str | None) -> dict[str, Any]:
        """The subject as stored, or :class:`RequestInvalid`: complete or refused, never cut (decision 3)."""

    @abstractmethod
    def summary(self, req: DecisionRequest) -> str:
        """One line for lists, notifications and the CLI (agent-made parts are data: clients escape them)."""

    @abstractmethod
    def review(self, req: DecisionRequest) -> dict[str, Any]:
        """What the human sees, rendered from the subject alone (display == effect)."""

    @abstractmethod
    def stale_reason(self, req: DecisionRequest) -> str:
        """Why the subject no longer applies ("" if it still does)."""

    @abstractmethod
    def apply(self, req: DecisionRequest) -> str:
        """Apply an approved request exactly as its subject says; returns the result (e.g. the pushed commit).

        Raises :class:`SubjectStale` if the world moved, any other exception if the effect failed."""


_KINDS: dict[str, Kind] = {}


def register_kind(kind: Kind, *, replace: bool = False) -> None:
    """Register ``kind`` under its name."""
    if kind.name in _KINDS and not replace:
        raise ValueError(f"decision request kind {kind.name!r} is already registered")
    _KINDS[kind.name] = kind


def get_kind(name: str) -> Kind:
    """The registered kind ``name``; :class:`RequestInvalid` for an unknown one."""
    _load_builtin()
    try:
        return _KINDS[name]
    except KeyError:
        raise RequestInvalid(t("decisions.unknown_kind", kind=name, known=", ".join(sorted(_KINDS)))) from None


def kind_names() -> list[str]:
    """Names of all registered kinds (sorted)."""
    _load_builtin()
    return sorted(_KINDS)


def _load_builtin() -> None:
    """Import the built-in kind modules (they register themselves); lazy, so that the store needs no git code."""
    from . import git_push  # noqa: F401
