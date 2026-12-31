"""The copilot's tools as an MCP server over HTTP (ADR 0078, "Chat copilot", 2): ``POST /api/chat/mcp``.

It is served on a listener of its own (:func:`start_listener`, ``FABRIKANT_CHAT_MCP_LISTEN``), meant only for the
chat containers' network: that listener serves this one path and nothing of the HTTP API, so the main server never
has to bind beyond loopback. It exists only with authentication on (ADR 0064 "Profiles": a hosted MCP profile
refuses to run without it); each token belongs to one logged-in user's chat request and carries their role.

With a certificate (:data:`TLS_CERT_VAR`, :data:`TLS_KEY_VAR`) the listener speaks TLS, so the token is encrypted from
the chat container to this process: the chat proxy only forwards the tunnel (#365).

The protocol is the official SDK's (ADR 0064): its streamable-HTTP app in stateless JSON mode. The fabrikant
server is a threading stdlib HTTP server, so a small ASGI bridge hands each request to the app, which runs on one
event loop in a daemon thread (:class:`fabrikant.mcp_asgi.AsgiBridge`). Before the app sees a request, :func:`handle` authenticates it:
the ``Authorization: Bearer`` token of one chat request (:mod:`.scope`) and nothing else. The tool calls then act
as that request's chat agent, and each counts against the token's call budget.
"""

from __future__ import annotations

import contextlib
import logging
import os
import socket
import ssl
import threading
from collections.abc import Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .. import auth, egress, sandbox
from ..execution import registry as execution_registry
from ..i18n import t
from ..mcp_asgi import (
    BODY_TOO_LARGE,
    BUDGET,
    FORBIDDEN,
    INTERNAL_ERROR,
    INVALID_REQUEST,
    MAX_BODY_BYTES,
    REQUEST_TIMEOUT_S,
    UNAUTHORIZED,
    AsgiBridge,
    HttpResponse,
    LazyBridge,
    bearer_token,
    jsonrpc_error,
    only_tools,
    tool_calls,
)
from . import scope as _scope
from . import tools

#: The path the fabrikant server serves the endpoint at (``FABRIKANT_CHAT_MCP_URL`` + this path).
PATH = "/api/chat/mcp"
#: ``WWW-Authenticate`` realm of a refused request.
REALM = "fabrikant-chat"

# Fixed English MCP endpoint errors (model inputs never depend on FABRIKANT_LANG).
_UNAUTHORIZED = "unauthorized: this endpoint takes only the token of a running chat request"
_BUDGET = "tool-call budget of this chat request used up ({limit} calls)"

log = logging.getLogger("fabrikant.copilot")

__all__ = ["MAX_BODY_BYTES", "PATH", "HttpResponse", "bearer_token", "handle", "start_listener"]


def _error(status: int, code: int, message: str, *, auth: bool = False) -> HttpResponse:
    return jsonrpc_error(status, code, message, realm=REALM if auth else "")


_bridge = LazyBridge(lambda: AsgiBridge(tools.server(), PATH, "fabrikant-chat-mcp"))


def handle(headers: Mapping[str, str], body: bytes) -> HttpResponse:
    """Serve one ``POST`` of the endpoint: authenticate the chat token, charge tool calls, run the SDK app.

    No token, an unknown, revoked or expired one → ``401``; a used-up call budget → ``429``; an oversized body →
    ``413``; a ``tools/call`` of a tool outside the token's scope → ``403`` (the app itself offers only the registry's
    tools, so anything else is an unknown tool there too)."""
    token = bearer_token(headers)
    scope = _scope.resolve(token)
    if scope is None:
        return _error(401, UNAUTHORIZED, _UNAUTHORIZED, auth=True)
    if len(body) > MAX_BODY_BYTES:
        return _error(413, INVALID_REQUEST, BODY_TOO_LARGE.format(limit=MAX_BODY_BYTES))
    called = tool_calls(body)
    if refused := [name for name in called if not tools.permitted(scope, name)]:
        allowed = ", ".join(sorted(scope.tools & tools.tools_for(scope.role)))
        return _error(
            403,
            FORBIDDEN,
            tools.TOOL_NOT_ALLOWED.format(tool=", ".join(refused), allowed=allowed),
        )
    for _ in called:
        if not _scope.charge(token):
            return _error(429, BUDGET, _BUDGET.format(limit=scope.max_calls))
    resp = _bridge.get().request(lambda: _scope.acting(scope), headers, body)
    # ``tools/list`` names only what the scope's role may call (the calls themselves are refused above).
    return only_tools(resp, lambda name: tools.permitted(scope, name))


def endpoint_url() -> str:
    """The endpoint as the sandbox reaches it: ``FABRIKANT_CHAT_MCP_URL`` (the server's base URL) + :data:`PATH`
    ("" when unset)."""
    base = os.environ.get(egress.CHAT_MCP_URL_VAR, "").strip().rstrip("/")
    return f"{base}{PATH}" if base else ""


def cli_unavailable_reason(*, with_tools: bool) -> str:
    """Why a CLI provider cannot answer in the chat ("" if it can): the chat runs a CLI only in the sandbox, on a
    runtime with the chat egress profile (ADR 0078, "Chat copilot", 4); with tools also with the endpoint's own
    listener and its URL configured. On Docker ``fabrikant egress start`` creates the chat network only when the
    chat proxy is wanted (``FABRIKANT_CHAT_MCP_URL`` is set), so without it a CLI needs a chat network of the
    operator's own (``FABRIKANT_CHAT_SANDBOX_NETWORK``)."""
    if not sandbox.sandbox_enabled():
        return t("copilot.cli_needs_sandbox", var=sandbox.ENABLE_VAR)
    if (runtime := execution_registry.configured_runtime()) not in CHAT_RUNTIMES:
        return t("copilot.cli_runtime_unsupported", runtime=runtime)
    own_network = os.environ.get(sandbox.CHAT_NETWORK_VAR, "")
    if runtime == execution_registry.DEFAULT_RUNTIME and not own_network and not egress.chat_proxy_wanted():
        return t(
            "copilot.cli_needs_chat_egress",
            listen_var=LISTEN_VAR,
            url_var=egress.CHAT_MCP_URL_VAR,
        )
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
#: PEM files of the listener's certificate (chain) and private key: with both it speaks TLS, without it plain HTTP.
TLS_CERT_VAR = "FABRIKANT_CHAT_MCP_TLS_CERT"
TLS_KEY_VAR = "FABRIKANT_CHAT_MCP_TLS_KEY"
#: A client that opens a connection and never finishes the handshake is dropped after this time.
_HANDSHAKE_TIMEOUT_S = 10.0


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
    tls_files()
    egress.chat_mcp_ca()


def tls_files() -> tuple[Path, Path] | None:
    """The listener's certificate and key files; ``None`` without TLS. ``ValueError`` for only one of the two, and
    for a certificate or a CA while the containers are told an ``http://`` URL."""
    cert, key = (os.environ.get(v, "").strip() for v in (TLS_CERT_VAR, TLS_KEY_VAR))
    scheme = urlsplit(endpoint_url()).scheme
    if not cert and not key:
        if scheme == "http" and os.environ.get(egress.CHAT_MCP_CA_VAR, "").strip():
            raise ValueError(t("copilot.ca_url_scheme", var=egress.CHAT_MCP_URL_VAR, ca_var=egress.CHAT_MCP_CA_VAR))
        return None
    if not cert or not key:
        raise ValueError(t("copilot.tls_incomplete", cert_var=TLS_CERT_VAR, key_var=TLS_KEY_VAR))
    if scheme == "http":
        raise ValueError(t("copilot.tls_url_scheme", var=egress.CHAT_MCP_URL_VAR, cert_var=TLS_CERT_VAR))
    return Path(cert), Path(key)


class _Certificate:
    """The listener's TLS context, rebuilt when the files change: a renewed certificate needs no restart."""

    def __init__(self, cert: Path, key: Path) -> None:
        self._files = (cert, key)
        self._stamp = self._read_stamp()
        self._context = self._load()

    def _read_stamp(self) -> tuple[int, ...]:
        return tuple(f.stat().st_mtime_ns for f in self._files)

    def _load(self) -> ssl.SSLContext:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        # An encrypted key must fail, not ask for its passphrase on the terminal (on a renewal: in the accept loop).
        context.load_cert_chain(*self._files, password=lambda: "")
        return context

    def context(self) -> ssl.SSLContext:
        """The current context; files that cannot be read (or do not match yet) keep the previous one."""
        try:
            if (stamp := self._read_stamp()) != self._stamp:
                self._context, self._stamp = self._load(), stamp
        except OSError as e:  # includes ssl.SSLError
            log.warning("chat mcp: cannot reload the TLS certificate, keeping the previous one: %s", e)
        return self._context


class _TlsServer(ThreadingHTTPServer):
    """The listener over TLS. The handshake runs in the connection's own thread, so a silent client blocks nobody."""

    def __init__(self, address: tuple[str, int], certificate: _Certificate) -> None:
        super().__init__(address, _ListenerHandler)
        self._certificate = certificate

    def get_request(self) -> tuple[socket.socket, Any]:
        sock, peer = super().get_request()
        try:
            context = self._certificate.context()
            return context.wrap_socket(sock, server_side=True, do_handshake_on_connect=False), peer
        except OSError:
            sock.close()
            raise

    def finish_request(self, request: Any, client_address: Any) -> None:
        try:
            request.settimeout(_HANDSHAKE_TIMEOUT_S)
            request.do_handshake()
            request.settimeout(None)
        except (ssl.SSLError, ConnectionError, TimeoutError) as e:
            log.debug("chat mcp: TLS handshake with %s failed: %s", client_address, e)
            return
        try:
            super().finish_request(request, client_address)
        except (ssl.SSLError, ConnectionError) as e:
            # With TLS 1.3 a client that rejects the certificate shows up only at the first read, after the handshake.
            log.debug("chat mcp: TLS connection from %s failed: %s", client_address, e)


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
        self._send(_error(404, INVALID_REQUEST, "unknown route"))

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
            self._send(_error(413, INVALID_REQUEST, BODY_TOO_LARGE.format(limit=MAX_BODY_BYTES)))
            return
        body = self.rfile.read(length) if length else b""
        try:
            resp = handle(dict(self.headers.items()), body)
        except TimeoutError:  # http.server would drop the connection and only note it at debug level
            log.warning("chat mcp: a request was not answered within %.0f s", REQUEST_TIMEOUT_S)
            resp = _error(504, INTERNAL_ERROR, "the request timed out")
        self._send(resp)

    do_GET = do_PUT = do_DELETE = do_PATCH = do_HEAD = do_OPTIONS = _not_found  # noqa: N815

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 — http.server's signature
        log.debug("chat mcp: " + format, *args)


def listener_url(listener: ThreadingHTTPServer) -> str:
    """Address of a started listener with the scheme it speaks."""
    host, port = listener.server_address[:2]
    return f"{'https' if isinstance(listener, _TlsServer) else 'http'}://{host!s}:{port}"


def start_listener(address: tuple[str, int] | None = None) -> ThreadingHTTPServer | None:
    """Start the endpoint's own listener in a daemon thread (``FABRIKANT_CHAT_MCP_LISTEN`` unless ``address``);
    ``None`` when none is configured. Refuses without authentication (:func:`check_config`)."""
    check_config()
    address = address or listen_address()
    if address is None:
        return None
    if auth.mode() == auth.MODE_NONE:
        raise auth.AuthError(t("copilot.mcp_needs_auth", vars=LISTEN_VAR))
    listener: ThreadingHTTPServer
    if files := tls_files():
        try:  # apart from the bind below, whose errors say nothing about the certificate
            certificate = _Certificate(*files)
        except OSError as e:  # includes ssl.SSLError
            raise ValueError(t("copilot.tls_unusable", cert_var=TLS_CERT_VAR, key_var=TLS_KEY_VAR, error=e)) from e
        listener = _TlsServer(address, certificate)
    else:
        if urlsplit(endpoint_url()).scheme == "https":
            log.warning(t("copilot.tls_elsewhere", var=egress.CHAT_MCP_URL_VAR, cert_var=TLS_CERT_VAR))
        listener = ThreadingHTTPServer(address, _ListenerHandler)
    listener.daemon_threads = True
    threading.Thread(target=listener.serve_forever, daemon=True, name="fabrikant-chat-mcp-listener").start()
    return listener
