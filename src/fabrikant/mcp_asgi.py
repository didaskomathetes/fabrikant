"""The MCP SDK's streamable-HTTP app behind fabrikant's threading stdlib HTTP servers (ADR 0064, hosted profiles).

Both hosted MCP endpoints — the chat copilot's (:mod:`fabrikant.copilot.mcp_http`) and the general one
(:mod:`fabrikant.mcp_hosted`) — authenticate a request themselves and then hand it to the SDK's app in stateless
JSON mode. This module holds what they share: the response type, JSON-RPC errors, the bearer header, the tool names
a body calls, the ``tools/list`` filter, and :class:`AsgiBridge`, which runs the app on one event loop in a daemon
thread and serves requests from any thread, each with the caller's principal bound for the tool calls it makes.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass, field

from mcp.server import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.types import ASGIApp, Message

#: A JSON-RPC message larger than this is refused before it is parsed.
MAX_BODY_BYTES = 1024 * 1024
#: How long one request may take in the app (a tool call included).
REQUEST_TIMEOUT_S = 120.0
BEARER = "bearer "
# JSON-RPC error codes (the SDK's own codes for the protocol; these are ours, answered before the app).
UNAUTHORIZED = -32001
BUDGET = -32002
FORBIDDEN = -32003
INVALID_REQUEST = -32600
INTERNAL_ERROR = -32603
#: Request headers never handed to the app (credentials stay with the endpoint; the host is fixed).
_DROPPED_HEADERS = ("authorization", "cookie", "host")
# Fixed English errors of the hosted MCP-shaped endpoints (model inputs never depend on FABRIKANT_LANG).
BODY_TOO_LARGE = "request body too large (limit {limit} bytes)"
HOSTED_ORIGIN_REFUSED = "requests with an Origin header are refused: the hosted MCP endpoint is not for web pages"

# The SDK logs every stateless exchange at INFO; the server's log stays for warnings.
for _name in ("mcp.server.streamable_http", "mcp.server.streamable_http_manager"):
    logging.getLogger(_name).setLevel(logging.WARNING)


@dataclass
class HttpResponse:
    """What the HTTP handler sends: status, headers, body."""

    status: int
    body: bytes = b""
    headers: dict[str, str] = field(default_factory=dict)


def jsonrpc_error(status: int, code: int, message: str, *, realm: str = "") -> HttpResponse:
    """A JSON-RPC error answered before the app; ``realm`` adds a ``WWW-Authenticate: Bearer`` challenge."""
    body = json.dumps({"jsonrpc": "2.0", "id": None, "error": {"code": code, "message": message}}).encode()
    headers = {"Content-Type": "application/json"}
    if realm:
        headers["WWW-Authenticate"] = f'Bearer realm="{realm}"'
    return HttpResponse(status, body, headers)


def bearer_token(headers: Mapping[str, str]) -> str:
    """The token of an ``Authorization: Bearer <token>`` header ("" without one)."""
    value = next((v for k, v in headers.items() if k.lower() == "authorization"), "")
    return value[len(BEARER) :].strip() if value.lower().startswith(BEARER) else ""


def tool_calls(body: bytes) -> list[str]:
    """The tool names of the ``tools/call`` requests a JSON-RPC body holds (a batch lists each; a malformed body
    none — the app answers it with the protocol's error; so does one nested too deeply to parse)."""
    try:
        message = json.loads(body)
    except (ValueError, RecursionError):
        return []
    messages = message if isinstance(message, list) else [message]
    calls = [m for m in messages if isinstance(m, dict) and m.get("method") == "tools/call"]
    return [str((m.get("params") or {}).get("name", "")) if isinstance(m.get("params"), dict) else "" for m in calls]


def _filter_tools_list(message: object, keep: Callable[[str], bool]) -> bool:
    """Reduce one JSON-RPC ``tools/list`` answer in place; whether ``message`` was one."""
    result = message.get("result") if isinstance(message, dict) else None
    if not isinstance(result, dict) or not isinstance(result.get("tools"), list):
        return False
    result["tools"] = [tool for tool in result["tools"] if keep(str(tool.get("name", "")))]
    return True


def only_tools(resp: HttpResponse, keep: Callable[[str], bool]) -> HttpResponse:
    """A ``tools/list`` answer (or each such item of a batch) reduced to the tools ``keep`` accepts (any other
    answer unchanged)."""
    try:
        message = json.loads(resp.body)
    except ValueError:
        return resp
    messages = message if isinstance(message, list) else [message]
    filtered = False
    for item in messages:
        filtered = _filter_tools_list(item, keep) or filtered
    if not filtered:
        return resp
    return HttpResponse(resp.status, json.dumps(message).encode(), resp.headers)


def forwarded_headers(headers: Mapping[str, str]) -> list[tuple[bytes, bytes]]:
    """The request headers as the app gets them: without credentials, with a fixed host."""
    forwarded = [
        (k.lower().encode("latin-1"), v.encode("latin-1"))
        for k, v in headers.items()
        if k.lower() not in _DROPPED_HEADERS
    ]
    forwarded.append((b"host", b"fabrikant"))
    return forwarded


class AsgiBridge:
    """An :class:`MCPServer`'s streamable-HTTP app on one event loop in a daemon thread; :meth:`request` is called
    from any thread."""

    def __init__(self, server: MCPServer, path: str, thread_name: str) -> None:
        self.path = path
        security = TransportSecuritySettings(enable_dns_rebinding_protection=False)  # the bearer token authenticates
        self.app: ASGIApp = server.streamable_http_app(
            streamable_http_path=path, json_response=True, stateless_http=True, transport_security=security
        )
        self.loop = asyncio.new_event_loop()
        ready = threading.Event()

        async def serve() -> None:
            async with server.session_manager.run():
                ready.set()
                await asyncio.Event().wait()  # until the process ends

        threading.Thread(target=self.loop.run_until_complete, args=(serve(),), daemon=True, name=thread_name).start()
        ready.wait()

    async def _call(
        self, bind: Callable[[], AbstractContextManager[object]], headers: list[tuple[bytes, bytes]], body: bytes
    ) -> HttpResponse:
        with bind():  # the tool calls the app runs for this request act for its principal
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
                "path": self.path,
                "raw_path": self.path.encode(),
                "query_string": b"",
                "root_path": "",
                "headers": headers,
                "client": ("127.0.0.1", 0),  # NOSONAR # synthetic loopback client address
                "server": ("fabrikant", 0),
            }
            await self.app(asgi_scope, receive, send)
        start = next(m for m in sent if m["type"] == "http.response.start")
        out = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
        resp_headers = {k.decode(): v.decode() for k, v in start.get("headers", [])}
        resp_headers.pop("content-length", None)
        return HttpResponse(int(start["status"]), out, resp_headers)

    def request(
        self, bind: Callable[[], AbstractContextManager[object]], headers: Mapping[str, str], body: bytes
    ) -> HttpResponse:
        """Serve one ``POST`` with ``bind()`` active around the app (binds the caller for its tool calls)."""
        future = asyncio.run_coroutine_threadsafe(self._call(bind, forwarded_headers(headers), body), self.loop)
        return future.result(REQUEST_TIMEOUT_S)


class LazyBridge:
    """An :class:`AsgiBridge` built on first use (the app and its thread only exist once a request comes)."""

    def __init__(self, build: Callable[[], AsgiBridge]) -> None:
        self._build = build
        self._bridge: AsgiBridge | None = None
        self._guard = threading.Lock()

    def get(self) -> AsgiBridge:
        with self._guard:
            if self._bridge is None:
                self._bridge = self._build()
            return self._bridge
