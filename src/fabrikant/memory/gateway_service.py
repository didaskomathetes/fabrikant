"""The memory gateway service (ADR 0095): MCP tools over streamable HTTP, forwarding reads to the server.

``fabrikant memory-gateway serve`` runs next to the egress proxy. It offers exactly the four read tools
(``memory_list``, ``memory_get``, ``memory_search``, ``memory_proposed_in_run``) over MCP streamable HTTP and
forwards every call to the server's ``POST /api/memory-gateway`` with its own credential and the run token of the
calling session. The sandbox presents only an opaque session id (#632); the engine registers ``session id -> run
token`` with this service (:mod:`fabrikant.memory.gateway`), so no run token or server credential ever reaches the
sandbox.

Configuration is environment-only:

- ``FABRIKANT_MEMORY_GATEWAY_SERVER_URL`` (or ``FABRIKANT_URL``): base URL of the fabrikant server.
- ``FABRIKANT_MEMORY_GATEWAY_TOKEN``: the gateway's credential (bearer).
- ``FABRIKANT_MEMORY_GATEWAY_LISTEN``: ``host:port`` the service listens on.
- ``FABRIKANT_MEMORY_GATEWAY_URL``: base URL at which the engine reaches this service (for session registration).
"""

from __future__ import annotations

import contextlib
import hmac
import json
import logging
import os
import secrets
import threading
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator, Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as package_version
from typing import Any
from urllib.parse import urlsplit

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .. import config
from ..httpsafe import urlopen as _urlopen
from ..i18n import t
from ..mcp_asgi import (
    FORBIDDEN,
    HOSTED_ORIGIN_REFUSED,
    INVALID_REQUEST,
    MAX_BODY_BYTES,
    UNAUTHORIZED,
    AsgiBridge,
    HttpResponse,
    LazyBridge,
    bearer_token,
    jsonrpc_error,
    tool_calls,
)
from . import gateway
from .run_reads import TOOLS

log = logging.getLogger("fabrikant.memory")

#: Path of the MCP endpoint on the gateway service.
PATH = gateway.SERVICE_MCP_PATH
#: ``WWW-Authenticate`` realm of a refused MCP request.
REALM = "fabrikant-memory-gateway"
#: Base URL of the fabrikant server the gateway forwards to (falls back to ``FABRIKANT_URL``).
SERVER_URL_VAR = "FABRIKANT_MEMORY_GATEWAY_SERVER_URL"
#: ``host:port`` the service listens on.
LISTEN_VAR = "FABRIKANT_MEMORY_GATEWAY_LISTEN"
#: Maximum response body read from the server.
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
#: Default HTTP timeout for one forwarded call.
DEFAULT_TIMEOUT_S = 30.0
#: Tool names in the fixed allowlist, and their trust label.
TOOL_NAMES = tuple(TOOLS)
_UNTRUSTED_TOOL = "memory_proposed_in_run"
_TRUSTED = "trusted"
_UNAPPROVED = "unapproved"

# Fixed English MCP tool descriptions (model inputs never depend on FABRIKANT_LANG).
_TOOL_LIST_DESCRIPTION = "List the approved project and global memories readable by this run"
_TOOL_GET_DESCRIPTION = "Get one approved memory readable by this run by its memory_id"
_TOOL_SEARCH_DESCRIPTION = "Search the approved memories readable by this run for words in the query"
_TOOL_PROPOSED_DESCRIPTION = (
    "List this run's unapproved memory proposals with their scan verdict (unapproved data, never memory)"
)
# Fixed English MCP/tool/registration errors (agent/model inputs never depend on FABRIKANT_LANG).
_UNKNOWN_ROUTE = "unknown route"
_SESSION_UNKNOWN = "the memory session is unknown or has ended"
_BAD_REGISTRATION = "the session registration must hold session_id, run_token and an optional nonce"
_METHOD_NOT_ALLOWED = "method not allowed"
_UPSTREAM_ERROR = "the memory server refused the read ({status}): {error}"
_UPSTREAM_HTTP = "the memory server answered HTTP {status}"
_UPSTREAM_UNREACHABLE = "the fabrikant server is unreachable"
_UPSTREAM_DISABLED = "the memory gateway route is not enabled on the fabrikant server"
_BAD_RESPONSE = "the fabrikant server returned a malformed memory response"
_RESPONSE_TOO_LARGE = "the memory response is larger than {limit} bytes"

_SERVICE_NAME = "fabrikant-memory-gateway"
try:
    _SERVICE_VERSION = package_version("fabrikant")
except PackageNotFoundError:  # running from a bare checkout
    _SERVICE_VERSION = "0.0.0+unknown"


class GatewayError(RuntimeError):
    """A forwarded read failed; the message is safe to show to the agent (no credential or run token)."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class GatewayConfig:
    """Environment configuration of the gateway service."""

    server_url: str
    credential: str
    listen: tuple[str, int]
    timeout_s: float = DEFAULT_TIMEOUT_S

    @classmethod
    def from_env(cls) -> GatewayConfig:
        """Read and validate the configuration; :class:`ValueError` names the missing or malformed variable."""
        credential = os.environ.get(gateway.TOKEN_VAR, "").strip()
        if not credential:
            raise ValueError(t("memory_gateway_service.needs_token", var=gateway.TOKEN_VAR))
        listen = listen_address()
        if listen is None:
            raise ValueError(t("memory_gateway_service.needs_listen", var=LISTEN_VAR))
        return cls(server_url=server_url(), credential=credential, listen=listen)


def listen_address() -> tuple[str, int] | None:
    """``FABRIKANT_MEMORY_GATEWAY_LISTEN`` as ``(host, port)``; ``None`` when unset. Malformed → ``ValueError``."""
    raw = os.environ.get(LISTEN_VAR, "").strip()
    if not raw:
        return None
    host, sep, port = raw.rpartition(":")
    if not sep or not host or not port.isdigit() or not 0 <= int(port) < 65536:
        raise ValueError(t("memory_gateway_service.bad_listen", var=LISTEN_VAR, value=raw))
    return host.strip("[]"), int(port)


def server_url() -> str:
    """Base URL of the fabrikant server: ``FABRIKANT_MEMORY_GATEWAY_SERVER_URL``, else ``FABRIKANT_URL``, else the
    local default port. Malformed → ``ValueError``."""
    raw = (
        os.environ.get(SERVER_URL_VAR, "").strip()
        or os.environ.get("FABRIKANT_URL", "").strip()
        or f"http://127.0.0.1:{config.DEFAULT_PORT}"  # NOSONAR # loopback default server URL
    )
    parts = urlsplit(raw)
    if parts.scheme not in ("http", "https") or not parts.hostname or any(c in raw for c in '"%\\ \n'):
        raise ValueError(t("memory_gateway_service.bad_server_url", var=SERVER_URL_VAR, value=raw))
    return raw.rstrip("/")


@dataclass(frozen=True)
class Session:
    """Gateway-side registration of one opaque sandbox session id (#632)."""

    session_id: str
    run_token: str
    nonce: str


_session_var: ContextVar[Session | None] = ContextVar("fabrikant_memory_gateway_session", default=None)


@contextlib.contextmanager
def _bound(session: Session) -> Iterator[None]:
    reset = _session_var.set(session)
    try:
        yield
    finally:
        _session_var.reset(reset)


def _header(headers: Mapping[str, str], name: str) -> str:
    return next((v for k, v in headers.items() if k.lower() == name.lower()), "").strip()


def _redact(text: str, session: Session | None, credential: str) -> str:
    for value in (credential, session.run_token if session else ""):
        if value:
            text = text.replace(value, "***")
    return text


def _json(status: int, payload: object, headers: dict[str, str] | None = None) -> HttpResponse:
    body = json.dumps(payload, ensure_ascii=False).encode()
    return HttpResponse(status, body, {"Content-Type": "application/json; charset=utf-8", **(headers or {})})


class GatewayService:
    """Session registry and forwarding MCP server of the memory gateway (ADR 0095, #632)."""

    def __init__(self, config: GatewayConfig) -> None:
        self.config = config
        self._sessions: dict[str, Session] = {}
        self._lock = threading.Lock()
        self._bridge = LazyBridge(lambda: AsgiBridge(self._build_server(), PATH, "fabrikant-memory-gateway"))

    # ------------------------------------------------------------ session registry (#632)

    def register(self, session_id: str, run_token: str, nonce: str = "") -> Session:
        """Register an opaque session id with its run token; a fresh nonce is made when none is given."""
        session = Session(session_id, run_token, nonce or secrets.token_hex(8))
        with self._lock:
            self._sessions[session_id] = session
        return session

    def revoke(self, session_id: str) -> bool:
        """Forget a session id; whether it was registered."""
        with self._lock:
            return self._sessions.pop(session_id, None) is not None

    def resolve(self, session_id: str) -> Session | None:
        """The registered session for ``session_id``, or ``None``."""
        with self._lock:
            return self._sessions.get(session_id)

    def _authorized(self, headers: Mapping[str, str]) -> bool:
        supplied = _header(headers, "Authorization")
        expected = f"Bearer {self.config.credential}"
        return hmac.compare_digest(supplied.encode(), expected.encode())

    def _session_id(self, headers: Mapping[str, str]) -> str:
        """The opaque session id the sandbox presents: custom header, else bearer for clients that only send one."""
        sid = _header(headers, gateway.SESSION_HEADER)
        if sid:
            return sid
        return bearer_token(headers)

    # ------------------------------------------------------------ forwarding

    def _upstream_message(self, status: int, raw: bytes, session: Session) -> str:
        detail = ""
        try:
            parsed = json.loads(raw.decode("utf-8", "replace"))
            if isinstance(parsed, dict) and isinstance(parsed.get("error"), str):
                detail = parsed["error"]
        except (ValueError, RecursionError):
            pass
        detail = _redact(detail, session, self.config.credential)[:300]
        if status == 401:
            return gateway.RUN_TOKEN_INVALID
        if status == 404:
            return _UPSTREAM_DISABLED
        if detail:
            return _UPSTREAM_ERROR.format(status=status, error=detail)
        return _UPSTREAM_HTTP.format(status=status)

    def forward(self, session: Session, tool: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
        """Forward one allowlisted tool call to the server and add only its trust framing.

        Raises :class:`GatewayError` for an unknown tool, an HTTP error, an unreachable server or a malformed
        response. Neither the gateway credential nor the run token is ever part of a message or log line."""
        if tool not in TOOLS:
            raise GatewayError(gateway.UNKNOWN_TOOL.format(known=", ".join(sorted(TOOLS))), status=404)
        body = json.dumps({"tool": tool, "arguments": dict(arguments)}).encode()
        headers = {
            "Authorization": f"Bearer {self.config.credential}",
            "Content-Type": "application/json",
            gateway.RUN_TOKEN_HEADER: session.run_token,
        }
        url = f"{self.config.server_url}{gateway.PATH}"
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            with _urlopen(req, timeout=self.config.timeout_s) as response:
                raw = response.read(MAX_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as e:
            try:
                raw_error = e.read(MAX_RESPONSE_BYTES)
            except OSError:
                raw_error = b""
            log.warning(
                "memory gateway tool %s failed upstream: HTTP %s", tool, e.code
            )  # never log headers or the body
            raise GatewayError(self._upstream_message(e.code, raw_error, session), status=e.code) from None
        except (urllib.error.URLError, OSError, TimeoutError, ValueError):
            log.warning("memory gateway tool %s failed: server unreachable", tool)
            raise GatewayError(_UPSTREAM_UNREACHABLE) from None
        if len(raw) > MAX_RESPONSE_BYTES:
            raise GatewayError(_RESPONSE_TOO_LARGE.format(limit=MAX_RESPONSE_BYTES))
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError, RecursionError):
            raise GatewayError(_BAD_RESPONSE) from None
        if not isinstance(payload, dict) or not isinstance(payload.get("result"), dict):
            raise GatewayError(_BAD_RESPONSE)
        result = payload["result"]
        trust = _UNAPPROVED if tool == _UNTRUSTED_TOOL else _TRUSTED
        # Keep the server's result unchanged; only add the trust frame (and never let a server field forge it).
        return {**result, "trust": trust, "nonce": session.nonce}

    def call_tool(self, session_id: str, tool: str, arguments: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Resolve ``session_id`` and run one tool call (the direct path used in tests and by the MCP app)."""
        session = self.resolve(session_id)
        if session is None:
            raise GatewayError(_SESSION_UNKNOWN, status=401)
        return self.forward(session, tool, arguments or {})

    # ------------------------------------------------------------ HTTP: session registry

    def handle_registration(self, method: str, path: str, headers: Mapping[str, str], body: bytes) -> HttpResponse:
        """``POST /api/sessions`` and ``DELETE /api/sessions/<id>`` (gateway credential required)."""
        if _header(headers, "Origin"):
            return _json(403, {"error": HOSTED_ORIGIN_REFUSED})
        if not self._authorized(headers):
            return _json(401, {"error": gateway.UNAUTHORIZED})
        if path == gateway.SESSIONS_PATH and method == "POST":
            try:
                payload = json.loads(body.decode("utf-8") or "{}")
            except (ValueError, UnicodeDecodeError, RecursionError):
                payload = None
            if not isinstance(payload, dict):
                return _json(400, {"error": _BAD_REGISTRATION})
            session_id, run_token = payload.get("session_id"), payload.get("run_token")
            nonce = payload.get("nonce", "")
            if (
                not isinstance(session_id, str)
                or not session_id.strip()
                or not isinstance(run_token, str)
                or not run_token.strip()
                or not isinstance(nonce, str)
            ):
                return _json(400, {"error": _BAD_REGISTRATION})
            session = self.register(session_id.strip(), run_token.strip(), nonce)
            return _json(200, {"ok": True, "session_id": session.session_id, "nonce": session.nonce})
        prefix = gateway.SESSIONS_PATH + "/"
        if path.startswith(prefix) and method == "DELETE":
            session_id = urllib.parse.unquote(path[len(prefix) :]).strip("/")
            if not session_id:
                return _json(400, {"error": _BAD_REGISTRATION})
            self.revoke(session_id)
            return _json(200, {"ok": True})
        if path == gateway.SESSIONS_PATH or path.startswith(prefix):
            return _json(405, {"error": _METHOD_NOT_ALLOWED}, {"Allow": "POST, DELETE"})
        return _json(404, {"error": _UNKNOWN_ROUTE})

    # ------------------------------------------------------------ HTTP: MCP endpoint

    def _mcp_refusal(self, headers: Mapping[str, str]) -> HttpResponse | None:
        if _header(headers, "Origin"):
            return jsonrpc_error(403, FORBIDDEN, HOSTED_ORIGIN_REFUSED)
        sid = self._session_id(headers)
        session = self.resolve(sid) if sid else None
        if session is None:
            return jsonrpc_error(401, UNAUTHORIZED, _SESSION_UNKNOWN, realm=REALM)
        return None

    def handle_mcp(self, headers: Mapping[str, str], body: bytes) -> HttpResponse:
        """Serve one ``POST /mcp``: authenticate the opaque session id and hand the JSON-RPC body to the SDK app."""
        refused = self._mcp_refusal(headers)
        if refused is not None:
            return refused
        if len(body) > MAX_BODY_BYTES:
            return jsonrpc_error(413, INVALID_REQUEST, gateway.BODY_TOO_LARGE.format(limit=MAX_BODY_BYTES))
        called = tool_calls(body)
        if any(name and name not in TOOLS for name in called):
            return jsonrpc_error(404, INVALID_REQUEST, gateway.UNKNOWN_TOOL.format(known=", ".join(sorted(TOOLS))))
        sid = self._session_id(headers)
        session = self.resolve(sid)
        assert session is not None  # checked in _mcp_refusal  # nosec B101 # internal invariant, not input validation
        for name in called:
            if name in TOOLS:  # only known names reach the log, never request-provided junk
                log.info("memory gateway tool %s", name)
        return self._bridge.get().request(lambda: _bound(session), headers, body)

    def handle_http(self, method: str, path: str, headers: Mapping[str, str], body: bytes) -> HttpResponse:
        """Route one HTTP request; only the gateway service's own paths exist."""
        clean = urlsplit(path).path
        if clean == PATH:
            if method != "POST":
                return _json(
                    405,
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": INVALID_REQUEST, "message": _METHOD_NOT_ALLOWED},
                    },
                    {"Allow": "POST"},
                )
            return self.handle_mcp(headers, body)
        if clean == gateway.SESSIONS_PATH or clean.startswith(gateway.SESSIONS_PATH + "/"):
            return self.handle_registration(method, clean, headers, body)
        return _json(404, {"error": _UNKNOWN_ROUTE})

    # ------------------------------------------------------------ MCP app

    def _build_server(self) -> MCPServer:
        server = MCPServer(_SERVICE_NAME, version=_SERVICE_VERSION)
        service = self

        def run(tool: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
            session = _session_var.get()
            if session is None:
                raise ToolError(_SESSION_UNKNOWN)
            try:
                return service.forward(session, tool, arguments)
            except GatewayError as e:
                raise ToolError(str(e)) from None

        def memory_list(kind: str | None = None, limit: int | None = None) -> dict[str, Any]:
            args = {k: v for k, v in (("kind", kind), ("limit", limit)) if v is not None}
            return run("memory_list", args)

        def memory_get(memory_id: str) -> dict[str, Any]:
            return run("memory_get", {"memory_id": memory_id})

        def memory_search(query: str, limit: int | None = None) -> dict[str, Any]:
            args = {"query": query, **({"limit": limit} if limit is not None else {})}
            return run("memory_search", args)

        def memory_proposed_in_run() -> dict[str, Any]:
            return run(_UNTRUSTED_TOOL, {})

        for fn, name, description in (
            (memory_list, "memory_list", _TOOL_LIST_DESCRIPTION),
            (memory_get, "memory_get", _TOOL_GET_DESCRIPTION),
            (memory_search, "memory_search", _TOOL_SEARCH_DESCRIPTION),
            (memory_proposed_in_run, _UNTRUSTED_TOOL, _TOOL_PROPOSED_DESCRIPTION),
        ):
            server.add_tool(fn, name=name, description=description)
        return server


class _GatewayHandler(BaseHTTPRequestHandler):
    """Serves the MCP endpoint and the session registry on the gateway service's listener."""

    server_version = _SERVICE_NAME
    service: GatewayService

    def _send(self, resp: HttpResponse) -> None:
        self.send_response(resp.status)
        for name, value in resp.headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(resp.body)))
        self.end_headers()
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            self.wfile.write(resp.body)

    def _body(self) -> bytes | None:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length < 0 or length > MAX_BODY_BYTES:
            self._send(
                _json(
                    413,
                    {"error": gateway.BODY_TOO_LARGE.format(limit=MAX_BODY_BYTES)},
                )
            )
            return None
        return self.rfile.read(length) if length else b""

    def _dispatch(self, method: str) -> None:
        body = self._body()
        if body is None:
            return
        self._send(self.service.handle_http(method, self.path, dict(self.headers.items()), body))

    def do_POST(self) -> None:  # noqa: N802 — http.server's name
        self._dispatch("POST")

    def do_DELETE(self) -> None:  # noqa: N802
        self._dispatch("DELETE")

    def do_GET(self) -> None:  # noqa: N802
        self._dispatch("GET")

    def do_PUT(self) -> None:  # noqa: N802
        self._dispatch("PUT")

    def do_PATCH(self) -> None:  # noqa: N802
        self._dispatch("PATCH")

    def do_HEAD(self) -> None:  # noqa: N802
        self._dispatch("HEAD")

    def do_OPTIONS(self) -> None:  # noqa: N802
        self._dispatch("OPTIONS")

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 — http.server's signature
        log.debug("memory gateway: " + format, *args)


def make_server(service: GatewayService, address: tuple[str, int] | None = None) -> ThreadingHTTPServer:
    """Build the HTTP server for ``service`` (``address`` defaults to its configured listen address)."""
    handler = type("_BoundGatewayHandler", (_GatewayHandler,), {"service": service})
    server = ThreadingHTTPServer(address or service.config.listen, handler)
    server.daemon_threads = True
    return server


def serve(config: GatewayConfig | None = None) -> None:
    """Run the gateway service until interrupted (configuration from the environment by default)."""
    cfg = config or GatewayConfig.from_env()
    service = GatewayService(cfg)
    server = make_server(service, cfg.listen)
    host, port = server.server_address[:2]
    log.info(t("memory_gateway_service.listening", address=f"{host}:{port}"))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
