"""The hosted MCP profile (ADR 0064, "Hosted profile"): fabrikant's MCP tools over streamable HTTP at ``/api/mcp``.

The local profile (:mod:`fabrikant.mcp_server`, stdio) trusts the OS user. This one is for a server installation
that MCP clients reach over the network, so a client needs no shell on the server (``kubectl exec``):

- **Placement:** a path of the main HTTP server, so it shares the server's bind address, its reverse proxy and TLS
  termination; the chat endpoint has a listener of its own only because sandbox containers must not reach the API.
  Requests through the webhook tunnel host never reach it.
- **Opt-in and only with authentication:** ``FABRIKANT_MCP_HTTP=1`` turns it on; the server refuses to start with
  it and ``FABRIKANT_AUTH=none`` (:func:`check_config`, like :func:`fabrikant.auth.check_bind`). Off, the path is
  unknown (404).
- **Credential:** a per-user API token (:mod:`fabrikant.api_tokens`) as ``Authorization: Bearer``, checked on every
  request (stateless mode): an unknown, revoked or expired token, or one of a deleted user → ``401``. Revoking a
  token therefore cuts off a connected client on its next call.
- **RBAC:** the token's user acts with their current ADR 0030 role: ``viewer`` the read tools, ``operator`` also
  ``start_run``, decision requests (``spec_change`` included), memory proposals; ``admin`` everything.
  ``FABRIKANT_MCP_READONLY`` limits every caller to the read tools. A ``tools/call`` outside that → ``403``;
  ``tools/list`` names only the permitted tools.
- **Audit:** every action is recorded as ``mcp:<user>``; results are masked as in the local profile.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping

from . import api_tokens, auth, mcp_server
from .i18n import t
from .mcp_asgi import (
    BODY_TOO_LARGE,
    FORBIDDEN,
    INVALID_REQUEST,
    MAX_BODY_BYTES,
    UNAUTHORIZED,
    AsgiBridge,
    HttpResponse,
    LazyBridge,
    bearer_token,
    jsonrpc_error,
    only_tools,
    tool_calls,
)

#: Path of the endpoint on the main HTTP server.
PATH = "/api/mcp"
#: Truthy → the endpoint is served (only with authentication).
ENABLE_VAR = "FABRIKANT_MCP_HTTP"
#: ``WWW-Authenticate`` realm of a refused request.
REALM = "fabrikant-mcp"
#: The methods the endpoint answers; ``GET`` (a server-initiated stream) and ``DELETE`` (end a session) do not exist
#: in stateless mode, so they get ``405`` as the protocol asks.
ALLOWED_METHODS = "POST"
#: Fixed English error text of the stateless endpoint (model inputs never depend on FABRIKANT_LANG).
METHOD_NOT_ALLOWED = "the hosted MCP endpoint is stateless: only POST"
_UNAUTHORIZED = (
    "unauthorized: send a valid API token as `Authorization: Bearer <token>` "
    "(create one with `fabrikant token create <user>`)"
)
_FORBIDDEN = "not allowed for role {role}: {tool} (allowed: {allowed})"

log = logging.getLogger("fabrikant.mcp")

_bridge = LazyBridge(lambda: AsgiBridge(mcp_server.build_hosted_server(), PATH, "fabrikant-mcp-hosted"))


def enabled() -> bool:
    """Whether ``FABRIKANT_MCP_HTTP`` asks for the endpoint."""
    return mcp_server.env_flag(ENABLE_VAR)


def active() -> bool:
    """Whether the endpoint is served: enabled and authentication on (never without it, even if the start check
    was bypassed)."""
    return enabled() and auth.mode() != auth.MODE_NONE


def check_config() -> None:
    """Refuse the endpoint without authentication (ADR 0064): ``FABRIKANT_MCP_HTTP`` with ``FABRIKANT_AUTH=none``
    raises ``AuthError``."""
    if enabled() and auth.mode() == auth.MODE_NONE:
        raise auth.AuthError(t("mcp.hosted_needs_auth", var=ENABLE_VAR))


def _caller(principal: auth.Principal) -> mcp_server.HostedCaller:
    return mcp_server.HostedCaller(principal.name, principal.role, read_only=mcp_server.read_only_env())


def handle(headers: Mapping[str, str], body: bytes) -> HttpResponse:
    """Serve one ``POST`` of the endpoint: authenticate the token, check the role for every tool call, run the app.

    No token, or one that is unknown, revoked, expired or of a deleted user → ``401``; an oversized body → ``413``;
    a ``tools/call`` the caller's role (or the server-wide read-only limit) does not allow → ``403``."""
    principal = api_tokens.authenticate(bearer_token(headers))
    if principal is None:
        return jsonrpc_error(401, UNAUTHORIZED, _UNAUTHORIZED, realm=REALM)
    if len(body) > MAX_BODY_BYTES:
        return jsonrpc_error(413, INVALID_REQUEST, BODY_TOO_LARGE.format(limit=MAX_BODY_BYTES))
    caller = _caller(principal)
    permitted = mcp_server.hosted_tools(caller)
    called = tool_calls(body)
    # A name that is no tool at all goes on to the app, which answers it with the protocol's error.
    if refused := [name for name in called if name in mcp_server.TOOL_NAMES and name not in permitted]:
        message = _FORBIDDEN.format(tool=", ".join(refused), role=caller.role, allowed=", ".join(sorted(permitted)))
        return jsonrpc_error(403, FORBIDDEN, message)
    for name in called:
        if name in mcp_server.TOOL_NAMES:  # known names only: the request's own string may not reach the log
            log.info("mcp tool %s by %s (%s)", name, caller.actor, caller.role)  # the audit names the user
    resp = _bridge.get().request(lambda: mcp_server.acting_as(caller), headers, body)
    return only_tools(resp, permitted.__contains__)
