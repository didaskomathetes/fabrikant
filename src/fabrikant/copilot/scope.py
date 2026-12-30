"""The principal of one chat request and its token (ADR 0078, "Chat copilot", 1 and 2).

Only a logged-in user's chat request gets tools (ADR 0064 "Profiles": no hosted MCP without authentication): the
scope carries that user's name and role (ADR 0030), and the tools the role allows. A chat request acts as the chat
agent ``chat:<user>/<session id>`` (an agent actor: it reads and creates requests, never responds). For a CLI provider
the server mints a token for the request: 256 random bits, kept only as a hash in this process, bound to the scope (principal, tools, expiry, call budget) and revoked when the request ends. While
it is live the token is registered as a secret, so redaction masks it wherever it would appear; revoking it, or
dropping it once expired, unregisters it again, so the secret list does not grow with every chat request.
"""

from __future__ import annotations

import contextlib
import hashlib
import secrets
import threading
import time
from collections.abc import Callable, Iterator
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from ..auth import VIEWER, Principal
from ..decisions.model import Actor
from ..secrets import register_secret, unregister_secret

if TYPE_CHECKING:  # pragma: no cover
    from ..chat_sessions import TurnRun

TOKEN_BYTES = 32
#: Tool calls one chat request may make (a model stuck in a loop stops here, not at the timeout).
MAX_CALLS = 64
#: Added to the chat timeout: the token outlives a CLI that is still shutting down, nothing more.
TTL_MARGIN_S = 30.0
ACTOR_PREFIX = "chat"

Clock = Callable[[], float]


@dataclass(frozen=True)
class ChatScope:
    """What one chat request may do: act as ``chat:<user>`` with ``tools``, until ``expires_at``."""

    user: str
    chat_id: str
    tools: frozenset[str]
    #: The logged-in user's role (ADR 0030): which tools the registry lets this scope call.
    role: str = VIEWER
    expires_at: float = float("inf")
    max_calls: int = MAX_CALLS
    #: The stored turn the request answers: its session is named in the audit, and it records the tool calls.
    run: TurnRun | None = field(default=None, repr=False, compare=False)

    @property
    def session_id(self) -> str:
        """The chat session the request belongs to ("" without a stored one)."""
        return self.run.session_id if self.run else ""

    @property
    def principal(self) -> str:
        """The audit name: ``chat:<user>/<session id>`` (without a stored session ``chat:<user>``)."""
        name = f"{ACTOR_PREFIX}:{self.user}"
        return f"{name}/{self.session_id}" if self.session_id else name

    @property
    def actor(self) -> Actor:
        """The chat agent (decision 5: creates and reads, never responds)."""
        return Actor.agent(self.principal)

    def allows(self, tool: str) -> bool:
        return tool in self.tools


def for_user(
    user: Principal, chat_id: str, tools: frozenset[str], expires_at: float, run: TurnRun | None = None
) -> ChatScope:
    """The scope of a logged-in user's chat request: their name and role; ``tools`` already narrowed to the role
    (:func:`fabrikant.copilot.tools.tools_for`); ``run``: the stored turn it answers."""
    return ChatScope(user=user.name, chat_id=chat_id, tools=tools, role=user.role, expires_at=expires_at, run=run)


@dataclass
class _Grant:
    scope: ChatScope
    #: The token itself, only to unregister it from masking when the grant goes (it is a registered secret anyway).
    token: str = field(repr=False)
    calls: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock)


_grants: dict[str, _Grant] = {}
_guard = threading.Lock()


def _key(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _drop(key: str) -> None:
    """Remove a grant and stop masking its token (caller holds ``_guard``)."""
    grant = _grants.pop(key, None)
    if grant is not None:
        unregister_secret(grant.token)


def _sweep(now: float) -> None:
    """Drop every expired grant (caller holds ``_guard``): a token that was never revoked does not stay forever."""
    for key in [k for k, g in _grants.items() if now >= g.scope.expires_at]:
        _drop(key)


def mint(scope: ChatScope, clock: Clock = time.monotonic) -> str:
    """A fresh token for ``scope``, masked while it lives (grants keyed by its hash); expired grants go first."""
    token = secrets.token_urlsafe(TOKEN_BYTES)
    register_secret(token)
    with _guard:
        _sweep(clock())
        _grants[_key(token)] = _Grant(scope, token)
    return token


def resolve(token: str, clock: Clock = time.monotonic) -> ChatScope | None:
    """The scope of a live token; ``None`` for an unknown, revoked or expired one (an expired one is dropped)."""
    if not token:
        return None
    key = _key(token)
    with _guard:
        grant = _grants.get(key)
        if grant is not None and clock() >= grant.scope.expires_at:
            _drop(key)
            grant = None
    return grant.scope if grant else None


def charge(token: str) -> bool:
    """Count one tool call against the token's budget; ``False`` when it is used up (or the token is gone)."""
    with _guard:
        grant = _grants.get(_key(token))
    if grant is None:
        return False
    with grant.lock:
        if grant.calls >= grant.scope.max_calls:
            return False
        grant.calls += 1
        return True


def revoke(token: str) -> None:
    """End the token's grant and its masking."""
    with _guard:
        _drop(_key(token))


@contextlib.contextmanager
def minted(scope: ChatScope) -> Iterator[str]:
    """A token for ``scope`` that is revoked when the block ends (the chat request is over or cancelled)."""
    token = mint(scope)
    try:
        yield token
    finally:
        revoke(token)


_current: ContextVar[ChatScope | None] = ContextVar("fabrikant_chat_scope", default=None)


@contextlib.contextmanager
def acting(scope: ChatScope) -> Iterator[None]:
    """Bind ``scope`` as the principal of the tool calls made in this context."""
    reset = _current.set(scope)
    try:
        yield
    finally:
        _current.reset(reset)


def current() -> ChatScope | None:
    """The chat scope the running tool call acts for (``None`` outside a chat tool call)."""
    return _current.get()
