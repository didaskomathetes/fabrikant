"""The hosted MCP endpoint and the per-user API tokens it takes (ADR 0064, "Hosted profile").

``/api/mcp`` authenticates its own bearer token (:mod:`fabrikant.mcp_hosted`): the route is marked ``bearer`` and
skips the session gate. ``/api/tokens`` is a normal API route for a logged-in user: everyone manages their own
tokens, an admin also those of other users (:mod:`fabrikant.api_tokens`). An OIDC session has no own tokens: only
an OIDC admin may use the route.
"""

from __future__ import annotations

import contextlib
from typing import Any

from . import api_tokens, auth, mcp_hosted
from .i18n import t
from .mcp_asgi import (
    BODY_TOO_LARGE,
    FORBIDDEN,
    HOSTED_ORIGIN_REFUSED,
    INVALID_REQUEST,
    MAX_BODY_BYTES,
    HttpResponse,
    jsonrpc_error,
)
from .memory import gateway as memory_gateway
from .server_handler_base import HandlerBase

#: Path of the token API (all methods: role ``viewer``, ownership checked per token).
TOKENS_PATH = auth.TOKENS_PATH
#: Query value of ``all`` that lists every user's tokens (admin).
_YES = "1"


class McpEndpointsMixin(HandlerBase):
    """``/api/mcp`` (hosted MCP) and ``/api/tokens`` (per-user API tokens)."""

    # ------------------------------------------------------------------ /api/mcp
    def _send_raw(self, resp: HttpResponse) -> None:
        self.send_response(resp.status)
        for name, value in resp.headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(resp.body)))
        self.end_headers()
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            self.wfile.write(resp.body)

    def _mcp_refused(self) -> bool:
        """Answer a request ``/api/mcp`` does not serve at all: ``404`` when off, ``403`` with an ``Origin`` header.

        No origin is valid: MCP clients are no web pages and send none, and the endpoint offers no CORS. Comparing
        with ``Host`` (:meth:`_origin_ok`) would not do, as a DNS-rebinding page sends matching ones."""
        if not mcp_hosted.active():
            self._json({"error": "unknown route"}, 404)
        elif self.headers.get("Origin") is not None:
            self._send_raw(jsonrpc_error(403, FORBIDDEN, HOSTED_ORIGIN_REFUSED))
        else:
            return False
        return True

    def _post_mcp(self) -> None:
        """POST /api/mcp — one JSON-RPC message (or batch) of an MCP client, with its API token."""
        if self._mcp_refused():
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length < 0 or length > MAX_BODY_BYTES:
            self._send_raw(jsonrpc_error(413, INVALID_REQUEST, BODY_TOO_LARGE.format(limit=MAX_BODY_BYTES)))
            return
        body = self.rfile.read(length) if length else b""
        self._send_raw(mcp_hosted.handle(dict(self.headers.items()), body))

    def _mcp_not_allowed(self) -> None:
        """GET/DELETE /api/mcp — no server-initiated stream and no session in stateless mode: ``405``."""
        if self._mcp_refused():
            return
        self._json({"error": mcp_hosted.METHOD_NOT_ALLOWED}, 405, headers={"Allow": mcp_hosted.ALLOWED_METHODS})

    # ------------------------------------------------------------------ /api/memory-gateway
    def _post_memory_gateway(self) -> None:
        """POST /api/memory-gateway — one read of an agent session, made by the memory gateway (ADR 0095) with its
        credential and the session's run token. No browser calls it: a request with ``Origin`` is refused."""
        if not memory_gateway.active():
            self._json({"error": "unknown route"}, 404)
            return
        if self.headers.get("Origin") is not None:
            self._json({"error": HOSTED_ORIGIN_REFUSED}, 403)
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length < 0 or length > memory_gateway.MAX_BODY_BYTES:
            self._json(
                {"error": memory_gateway.BODY_TOO_LARGE.format(limit=memory_gateway.MAX_BODY_BYTES)},
                413,
            )
            return
        status, payload = memory_gateway.handle(dict(self.headers.items()), self.rfile.read(length) if length else b"")
        self._json(payload, status)

    # ------------------------------------------------------------------ /api/tokens
    def _token_caller(self) -> auth.Principal | None:
        """The logged-in caller, or ``None`` after answering ``401`` (tokens need a user, also in mode ``none``) or
        ``403`` (an OIDC session below admin: its name is not tied to the local account of that name)."""
        who = self._who
        if who is None:
            self._json({"error": t("api.login_required")}, 401)
        elif who.external and not who.allows(auth.ADMIN):
            self._json({"error": t("tokens.no_self_service_oidc")}, 403)
            return None
        return who

    def _may_manage(self, who: auth.Principal, user: str) -> bool:
        """Own tokens: everyone; another user's: admins only (answers ``403`` otherwise)."""
        if user == who.name or who.allows(auth.ADMIN):
            return True
        self._json({"error": t("api.role_required", role=auth.ADMIN)}, 403)
        return False

    def _get_tokens(self) -> None:
        """GET /api/tokens — the caller's tokens; an admin may ask for ``user=<name>`` or ``all=1``."""
        who = self._token_caller()
        if who is None:
            return
        params = self._query_params()
        if params.get("all") == _YES:
            if not who.allows(auth.ADMIN):
                self._json({"error": t("api.role_required", role=auth.ADMIN)}, 403)
                return
            user = None
        else:
            user = params.get("user") or who.name
            if not self._may_manage(who, user):
                return
        found = api_tokens.list_tokens(user)
        self._json({"tokens": [token.to_payload() for token in found]})

    def _post_token(self) -> None:
        """POST /api/tokens {name?, expires_days?, user?} — a new token; its secret is in this answer only."""
        who = self._token_caller()
        payload = self._read_json() if who else None
        if who is None or payload is None:
            return
        user = str(payload.get("user") or who.name)
        if not self._may_manage(who, user):
            return
        expires = payload.get("expires_days")
        try:
            created = api_tokens.create(
                user,
                name=str(payload.get("name") or ""),
                expires_days=None if expires in (None, "") else _as_int(expires),
                created_by=who.name,
            )
        except api_tokens.TokenError as e:
            self._json({"error": str(e)}, 400)
            return
        self._json(
            {"token": created.token.to_payload(), "secret": created.secret},
            201,
            headers={"Cache-Control": "no-store"},
        )

    def _delete_token(self, token_id: str) -> None:
        """DELETE /api/tokens/<id> — revoke a token (own, or any as admin)."""
        who = self._token_caller()
        if who is None:
            return
        token = api_tokens.get(token_id)
        if token is None:
            self._json({"error": t("tokens.unknown_token", id=token_id)}, 404)
            return
        if not self._may_manage(who, token.user):
            return
        try:
            revoked = api_tokens.revoke(token_id, revoked_by=who.name)
        except api_tokens.TokenError:
            self._json({"error": t("tokens.unknown_token", id=token_id)}, 404)
            return
        self._json({"token": revoked.to_payload()})


def _as_int(value: Any) -> Any:
    """A JSON number as ``int`` if it is a whole one; anything else unchanged (``create`` refuses it)."""
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value
