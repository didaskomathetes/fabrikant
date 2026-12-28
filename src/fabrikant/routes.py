"""HTTP routes as data: what the server dispatches on and what ``docs/api.md`` is generated from (issue #105).

The table itself is ``fabrikant.server.handler.ROUTES``. A route says nothing about authorization: the minimum role
comes from ``auth.required_role``, the only exceptions being :attr:`Route.signed` and :attr:`Route.bearer`.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any, NamedTuple

_PARAMETER = re.compile(r"<[a-z_]+>")
# One path segment (possibly empty): a value never contains "/", so it cannot name a file elsewhere.
_SEGMENT = "([^/]*)"


@dataclass(frozen=True)
class Route:
    """One method and path of the HTTP API."""

    method: str
    #: Path as documented; ``<name>`` stands for one segment.
    path: str
    #: Called as ``handler(request_handler, *segments)``; a signed route gets the whole path instead.
    handler: Callable[..., None]
    summary: str
    #: Query string and JSON body as shown in the docs; they describe, the handler reads.
    query: str = ""
    body: str = ""
    #: The route authenticates the raw body itself (HMAC): no session, origin or tunnel-host check. It takes
    #: every path below its fixed prefix, so a malformed one is answered like a bad signature.
    signed: bool = False
    #: The route checks its own bearer credential (the hosted MCP endpoint's per-user API token): no session,
    #: origin, CSRF or role check here; unlike a signed route it is not reachable through the tunnel host.
    bearer: bool = False
    #: Display label for the docs' Role column when neither :attr:`signed` nor :attr:`bearer` describes its auth.
    docs_auth: str = ""
    _pattern: re.Pattern[str] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        literals = [re.escape(part) for part in _PARAMETER.split(self.path)]
        object.__setattr__(self, "_pattern", re.compile(_SEGMENT.join(literals)))

    @property
    def prefix(self) -> str:
        """The part of the path before its first parameter."""
        return _PARAMETER.split(self.path)[0]

    def match(self, method: str, path: str) -> tuple[str, ...] | None:
        """The handler's arguments if this route serves ``method path`` (without query string), else None."""
        if method != self.method:
            return None
        if self.signed:
            return (path,) if path.startswith(self.prefix) else None
        found = self._pattern.fullmatch(path)
        return found.groups() if found else None


class Match(NamedTuple):
    """A route found for a request, with the arguments for its handler."""

    route: Route
    args: tuple[Any, ...]


def find_route(routes: Iterable[Route], method: str, path: str) -> Match | None:
    """The route serving ``method path``; the first one wins."""
    for route in routes:
        args = route.match(method, path)
        if args is not None:
            return Match(route, args)
    return None
