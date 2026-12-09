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
The endpoint host must be on the egress allowlist.

Cost and billing: a custom-configured model has no catalog entry, so opencode cannot price it
and reports `cost: 0` — `FABRIKANT_LLM_<NAME>_COST_JSON` (list prices in USD per 1M tokens,
:class:`ModelCost`) is carried into the model config — also for the built-in provider — so the
CLI prices the run. The billing kind (:func:`connection_billing`) follows the connection:
opencode Go endpoint (`/inference/go`) → `subscription`, a secret → `api`; a built-in
`opencode` connection whose env declares the opencode account subscription → `subscription`,
else `unknown`.

Isolation on top of the sandbox: no project config from the (untrusted) repo, no
Claude Code import, no model-catalog download, no auto-update, no sharing.
"""

from __future__ import annotations

import json
import math
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from .. import connections, egress, llm
from ..billing import Billing
from ..i18n import t as _t
from ..tokens import TokenCounts
from ._oneshot import OneShotCliBackend
from .opencode import opencode_tokens, tool_calls_from_parts

CONFIG_CONTENT_VAR = "OPENCODE_CONFIG_CONTENT"
# opencode switches in the sandbox: take nothing from the repo or HOME, download nothing.
ISOLATION_ENV = {
    "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
    "OPENCODE_DISABLE_CLAUDE_CODE": "1",
    "OPENCODE_DISABLE_MODELS_FETCH": "1",
    "OPENCODE_DISABLE_AUTOUPDATE": "1",
}
OPENAI_COMPATIBLE_PACKAGE = "@ai-sdk/openai-compatible"
CHAT_COMPLETIONS_SUFFIX = "/chat/completions"
# Suffix of the env variable with a connection's list prices (USD per 1M tokens, the unit of
# the models.dev/opencode `cost`): FABRIKANT_LLM_<NAME>_COST_JSON (prefix from `llm.env_prefix`).
COST_JSON_SUFFIX = "COST_JSON"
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
    """Is the endpoint host on the egress allowlist (ADR 0051)? Subdomains count.
    Broken allowlist → False (fail-closed; the egress start reports the cause)."""
    try:
        allowed = egress.load_allowlist()
    except RuntimeError:
        return False
    return any(host == h or host.endswith("." + h) for h in allowed)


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
            raise ValueError(f"opencode: Permission-Regel braucht permission + action: {rule!r}")
        out.setdefault(str(rule["permission"]), {})[str(rule.get("pattern") or "*")] = str(rule["action"])
    return out


@dataclass(frozen=True)
class ModelCost:
    """List prices (USD per 1M tokens, the unit of the models.dev/opencode `cost`) of a model,
    so the opencode CLI prices the run.

    A custom-configured model has no catalog entry, so opencode cannot price it and reports
    ``cost: 0``; the prices come from the connection's ``FABRIKANT_LLM_<NAME>_COST_JSON``
    (opencode model config ``cost``: ``input``/``output`` required, ``cache_read``/
    ``cache_write`` optional)."""

    input: float
    output: float
    cache_read: float | None = None
    cache_write: float | None = None

    @classmethod
    def from_mapping(cls, data: Mapping[str, object]) -> ModelCost:
        """Parse a cost object: ``input``/``output`` required, all prices finite numbers ≥ 0."""
        values: dict[str, float | None] = {}
        for key in ("input", "output", "cache_read", "cache_write"):
            if key not in data:
                if key in ("input", "output"):
                    raise ValueError(f"cost needs '{key}': {dict(data)!r}")
                values[key] = None
                continue
            value = data[key]
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
                raise ValueError(f"cost '{key}' must be a finite number >= 0 (is {value!r})")
            values[key] = float(value)
        cost_in, cost_out = values["input"], values["output"]
        assert cost_in is not None and cost_out is not None  # validated above (required keys)
        return cls(input=cost_in, output=cost_out, cache_read=values["cache_read"], cache_write=values["cache_write"])

    def to_config(self) -> dict[str, float]:
        """opencode model config ``cost`` (unset cache prices stay out)."""
        cost: dict[str, float] = {"input": self.input, "output": self.output}
        if self.cache_read is not None:
            cost["cache_read"] = self.cache_read
        if self.cache_write is not None:
            cost["cache_write"] = self.cache_write
        return cost


def model_cost(connection_name: str) -> ModelCost | None:
    """`FABRIKANT_LLM_<NAME>_COST_JSON` → list prices (USD per 1M tokens) for the connection's
    provider (unset → ``None``: the CLI then reports ``cost: 0`` for the model)."""
    var = llm.env_prefix(connection_name) + COST_JSON_SUFFIX
    raw = os.environ.get(var, "").strip()
    if not raw:
        return None
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("must be a JSON object")
        return ModelCost.from_mapping(data)
    except ValueError as e:
        raise connections.InvalidConnection(
            f"opencode (sandbox): {var} is invalid ({e}) — expected e.g. "
            '{"input": 0.15, "output": 0.6, "cache_read": 0.02, "cache_write": 0.0}'
        ) from None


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
class OpenCodeConfig:
    """Minimal opencode config for a run: one provider from an LLM connection + permissions."""

    provider: str
    model: str
    base_url: str = ""
    api_key: str = field(default="", repr=False)
    permissions: dict[str, dict[str, str]] = field(default_factory=dict)
    builtin: bool = False  # opencode's built-in provider (free models): no custom provider block
    cost: ModelCost | None = None  # list prices in USD per 1M tokens (models without a catalog entry)

    @classmethod
    def from_connection(cls, model_ref: str, permissions: list | None = None) -> OpenCodeConfig:
        """`<connection>/<model>` → config. If the model is missing, the connection's model applies.
        Raises :class:`connections.InvalidConnection` for an unknown/unsuitable connection."""
        name, _, model = model_ref.strip().partition("/")
        conn = connections.resolve_connection(name, connections.ConnectionKind.LLM)
        if conn is None:
            raise connections.InvalidConnection(
                f"opencode (Sandbox): LLM connection '{name}' unknown — specify the model as <connection>/<model>. "
                f"{_t('connections.llm_connection_not_visible')}"
            )
        if conn.driver == connections.DRIVER_OPENCODE:
            # Built-in opencode provider (free models): opencode routes internally with
            # `apiKey: "public"` — no custom provider block, no endpoint, no egress host check.
            # The model reads as in the chat (`opencode_model_ref`): bare → `opencode/<model>`, never
            # `opencode/<provider>/<model>`. Prices still apply (a model override in `content`):
            # the sandbox has no catalog entry for the model either.
            provider, _, builtin_model = opencode_model_ref(model or conn.model).partition("/")
            return cls(
                provider=provider,
                model=builtin_model,
                permissions=permission_rules(permissions),
                builtin=True,
                cost=model_cost(name),
            )
        if conn.driver != connections.DRIVER_HTTP or not conn.endpoint:
            raise connections.InvalidConnection(
                f"opencode (sandbox): connection '{name}' is not an OpenAI-compatible http endpoint ({conn.driver})"
            )
        if conn.secret_unreadable:
            raise connections.UndecryptableSecret(f"Connection '{name}': secret cannot be decrypted — enter it again")
        host = endpoint_host(conn.endpoint)
        if host and not _host_allowed(host):
            raise connections.InvalidConnection(
                f"opencode (sandbox): endpoint host '{host}' is not on the egress allowlist (ADR 0051) — "
                f"add the host via {egress.ALLOWLIST_VAR} or {egress.ALLOWLIST_FILE_VAR}"
            )
        return cls(
            provider=name,
            model=model or conn.model,
            base_url=provider_base_url(conn.endpoint),
            api_key=conn.secret,
            permissions=permission_rules(permissions),
            cost=model_cost(name),
        )

    @property
    def model_ref(self) -> str:
        return f"{self.provider}/{self.model}"

    def content(self) -> str:
        """JSON for `OPENCODE_CONFIG_CONTENT`."""
        if self.builtin:
            # Built-in opencode provider: no custom provider block — opencode routes the
            # `opencode/<model>` reference internally (free models use `apiKey: "public"`).
            # With prices: a model override, so the CLI prices the run (the sandbox has no
            # catalog entry for it and would report `cost: 0`).
            builtin: dict = {
                "model": self.model_ref,
                "permission": self.permissions,
                "autoupdate": False,
                "share": "disabled",
            }
            if self.cost is not None:
                builtin["provider"] = {self.provider: {"models": {self.model: {"cost": self.cost.to_config()}}}}
            return json.dumps(builtin)
        options = {"baseURL": self.base_url} | ({"apiKey": self.api_key} if self.api_key else {})
        model_config: dict = {"name": self.model, "tool_call": True}
        if self.cost is not None:
            # List prices (USD per 1M tokens): without them opencode cannot price the model
            # (no catalog entry) and reports `cost: 0`.
            model_config["cost"] = self.cost.to_config()
        provider = {
            "npm": OPENAI_COMPATIBLE_PACKAGE,
            "name": self.provider,
            "options": options,
            "models": {self.model: model_config},
        }
        return json.dumps(
            {
                "provider": {self.provider: provider},
                "model": self.model_ref,
                "permission": self.permissions,
                "autoupdate": False,
                "share": "disabled",
            }
        )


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

    def __init__(self, endpoint: str = "", model: str = "", stale_after: int = 900, variant: str | None = None):
        super().__init__(endpoint, model.strip(), stale_after)
        self.variant = (variant or "").strip()
        self._config: OpenCodeConfig | None = None

    @classmethod
    def create(cls, step: dict, endpoint: str, model: str, stale_after: int) -> OpenCodeCliBackend:
        return cls(endpoint, model, stale_after=stale_after, variant=str(step.get("variant") or "") or None)

    def create_task(self, workdir: str, title: str, permissions: list | None = None) -> str:
        # Config per task: connection + the step's permission rules (fail early, before the container).
        self._config = OpenCodeConfig.from_connection(self.model, permissions)
        return super().create_task(workdir, title, permissions)

    # ------------------------------------------------------------------ Hooks
    def _cli(self) -> str:
        return "opencode"

    def billing(self) -> Billing:
        """Billing kind from the LLM connection (:func:`connection_billing`); a step's
        ``billing:`` takes precedence (``steps.agent``). Unknown connection → ``unknown``."""
        name = self.model.strip().partition("/")[0]
        conn = connections.resolve_connection(name, connections.ConnectionKind.LLM)
        return connection_billing(conn) if conn is not None else Billing.UNKNOWN

    def _stale_after(self) -> int | None:
        return None  # local models are slow; the limit is the step timeout

    def _env(self) -> dict:
        if self._config is None:
            raise RuntimeError("opencode: call create_task before send_prompt")
        return {CONFIG_CONTENT_VAR: self._config.content(), **ISOLATION_ENV}

    def _build_cmd(self) -> list[str]:
        model = self._config.model_ref if self._config else self.model
        if self.variant:
            model = f"{model}#{self.variant}"
        return ["opencode", "run", "--standalone", "--format", "json", "--model", model]

    def _parse(self, out: str, err: str, returncode: int) -> dict:
        text, tokens, cost, tools, error, step_finishes = parse_events(out)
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
