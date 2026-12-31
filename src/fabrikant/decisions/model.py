"""The decision request, who acts on it, and its errors (ADR proposal 0078, decisions 1 and 5).

Pure data: no store, no kinds. A request's ``subject`` is the thing decided on (its shape belongs to the kind
module) and never changes after creation; ``context`` is display-only (reason, issue, branch of the run).
"""

from __future__ import annotations

import secrets
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from .. import auth
from ..runmodel import DecisionStatus

ID_PREFIX = "dr_"
#: ``context`` key only fabrikant sets: the chat session a request was created from.
CHAT_SESSION_CONTEXT = "chat_session"
ID_HEX_BYTES = 12  # 96 bit: opaque and unguessable, short enough for links
OPEN_STATUSES = frozenset({DecisionStatus.PENDING})
DONE_STATUSES = frozenset(DecisionStatus) - OPEN_STATUSES


def new_request_id() -> str:
    """A fresh opaque request id (``dr_<hex>``)."""
    return ID_PREFIX + secrets.token_hex(ID_HEX_BYTES)


def valid_request_id(value: object) -> bool:
    """Whether ``value`` has the form of a request id (checked before it reaches a query or a URL)."""
    if not isinstance(value, str) or not value.startswith(ID_PREFIX):
        return False
    rest = value.removeprefix(ID_PREFIX)
    return len(rest) == 2 * ID_HEX_BYTES and all(c in "0123456789abcdef" for c in rest)


class Response(StrEnum):
    """What a human answers to an approve/reject request."""

    APPROVE = "approve"
    REJECT = "reject"


class ActorKind(StrEnum):
    """Who acts: a person (UI session, the local CLI), an agent (run, MCP session, chat) or a machine (the API
    token ``FABRIKANT_TOKEN``: automation, scripts — and anything else that can read the token)."""

    HUMAN = "human"
    AGENT = "agent"
    MACHINE = "machine"


@dataclass(frozen=True)
class Actor:
    """The caller of a request operation, as the one place that decides who may respond (decision 5).

    The rule is on the actor, not on the channel: a new channel builds agent actors unless it proves a person, so
    it is closed by default."""

    kind: ActorKind
    name: str
    role: str = ""

    @classmethod
    def human(cls, name: str, role: str) -> Actor:
        """A person with a role of ADR 0030 (viewer, operator, admin)."""
        return cls(ActorKind.HUMAN, name, role)

    @classmethod
    def agent(cls, name: str) -> Actor:
        """An agent: a run (``run:<id>``), an MCP session (``mcp:<session>``) or the chat copilot
        (``chat:<user>``, with ``/<session id>`` when it answers a stored session)."""
        return cls(ActorKind.AGENT, name)

    @classmethod
    def machine(cls, name: str) -> Actor:
        """A non-interactive caller with a shared credential (``api:token``): creates, reads and withdraws its own
        requests, never responds — a token proves no human presence."""
        return cls(ActorKind.MACHINE, name)

    @property
    def may_respond(self) -> bool:
        """Only a person with at least the operator role responds; agents and machines never do."""
        if self.kind is not ActorKind.HUMAN or self.role not in auth.ROLES:
            return False
        return auth.Principal(self.name, self.role).allows(auth.OPERATOR)


class DecisionError(Exception):
    """Base class of request errors; ``status`` is the HTTP status an API answers with."""

    status = 400


class RequestNotFound(DecisionError):
    status = 404


class RequestForbidden(DecisionError):
    status = 403


class RequestConflict(DecisionError):
    """The request is not in a state that allows the operation (already decided, stale, withdrawn)."""

    status = 409


class StaleCheckFailed(DecisionError):
    """An approval whose stale check could not be made (the code host did not answer): refused for now, the request
    stays pending — a check that cannot be made never opens a decision, and never marks it stale either."""

    status = 503


class RequestInvalid(DecisionError):
    """The subject or the response is refused (validation, size, secrets, unknown kind)."""

    status = 422


class NoteRequired(RequestInvalid):
    """A rejection without a note (decision 5: a rejection says why): a request the caller must complete, so ``400``
    for every caller and every kind."""

    status = 400


def _frozen(data: Mapping[str, Any] | None) -> Mapping[str, Any]:
    return MappingProxyType(dict(data or {}))


@dataclass(frozen=True)
class DecisionRequest:
    """One question to a human (decision 1). Times are ISO-8601 UTC strings; ``result`` says what the effect did
    (or why it failed or went stale)."""

    id: str
    kind: str
    source: str
    subject: Mapping[str, Any]
    requested_by: str
    requested_at: str
    status: DecisionStatus = DecisionStatus.PENDING
    project: str | None = None
    run_id: str | None = None
    context: Mapping[str, Any] = field(default_factory=dict)
    response: str | None = None
    note: str | None = None
    result: str | None = None
    decided_by: str | None = None
    decided_at: str | None = None
    applied_at: str | None = None
    #: The run that made the request waits on it (decision 6); the kind gives the default.
    blocks: bool = False
    #: Set durably right before an approved request's effect runs (crash recovery tells "never started" apart).
    effect_started_at: str | None = None
    #: The process that runs the effect (``host:pid:boot``, :mod:`fabrikant.decisions.owner`); internal, not in
    #: :meth:`to_dict`.
    effect_owner: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "subject", _frozen(self.subject))
        object.__setattr__(self, "context", _frozen(self.context))
        object.__setattr__(self, "status", DecisionStatus(self.status))
        object.__setattr__(self, "blocks", bool(self.blocks))

    @property
    def is_open(self) -> bool:
        return self.status in OPEN_STATUSES

    def evolve(self, **changes: Any) -> DecisionRequest:
        """Copy with changed decision fields; the subject is immutable (a new state means a new request)."""
        if "subject" in changes or "kind" in changes:
            raise ValueError("a decision request's subject and kind never change")
        return replace(self, **changes)

    def to_dict(self, *, subject: bool = True) -> dict[str, Any]:
        """JSON form; ``subject=False`` leaves the (possibly large) subject out, e.g. for lists."""
        out: dict[str, Any] = {
            "id": self.id,
            "kind": self.kind,
            "project": self.project,
            "source": self.source,
            "run_id": self.run_id,
            "status": str(self.status),
            "response": self.response,
            "note": self.note,
            "result": self.result,
            "requested_by": self.requested_by,
            "decided_by": self.decided_by,
            "requested_at": self.requested_at,
            "decided_at": self.decided_at,
            "applied_at": self.applied_at,
            "blocks": self.blocks,
            "effect_started_at": self.effect_started_at,
            "context": dict(self.context),
        }
        if subject:
            out["subject"] = dict(self.subject)
        return out
