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
from collections.abc import Iterator, Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from ..fetch import profiles as access_profiles
from ..i18n import t
from .run_reads import TOOLS, RunMemoryReader, RunScope
from .run_store import RunMemoryStore, run_memory_store

log = logging.getLogger("fabrikant.memory")

#: The gateway's credential (bearer of every call it makes to the route).
TOKEN_VAR = "FABRIKANT_MEMORY_GATEWAY_TOKEN"
#: Header carrying the session's run token.
RUN_TOKEN_HEADER = "X-Fabrikant-Run-Token"
PATH = "/api/memory-gateway"
MAX_BODY_BYTES = 64 * 1024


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
    """The run token of the session being started ("" without one): what the backend hands to the gateway."""
    return _run_token.get()


@contextlib.contextmanager
def session(run_id: str, store: RunMemoryStore | None = None) -> Iterator[str]:
    """A run token for one agent session (when reading is allowed), revoked when the session ends."""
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
    reset = _run_token.set(token)
    try:
        yield token
    finally:
        _run_token.reset(reset)
        try:
            store.revoke_token(token)
            store.purge_tokens()
        except Exception as e:  # noqa: BLE001 — the TTL bounds a lost revocation; never fail the step
            log.warning(t("memory_runtime.token_revoke_failed", error=e))


# --------------------------------------------------------------------------- the route


def _header(headers: Mapping[str, str], name: str) -> str:
    return next((v for k, v in headers.items() if k.lower() == name.lower()), "").strip()


def handle(headers: Mapping[str, str], body: bytes, store: RunMemoryStore | None = None) -> tuple[int, dict[str, Any]]:
    """One call of the gateway: ``{"tool": "<name>", "arguments": {...}}`` → ``(status, payload)``.

    404 without a configured gateway; 401 for a wrong gateway credential or an invalid run token (unknown, revoked,
    expired, or its run no longer running); 400 for a malformed body; 404 for a tool not offered."""
    credential = _credential()
    if not credential:
        return 404, {"error": t("api.unknown_route")}
    supplied = _header(headers, "Authorization")
    if not hmac.compare_digest(supplied.encode(), f"Bearer {credential}".encode()):
        return 401, {"error": t("memory_gateway.unauthorized")}
    store = store or run_memory_store()
    run_id = store.token_run(_header(headers, RUN_TOKEN_HEADER))
    scope = RunScope.for_run(run_id) if run_id else None
    if scope is None:
        return 401, {"error": t("memory_gateway.run_token_invalid")}
    if len(body) > MAX_BODY_BYTES:
        return 400, {"error": t("memory_gateway.body_too_large", limit=MAX_BODY_BYTES)}
    try:
        call = json.loads(body or b"{}")
    except (ValueError, RecursionError):
        call = None
    if not isinstance(call, dict) or not isinstance(call.get("arguments", {}), dict):
        return 400, {"error": t("memory_gateway.bad_body")}
    tool = TOOLS.get(str(call.get("tool") or ""))
    if tool is None:
        return 404, {"error": t("memory_gateway.unknown_tool", known=", ".join(sorted(TOOLS)))}
    result = tool(RunMemoryReader(scope, runs=store), call.get("arguments") or {})
    return 200, {"run_id": scope.run_id, "replay": scope.is_replay, "result": result}
