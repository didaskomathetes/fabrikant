"""LLM provider registry: several OpenAI-compatible endpoints, switchable.

Providers are configured via env (fabrikant.env):

  - Legacy (one endpoint, becomes provider ``default``):
        FABRIKANT_LLM_URL=http://127.0.0.1:11434/v1/chat/completions
        FABRIKANT_LLM_MODEL=llama3.2:3b
        # FABRIKANT_LLM_KEY=
  - Named (any number, e.g. Ollama + local llama.cpp):
        FABRIKANT_LLM_PROVIDERS=ollama,llama-cpp
        FABRIKANT_LLM_OLLAMA_URL=http://127.0.0.1:11434/v1/chat/completions
        FABRIKANT_LLM_OLLAMA_MODEL=llama3.2:3b
        FABRIKANT_LLM_LLAMA_CPP_URL=http://127.0.0.1:8080/v1/chat/completions
        FABRIKANT_LLM_LLAMA_CPP_MODEL=Qwen3.8-27B-GGUF
  - CLI instead of HTTP (``_CLI`` instead of ``_URL``; the name must be in
    FABRIKANT_LLM_PROVIDERS; auth = CLI login, see ``llm_cli``):
        FABRIKANT_LLM_PROVIDERS=claude
        FABRIKANT_LLM_CLAUDE_CLI=claude
        FABRIKANT_LLM_CLAUDE_MODEL=claude-sonnet-5-5
    ``opencode`` takes ``provider/model``; a bare model name is a model of opencode's built-in
    provider (free models need no login). A UI connection with the built-in ``opencode`` driver
    becomes the same CLI provider.

The active provider is switchable at runtime (UI: ``POST /api/llm``) and
is persisted in the store (``active_llm`` table, survives restarts and is shared by every instance on
the database; the legacy file ``state/active_llm`` is imported once, then renamed aside). The
in-process cache expires after :data:`ACTIVE_CACHE_TTL_S`, so a choice made by another instance
takes effect without a restart. Since the multi-model amendment
(ADR 0052, 2026-12-09) the persisted choice also carries the provider's model. That model applies
to the chat only (``active_chat_provider``); ``llm`` steps use the provider's default model. Without an
explicit choice the default applies (first named provider, otherwise ``default``); the
built-in opencode connection is never that default, only an explicit choice.

A step can pin its provider via ``provider: <name>`` and override the model
via ``model: <name>`` (``steps/llm.py``). ``complete()`` is the
shared call for chat and llm step (HTTP or CLI).
"""

from __future__ import annotations

import importlib.metadata
import json
import logging
import os
import re
import threading
import time
import urllib.parse
import urllib.request
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from . import config, connections, httpsafe, llm_cli
from .i18n import t
from .legacy_import import import_legacy_files
from .runstore import STORE, ActiveLlm, RunStoreError
from .tokens import TokenCounts

log = logging.getLogger("fabrikant.llm")
_ACTIVE_FILE = config.STATE_DIR / "active_llm"  # legacy (pre-store) choice, imported once
#: Seconds the resolved active choice is cached in-process before the store is read again.
ACTIVE_CACHE_TTL_S = 5.0
_guard = threading.Lock()
_import_lock = threading.Lock()
_imported: set[Path] = set()  # legacy files already imported by this process
_active_cache: tuple[str, str] | None = None  # (name, model); None = not yet resolved
_active_cache_at = 0.0  # time.monotonic() of the last resolution
try:
    _USER_AGENT = f"fabrikant/{importlib.metadata.version('fabrikant')}"
except importlib.metadata.PackageNotFoundError:  # running from a bare checkout
    _USER_AGENT = "fabrikant/dev"
# OpenCode Go (https://opencode.ai/docs/go) requires a stable session ID per
# conversation in this header, for routing and prompt caching.
_OPENCODE_HOST = "opencode.ai"
_OPENCODE_SESSION_HEADER = "x-opencode-session"


def _env(name: str) -> str:
    return os.environ.get(name, "").strip()


def _named_providers() -> list[str]:
    raw = _env("FABRIKANT_LLM_PROVIDERS")
    if not raw:
        return []
    return [n.strip() for n in raw.split(",") if n.strip()]


def env_prefix(name: str) -> str:
    """Env variable prefix of a named provider (``llama-cpp`` → ``FABRIKANT_LLM_LLAMA_CPP_``).

    The name is normalized for the prefix, since env variables cannot carry hyphens as shell names."""
    return "FABRIKANT_LLM_" + re.sub(r"[^A-Z0-9]", "_", name.upper()) + "_"


def _provider_cfg(name: str) -> dict | None:
    """Config of a named provider from FABRIKANT_LLM_<NAME>_{URL,MODEL,KEY}."""
    prefix = env_prefix(name)
    url = _env(prefix + "URL")
    cli = _env(prefix + "CLI")
    model = _env(prefix + "MODEL")
    if not model or (not url and cli not in llm_cli.CLIS):
        return None
    if cli:
        return {"name": name, "url": "", "cli": cli, "model": model, "key": ""}
    return {"name": name, "url": url, "model": model, "key": _env(prefix + "KEY")}


def _legacy_provider() -> dict | None:
    """Legacy FABRIKANT_LLM_URL/MODEL/KEY → Provider 'default'."""
    url = _env("FABRIKANT_LLM_URL")
    model = _env("FABRIKANT_LLM_MODEL")
    if not url or not model:
        return None
    return {"name": "default", "url": url, "model": model, "key": _env("FABRIKANT_LLM_KEY")}


def env_providers() -> list[dict]:
    """Env-configured providers (named first, then legacy 'default'); read-only."""
    out: list[dict] = []
    seen: set[str] = set()
    for name in _named_providers():
        cfg = _provider_cfg(name)
        if cfg and cfg["name"] not in seen:
            out.append(cfg)
            seen.add(cfg["name"])
    legacy = _legacy_provider()
    if legacy and legacy["name"] not in seen:
        out.append(legacy)
    return out


def list_providers() -> list[dict]:
    """All providers: env providers plus UI connections (ADR 0052; same name → the UI one replaces the env one)."""
    merged = {p["name"]: p for p in env_providers()}
    try:
        for c in connections.db_connections(connections.ConnectionKind.LLM):
            merged[c.name] = c.as_llm_provider()
    except Exception:  # DB not available → env providers remain usable
        log.warning(t("llm.ui_connections_unreadable_env_providers"), exc_info=True)
    return list(merged.values())


def get_provider(name: str) -> dict | None:
    for p in list_providers():
        if p["name"] == name:
            return p
    return None


def _explicit_only_names() -> set[str]:
    """Providers that become active only when chosen: the built-in opencode connection(s).

    The built-in connection sends prompts to opencode.ai's free models. It exists for agent steps, so
    neither being the only LLM connection nor its ``is_default`` flag (agent-step selection) may make it
    the chat/``llm`` provider; ``POST /api/llm`` (persisted) or an ``llm`` step's ``provider:`` does."""
    try:
        return {
            c.name
            for c in connections.db_connections(connections.ConnectionKind.LLM)
            if c.driver == connections.DRIVER_OPENCODE
        }
    except Exception:  # DB not available → only env providers are listed anyway
        return set()


def default_name() -> str | None:
    """Fallback active: UI connection marked as default, otherwise first provider, otherwise None.

    Never the built-in opencode connection (:func:`_explicit_only_names`)."""
    explicit_only = _explicit_only_names()
    providers = [p for p in list_providers() if p["name"] not in explicit_only]
    try:
        flagged = connections.default_connection(connections.ConnectionKind.LLM)
    except Exception:
        flagged = None
    if flagged and any(p["name"] == flagged.name for p in providers):
        return flagged.name
    return providers[0]["name"] if providers else None


def _import_legacy(path: Path) -> None:
    """Import the legacy two-line file (provider, model; a pre-amendment file has the name only).
    An existing store choice wins (``if_absent``); an empty or unreadable file is skipped."""
    try:
        lines = path.read_text().splitlines()
    except (OSError, UnicodeDecodeError):
        return
    name = lines[0].strip() if lines else ""
    model = lines[1].strip() if len(lines) > 1 else ""
    if name:
        STORE.active_llm_put(ActiveLlm(name, model), if_absent=True)


def _read_persisted() -> tuple[str, str]:
    """Persisted active choice → ``(name, model)``; ``("", "")`` if none or the store is unavailable
    (the configured default applies then, as for an unreachable connections table)."""
    try:
        import_legacy_files(_imported, _import_lock, ((_ACTIVE_FILE, _import_legacy),))
        choice = STORE.active_llm()
    except RunStoreError:
        log.warning("active LLM choice unreadable; using the default provider", exc_info=True)
        return ("", "")
    return (choice.provider, choice.model) if choice else ("", "")


def _cache(choice: tuple[str, str]) -> tuple[str, str]:
    global _active_cache, _active_cache_at
    _active_cache, _active_cache_at = choice, time.monotonic()
    return choice


def _resolve_active() -> tuple[str | None, str]:
    """Active ``(name, model)``: fresh cache → persisted → default. The caller holds ``_guard``."""
    fresh = time.monotonic() - _active_cache_at < ACTIVE_CACHE_TTL_S
    if _active_cache and fresh and get_provider(_active_cache[0]):
        return _active_cache
    name, model = _read_persisted()
    if name and get_provider(name):
        return _cache((name, model))
    return _cache((default_name() or "", ""))


def active_name() -> str | None:
    """Name of the active provider (cache → persisted → default)."""
    with _guard:
        name, _ = _resolve_active()
        return name or None


def active_model() -> str:
    """The active model (``""`` = the provider's own default model). Persisted with the provider
    since the multi-model amendment (ADR 0052, 2026-12-09); one persisted active choice."""
    with _guard:
        _, model = _resolve_active()
        return model


def set_active(name: str, model: str = "") -> str:
    """Set and persist the active provider (and optionally its model). Raises ValueError for an
    unknown name or a model id with control characters. A model outside the provider's list is accepted — the list drives the picker,
    it is not a gate (ADR 0052 amendment)."""
    model = model.strip()
    if model and not connections.valid_model_id(model):
        raise ValueError(t("llm.model_invalid", model=model))
    with _guard:
        if not get_provider(name):
            known = ", ".join(p["name"] for p in list_providers()) or t("llm.none")
            raise ValueError(t("llm.llm_provider_unknown_available", name=name, known=known))
        STORE.active_llm_put(ActiveLlm(name, model))
        _cache((name, model))
        return name


def active_provider() -> dict | None:
    """Config of the active provider with its own default model (None = no LLM configured).

    Used by ``llm`` steps without ``provider:``: the model picked in the chat does not apply to them,
    so a chat choice cannot silently retarget loop runs (a step overrides via ``model:``)."""
    with _guard:
        name, _ = _resolve_active()
    return get_provider(name) if name else None


def active_chat_provider() -> dict | None:
    """Config of the active provider for the chat: the persisted active model (the chat's model
    picker, ADR 0052 amendment) overrides the provider's default model (``""`` → the default)."""
    with _guard:
        name, model = _resolve_active()
    if not name:
        return None
    prov = get_provider(name)
    if prov is not None and model and model != prov.get("model"):
        prov = {**prov, "model": model}
    return prov


def reset_cache() -> None:
    """Clear the in-memory cache (tests / after env change)."""
    global _active_cache, _active_cache_at
    with _guard:
        _active_cache, _active_cache_at = None, 0.0


def _is_opencode(url: str) -> bool:
    """True if ``url`` points at an opencode.ai host (or a subdomain of it).

    Matches on the hostname, not a substring of the URL, so a proxy path or
    query naming opencode.ai or a look-alike host (``opencode.ai.example``)
    does not receive the session header.
    """
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    return host == _OPENCODE_HOST or host.endswith("." + _OPENCODE_HOST)


def complete(
    prov: dict,
    system: str,
    user: str,
    *,
    model: str = "",
    temperature: float = 0.2,
    max_tokens: int = 2000,
    timeout: int = 180,
    cancel_event: threading.Event | None = None,
    session_id: str | None = None,
    mcp: llm_cli.McpAccess | None = None,
    chat_sandbox: bool = False,
    history: Sequence[dict] = (),
) -> dict:
    """One chat-completion call against ``prov`` (HTTP or CLI).

    → ``{"text": str | None, "reasoning": str | None, "finish_reason": str,
    "usage": {prompt_tokens, completion_tokens, total_tokens, cache_read_tokens,
    cache_write_tokens}}``. ``text`` is the answer without thinking output;
    ``reasoning`` holds ``reasoning_content``/``reasoning`` and
    ``<think>``/``<thinking>`` segments (None if absent). ``text`` None/empty =
    empty answer (caller decides). Transport errors raise. CLI providers ignore
    ``temperature``/``max_tokens``; ``cancel_event`` kills the CLI there.
    ``session_id`` is sent as a stable ``x-opencode-session`` header for
    opencode.ai endpoints (required by OpenCode Go for routing and prompt
    caching); without it a fresh ID is generated per call.
    ``mcp``: a CLI provider gets the chat copilot's MCP endpoint (ADR 0078, "Chat copilot") and runs only in
    the sandbox, behind the chat egress proxy. ``chat_sandbox``: the same sandbox without tools (a chat request
    without a login). ``history``: earlier messages of the conversation, sent before ``user`` (HTTP providers only;
    a CLI takes them as part of its prompt).
    """
    model = model or prov["model"]
    if prov.get("cli"):
        extra: dict[str, Any] = {"mcp": mcp} if mcp is not None else {}
        if chat_sandbox:
            extra["chat"] = True
        text, tokens = llm_cli.complete(prov["cli"], model, system, user, timeout, cancel_event, **extra)
        answer, reasoning = _split_reasoning(text, None)
        return {
            "text": answer,
            "reasoning": reasoning,
            "finish_reason": "stop",
            "usage": TokenCounts.from_poll(tokens).usage_fields(),
        }
    payload = {
        "model": model,
        "messages": [{"role": "system", "content": system}, *history, {"role": "user", "content": user}],
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    data = _post(prov, payload, timeout=timeout, session_id=session_id)
    choice = (data.get("choices") or [{}])[0]
    message = choice.get("message") or {}
    answer, reasoning = _split_reasoning(
        message.get("content"), message.get("reasoning_content") or message.get("reasoning")
    )
    return {
        "text": answer,
        "reasoning": reasoning,
        "finish_reason": choice.get("finish_reason", "?"),
        "usage": _usage(data.get("usage")),
    }


def _post(prov: dict, payload: dict, *, timeout: float, session_id: str | None = None) -> dict:
    """POST one chat-completion ``payload`` to an HTTP provider → the decoded JSON answer (transport errors raise)."""
    headers = {"Content-Type": "application/json", "User-Agent": _USER_AGENT}
    if prov.get("key"):
        headers["Authorization"] = f"Bearer {prov['key']}"
    if _is_opencode(prov["url"]):
        headers[_OPENCODE_SESSION_HEADER] = session_id or str(uuid.uuid4())
    req = urllib.request.Request(prov["url"], data=json.dumps(payload).encode(), headers=headers, method="POST")
    with httpsafe.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def chat_turn(
    prov: dict,
    messages: list[dict],
    *,
    tools: list[dict] | None = None,
    tool_choice: str | None = None,
    model: str = "",
    temperature: float = 0.2,
    max_tokens: int = 2000,
    timeout: float = 180,
    session_id: str | None = None,
) -> dict:
    """One completion of a conversation on an HTTP provider, with OpenAI function calling (the chat copilot's
    tool loop, ADR 0078 "Chat copilot").

    ``tools``: ``[{"type": "function", "function": {name, description, parameters}}]``; ``tool_choice``:
    ``"none"`` asks for an answer without calls. → ``{"message": <assistant message as sent back in the next
    turn>, "text", "reasoning", "tool_calls": [...], "finish_reason", "usage"}``."""
    if prov.get("cli"):
        raise ValueError(t("llm.chat_turn_http_only", name=prov.get("name", "?")))
    payload: dict[str, Any] = {
        "model": model or prov["model"],
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    if tools:
        payload["tools"] = tools
        if tool_choice:
            payload["tool_choice"] = tool_choice
    data = _post(prov, payload, timeout=timeout, session_id=session_id)
    choice = (data.get("choices") or [{}])[0]
    message = choice.get("message") or {}
    calls = [c for c in message.get("tool_calls") or [] if isinstance(c, dict)]
    answer, reasoning = _split_reasoning(
        message.get("content"), message.get("reasoning_content") or message.get("reasoning")
    )
    sent_back: dict[str, Any] = {"role": "assistant", "content": message.get("content") or ""}
    if calls:
        sent_back["tool_calls"] = calls
    return {
        "message": sent_back,
        "text": answer,
        "reasoning": reasoning,
        "tool_calls": calls,
        "finish_reason": choice.get("finish_reason", "?"),
        "usage": _usage(data.get("usage")),
    }


_REASONING_BLOCK_RE = re.compile(r"<think(?:ing)?>.*?</think(?:ing)?>", re.S | re.I)
_REASONING_OPEN_RE = re.compile(r"<think(?:ing)?>.*\Z", re.S | re.I)


def _split_reasoning(content: object, reasoning: object) -> tuple[str | None, str | None]:
    """Split an answer into user-visible text and thinking output.

    Reasoning-capable endpoints expose ``reasoning_content``/``reasoning`` and
    some models also leak ``<think>…</think>`` blocks into ``content``. Both are
    removed from the answer; open (truncated) thinking blocks are dropped to the
    end. Returns ``(answer, reasoning)``; empty values become None."""
    text = content if isinstance(content, str) else ("" if content is None else str(content))
    parts = [reasoning] if isinstance(reasoning, str) and reasoning else []
    parts += _REASONING_BLOCK_RE.findall(text)
    text = _REASONING_BLOCK_RE.sub("", text)
    if open_block := _REASONING_OPEN_RE.search(text):
        parts.append(open_block.group(0))
        text = text[: open_block.start()]
    answer = text.strip() or None
    return answer, "\n".join(parts) or None


def _usage(u: object) -> dict[str, int]:
    """OpenAI usage block → step usage token fields; malformed → zeros (third-party APIs
    must not turn a successful call into a failure).

    Cache reads are in ``prompt_tokens_details.cached_tokens``, cache writes — where the provider
    reports them (e.g. OpenRouter) — in ``prompt_tokens_details.cache_write_tokens``; both are
    included in ``prompt_tokens``."""

    if not isinstance(u, Mapping):
        return TokenCounts().usage_fields()
    raw_details = u.get("prompt_tokens_details")
    details: Mapping = raw_details if isinstance(raw_details, Mapping) else {}
    fields = TokenCounts(
        _token_count(u.get("prompt_tokens")),
        _token_count(u.get("completion_tokens")),
        _token_count(details.get("cached_tokens")),
        _token_count(details.get("cache_write_tokens")),
    ).usage_fields()
    # A reported total_tokens takes precedence (some providers count e.g. reasoning separately).
    fields["total_tokens"] = _token_count(u.get("total_tokens"))
    return fields


def _token_count(v: Any) -> int:
    """One usage field → int; malformed (``"n/a"``, ``inf``, ``nan``, list …) → 0.

    Per field, so a broken field does not zero the valid ones. Via
    ``float`` so ``5.5`` and ``"5.5"`` count the same (truncated → 5)."""
    try:
        return int(float(v or 0))
    except (TypeError, ValueError, OverflowError):
        return 0
