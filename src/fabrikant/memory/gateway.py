"""The server side of the memory gateway (ADR 0095): run tokens, the loop's read policy, ``POST /api/memory-gateway``.

The gateway runs in the egress network, next to the allowlist proxy. An agent session calls *it*, never the server:
the gateway checks the tool against its allowlist, calls this route with its own credential and the session's run
token, and forwards only the result into the sandbox. The sandbox holds no server credential and cannot reach the
server; its run token is worth nothing without the gateway's credential.

- **Gateway credential:** ``FABRIKANT_MEMORY_GATEWAY_TOKEN`` (bearer). Unset, the route does not exist (404) and no
  run token is minted.
- **Run token:** one per agent session (:func:`session`), revoked when it ends; valid only while its run is running.
- **Read policy:** the built-in access profile ``memory-read``, granted by default; a loop opts out with
  ``access: {memory-read: forbidden}`` (ADR 0060 §4a). The engine binds the loop's policy for the run
  (:func:`loop_policy`); no token is minted for a loop that opted out, so it cannot read.
"""

from __future__ import annotations

import contextlib
import hmac
import json
import logging
import os
import secrets
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator, Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from ..fetch import profiles as access_profiles
from ..httpsafe import urlopen as _urlopen
from ..i18n import t
from .run_reads import TOOLS, RunMemoryReader, RunScope
from .run_store import RunMemoryStore, run_memory_store

log = logging.getLogger("fabrikant.memory")

#: The gateway's credential (bearer of every call it makes to the route).
TOKEN_VAR = "FABRIKANT_MEMORY_GATEWAY_TOKEN"  # nosec B105 # env var or header name, not a secret
#: Base URL of the long-running memory gateway service, as the engine reaches it (#632).
SERVICE_URL_VAR = "FABRIKANT_MEMORY_GATEWAY_URL"
#: Header carrying the session's run token (gateway -> server only).
RUN_TOKEN_HEADER = "X-Fabrikant-Run-Token"  # nosec B105 # env var or header name, not a secret
#: Header the sandbox uses to present its opaque, non-secret session id (gateway service only).
SESSION_HEADER = "X-Fabrikant-Memory-Session"
#: Path of the gateway route on the server, and of the session registry on the gateway service.
PATH = "/api/memory-gateway"
SESSIONS_PATH = "/api/sessions"
MAX_BODY_BYTES = 64 * 1024
# Fixed English route errors (agent/model inputs never depend on FABRIKANT_LANG).
UNAUTHORIZED = "the memory gateway's credential is missing or wrong"
RUN_TOKEN_INVALID = "the run token is unknown, revoked or expired, or its run is no longer running"
BODY_TOO_LARGE = "the call is larger than {limit} bytes"
BAD_BODY = "the call must be a JSON object with tool and arguments"
UNKNOWN_TOOL = "unknown memory tool; offered: {known}"
#: Opaque session ids have their own prefix so they can never be mistaken for a run token.
SESSION_PREFIX = "fbk_ses_"
_SESSION_BYTES = 24
_NONCE_BYTES = 8
_CLIENT_TIMEOUT_S = 30.0


@dataclass(frozen=True)
class LoopMemoryPolicy:
    """A loop's memory access: whether its sessions may read memory — the built-in access profile ``memory-read``,
    granted unless the loop says ``access: {memory-read: forbidden}`` (ADR 0060 §4a)."""

    read: bool = True

    @classmethod
    def of(cls, loop: Mapping[str, Any]) -> LoopMemoryPolicy:
        return cls(
            read=access_profiles.access_state(dict(loop), access_profiles.MEMORY_READ) == access_profiles.GRANTED
        )


_policy: ContextVar[LoopMemoryPolicy | None] = ContextVar("fabrikant_memory_policy", default=None)
_run_token: ContextVar[str] = ContextVar("fabrikant_memory_run_token", default="")
_session_id: ContextVar[str] = ContextVar("fabrikant_memory_session_id", default="")


@contextlib.contextmanager
def loop_policy(loop: Mapping[str, Any]) -> Iterator[LoopMemoryPolicy]:
    """Bind the loop's memory policy for the run's steps."""
    policy = LoopMemoryPolicy.of(loop)
    reset = _policy.set(policy)
    try:
        yield policy
    finally:
        _policy.reset(reset)


def _credential() -> str:
    return os.environ.get(TOKEN_VAR, "").strip()


def active() -> bool:
    """Whether a memory gateway is configured (its credential is set)."""
    return bool(_credential())


def read_allowed() -> bool:
    """Whether the current run's sessions may read memory: a gateway is configured and the loop did not opt out."""
    policy = _policy.get()
    return active() and (policy is None or policy.read)


def current_run_token() -> str:
    """The run token of the session being started ("" without one): server-side only, never handed to the sandbox."""
    return _run_token.get()


def current_session_id() -> str:
    """The opaque session id the sandbox presents to the gateway ("" without a session); never the run token."""
    return _session_id.get()


def _credential_text() -> str:
    return _credential()


def _redact(text: str, *secrets_to_hide: str) -> str:
    for value in secrets_to_hide:
        if value:
            text = text.replace(value, "***")
    return text


#: Name an agent session knows the gateway's MCP server by (session config and prompt).
MCP_SERVER_NAME = "fabrikant-memory"
#: Path of the MCP endpoint on the gateway service.
SERVICE_MCP_PATH = "/mcp"


def service_url() -> str:
    """Base URL of the gateway service as the engine reaches it ("" when unset)."""
    return os.environ.get(SERVICE_URL_VAR, "").strip().rstrip("/")


def mcp_url() -> str:
    """MCP endpoint URL of the configured gateway service ("" when no service URL is set)."""
    base = service_url()
    return f"{base}{SERVICE_MCP_PATH}" if base else ""


def _registry_request(url: str, method: str, body: dict[str, Any] | None = None) -> None:
    """Call the gateway's session registry with the gateway credential; never echoes a secret in its error."""
    credential = _credential_text()
    headers = {"Authorization": f"Bearer {credential}", "Content-Type": "application/json"}
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with _urlopen(req, timeout=_CLIENT_TIMEOUT_S):
            return
    except urllib.error.HTTPError as e:
        raise RuntimeError(t("memory_gateway.session_registry_http", status=e.code)) from None
    except (urllib.error.URLError, OSError, ValueError, TimeoutError):
        raise RuntimeError(t("memory_gateway.session_registry_unreachable")) from None


def register_session(base_url: str, session_id: str, run_token: str, nonce: str) -> None:
    """Register one opaque session id with the gateway; the run token stays on the gateway side (#632)."""
    body = {"session_id": session_id, "run_token": run_token, "nonce": nonce}
    _registry_request(f"{base_url.rstrip('/')}{SESSIONS_PATH}", "POST", body)


def revoke_session(base_url: str, session_id: str) -> None:
    """Forget a session id at the gateway when the agent session ends."""
    quoted = urllib.parse.quote(session_id, safe="")
    _registry_request(f"{base_url.rstrip('/')}{SESSIONS_PATH}/{quoted}", "DELETE")


@contextlib.contextmanager
def session(run_id: str, store: RunMemoryStore | None = None) -> Iterator[str]:
    """An opaque session id for one agent session (when reading is allowed), revoked when the session ends.

    The engine mints the run token, registers ``session id -> run token`` with the gateway (#632), and hands the
    sandbox only the session id. The run token itself never leaves the engine/gateway side."""
    if not run_id or not read_allowed():
        yield ""
        return
    store = store or run_memory_store()
    try:
        token = store.mint_token(run_id)
    except Exception as e:  # noqa: BLE001 — a store failure loses memory reads, never the step
        log.warning(t("memory_runtime.token_failed", error=e))
        yield ""
        return
    session_id = SESSION_PREFIX + secrets.token_urlsafe(_SESSION_BYTES)
    nonce = secrets.token_hex(_NONCE_BYTES)
    gateway_url = service_url()
    registered = False
    if gateway_url:
        try:
            register_session(gateway_url, session_id, token, nonce)
            registered = True
        except Exception as e:  # noqa: BLE001 — no registration means no memory reads, never the step
            log.warning(t("memory_runtime.session_register_failed", error=_redact(str(e), token)))
            try:
                store.revoke_token(token)
                store.purge_tokens()
            except Exception as revoke_error:  # noqa: BLE001
                log.warning(t("memory_runtime.token_revoke_failed", error=_redact(str(revoke_error), token)))
            yield ""
            return
    run_reset = _run_token.set(token)
    session_reset = _session_id.set(session_id)
    try:
        yield session_id
    finally:
        _session_id.reset(session_reset)
        _run_token.reset(run_reset)
        if registered:
            try:
                revoke_session(gateway_url, session_id)
            except Exception as e:  # noqa: BLE001 — the server-side token revocation below still ends access
                log.warning(t("memory_runtime.session_unregister_failed", error=_redact(str(e), token)))
        try:
            store.revoke_token(token)
            store.purge_tokens()
        except Exception as e:  # noqa: BLE001 — the TTL bounds a lost revocation; never fail the step
            log.warning(t("memory_runtime.token_revoke_failed", error=_redact(str(e), token)))


# --------------------------------------------------------------------------- the route


def _header(headers: Mapping[str, str], name: str) -> str:
    return next((v for k, v in headers.items() if k.lower() == name.lower()), "").strip()


def handle(headers: Mapping[str, str], body: bytes, store: RunMemoryStore | None = None) -> tuple[int, dict[str, Any]]:
    """One call of the gateway: ``{"tool": "<name>", "arguments": {...}}`` → ``(status, payload)``.

    404 without a configured gateway; 401 for a wrong gateway credential or an invalid run token (unknown, revoked,
    expired, or its run no longer running); 413 for an oversized body; 400 for a malformed body; 404 for a tool not
    offered."""
    credential = _credential()
    if not credential:
        return 404, {"error": "unknown route"}
    supplied = _header(headers, "Authorization")
    if not hmac.compare_digest(supplied.encode(), f"Bearer {credential}".encode()):
        return 401, {"error": UNAUTHORIZED}
    store = store or run_memory_store()
    run_id = store.token_run(_header(headers, RUN_TOKEN_HEADER))
    scope = RunScope.for_run(run_id) if run_id else None
    if scope is None:
        return 401, {"error": RUN_TOKEN_INVALID}
    if len(body) > MAX_BODY_BYTES:
        return 413, {"error": BODY_TOO_LARGE.format(limit=MAX_BODY_BYTES)}
    try:
        call = json.loads(body or b"{}")
    except (ValueError, RecursionError):
        call = None
    if not isinstance(call, dict) or not isinstance(call.get("arguments", {}), dict):
        return 400, {"error": BAD_BODY}
    tool = TOOLS.get(str(call.get("tool") or ""))
    if tool is None:
        return 404, {"error": UNKNOWN_TOOL.format(known=", ".join(sorted(TOOLS)))}
    result = tool(RunMemoryReader(scope, runs=store), call.get("arguments") or {})
    return 200, {"run_id": scope.run_id, "replay": scope.is_replay, "result": result}
