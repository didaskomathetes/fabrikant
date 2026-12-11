"""Kinds of decision requests, registered like steps (ADR proposal 0078, decision 2).

A kind module defines what a request of its kind is: the subject's validation, the rendered review, the stale
check, the effect of an approval and whether the request blocks its run. New kinds add a module, not a mechanism.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, ClassVar

from ..i18n import t
from ..runmodel import DecisionStatus
from .model import DecisionRequest, RequestInvalid, Response


class CreationDeferred(Exception):
    """Raised by :meth:`Kind.on_created` when its part failed for a passing reason (the code host did not answer):
    the request stays pending and the kind's reconcile completes it later, instead of the request ending."""


class SubjectStale(Exception):
    """The subject no longer applies (raised by an effect that finds the world moved): the request becomes stale."""


@dataclass(frozen=True)
class ParsedResponse:
    """A human's response as its kind reads it: the value stored as the request's ``response`` and whether it
    rejects (``reject`` needs a note; otherwise the stale check and the effect follow)."""

    value: str
    reject: bool = False


class EffectClass(StrEnum):
    """Where an approved request's effect acts, and so how a crash between approval and outcome is recovered.

    - ``internal``: in the run-store database only, or no effect beyond waking the run. :meth:`Kind.apply_internal`
      runs in the transaction that records the response and ``applied`` (``pending → applied``, no ``approved`` in
      between): there is no gap a crash could fall into. An ``approved`` row from before is simply completed.
    - ``external``: outside fabrikant (a push to the code host). The kind must implement :meth:`Kind.find_applied`
      (its reconciler); registering one without it fails."""

    INTERNAL = "internal"
    EXTERNAL = "external"


class Kind(ABC):
    """One kind of decision request."""

    #: Name stored with each request (``git_push``).
    name: ClassVar[str]
    #: Default of a request's ``blocks``: a request created by a run pauses that run until the response (decision
    #: 6). The creator may override it per request (:func:`~fabrikant.decisions.service.create`).
    blocks: ClassVar[bool] = False
    #: Where the effect acts (:class:`EffectClass`): ``internal`` effects run in the transaction that records
    #: ``applied``; ``external`` ones need :meth:`find_applied` (checked at registration).
    effect: ClassVar[EffectClass] = EffectClass.INTERNAL
    #: ``context`` keys only fabrikant itself sets (:func:`~fabrikant.decisions.service.create`'s
    #: ``server_context``): a creator's own values for them (API, MCP) are dropped, so they cannot be forged.
    server_context: ClassVar[frozenset[str]] = frozenset()
    #: Whether clients (the API, MCP) may create requests of this kind; ``step_run`` is made by the engine only.
    client_creatable: ClassVar[bool] = True
    #: Whether a human operator may withdraw a request of this kind; a ``step_run`` withdrawal would end its run like
    #: a rejection without a note, so a human rejects it instead (with a note). Its source may always withdraw.
    human_withdraw: ClassVar[bool] = True
    #: Whether the server's periodic reconcile checks pending requests of this kind for staleness
    #: (:func:`~fabrikant.decisions.staleness.reconcile_pending`). ``human_input`` has its own escalation reconcile.
    reconcile_stale: ClassVar[bool] = False
    #: Whether a run that waits on a request of this kind ends when the request goes ``stale`` (instead of resuming
    #: into the step, which reads the outcome): the loop's next trigger redoes the work on the new state. The
    #: escalation step of ``human_input`` resumes to clean up its label.
    stale_ends_run: ClassVar[bool] = True

    @abstractmethod
    def validate(self, subject: Mapping[str, Any], *, project: str | None, run_id: str | None = None) -> dict[str, Any]:
        """The subject as stored, or :class:`RequestInvalid`: complete or refused, never cut (decision 3).

        ``run_id``: the run the request is made for (a kind may require one: ``git_push`` pushes only its branch)."""

    def parse_response(self, req: DecisionRequest, response: object, *, give_up: bool = False) -> ParsedResponse:
        """Read a human's ``response`` (:class:`RequestInvalid` if it is none this kind accepts). Default:
        approve/reject (:class:`~fabrikant.decisions.model.Response`); ``human_input`` takes an answer instead.
        ``give_up``: the explicit rejection (API ``{"action": "give_up"}``, CLI ``reject``), whatever ``response``
        says."""
        if give_up:
            return ParsedResponse(str(Response.REJECT), reject=True)
        try:
            answer = Response(response)
        except ValueError:
            raise RequestInvalid(t("decisions.bad_response", responses=", ".join(Response))) from None
        return ParsedResponse(str(answer), reject=answer is Response.REJECT)

    def status_label(self, status: DecisionStatus) -> str:
        """How this kind names ``status`` for people (API ``status_label``, CLI); default: the status itself.
        ``human_input`` says "answered" for ``applied`` and "given up" for ``rejected``."""
        return str(status)

    @abstractmethod
    def summary(self, req: DecisionRequest) -> str:
        """One line for lists, notifications and the CLI (agent-made parts are data: clients escape them)."""

    @abstractmethod
    def review(self, req: DecisionRequest) -> dict[str, Any]:
        """What the human sees, rendered from the subject alone (display == effect)."""

    def agent_subject(self, req: DecisionRequest) -> dict[str, Any]:
        """The subject as an agent may read it (MCP, the chat copilot); masked for agents on top. Default: the whole
        subject. A kind whose subject holds text that the agent masking cannot read (a whole spec file, where a
        secret sits under a key inside the text) returns less and leaves the rest to its masked review."""
        return dict(req.subject)

    @abstractmethod
    def stale_reason(self, req: DecisionRequest) -> str:
        """Why the subject no longer applies ("" if it still does). Raises if the check cannot be made (the code host
        does not answer): that is *unknown*, never stale (:mod:`~fabrikant.decisions.staleness`). Host lookups go
        through :func:`~fabrikant.decisions.staleness.cached`, so a reconcile poll asks the host once per item."""

    @abstractmethod
    def apply(self, req: DecisionRequest) -> str:
        """Apply an approved request exactly as its subject says; returns the result (e.g. the pushed commit).

        Raises :class:`SubjectStale` if the world moved, any other exception if the effect failed."""

    def response_refused(self, req: DecisionRequest) -> str:
        """Why no response in fabrikant decides ``req`` ("" if one does): a ``spec_change`` of a target repository
        is decided by merging its pull request on the code host (decision 11)."""
        return ""

    def on_created(self, req: DecisionRequest) -> Mapping[str, Any] | None:
        """Called once the request is stored: what the kind does on creation (a ``spec_change`` of a target
        repository opens its pull request). Returns server-set ``context`` to add; raising ends the request as
        ``failed``, except :class:`CreationDeferred` (it stays pending). Must be safe to repeat (a crash before it
        finished is completed later)."""
        return None

    def on_withdrawn(self, req: DecisionRequest) -> Mapping[str, Any] | None:
        """Called once a request was withdrawn: undo what :meth:`on_created` did outside fabrikant (a ``spec_change``
        closes its pull request). Returns server-set ``context`` to add. Best effort: an error is logged, the
        withdrawal stands (the kind's reconcile may retry)."""
        return None

    def apply_internal(self, req: DecisionRequest, conn: Any) -> str:
        """The effect of an ``internal`` kind inside the store's write transaction ``conn`` (database writes go
        through it, so they commit or roll back with the transition to ``applied``). Default: :meth:`apply`."""
        return self.apply(req)

    def prompt_block(self, req: DecisionRequest, nonce: str) -> str:
        """The decided request as a trusted ``<human_decision>`` prompt block for a run that gets it (with the run's
        ``nonce``); "" for a kind whose decision does not reach prompts."""
        return ""

    def find_applied(self, req: DecisionRequest) -> str | None:
        """Reconciler of an ``external`` kind: after a restart, the result of ``req``'s effect if it already happened
        (e.g. the pushed commit), ``None`` if it did not — then the effect is applied again, so it must be safe to
        repeat (compare-and-set). Raises if the outcome cannot be determined."""
        raise NotImplementedError


_KINDS: dict[str, Kind] = {}


def register_kind(kind: Kind, *, replace: bool = False) -> None:
    """Register ``kind`` under its name."""
    if kind.name in _KINDS and not replace:
        raise ValueError(f"decision request kind {kind.name!r} is already registered")
    if kind.effect is EffectClass.EXTERNAL and type(kind).find_applied is Kind.find_applied:
        raise ValueError(
            f"decision request kind {kind.name!r} has an external effect but no reconciler (find_applied): "
            "a crash between approval and outcome could not be recovered"
        )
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
    from . import git_push, human_input, memory_change, spec_change, step_run  # noqa: F401
