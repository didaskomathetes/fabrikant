"""The copilot's tools as an MCP server over HTTP (ADR 0078, "Chat copilot", 2): ``POST /api/chat/mcp``.

It is served on a listener of its own (:func:`start_listener`, ``FABRIKANT_CHAT_MCP_LISTEN``), meant only for the
chat containers' network: that listener serves this one path and nothing of the HTTP API, so the main server never
has to bind beyond loopback. It exists only with authentication on (ADR 0064 "Profiles": a hosted MCP profile
refuses to run without it); each token belongs to one logged-in user's chat request and carries their role.

The protocol is the official SDK's (ADR 0064): its streamable-HTTP app in stateless JSON mode. The fabrikant
server is a threading stdlib HTTP server, so a small ASGI bridge hands each request to the app, which runs on one
event loop in a daemon thread (:class:`_Bridge`). Before the app sees a request, :func:`handle` authenticates it:
the ``Authorization: Bearer`` token of one chat request (:mod:`.scope`) and nothing else. The tool calls then act
as that request's chat agent, and each counts against the token's call budget.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import threading
from collections.abc import Mapping
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit

from mcp.server.transport_security import TransportSecuritySettings
from starlette.types import ASGIApp, Message

from .. import auth, egress, sandbox
from ..execution import registry as execution_registry
from ..i18n import t
from . import scope as _scope
from . import tools

#: The path the fabrikant server serves the endpoint at (``FABRIKANT_CHAT_MCP_URL`` + this path).
PATH = "/api/chat/mcp"
#: A JSON-RPC message larger than this is refused before it is parsed.
MAX_BODY_BYTES = 1024 * 1024
#: How long one request may take in the app (a tool call included).
REQUEST_TIMEOUT_S = 120.0
BEARER = "bearer "
# JSON-RPC error codes (the SDK's own codes for the protocol; these two are ours, before the app).
_UNAUTHORIZED = -32001
_BUDGET = -32002
_FORBIDDEN = -32003
_INVALID_REQUEST = -32600

log = logging.getLogger("fabrikant.copilot")

# The SDK logs every stateless exchange at INFO; the server's log stays for warnings.
for _name in ("mcp.server.streamable_http", "mcp.server.streamable_http_manager"):
    logging.getLogger(_name).setLevel(logging.WARNING)


@dataclass
class HttpResponse:
    """What the HTTP handler sends: status, headers, body."""

    status: int
    body: bytes = b""
    headers: dict[str, str] = field(default_factory=dict)


def _error(status: int, code: int, message: str, *, auth: bool = False) -> HttpResponse:
    body = json.dumps({"jsonrpc": "2.0", "id": None, "error": {"code": code, "message": message}}).encode()
    headers = {"Content-Type": "application/json"}
    if auth:
        headers["WWW-Authenticate"] = 'Bearer realm="fabrikant-chat"'
    return HttpResponse(status, body, headers)


class _Bridge:
    """The SDK's ASGI app on one event loop in a daemon thread; :meth:`request` is called from any thread."""

    def __init__(self) -> None:
        mcp = tools.server()
        security = TransportSecuritySettings(enable_dns_rebinding_protection=False)  # the bearer token authenticates
        self.app: ASGIApp = mcp.streamable_http_app(
            streamable_http_path=PATH, json_response=True, stateless_http=True, transport_security=security
        )
        self.loop = asyncio.new_event_loop()
        ready = threading.Event()

        async def serve() -> None:
            async with mcp.session_manager.run():
                ready.set()
                await asyncio.Event().wait()  # until the process ends

        threading.Thread(
            target=self.loop.run_until_complete, args=(serve(),), daemon=True, name="fabrikant-chat-mcp"
        ).start()
        ready.wait()

    async def _call(self, scope: _scope.ChatScope, headers: list[tuple[bytes, bytes]], body: bytes) -> HttpResponse:
        with _scope.acting(scope):  # the tool calls the app runs for this request act for this scope
            sent: list[Message] = []
            pending: list[Message] = [{"type": "http.request", "body": body, "more_body": False}]

            async def receive() -> Message:
                return pending.pop(0) if pending else {"type": "http.disconnect"}

            async def send(message: Message) -> None:
                sent.append(message)

            asgi_scope = {
                "type": "http",
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
                "method": "POST",
                "scheme": "http",
                "path": PATH,
                "raw_path": PATH.encode(),
                "query_string": b"",
                "root_path": "",
                "headers": headers,
                "client": ("127.0.0.1", 0),
                "server": ("fabrikant", 0),
            }
            await self.app(asgi_scope, receive, send)
        start = next(m for m in sent if m["type"] == "http.response.start")
        out = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
        resp_headers = {k.decode(): v.decode() for k, v in start.get("headers", [])}
        resp_headers.pop("content-length", None)
        return HttpResponse(int(start["status"]), out, resp_headers)

    def request(self, scope: _scope.ChatScope, headers: list[tuple[bytes, bytes]], body: bytes) -> HttpResponse:
        future = asyncio.run_coroutine_threadsafe(self._call(scope, headers, body), self.loop)
        return future.result(REQUEST_TIMEOUT_S)


_bridge: _Bridge | None = None
_bridge_guard = threading.Lock()


def _app() -> _Bridge:
    global _bridge
    with _bridge_guard:
        if _bridge is None:
            _bridge = _Bridge()
        return _bridge


def bearer_token(headers: Mapping[str, str]) -> str:
    """The token of an ``Authorization: Bearer <token>`` header ("" without one)."""
    value = next((v for k, v in headers.items() if k.lower() == "authorization"), "")
    return value[len(BEARER) :].strip() if value.lower().startswith(BEARER) else ""


def _tool_calls(body: bytes) -> list[str]:
    """The tool names of the ``tools/call`` requests a JSON-RPC body holds (a batch lists each; a malformed body
    none — the app answers it with the protocol's error)."""
    try:
        message = json.loads(body)
    except ValueError:
        return []
    messages = message if isinstance(message, list) else [message]
    calls = [m for m in messages if isinstance(m, dict) and m.get("method") == "tools/call"]
    return [str((m.get("params") or {}).get("name", "")) if isinstance(m.get("params"), dict) else "" for m in calls]


def handle(headers: Mapping[str, str], body: bytes) -> HttpResponse:
    """Serve one ``POST`` of the endpoint: authenticate the chat token, charge tool calls, run the SDK app.

    No token, an unknown, revoked or expired one → ``401``; a used-up call budget → ``429``; an oversized body →
    ``413``; a ``tools/call`` of a tool outside the token's scope → ``403`` (the app itself offers only the registry's
    tools, so anything else is an unknown tool there too)."""
    token = bearer_token(headers)
    scope = _scope.resolve(token)
    if scope is None:
        return _error(401, _UNAUTHORIZED, t("copilot.mcp_unauthorized"), auth=True)
    if len(body) > MAX_BODY_BYTES:
        return _error(413, _INVALID_REQUEST, t("copilot.mcp_body_too_large", limit=MAX_BODY_BYTES))
    called = _tool_calls(body)
    if refused := [name for name in called if not tools.permitted(scope, name)]:
        allowed = ", ".join(sorted(scope.tools & tools.tools_for(scope.role)))
        return _error(403, _FORBIDDEN, t("copilot.tool_not_allowed", tool=", ".join(refused), allowed=allowed))
    for _ in called:
        if not _scope.charge(token):
            return _error(429, _BUDGET, t("copilot.mcp_budget", limit=scope.max_calls))
    forwarded = [
        (k.lower().encode("latin-1"), v.encode("latin-1"))
        for k, v in headers.items()
        if k.lower() not in ("authorization", "cookie", "host")
    ]
    forwarded.append((b"host", b"fabrikant"))
    resp = _app().request(scope, forwarded, body)
    return _only_permitted_tools(resp, scope)


def _only_permitted_tools(resp: HttpResponse, scope: _scope.ChatScope) -> HttpResponse:
    """``tools/list`` names only what the scope's role may call (the calls themselves are refused above)."""
    try:
        message = json.loads(resp.body)
    except ValueError:
        return resp
    result = message.get("result") if isinstance(message, dict) else None
    if not isinstance(result, dict) or not isinstance(result.get("tools"), list):
        return resp
    result["tools"] = [tool for tool in result["tools"] if tools.permitted(scope, str(tool.get("name", "")))]
    return HttpResponse(resp.status, json.dumps(message).encode(), resp.headers)


def endpoint_url() -> str:
    """The endpoint as the sandbox reaches it: ``FABRIKANT_CHAT_MCP_URL`` (the server's base URL) + :data:`PATH`
    ("" when unset)."""
    base = os.environ.get(egress.CHAT_MCP_URL_VAR, "").strip().rstrip("/")
    return f"{base}{PATH}" if base else ""


def cli_unavailable_reason(*, with_tools: bool) -> str:
    """Why a CLI provider cannot answer in the chat ("" if it can): the chat runs a CLI only in the sandbox, on a
    runtime with the chat egress profile (ADR 0078, "Chat copilot", 4); with tools also with the endpoint's own
    listener and its URL configured."""
    if not sandbox.sandbox_enabled():
        return t("copilot.cli_needs_sandbox", var=sandbox.ENABLE_VAR)
    if (runtime := execution_registry.configured_runtime()) not in CHAT_RUNTIMES:
        return t("copilot.cli_runtime_unsupported", runtime=runtime)
    if with_tools and not listen_address():
        return t("copilot.cli_needs_listener", var=LISTEN_VAR)
    if with_tools and not endpoint_url():
        return t("copilot.cli_needs_mcp_url", var=egress.CHAT_MCP_URL_VAR)
    return ""


# --------------------------------------------------------------------------- the dedicated listener

#: Sandbox runtimes with a chat egress profile (Docker: own network and proxy; Kubernetes: the step chart's chat
#: proxy and NetworkPolicy).
CHAT_RUNTIMES = ("docker", "kubernetes")

#: ``host:port`` of the endpoint's own listener (for the chat containers' network, e.g. the Docker bridge address).
LISTEN_VAR = "FABRIKANT_CHAT_MCP_LISTEN"


def listen_address() -> tuple[str, int] | None:
    """``FABRIKANT_CHAT_MCP_LISTEN`` as ``(host, port)``; ``None`` when unset. Malformed → ``ValueError``."""
    raw = os.environ.get(LISTEN_VAR, "").strip()
    if not raw:
        return None
    host, sep, port = raw.rpartition(":")
    if not sep or not host or not port.isdigit() or not 0 < int(port) < 65536:
        raise ValueError(t("copilot.bad_listen", var=LISTEN_VAR, value=raw))
    return host.strip("[]"), int(port)


def check_config() -> None:
    """Refuse a chat MCP endpoint without authentication (ADR 0064 "Profiles"): with ``FABRIKANT_AUTH=none`` neither
    ``FABRIKANT_CHAT_MCP_URL`` nor ``FABRIKANT_CHAT_MCP_LISTEN`` may be set. Raises ``AuthError``."""
    configured = [v for v in (egress.CHAT_MCP_URL_VAR, LISTEN_VAR) if os.environ.get(v, "").strip()]
    if configured and auth.mode() == auth.MODE_NONE:
        raise auth.AuthError(t("copilot.mcp_needs_auth", vars=", ".join(configured)))


class _ListenerHandler(BaseHTTPRequestHandler):
    """Serves ``POST /api/chat/mcp`` and nothing else (every other method and path: 404)."""

    server_version = "fabrikant-chat-mcp"

    def _send(self, resp: HttpResponse) -> None:
        self.send_response(resp.status)
        for name, value in resp.headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(resp.body)))
        self.end_headers()
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            self.wfile.write(resp.body)

    def _not_found(self) -> None:
        self._send(_error(404, _INVALID_REQUEST, t("api.unknown_route")))

    def do_POST(self) -> None:  # noqa: N802 — http.server's name
        # A proxy may forward the absolute form (`POST http://host:port/api/chat/mcp`): compare the path only.
        if urlsplit(self.path).path != PATH or auth.mode() == auth.MODE_NONE:
            self._not_found()
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length < 0 or length > MAX_BODY_BYTES:
            self._send(_error(413, _INVALID_REQUEST, t("copilot.mcp_body_too_large", limit=MAX_BODY_BYTES)))
            return
        self._send(handle(dict(self.headers.items()), self.rfile.read(length) if length else b""))

    do_GET = do_PUT = do_DELETE = do_PATCH = do_HEAD = do_OPTIONS = _not_found  # noqa: N815

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 — http.server's signature
        log.debug("chat mcp: " + format, *args)


def start_listener(address: tuple[str, int] | None = None) -> ThreadingHTTPServer | None:
    """Start the endpoint's own listener in a daemon thread (``FABRIKANT_CHAT_MCP_LISTEN`` unless ``address``);
    ``None`` when none is configured. Refuses without authentication (:func:`check_config`)."""
    check_config()
    address = address or listen_address()
    if address is None:
        return None
    if auth.mode() == auth.MODE_NONE:
        raise auth.AuthError(t("copilot.mcp_needs_auth", vars=LISTEN_VAR))
    listener = ThreadingHTTPServer(address, _ListenerHandler)
    listener.daemon_threads = True
    threading.Thread(target=listener.serve_forever, daemon=True, name="fabrikant-chat-mcp-listener").start()
    return listener
