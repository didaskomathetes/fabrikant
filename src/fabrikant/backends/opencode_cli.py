"""opencode as a one-shot CLI in the agent sandbox (ADR 0054): `opencode run --standalone`.

With `FABRIKANT_SANDBOX=1` the opencode adapter does not talk to a shared `opencode serve` on the host
but starts its own opencode instance per session in the hardened container (mechanics:
:class:`OneShotCliBackend`). The container is the boundary: no host mount, network only via the
egress proxy (ADR 0051), env only from the allowlist (ADR 0050).

Configuration: the model is called `<LLM connection>/<model>` (ADR 0052, e.g.
`llama-cpp/Qwen3.8-27B-GGUF`). A minimal opencode config is built from the connection
(:class:`OpenCodeConfig`): an OpenAI-compatible provider (endpoint without `/chat/completions`
as `baseURL`, `apiKey` only if the connection has a secret) plus the step's permission rules.
It goes into the container as `OPENCODE_CONFIG_CONTENT` — as `-e KEY` without a value in argv.
The endpoint host must be on the egress allowlist. While a memory gateway session is active
(ADR 0095, #670), the config also registers the gateway as a remote MCP server with the
opaque session id header — never the gateway credential or run token.

Usage, cost and billing: token counts (input, output, cache read/write) are recorded for every
run, whatever the billing. A `cost` is taken over only as far as the CLI reports one: opencode
prefers the cost the endpoint reports and otherwise prices from its model catalog; for a model it
has no price for (every custom-configured model) or a request the endpoint charged nothing for (Go
within the plan limits) it reports `cost: 0`. For that case fabrikant prices the tokens itself
from the connection's model entry (:meth:`connections.ModelSpec.list_price`: `input`/`output`/
`cache_read`/`cache_write`, USD per 1M tokens) — the API list-price equivalent, which is what
`cost_usd` means for `subscription` billing (issue #289). Without a price on the entry the agent
step records the cost as unknown (`cost_usd` NULL), never as a fake `0`. fabrikant injects no
prices into the opencode config (a reported `0` from the endpoint would override them). The billing kind
(:func:`connection_billing`) follows the connection: opencode Go endpoint (`/inference/go`) →
`subscription`, a secret → `api`; a built-in `opencode` connection whose env declares the opencode
account subscription → `subscription`, else `unknown`.

Isolation on top of the sandbox: no project config from the (untrusted) repo, no
Claude Code import or skills, no model-catalog download, no auto-update, no sharing. The
sandbox's empty HOME also closes opencode's skill search paths (the built-in `skill` tool
itself survives deny-all permissions and can still load its bundled skill, #373).
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from .. import connections, egress, llm, sandbox
from ..billing import Billing
from ..execution.registry import KUBERNETES_RUNTIME, configured_runtime, create_runtime, runtime_for
from ..i18n import t as _t
from ..memory import gateway, run_proposals
from ..sandbox import SandboxError
from ..tokens import TokenCounts
from ._oneshot import SILENT_TOOL_STALE_FLOOR_S, OneShotCliBackend
from .opencode import opencode_tokens, tool_calls_from_parts

log = logging.getLogger("fabrikant.backends.opencode_cli")

CONFIG_CONTENT_VAR = "OPENCODE_CONFIG_CONTENT"
# opencode switches in the sandbox: take nothing from the repo or HOME, download nothing.
ISOLATION_ENV = {
    "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
    "OPENCODE_DISABLE_CLAUDE_CODE": "1",
    # Explicit as well: opencode 2.2.5 reads the separate flag in older/other paths (claude skills off anyway).
    "OPENCODE_DISABLE_CLAUDE_CODE_SKILLS": "1",
    "OPENCODE_DISABLE_MODELS_FETCH": "1",
    "OPENCODE_DISABLE_AUTOUPDATE": "1",
}
OPENAI_COMPATIBLE_PACKAGE = "@ai-sdk/openai-compatible"
CHAT_COMPLETIONS_SUFFIX = "/chat/completions"
# Suffix of the env variable declaring the connection's opencode account subscription (Go):
# FABRIKANT_LLM_<NAME>_SUBSCRIPTION (prefix from `llm.env_prefix`). The sandbox container has
# no opencode login of its own, so the operator declares the account here.
SUBSCRIPTION_SUFFIX = "SUBSCRIPTION"
# opencode Go provider endpoint (https://opencode.ai/inference/go/...): the run consumes
# the Go subscription instead of an API key's pay-as-you-go balance.
OPENCODE_GO_PATH = "/inference/go"
# Without step rules: the container is the boundary — the agent may edit and use the shell.
DEFAULT_PERMISSIONS: dict[str, dict[str, str]] = {"edit": {"*": "allow"}, "bash": {"*": "allow"}}
# opencode 2.x: the base policy allows EVERYTHING (`*`/`*` allow) and config rules are appended
# afterwards (last match wins). So if the step names rules, all built-in permissions must be set to
# `*` deny, otherwise unnamed ones stay open (e.g. `bash` with only `edit` rules) and the agent
# bypasses the restriction through the shell.
BUILTIN_PERMISSIONS: tuple[str, ...] = ("edit", "bash", "read", "webfetch")
_FAILURE_TEXT_MAX = 300
WILDCARD, DENY = "*", "deny"


# opencode's built-in provider (the `opencode` connection driver): a bare model name means `opencode/<model>`.
OPENCODE_BUILTIN_PROVIDER = "opencode"
#: The built-in provider's API host (free models route through opencode.ai): it has no endpoint of its own, so
#: this is the host the egress refusal hint (``403 Filtered``) names for it.
OPENCODE_BUILTIN_HOST = egress.OPENCODE_API_HOST
# Provider ids opencode 2.x carries built-in. A connection whose name is one of these would shadow the
# built-in provider in the generated config and route through the wrong endpoint (issue #405), so it is
# registered under a safe internal name instead (ADR 0052 amendment, decision 3).
OPENCODE_BUILTIN_PROVIDER_IDS = frozenset({OPENCODE_BUILTIN_PROVIDER, "opencode-go"})
PROVIDER_ALIAS_SUFFIX = "-fabrikant"


def safe_provider_name(name: str) -> str:
    """Connection name → the opencode provider id used in the generated config.

    A name that collides with an opencode built-in provider id (``opencode``, ``opencode-go``) gets a
    deterministic suffix, so the config registers the connection under a safe internal name instead of
    shadowing the built-in. The connection name in the spec and the UI stays as the administrator chose
    it; :func:`OpenCodeConfig.from_connection` logs the mapping for debugging."""
    return f"{name}{PROVIDER_ALIAS_SUFFIX}" if name in OPENCODE_BUILTIN_PROVIDER_IDS else name


def opencode_model_ref(model: str) -> str:
    """Model of an opencode provider → `provider/model`; a bare name is a model of the built-in provider.

    The one reading of a built-in connection's model, on the agent path (:class:`OpenCodeConfig`) and on the
    chat path (``llm_cli``): `deepseek-v4.1-flash-free` → `opencode/deepseek-v4.1-flash-free`, while
    `anthropic/claude-sonnet-5-5` stays as it is (another provider of the opencode login)."""
    model = model.strip()
    return model if "/" in model else f"{OPENCODE_BUILTIN_PROVIDER}/{model}"


def provider_base_url(endpoint: str) -> str:
    """Endpoint of an `http` LLM connection → `baseURL` for opencode (without `/chat/completions`)."""
    url = endpoint.strip().rstrip("/")
    return url[: -len(CHAT_COMPLETIONS_SUFFIX)] if url.endswith(CHAT_COMPLETIONS_SUFFIX) else url


def endpoint_host(endpoint: str) -> str:
    """Hostname of the endpoint (for egress-allowlist hints)."""
    return urlsplit(endpoint).hostname or ""


def _host_allowed(host: str) -> bool:
    """Is the endpoint host on the egress allowlist (ADR 0051, :func:`fabrikant.egress.host_allowed`)? Reads the
    one value the configured runtime's proxy renders its filter from (amendment 2026-12-10): on Kubernetes the
    steps chart's ConfigMap, elsewhere this process's env.

    Raises:
        SandboxError: the runtime's value cannot be read (the caller fails closed, like the proxy)."""
    return egress.host_allowed(host, create_runtime().egress_allowlist_env())


def _check_endpoint_host(host: str) -> None:
    """Pre-flight of an http connection's endpoint host against the installation's one allowlist value
    (:func:`_host_allowed`), so an off-list host fails when the connection is resolved, not in the session.

    Raises:
        connections.InvalidConnection: the host is not on the list, or the list cannot be read (fail-closed);
            the message names the setting that controls the list in the configured runtime."""
    setting, apply = egress.allowlist_setting(kubernetes=configured_runtime() == KUBERNETES_RUNTIME)
    try:
        allowed = _host_allowed(host)
    except SandboxError as e:
        raise connections.InvalidConnection(
            f"opencode (sandbox): cannot check endpoint host '{host}' against the egress allowlist (ADR 0051): {e}"
        ) from e
    if not allowed:
        raise connections.InvalidConnection(
            f"opencode (sandbox): endpoint host '{host}' is not on the egress allowlist (ADR 0051) — "
            f"add the host to {setting}, then {apply}"
        )


def permission_rules(rules: list | None) -> dict[str, dict[str, str]]:
    """Step `permissions` (1.x rules `{permission, pattern, action}`) → opencode config
    `{permission: {pattern: action}}`. Without rules: :data:`DEFAULT_PERMISSIONS`.

    Restrictive: opencode 2.x allows everything by base policy (`*`/`*` allow, last match
    wins) — so if the step names rules, all built-in permissions
    (:data:`BUILTIN_PERMISSIONS`) are set to `*` deny first, then the step rules on top (unless
    the step sets `*` itself). Otherwise unnamed ones would stay open — `edit: review.json allow`
    would also grant `bash` (and with it every other file)."""
    if not rules:
        return {k: dict(v) for k, v in DEFAULT_PERMISSIONS.items()}
    out: dict[str, dict[str, str]] = {perm: {WILDCARD: DENY} for perm in BUILTIN_PERMISSIONS}
    for rule in rules:
        if not isinstance(rule, dict) or not rule.get("permission") or not rule.get("action"):
            raise ValueError(_t("backends.opencode_cli.permission_rule_needs_permission_action", rule=rule))
        out.setdefault(str(rule["permission"]), {})[str(rule.get("pattern") or "*")] = str(rule["action"])
    return out


def opencode_account_subscription(connection_name: str) -> bool:
    """Does the connection's env declare an opencode account subscription (Go)?

    `FABRIKANT_LLM_<NAME>_SUBSCRIPTION` (any non-empty value) marks the built-in `opencode`
    provider connection's account: the sandbox container has no opencode login of its own, so
    the operator declares the account here — runs on the connection consume the subscription."""
    var = llm.env_prefix(connection_name) + SUBSCRIPTION_SUFFIX
    return bool(os.environ.get(var, "").strip())


def _is_opencode_go_endpoint(endpoint: str) -> bool:
    """Is the endpoint the opencode Go provider (:data:`OPENCODE_GO_PATH`, with or without a
    trailing slash, or below it)? Matched on the URL path segments — not a substring of the
    whole URL — so a query naming the path or a look-alike path does not count."""
    path = urlsplit(endpoint).path.rstrip("/")
    return path == OPENCODE_GO_PATH or path.startswith(OPENCODE_GO_PATH + "/")


def connection_billing(conn: connections.Connection) -> Billing:
    """Billing kind of an LLM connection for the opencode sandbox backend.

    Built-in `opencode` provider connection: ``subscription`` when the env declares the
    opencode account subscription (:func:`opencode_account_subscription`), else ``unknown`` —
    the sandbox has no opencode login of its own. http connection: opencode Go endpoint
    (:func:`_is_opencode_go_endpoint`) → ``subscription`` (the run consumes the Go plan);
    otherwise a connection secret → ``api`` (pay-as-you-go key); else ``unknown`` (local
    model). A Go key on a pay-as-you-go URL is still API billing — the endpoint decides."""
    if conn.driver == connections.DRIVER_OPENCODE:
        return Billing.SUBSCRIPTION if opencode_account_subscription(conn.name) else Billing.UNKNOWN
    if conn.driver != connections.DRIVER_HTTP or not conn.endpoint:
        return Billing.UNKNOWN
    if _is_opencode_go_endpoint(conn.endpoint):
        return Billing.SUBSCRIPTION
    return Billing.API if conn.secret else Billing.UNKNOWN


@dataclass(frozen=True)
class ModelTarget:
    """A step's `<connection>/<model>` reference, resolved once (ADR 0052).

    ``model`` may be empty (the connection's model applies); ``connection`` is None when no LLM
    connection of that name is visible. Shared by the config (:meth:`OpenCodeConfig.for_target`)
    and the billing kind (:meth:`billing`), so both read the same connection."""

    name: str
    model: str
    connection: connections.Connection | None

    @classmethod
    def resolve(cls, model_ref: str) -> ModelTarget:
        name, _, model = model_ref.strip().partition("/")
        return cls(name, model, connections.resolve_connection(name, connections.ConnectionKind.LLM))

    def billing(self) -> Billing:
        """Billing kind of the connection (:func:`connection_billing`); unknown connection → ``unknown``."""
        return connection_billing(self.connection) if self.connection is not None else Billing.UNKNOWN

    def list_price(self, tokens: TokenCounts) -> float | None:
        """List-price equivalent of ``tokens`` from the connection's entry for the model
        (:meth:`connections.ModelSpec.list_price`); no connection, entry or price → None."""
        spec = self.connection.model_spec(self.model) if self.connection is not None else None
        return spec.list_price(tokens) if spec is not None else None


def memory_mcp_config() -> dict[str, dict[str, object]]:
    """The memory gateway as an opencode remote MCP server for the current session, or ``{}``.

    Only the opaque session id goes into the header; the gateway credential and the run token never do.
    Without an active gateway session (reading not allowed), a configured service URL or a resolvable
    gateway address there is no entry: the step runs without memory."""
    session_id = gateway.current_session_id()
    url = gateway.mcp_url()
    if not session_id or not url:
        return {}
    resolve = getattr(runtime_for(sandbox.sandbox_enabled()), "sandbox_url", None)
    if callable(resolve):
        try:
            url = str(resolve(url))
        except SandboxError as e:
            log.warning(_t("backends.opencode_cli.memory_gateway_unavailable", error=e))
            return {}
        if not url:
            return {}
    return {
        gateway.MCP_SERVER_NAME: {
            "type": "remote",
            "url": url,
            "headers": {gateway.SESSION_HEADER: session_id},
        }
    }


@dataclass(frozen=True)
class OpenCodeConfig:
    """Minimal opencode config for a run: one provider from an LLM connection + permissions."""

    provider: str
    model: str
    base_url: str = ""
    api_key: str = field(default="", repr=False)
    permissions: dict[str, dict[str, str]] = field(default_factory=dict)
    builtin: bool = False  # opencode's built-in provider (free models): no custom provider block

    @classmethod
    def from_connection(cls, model_ref: str, permissions: list | None = None) -> OpenCodeConfig:
        """`<connection>/<model>` → config (:meth:`for_target`)."""
        return cls.for_target(ModelTarget.resolve(model_ref), permissions)

    @classmethod
    def for_target(cls, target: ModelTarget, permissions: list | None = None) -> OpenCodeConfig:
        """Resolved `<connection>/<model>` → config. If the model is missing, the connection's model applies.
        Raises :class:`connections.InvalidConnection` for an unknown/unsuitable connection."""
        name, model, conn = target.name, target.model, target.connection
        if conn is None:
            raise connections.InvalidConnection(
                f"opencode (Sandbox): LLM connection '{name}' unknown — specify the model as <connection>/<model>. "
                f"{_t('connections.llm_connection_not_visible')}"
            )
        if conn.driver == connections.DRIVER_OPENCODE:
            # Built-in opencode provider (free models): opencode routes internally with
            # `apiKey: "public"` — no custom provider block, no endpoint, no egress host check.
            # The model reads as in the chat (`opencode_model_ref`): bare → `opencode/<model>`,
            # never `opencode/<provider>/<model>`.
            provider, _, builtin_model = opencode_model_ref(model or conn.model).partition("/")
            return cls(
                provider=provider,
                model=builtin_model,
                permissions=permission_rules(permissions),
                builtin=True,
            )
        if conn.driver != connections.DRIVER_HTTP or not conn.endpoint:
            raise connections.InvalidConnection(
                f"opencode (sandbox): connection '{name}' is not an OpenAI-compatible http endpoint ({conn.driver})"
            )
        if conn.secret_unreadable:
            raise connections.UndecryptableSecret(f"Connection '{name}': secret cannot be decrypted — enter it again")
        host = endpoint_host(conn.endpoint)
        if host:
            _check_endpoint_host(host)
        # Collision-safe provider id (ADR 0052 amendment): a connection named like an opencode
        # built-in provider would shadow it; register under a safe internal name and log the mapping.
        provider = safe_provider_name(name)
        if provider != name:
            log.info(_t("backends.opencode_cli.provider_aliased", name=name, provider=provider))
        return cls(
            provider=provider,
            model=model or conn.model,
            base_url=provider_base_url(conn.endpoint),
            api_key=conn.secret,
            permissions=permission_rules(permissions),
        )

    @property
    def model_ref(self) -> str:
        return f"{self.provider}/{self.model}"

    def content(self) -> str:
        """JSON for `OPENCODE_CONFIG_CONTENT`."""
        mcp = memory_mcp_config()
        if self.builtin:
            # Built-in opencode provider: no custom provider block — opencode routes the
            # `opencode/<model>` reference internally (free models use `apiKey: "public"`).
            data: dict[str, object] = {
                "model": self.model_ref,
                "permission": self.permissions,
                "autoupdate": False,
                "share": "disabled",
            }
            if mcp:
                data["mcp"] = mcp
            return json.dumps(data)
        options = {"baseURL": self.base_url} | ({"apiKey": self.api_key} if self.api_key else {})
        provider = {
            "npm": OPENAI_COMPATIBLE_PACKAGE,
            "name": self.provider,
            "options": options,
            "models": {self.model: {"name": self.model, "tool_call": True}},
        }
        data = {
            "provider": {self.provider: provider},
            "model": self.model_ref,
            "permission": self.permissions,
            "autoupdate": False,
            "share": "disabled",
        }
        if mcp:
            data["mcp"] = mcp
        return json.dumps(data)


def parse_events(out: str) -> tuple[str, dict[str, int], float, list[str], str, list[dict]]:
    """JSONL from `opencode run --format json` → (text, tokens, cost, tools, error, step_finishes).

    Text = all `text` parts in order; tokens/cost summed over `step_finish`
    (cache tokens count as input, reasoning as output); error = the last `error` message;
    step_finishes = one entry per model call with its own token counts (context size per
    call — the sum alone double-counts the cache)."""
    texts: list[str] = []
    tools: list[str] = []
    tokens = TokenCounts()
    cost = 0.0
    error = ""
    step_finishes: list[dict] = []
    for line in out.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        raw_part = event.get("part")
        part: dict = raw_part if isinstance(raw_part, dict) else {}
        if event.get("type") == "error":
            err = event.get("error")
            if isinstance(err, dict):
                # 2.2.5: `message` sits directly in the error object; older builds: `data.message`.
                error = str((err.get("data") or {}).get("message") or err.get("message") or err.get("name") or err)
            else:
                error = str(err)
        elif part.get("type") == "text" and part.get("text"):
            texts.append(str(part["text"]))
        elif part.get("type") == "tool" and part.get("tool"):
            tools.append(str(part["tool"]))
        elif part.get("type") == "step-finish":
            tokens += opencode_tokens(part.get("tokens"))
            cost += float(part.get("cost") or 0)
            step_finishes.append({"tokens": opencode_tokens(part.get("tokens")).as_poll()})
    return "\n".join(texts).strip(), tokens.as_poll(), cost, tools, error, step_finishes


def parse_tool_calls(out: str) -> list[dict]:
    """Tool parts of the JSONL → `{tool, status, input, output_chars, ts}` per call, in order.

    Parallel to the `tools` list of :func:`parse_events` (same length, same order);
    :func:`tool_call_from_part` caps the arguments."""
    parts: list[dict] = []
    for line in out.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        raw_part = event.get("part") if isinstance(event, dict) else None
        if isinstance(raw_part, dict) and raw_part.get("type") == "tool" and raw_part.get("tool"):
            parts.append(raw_part)
    return tool_calls_from_parts(parts)


class OpenCodeCliBackend(OneShotCliBackend):
    """Agent adapter: `opencode run --standalone` as a one-shot in the sandbox container."""

    name = "opencode"
    # Silent while a tool runs (and until the first token of a slow local model):
    # never stale below this floor.
    _stale_after_min = SILENT_TOOL_STALE_FLOOR_S

    def __init__(self, endpoint: str = "", model: str = "", stale_after: int = 900, variant: str | None = None):
        super().__init__(endpoint, model.strip(), stale_after)
        self.variant = (variant or "").strip()
        self._config: OpenCodeConfig | None = None
        self._target: ModelTarget | None = None

    @classmethod
    def create(cls, step: dict, endpoint: str, model: str, stale_after: int) -> OpenCodeCliBackend:
        return cls(endpoint, model, stale_after=stale_after, variant=str(step.get("variant") or "") or None)

    def create_task(self, workdir: str, title: str, permissions: list | None = None) -> str:
        # Config per task: connection + the step's permission rules (fail early, before the container).
        self._config = OpenCodeConfig.for_target(self._resolved_target(), permissions)
        return super().create_task(workdir, title, permissions)

    def _resolved_target(self) -> ModelTarget:
        """The step's `<connection>/<model>`, resolved once per backend (one step) — the billing kind and
        the config read the same connection."""
        if self._target is None:
            self._target = ModelTarget.resolve(self.model)
        return self._target

    def session_prompt(self, prompt: str) -> str:
        """The step's prompt plus the memory read tools, if this session has them; the agent step sends and logs it."""
        # Same condition as the config's MCP entry: the prompt names the read tools only when they are registered.
        return prompt + run_proposals.read_tools_note() if memory_mcp_config() else prompt

    # ------------------------------------------------------------------ Hooks
    def _cli(self) -> str:
        return "opencode"

    def billing(self) -> Billing:
        """Billing kind from the LLM connection (:func:`connection_billing`); a step's
        ``billing:`` takes precedence (``steps.agent``). Unknown connection → ``unknown``."""
        return self._resolved_target().billing()

    # Staleness: byte-level via the base class (ADR 0081, #466) — a slow local model that
    # keeps printing is never stale; a silent session fails retryable. A step that wants
    # no staleness check sets `stale_after: 0`. The effective window is floored
    # (`_stale_after_min`): a long silent tool execution or slow first token must not be
    # killed/restarted into the same silent step — set `stale_after` above the longest
    # expected silent tool to extend it further.

    def _egress_host(self) -> str:
        # The refused connection's host, for the egress refusal hint: the http connection's endpoint host, or
        # opencode.ai for the built-in provider (which has no endpoint of its own).
        if self._config is None:
            return ""
        if self._config.builtin:
            return OPENCODE_BUILTIN_HOST
        return endpoint_host(self._config.base_url)

    def _env(self) -> dict:
        if self._config is None:
            raise RuntimeError("opencode: call create_task before send_prompt")
        return {CONFIG_CONTENT_VAR: self._config.content(), **ISOLATION_ENV}

    def _build_cmd(self) -> list[str]:
        model = self._config.model_ref if self._config else self.model
        if self.variant:
            model = f"{model}#{self.variant}"
        return ["opencode", "run", "--standalone", "--format", "json", "--model", model]

    def _cost(self, reported: float, tokens: dict[str, int]) -> float:
        """The run's cost: the CLI's when it reports one, else the list price from the connection's model
        entry (:meth:`ModelTarget.list_price`), else ``0`` (recorded as unknown by the agent step)."""
        if reported > 0:
            return reported
        return self._resolved_target().list_price(TokenCounts.from_poll(tokens)) or 0.0

    def _parse_partial(self, out: str, err: str) -> dict:
        """Live view: text parts, tool parts and per-`step-finish` token sums so far."""
        text, tokens, reported, tools, _error, step_finishes = parse_events(out)
        return {
            "text": text,
            "tokens": tokens,
            "cost": self._cost(reported, tokens),
            "tools": tools,
            "tool_calls": parse_tool_calls(out),
            "step_finishes": step_finishes,
            "model_calls": len(step_finishes),
        }

    def _parse(self, out: str, err: str, returncode: int) -> dict:
        text, tokens, reported, tools, error, step_finishes = parse_events(out)
        cost = self._cost(reported, tokens)
        base = {
            "tokens": tokens,
            "cost": cost,
            "tools": tools,
            "tool_calls": parse_tool_calls(out),
            "step_finishes": step_finishes,
            "model_calls": len(step_finishes),
        }
        if returncode == 0 and not error:
            return {**base, "status": "done", "text": text}
        reason = error or err.strip() or text or f"opencode: Exit {returncode}"
        res = {**base, "status": "failed", "text": reason[-_FAILURE_TEXT_MAX:]}
        if not error and text and not err.strip():
            # Exit ≠ 0, but the model delivered prose and the CLI reported no error event:
            # the session "failed" only by exit code — not a backend error (`model_output`
            # carries the prose; the agent step and pr_review restart such a session).
            res["model_output"] = text[-_FAILURE_TEXT_MAX:]
            res["prose_failure"] = True
        return res
