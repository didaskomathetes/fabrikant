"""Connection test (Settings → Test): does a saved connection work with the stored values and secret?

No model is called. An HTTP LLM connection is asked for its model list (``GET <base>/models``, the
OpenAI-compatible route that needs the key), falling back to one ping of the endpoint itself; the status
code is judged (401/403 permission, 404 wrong URL, 5xx server error). A CLI LLM connection asks the
runtime that will start the CLI whether it has it (an isolated runtime cannot tell: the CLI comes from the
sandbox image, so the pass stays unverified); an agent connection asks its backend whether it is available
(server reachable and authenticated, or CLI installed). A failure is a *result* (``ok: False`` and a
reason), not an exception, so the UI can show it next to the connection. ``verified: False`` marks an
``ok`` that could not check everything (the key, or a CLI inside the sandbox image).
"""

from __future__ import annotations

import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass
from http import HTTPStatus

from . import config, httpsafe, llm, sandbox, secrets
from .backends._oneshot import OneShotCliBackend
from .backends.opencode_cli import CHAT_COMPLETIONS_SUFFIX, provider_base_url
from .backends.registry import create_backend
from .connections import CLAUDE_CODE_DRIVER, DRIVER_HTTP, Connection, ConnectionKind, claude_connection_subject
from .execution.registry import runtime_for
from .i18n import t

PING_TIMEOUT_S = 10
_AUTH_STATUSES = (HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN)
# The models route is missing or not routed for GET: fall back to the endpoint ping.
_NO_MODELS_ROUTE = (HTTPStatus.NOT_FOUND, HTTPStatus.METHOD_NOT_ALLOWED)
MODELS_PATH = "/models"
# create_backend() wants a stale-after timeout; the test only calls health(), so its value is irrelevant.
AGENT_STALE_AFTER_S = 60
MAX_DETAIL_CHARS = 300


@dataclass(frozen=True)
class CheckResult:
    """Outcome of a connection test; ``detail`` never contains a secret. ``verified``: False when the
    connection answered but something could not be checked (the key, or a CLI inside the sandbox image)."""

    ok: bool
    detail: str
    elapsed_ms: int
    verified: bool = True

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class _Outcome:
    """A passed check: the note shown to the user and whether everything could be verified."""

    detail: str
    verified: bool = True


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


def _judge_failure(status: int) -> None:
    """Raise for a status that means the connection does not work (permission, wrong URL, server error)."""
    if status in _AUTH_STATUSES:
        raise RuntimeError(t("connection_check.http_denied", status=status))
    if status == HTTPStatus.NOT_FOUND:
        raise RuntimeError(t("connection_check.http_not_found", status=status))
    if status >= HTTPStatus.INTERNAL_SERVER_ERROR:
        raise RuntimeError(t("connection_check.http_server_error", status=status))


def _check_http(conn: Connection) -> _Outcome:
    """``GET <base>/models`` proves endpoint and key; without that route, one ping of the endpoint
    (a chat-completions path answers a GET with 400/405/422: served, but the key is not proven).
    A 401/403 on the model list alone is not conclusive (some providers, e.g. Anthropic, take the bearer
    key for chat completions but not for their model list): the endpoint ping decides, and a pass there
    stays unverified and names the refusal."""
    models_denied: int | None = None
    if conn.endpoint.strip().rstrip("/").endswith(CHAT_COMPLETIONS_SUFFIX):
        status = _ping(provider_base_url(conn.endpoint) + MODELS_PATH, conn.secret)
        if status in _AUTH_STATUSES:
            models_denied = status
        elif status not in _NO_MODELS_ROUTE:
            _judge_failure(status)
            if status < HTTPStatus.BAD_REQUEST:
                return _Outcome(t("connection_check.http_key_accepted", status=status))
    status = _ping(conn.endpoint, conn.secret)
    _judge_failure(status)
    if models_denied is not None:
        return _Outcome(
            t("connection_check.http_models_refused", models_status=models_denied, status=status), verified=False
        )
    # 2xx on a plain GET proves the key only if the server checks it there; say so either way.
    return _Outcome(t("connection_check.http_reachable", status=status), verified=False)


def _check_llm(conn: Connection) -> _Outcome:
    """No model call: an HTTP driver is probed; a CLI driver is looked up by the runtime that will start
    it (ADR 0075), the same question ``OneShotCliBackend`` asks. An isolated runtime cannot tell (the
    CLI comes from the sandbox image, ADR 0054), so that pass stays unverified. Raises on a problem,
    including a ``SandboxError`` from a runtime that cannot be loaded."""
    if conn.driver != DRIVER_HTTP:
        found = runtime_for(sandbox.sandbox_enabled()).has_program(conn.driver)
        if found is None:  # only an execution can tell: the CLI comes from the sandbox image
            return _Outcome(t("connection_check.cli_in_sandbox", cli=conn.driver), verified=False)
        if not found:
            raise RuntimeError(t("connection_check.cli_missing", cli=conn.driver))
        return _Outcome(t("connection_check.cli_found", cli=conn.driver))
    return _check_http(conn)


def _check_agent(conn: Connection) -> _Outcome:
    """Ask the backend for its health → a short note; raises if it is unhealthy. A backend that cannot
    see its CLI (sandbox image) passes unverified, and a one-shot CLI does not test the connection's
    secret in ``health()``, so a pass with one stays unverified too."""
    # Such a secret is left out here as in a run; validate() has logged the warning already.
    unused = conn.driver == CLAUDE_CODE_DRIVER and bool(conn.secret.strip()) and conn.auth_mode is None
    step = {
        "backend": conn.driver,
        "username": conn.username,
        "password": "" if unused else conn.secret,
        "auth_mode": conn.auth_mode.value if conn.auth_mode is not None else "",
    }
    backend = create_backend(conn.driver, step, conn.endpoint, conn.model, AGENT_STALE_AFTER_S)
    if not backend.health():
        raise RuntimeError(backend.diagnose() or t("connection_check.backend_unhealthy", backend=conn.driver))
    verified = getattr(backend, "health_verified", lambda: True)()
    if unused:
        subject = claude_connection_subject(conn.name)
        return _Outcome(
            t("connections.claude_code_secret_unused", subject=subject, release=config.NEXT_DEFAULTS_RELEASE),
            verified=False,
        )
    secret_unchecked = isinstance(backend, OneShotCliBackend) and bool(conn.secret.strip())
    if secret_unchecked and not verified:
        return _Outcome(t("connection_check.backend_unverified_secret", backend=conn.driver), verified=False)
    if secret_unchecked:
        return _Outcome(t("connection_check.backend_secret_unverified", backend=conn.driver), verified=False)
    if not verified:
        return _Outcome(t("connection_check.backend_unverified", backend=conn.driver), verified=False)
    return _Outcome(t("connection_check.backend_healthy", backend=conn.driver))


def _failure_text(e: Exception) -> str:
    """A failure → its reason (transport errors carry it in ``reason``)."""
    if isinstance(e, urllib.error.URLError) and not isinstance(e, urllib.error.HTTPError):
        return str(e.reason)
    return str(e) or type(e).__name__


def check_connection(conn: Connection) -> CheckResult:
    """Test ``conn`` (with its secret); never raises."""
    started = time.monotonic()
    try:
        if conn.secret_unreadable:
            raise RuntimeError(t("connections.connection_secret_cannot_be_decrypted", v1=conn.name))
        conn.validate(require_auth_mode=False)
        outcome = _check_agent(conn) if conn.kind is ConnectionKind.AGENT else _check_llm(conn)
        detail, ok, verified = outcome.detail, True, outcome.verified
    except Exception as e:  # noqa: BLE001 - every failure of a driver is a test result
        detail, ok, verified = _failure_text(e), False, True
    elapsed_ms = round((time.monotonic() - started) * 1000)
    return CheckResult(ok, _scrub(detail, conn.secret), elapsed_ms, verified)
