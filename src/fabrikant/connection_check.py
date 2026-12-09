"""Connection test (Settings → Test): does a saved connection work with the stored values and secret?

No model is called. An HTTP LLM connection is pinged once and the status code is judged (401/403 permission, 404
wrong URL, 5xx server error); a CLI LLM connection must be installed; an agent connection asks its backend whether
it is available (server reachable and authenticated, or CLI installed). A failure is a *result* (``ok: False`` and a reason), not
an exception, so the UI can show it next to the connection.
"""

from __future__ import annotations

import shutil
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass
from http import HTTPStatus

from . import httpsafe, llm, secrets
from .backends.registry import create_backend
from .connections import DRIVER_HTTP, Connection, ConnectionKind
from .i18n import t

PING_TIMEOUT_S = 10
_AUTH_STATUSES = (HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN)
AGENT_STALE_AFTER_S = 60  # the backend is only asked for its health; no session is created
MAX_DETAIL_CHARS = 300


@dataclass(frozen=True)
class CheckResult:
    """Outcome of a connection test; ``detail`` never contains a secret."""

    ok: bool
    detail: str
    elapsed_ms: int

    def as_dict(self) -> dict:
        return asdict(self)


def _scrub(text: str, secret: str) -> str:
    """``text`` without the connection's own secret (it is not necessarily a registered one) or any known secret."""
    if secret:
        text = text.replace(secret, "[REDACTED]")
    return str(secrets.redact_for_agent(text)).strip()[:MAX_DETAIL_CHARS]


def _ping(url: str, key: str) -> int:
    """One GET of ``url`` (with the key as bearer token) → the HTTP status; transport errors raise."""
    headers = {"User-Agent": llm._USER_AGENT}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with httpsafe.urlopen(req, timeout=PING_TIMEOUT_S) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


def _check_llm(conn: Connection) -> str:
    """No model call: an HTTP driver is pinged once, a CLI driver must be installed. Raises on a problem."""
    if conn.driver != DRIVER_HTTP:
        if shutil.which(conn.driver) is None:
            raise RuntimeError(t("connection_check.cli_missing", cli=conn.driver))
        return t("connection_check.cli_found", cli=conn.driver)
    status = _ping(conn.endpoint, conn.secret)
    # A chat-completions endpoint answers a GET with 405 (or 400/422): that proves the path exists and is served.
    if status in _AUTH_STATUSES:
        raise RuntimeError(t("connection_check.http_denied", status=status))
    if status == HTTPStatus.NOT_FOUND:
        raise RuntimeError(t("connection_check.http_not_found", status=status))
    if status >= HTTPStatus.INTERNAL_SERVER_ERROR:
        raise RuntimeError(t("connection_check.http_server_error", status=status))
    return t("connection_check.http_reachable", status=status)


def _check_agent(conn: Connection) -> str:
    """Ask the backend for its health → a short note; raises if it is unhealthy."""
    step = {"backend": conn.driver, "username": conn.username, "password": conn.secret}
    backend = create_backend(conn.driver, step, conn.endpoint, conn.model, AGENT_STALE_AFTER_S)
    if not backend.health():
        raise RuntimeError(backend.diagnose() or t("connection_check.backend_unhealthy", backend=conn.driver))
    return t("connection_check.backend_healthy", backend=conn.driver)


def _failure_text(e: Exception) -> str:
    if isinstance(e, urllib.error.HTTPError):
        return f"HTTP {e.code} {e.reason}"
    if isinstance(e, urllib.error.URLError):
        return str(e.reason)
    return str(e) or type(e).__name__


def check_connection(conn: Connection) -> CheckResult:
    """Test ``conn`` (with its secret); never raises."""
    started = time.monotonic()
    try:
        if conn.secret_unreadable:
            raise RuntimeError(t("connections.connection_secret_cannot_be_decrypted", v1=conn.name))
        conn.validate()
        detail = _check_agent(conn) if conn.kind is ConnectionKind.AGENT else _check_llm(conn)
        ok = True
    except Exception as e:  # noqa: BLE001 - every failure of a driver is a test result
        detail, ok = _failure_text(e), False
    return CheckResult(ok, _scrub(detail, conn.secret), round((time.monotonic() - started) * 1000))
