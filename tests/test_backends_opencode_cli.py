"""opencode as a one-shot CLI in the sandbox (ADR 0054): config from the LLM connection (ADR 0052),
restrictive permissions, JSONL evaluation, switch-over in `OpenCodeBackend.create`."""

from __future__ import annotations

import json

import pytest

from fabrikant import connections, egress, sandbox
from fabrikant.backends import opencode_cli
from fabrikant.backends._oneshot import TOOL_ARG_MAX, OneShotCliBackend
from fabrikant.backends.opencode import OpenCodeBackend
from fabrikant.backends.opencode_cli import (
    OPENCODE_BUILTIN_HOST,
    OpenCodeCliBackend,
    OpenCodeConfig,
    parse_events,
    permission_rules,
)
from fabrikant.backends.registry import create_backend
from fabrikant.billing import Billing
from fabrikant.execution import registry as runtime_registry
from fabrikant.memory import gateway

ENDPOINT = "https://llm.example/v1/chat/completions"


def _conn(**kw) -> connections.Connection:
    base = {
        "name": "lan",
        "kind": connections.ConnectionKind.LLM,
        "driver": "http",
        "endpoint": ENDPOINT,
        "model": "qwen",
    }
    return connections.Connection(**(base | kw))


@pytest.fixture
def conn(monkeypatch):
    """`get_connection` returns the connection from `holder['conn']` (None = unknown).
    The test endpoint host is on the egress allowlist (otherwise fail-closed)."""
    holder = {"conn": _conn()}
    monkeypatch.setattr(
        connections, "get_connection", lambda name, kind, **_: holder["conn"] if name == "lan" else None
    )
    monkeypatch.setenv(egress.ALLOWLIST_VAR, "llm.example")
    return holder


@pytest.mark.parametrize(
    ("endpoint", "base"),
    [(ENDPOINT, "https://llm.example/v1"), ("https://llm.example/v1/", "https://llm.example/v1")],
)
def test_provider_base_url(endpoint, base):
    assert opencode_cli.provider_base_url(endpoint) == base


def test_permission_rules_are_restrictive():
    rules = [
        {"permission": "edit", "pattern": "review.json", "action": "allow"},
        {"permission": "bash", "pattern": "*", "action": "deny"},
    ]
    assert permission_rules(rules) == {
        "edit": {"*": "deny", "review.json": "allow"},
        "bash": {"*": "deny"},
        "read": {"*": "deny"},
        "webfetch": {"*": "deny"},
    }
    # an explicit `*` of the step wins
    assert permission_rules([{"permission": "edit", "pattern": "*", "action": "allow"}]) == {
        "edit": {"*": "allow"},
        "bash": {"*": "deny"},
        "read": {"*": "deny"},
        "webfetch": {"*": "deny"},
    }
    assert permission_rules(None) == opencode_cli.DEFAULT_PERMISSIONS
    with pytest.raises(ValueError, match="permission \\+ action"):
        permission_rules([{"pattern": "*"}])


@pytest.mark.parametrize(
    ("lang", "prefix"),
    [
        ("en", "opencode: permission rule needs"),
        ("de", "opencode: Permission-Regel braucht"),
    ],
)
def test_permission_rule_error_is_localized(monkeypatch, lang, prefix):
    monkeypatch.setenv("FABRIKANT_LANG", lang)
    with pytest.raises(ValueError) as exc:
        permission_rules([{"pattern": "*"}])
    assert prefix in str(exc.value)


def test_permission_rules_deny_unmentioned_builtins():
    """opencode 2.x base policy allows everything: if the step names only `edit`, `bash`
    (and co.) must still be `deny` — otherwise the agent bypasses the restriction via the shell."""
    rules = [{"permission": "edit", "pattern": "review.json", "action": "allow"}]
    out = permission_rules(rules)
    for perm in opencode_cli.BUILTIN_PERMISSIONS:
        assert out[perm]["*"] == "deny", perm
    assert out["edit"]["review.json"] == "allow"


def test_config_from_connection(conn):
    cfg = OpenCodeConfig.from_connection("lan/qwen-big", [{"permission": "bash", "pattern": "*", "action": "deny"}])
    data = json.loads(cfg.content())
    provider = data["provider"]["lan"]
    assert provider["npm"] == "@ai-sdk/openai-compatible"
    assert provider["options"] == {"baseURL": "https://llm.example/v1"}  # no apiKey without a secret
    assert list(provider["models"]) == ["qwen-big"] and data["model"] == "lan/qwen-big"
    assert (
        data["permission"]
        == {
            "edit": {"*": "deny"},
            "bash": {"*": "deny"},
            "read": {"*": "deny"},
            "webfetch": {"*": "deny"},
        }
        and data["share"] == "disabled"
    )
    assert OpenCodeConfig.from_connection("lan").model == "qwen"  # connection's model as default


class _MemoryStore:
    def mint_token(self, run_id: str) -> str:
        return "fbk_run_secret_value"

    def revoke_token(self, token: str) -> None:
        pass

    def purge_tokens(self) -> int:
        return 0


def test_config_registers_the_memory_gateway_only_during_a_memory_session(conn, monkeypatch):
    """Reading allowed: the config carries the gateway as a remote MCP server with the opaque session id only —
    never the gateway credential or the run token. Without a session (not allowed) there is no MCP entry."""
    monkeypatch.setenv(gateway.TOKEN_VAR, "gateway-secret-value")
    monkeypatch.setenv(gateway.SERVICE_URL_VAR, "http://gateway.internal:8765/")
    monkeypatch.setattr(gateway, "register_session", lambda *a, **k: None)
    monkeypatch.setattr(gateway, "revoke_session", lambda *a, **k: None)

    cfg = OpenCodeConfig.from_connection("lan/qwen")
    assert "mcp" not in json.loads(cfg.content())
    with gateway.session("r1", store=_MemoryStore()) as session_id:  # type: ignore[arg-type]
        raw = cfg.content()
        data = json.loads(raw)
        assert data["mcp"] == {
            "fabrikant-memory": {
                "type": "remote",
                "url": "http://gateway.internal:8765/mcp",
                "headers": {gateway.SESSION_HEADER: session_id},
            }
        }
        assert session_id.startswith(gateway.SESSION_PREFIX)
        assert "gateway-secret-value" not in raw and "fbk_run_secret_value" not in raw
    assert "mcp" not in json.loads(cfg.content())

    monkeypatch.setenv(gateway.SERVICE_URL_VAR, "")
    with gateway.session("r1", store=_MemoryStore()) as session_id:  # type: ignore[arg-type]
        assert session_id and "mcp" not in json.loads(cfg.content())


def test_config_uses_the_runtime_resolved_memory_gateway_url(conn, monkeypatch):
    """On Kubernetes execution pods have no DNS: the config carries the resolved gateway address."""
    monkeypatch.setenv(gateway.TOKEN_VAR, "gateway-secret-value")
    monkeypatch.setenv(gateway.SERVICE_URL_VAR, "http://gateway.internal:8765")
    monkeypatch.setattr(gateway, "register_session", lambda *a, **k: None)
    monkeypatch.setattr(gateway, "revoke_session", lambda *a, **k: None)
    seen: list[str] = []

    class _Resolver:
        def sandbox_url(self, url):
            seen.append(url)
            return "http://10.1.2.3:8765/mcp"

    monkeypatch.setattr(opencode_cli, "runtime_for", lambda isolated: _Resolver())
    cfg = OpenCodeConfig.from_connection("lan/qwen")
    with gateway.session("r1", store=_MemoryStore()):  # type: ignore[arg-type]
        data = json.loads(cfg.content())
    assert seen == ["http://gateway.internal:8765/mcp"]
    assert data["mcp"]["fabrikant-memory"]["url"] == "http://10.1.2.3:8765/mcp"
    assert "gateway-secret-value" not in json.dumps(data)


def test_config_omits_an_unresolvable_memory_gateway(conn, monkeypatch, caplog):
    monkeypatch.setenv(gateway.TOKEN_VAR, "gateway-secret-value")
    monkeypatch.setenv(gateway.SERVICE_URL_VAR, "http://gateway.internal:8765")
    monkeypatch.setattr(gateway, "register_session", lambda *a, **k: None)
    monkeypatch.setattr(gateway, "revoke_session", lambda *a, **k: None)

    class _Unresolvable:
        def sandbox_url(self, url):
            raise sandbox.SandboxError("the memory gateway host gateway.internal does not resolve here")

    monkeypatch.setattr(opencode_cli, "runtime_for", lambda isolated: _Unresolvable())
    cfg = OpenCodeConfig.from_connection("lan/qwen")
    with caplog.at_level("WARNING"), gateway.session("r1", store=_MemoryStore()):  # type: ignore[arg-type]
        data = json.loads(cfg.content())
    assert "mcp" not in data
    assert "memory gateway" in caplog.text and "does not resolve" in caplog.text


def test_builtin_config_also_registers_the_memory_gateway(conn, monkeypatch):
    builtin = _conn(name="opencode", driver="opencode", endpoint="", model="deepseek-v4.1-flash-free")
    monkeypatch.setattr(connections, "get_connection", lambda name, kind, **_: builtin if name == "opencode" else None)
    monkeypatch.setenv(gateway.TOKEN_VAR, "gateway-secret-value")
    monkeypatch.setenv(gateway.SERVICE_URL_VAR, "http://gateway.internal:8765")
    monkeypatch.setattr(gateway, "register_session", lambda *a, **k: None)
    monkeypatch.setattr(gateway, "revoke_session", lambda *a, **k: None)

    cfg = OpenCodeConfig.from_connection("opencode")
    with gateway.session("r1", store=_MemoryStore()) as session_id:  # type: ignore[arg-type]
        data = json.loads(cfg.content())
        assert data["mcp"]["fabrikant-memory"]["url"] == "http://gateway.internal:8765/mcp"
        assert data["mcp"]["fabrikant-memory"]["headers"] == {gateway.SESSION_HEADER: session_id}
        assert "gateway-secret-value" not in cfg.content() and "fbk_run_secret_value" not in cfg.content()
    assert "mcp" not in json.loads(cfg.content())


@pytest.mark.parametrize("case", ["registered", "no_url", "registration_fails", "forbidden"])
def test_prompt_names_the_read_tools_only_with_a_registered_gateway(conn, monkeypatch, case):
    """The prompt and the config agree: the tools are named exactly when the MCP entry is written."""

    def _register(*_a, **_k):
        if case == "registration_fails":
            raise OSError("gateway down")

    monkeypatch.setattr(gateway, "register_session", _register)
    monkeypatch.setattr(gateway, "revoke_session", lambda *a, **k: None)
    monkeypatch.setenv(gateway.TOKEN_VAR, "gateway-secret-value")
    monkeypatch.setenv(gateway.SERVICE_URL_VAR, "" if case == "no_url" else "http://gateway.internal:8765")
    loop = {"access": {"memory-read": "forbidden"}} if case == "forbidden" else {}

    backend = OpenCodeCliBackend("", "lan/qwen")
    config = OpenCodeConfig.from_connection("lan/qwen")
    with gateway.loop_policy(loop), gateway.session("r1", store=_MemoryStore()):  # type: ignore[arg-type]
        prompt = backend.session_prompt("Build it.")
        registered = "mcp" in json.loads(config.content())

    assert registered is (case == "registered")
    assert ("`memory_list`" in prompt) is registered and prompt.startswith("Build it.")
    assert (f"`{gateway.MCP_SERVER_NAME}`" in prompt) is registered
    assert backend.session_prompt("Build it.") == "Build it."


def test_config_carries_secret_only_in_content(conn):
    conn["conn"] = _conn(secret="sk-123")
    cfg = OpenCodeConfig.from_connection("lan/qwen")
    assert json.loads(cfg.content())["provider"]["lan"]["options"]["apiKey"] == "sk-123"
    assert "sk-123" not in repr(cfg)


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("opencode", "opencode-fabrikant"),
        ("opencode-go", "opencode-go-fabrikant"),
        ("lan", "lan"),  # a normal name is unchanged
        ("my-llm", "my-llm"),
    ],
)
def test_safe_provider_name(name, expected):
    """A connection name colliding with an opencode built-in provider id gets a deterministic suffix;
    any other name is used as the provider id verbatim."""
    assert opencode_cli.safe_provider_name(name) == expected


def test_connection_named_like_builtin_provider_is_not_shadowed(conn, monkeypatch):
    """Regression #405 / ADR 0052 amendment: a connection named `opencode-go` (an opencode built-in
    provider id) must be registered under a safe internal name, NOT the built-in id — otherwise the
    gateway routes the request through the built-in provider's wrong route (HTTP 404)."""
    colliding = _conn(name="opencode-go")
    monkeypatch.setattr(
        connections, "get_connection", lambda name, kind, **_: colliding if name == "opencode-go" else None
    )
    cfg = OpenCodeConfig.from_connection("opencode-go/qwen")
    assert cfg.provider == "opencode-go-fabrikant"  # safe internal name, never the built-in id
    data = json.loads(cfg.content())
    assert "opencode-go" not in data["provider"]  # the built-in id is not registered
    assert list(data["provider"]) == ["opencode-go-fabrikant"]
    assert data["model"] == "opencode-go-fabrikant/qwen"
    assert cfg.model_ref == "opencode-go-fabrikant/qwen"  # the CLI --model ref matches the config


def test_builtin_driver_connection_keeps_the_builtin_provider(conn, monkeypatch):
    """The built-in opencode driver (free models) is the one intentional `opencode` provider id —
    collision-safe naming must not touch it."""
    builtin = _conn(name="opencode", driver="opencode", endpoint="", model="deepseek-v4.1-flash-free")
    monkeypatch.setattr(connections, "get_connection", lambda name, kind, **_: builtin if name == "opencode" else None)
    cfg = OpenCodeConfig.from_connection("opencode")
    assert cfg.builtin and cfg.provider == "opencode"
    assert cfg.model_ref == "opencode/deepseek-v4.1-flash-free"


def test_config_injects_no_prices(conn):
    """fabrikant injects no prices: the generated model config has no `cost` key — a cost is taken
    over only as far as the CLI reports one."""
    model = json.loads(OpenCodeConfig.from_connection("lan/qwen").content())["provider"]["lan"]["models"]["qwen"]
    assert "cost" not in model


@pytest.mark.parametrize(
    ("conn_value", "expected"),
    [
        (_conn(), Billing.UNKNOWN),  # local/unknown endpoint, no key
        (_conn(secret="sk-1"), Billing.API),  # pay-as-you-go key
        (_conn(endpoint="https://opencode.ai/inference/go/v1/chat/completions"), Billing.SUBSCRIPTION),
        (_conn(endpoint="https://opencode.ai/inference/go"), Billing.SUBSCRIPTION),  # no trailing slash
        # the endpoint decides: a key on the Go endpoint is still the Go plan
        (
            _conn(endpoint="https://opencode.ai/inference/go/v1/chat/completions", secret="go-key"),
            Billing.SUBSCRIPTION,
        ),
        (_conn(driver="opencode", endpoint=""), Billing.UNKNOWN),  # built-in provider, no account declared
        (_conn(endpoint="https://proxy.example/inference/other"), Billing.UNKNOWN),
        # path-segment match: a query or a look-alike path is not the Go provider
        (_conn(endpoint="https://proxy.example/redirect?next=/inference/go/"), Billing.UNKNOWN),
        (_conn(endpoint="https://proxy.example/inference/goals"), Billing.UNKNOWN),
    ],
)
def test_connection_billing(conn_value, expected):
    assert opencode_cli.connection_billing(conn_value) == expected


def test_connection_billing_builtin_subscription_when_declared(monkeypatch):
    """Built-in opencode connection: the sandbox has no opencode login of its own — the operator
    declares the account subscription in the env (`FABRIKANT_LLM_<NAME>_SUBSCRIPTION`)."""
    assert opencode_cli.connection_billing(_conn(driver="opencode", endpoint="")) == Billing.UNKNOWN
    monkeypatch.setenv("FABRIKANT_LLM_LAN_SUBSCRIPTION", "go")
    assert opencode_cli.connection_billing(_conn(driver="opencode", endpoint="")) == Billing.SUBSCRIPTION


@pytest.mark.parametrize(
    ("conn_value", "expected"),
    [
        (_conn(), Billing.UNKNOWN),
        (_conn(secret="sk-1"), Billing.API),
        (_conn(endpoint="https://opencode.ai/inference/go/v1"), Billing.SUBSCRIPTION),
    ],
)
def test_backend_billing_derives_from_the_connection(conn, conn_value, expected):
    """`billing()` runs before `create_task`: it resolves the connection itself."""
    conn["conn"] = conn_value
    assert OpenCodeCliBackend(endpoint="", model="lan/qwen").billing() == expected


def test_backend_resolves_the_connection_once(conn, monkeypatch):
    """`billing()` and `create_task` read the same connection — one lookup per backend (step)."""
    calls: list[str] = []
    real = connections.resolve_connection
    monkeypatch.setattr(connections, "resolve_connection", lambda name, kind: calls.append(name) or real(name, kind))
    monkeypatch.setattr(OneShotCliBackend, "create_task", lambda self, *a, **k: "sid")
    conn["conn"] = _conn(secret="sk-1")
    be = OpenCodeCliBackend(endpoint="", model="lan/qwen")
    assert be.billing() == Billing.API
    be.create_task("/w", "t")
    assert calls == ["lan"]


def test_backend_billing_builtin_subscription_when_declared(conn, monkeypatch):
    conn["conn"] = _conn(driver="opencode", endpoint="")
    assert OpenCodeCliBackend(endpoint="", model="lan/glm-5.3-flash").billing() == Billing.UNKNOWN
    monkeypatch.setenv("FABRIKANT_LLM_LAN_SUBSCRIPTION", "go")
    assert OpenCodeCliBackend(endpoint="", model="lan/glm-5.3-flash").billing() == Billing.SUBSCRIPTION


def test_backend_billing_unknown_connection(conn, monkeypatch):
    monkeypatch.setattr(connections, "get_connection", lambda name, kind, **_: None)
    assert OpenCodeCliBackend(endpoint="", model="nope/qwen").billing() == Billing.UNKNOWN


def test_config_from_builtin_opencode_connection(conn):
    """Built-in opencode provider (free models): no custom provider block, no endpoint,
    no egress host check — opencode routes `opencode/<model>` internally."""
    conn["conn"] = _conn(driver="opencode", endpoint="", model="deepseek-v4.1-flash-free")
    cfg = OpenCodeConfig.from_connection("lan/deepseek-v4.1-flash-free")
    assert cfg.builtin and cfg.provider == "opencode"
    assert cfg.model_ref == "opencode/deepseek-v4.1-flash-free"
    data = json.loads(cfg.content())
    assert "provider" not in data  # no custom provider block
    assert data["model"] == "opencode/deepseek-v4.1-flash-free"
    assert data["share"] == "disabled" and data["autoupdate"] is False
    # connection's model as default
    assert OpenCodeConfig.from_connection("lan").model == "deepseek-v4.1-flash-free"


@pytest.mark.parametrize(
    ("conn_model", "ref", "model_ref"),
    [
        ("deepseek-v4.1-flash-free", "lan", "opencode/deepseek-v4.1-flash-free"),
        ("opencode/deepseek-v4.1-flash-free", "lan", "opencode/deepseek-v4.1-flash-free"),
        ("anthropic/claude-sonnet-5-5", "lan", "anthropic/claude-sonnet-5-5"),
        ("x", "lan/anthropic/claude-sonnet-5-5", "anthropic/claude-sonnet-5-5"),
    ],
)
def test_builtin_connection_model_reads_as_in_the_chat(conn, conn_model, ref, model_ref):
    """One model format per connection: the agent step reads a built-in connection's model like the chat
    (`opencode_model_ref`), never as `opencode/<provider>/<model>`."""
    from fabrikant import llm_cli

    conn["conn"] = _conn(driver="opencode", endpoint="", model=conn_model)
    cfg = OpenCodeConfig.from_connection(ref)
    model = ref.partition("/")[2] or conn_model
    assert cfg.model_ref == model_ref == llm_cli._OpenCodeChat(model, "s.md").model
    assert json.loads(cfg.content())["model"] == model_ref


def test_builtin_opencode_connection_ignores_egress_allowlist(conn, monkeypatch):
    """The built-in provider has no endpoint → no egress host check (opencode.ai is
    on the allowlist anyway; the check would run empty here)."""
    monkeypatch.delenv(egress.ALLOWLIST_VAR, raising=False)
    conn["conn"] = _conn(driver="opencode", endpoint="", model="kimi-k3.1-pro-free")
    cfg = OpenCodeConfig.from_connection("lan/kimi-k3.1-pro-free")
    assert cfg.builtin and cfg.model_ref == "opencode/kimi-k3.1-pro-free"


@pytest.mark.parametrize(
    ("conn_value", "ref", "error"),
    [
        (_conn(), "other/qwen", "unknown"),
        (_conn(driver="claude", endpoint=""), "lan/qwen", "not an OpenAI-compatible"),
        (_conn(secret_unreadable=True), "lan/qwen", "cannot be decrypted"),
    ],
)
def test_config_errors(conn, conn_value, ref, error):
    conn["conn"] = conn_value
    with pytest.raises(connections.InvalidConnection, match=error):
        OpenCodeConfig.from_connection(ref)


def test_unknown_connection_in_a_worker_without_state_db_explains_the_cause(monkeypatch):
    """A worker pod has no server state DB: a UI-defined LLM connection is unknown there.
    The error must name the cause instead of only suggesting <connection>/<model>."""
    monkeypatch.setenv("FABRIKANT_LANG", "en")
    with pytest.raises(connections.InvalidConnection) as exc:
        OpenCodeConfig.from_connection("llama/model")
    message = str(exc.value)
    assert "state database" in message and "worker" in message
    assert "FABRIKANT_LLM_PROVIDERS" in message and "FABRIKANT_LLM_<NAME>_URL" in message
    assert "FABRIKANT_LLM_<NAME>_MODEL" in message and "<env-provider>/<model>" in message


def test_unknown_connection_without_a_reachable_state_db_explains_the_cause(monkeypatch):
    """Also when the state DB cannot even be opened, the lookup reports an unknown connection
    with the worker hint instead of a database traceback."""
    monkeypatch.setenv("FABRIKANT_LANG", "en")

    def no_db():
        raise RuntimeError("no state db")

    monkeypatch.setattr(connections, "_store", no_db)
    with pytest.raises(connections.InvalidConnection) as exc:
        OpenCodeConfig.from_connection("llama/model")
    assert "state database" in str(exc.value) and "worker" in str(exc.value)


def test_complete_env_provider_resolves_without_a_state_db(monkeypatch):
    """A worker's unreadable state DB must not hide a complete env provider (Issue #238):
    with URL and MODEL set, the provider is registered and its model reference resolves."""
    monkeypatch.setenv("FABRIKANT_LLM_PROVIDERS", "llama")
    monkeypatch.setenv("FABRIKANT_LLM_LLAMA_URL", ENDPOINT)
    monkeypatch.setenv("FABRIKANT_LLM_LLAMA_MODEL", "qwen")
    monkeypatch.setenv(egress.ALLOWLIST_VAR, "llm.example")

    def no_db():
        raise RuntimeError("no state db")

    monkeypatch.setattr(connections, "_store", no_db)
    cfg = OpenCodeConfig.from_connection("llama/qwen-big")
    assert (cfg.provider, cfg.model, cfg.base_url) == ("llama", "qwen-big", "https://llm.example/v1")


def test_config_rejects_endpoint_host_off_allowlist(conn, monkeypatch):
    """Endpoint host without an egress-allowlist entry → fail-closed with a hint (ADR 0051)."""
    monkeypatch.delenv(egress.ALLOWLIST_VAR, raising=False)  # base allowlist only (github.com, …)
    with pytest.raises(connections.InvalidConnection, match="egress allowlist"):
        OpenCodeConfig.from_connection("lan/qwen")
    # a subdomain of an allowed host counts
    conn["conn"] = _conn(endpoint="https://api.github.com/v1/chat/completions")
    assert OpenCodeConfig.from_connection("lan/qwen").base_url == "https://api.github.com/v1"


class _K8sRuntime:
    """Stands in for the Kubernetes runtime: the steps chart's ConfigMap value, or an unreadable one."""

    def __init__(self, value: str | None) -> None:
        self.value = value

    def egress_allowlist_env(self) -> dict[str, str]:
        if self.value is None:
            raise sandbox.SandboxError("cannot read the egress allowlist from ConfigMap inst-x-egress-allowlist")
        return {egress.ALLOWLIST_VAR: self.value}


def _on_kubernetes(monkeypatch, value: str | None) -> None:
    monkeypatch.setenv(runtime_registry.RUNTIME_VAR, runtime_registry.KUBERNETES_RUNTIME)
    monkeypatch.setattr(opencode_cli, "create_runtime", lambda: _K8sRuntime(value))


def test_config_checks_the_endpoint_host_against_the_chart_value_on_kubernetes(conn, monkeypatch):
    """Issue #239 AC1 (ADR 0051 amendment 2026-12-10): on Kubernetes the pre-flight reads the steps chart's one
    value (the ConfigMap the proxy renders its filter from), never the server's own env."""
    monkeypatch.setenv(egress.ALLOWLIST_VAR, "llm.example")  # a second list on the server: ignored
    _on_kubernetes(monkeypatch, "")
    with pytest.raises(connections.InvalidConnection) as exc:
        OpenCodeConfig.from_connection("lan/qwen")  # llm.example is off the chart value
    assert "egressProxy.allowlist" in str(exc.value) and "helm upgrade" in str(exc.value)
    assert egress.ALLOWLIST_VAR not in str(exc.value)
    monkeypatch.delenv(egress.ALLOWLIST_VAR)
    _on_kubernetes(monkeypatch, "other.example,llm.example")  # the host added in the one place
    assert OpenCodeConfig.from_connection("lan/qwen").base_url == "https://llm.example/v1"


def test_config_fails_closed_when_the_chart_value_cannot_be_read(conn, monkeypatch):
    """A missing or unreadable ConfigMap keeps the proxy from starting; the pre-flight refuses as well."""
    _on_kubernetes(monkeypatch, None)
    with pytest.raises(connections.InvalidConnection, match="cannot check endpoint host 'llm.example'.*ConfigMap"):
        OpenCodeConfig.from_connection("lan/qwen")


def test_config_off_allowlist_message_on_docker_names_the_env_settings(conn, monkeypatch):
    monkeypatch.delenv(egress.ALLOWLIST_VAR, raising=False)
    with pytest.raises(connections.InvalidConnection) as exc:
        OpenCodeConfig.from_connection("lan/qwen")
    assert egress.ALLOWLIST_VAR in str(exc.value) and egress.ALLOWLIST_FILE_VAR in str(exc.value)
    assert "fabrikant egress start" in str(exc.value)


def _event(type_: str, **part) -> str:
    return json.dumps({"type": type_, "part": part})


def test_parse_events_sums_usage_and_collects_text():
    out = "\n".join(
        [
            _event("step_start", type="step-start"),
            _event("tool_use", type="tool", tool="read"),
            _event(
                "step_finish",
                type="step-finish",
                cost=0.25,
                tokens={"input": 100, "output": 5, "reasoning": 3, "cache": {"read": 10, "write": 2}},
            ),
            "no json",
            _event("text", type="text", text="Done."),
            _event("step_finish", type="step-finish", tokens={"input": 50, "output": 7}),
        ]
    )
    text, tokens, cost, tools, error, step_finishes = parse_events(out)
    assert text == "Done." and tools == ["read"] and error == ""
    assert tokens == {"input": 162, "output": 15, "cache_read": 10, "cache_write": 2} and cost == 0.25
    # Per model call its own context size (per-call view; the sum double-counts the cache).
    assert step_finishes == [
        {"tokens": {"input": 112, "output": 8, "cache_read": 10, "cache_write": 2}},
        {"tokens": {"input": 50, "output": 7, "cache_read": 0, "cache_write": 0}},
    ]


def test_parse_events_error_message():
    out = json.dumps({"type": "error", "error": {"name": "APIError", "data": {"message": "model not found"}}})
    assert parse_events(out)[4] == "model not found"


def test_parse_events_error_message_v2_2_5_shape():
    """opencode 2.2.5: `message` lies directly in the error object (no `data`, no `name`) —
    the clean message, not the dict repr, must be extracted."""
    out = json.dumps({"type": "error", "error": {"type": "provider.error", "message": "model not found"}})
    assert parse_events(out)[4] == "model not found"


def test_backend_cmd_env_and_parse(conn, monkeypatch):
    # The adapter exists only with the sandbox on: opencode comes from the image, never the server's PATH.
    monkeypatch.setenv(sandbox.ENABLE_VAR, "1")
    monkeypatch.setattr("shutil.which", lambda *a, **kw: None)
    be = OpenCodeCliBackend(model="lan/qwen", variant="high")
    be.create_task("/tmp", "t", [{"permission": "bash", "pattern": "*", "action": "deny"}])
    assert be._build_cmd() == ["opencode", "run", "--standalone", "--format", "json", "--model", "lan/qwen#high"]
    env = be._env()
    assert json.loads(env[opencode_cli.CONFIG_CONTENT_VAR])["permission"] == {
        perm: {"*": "deny"} for perm in opencode_cli.BUILTIN_PERMISSIONS
    }
    assert env["OPENCODE_DISABLE_PROJECT_CONFIG"] == "1"
    # Staleness enabled (ADR 0081, #466): byte-level, so slow-but-printing local models
    # are never stale; floored for long silent tool executions / slow first tokens;
    # `stale_after: 0` is the explicit opt-out (base class).
    assert be._stale_after() == opencode_cli.SILENT_TOOL_STALE_FLOOR_S
    assert OpenCodeCliBackend(stale_after=0)._stale_after() is None
    assert OpenCodeCliBackend(stale_after=42)._stale_after() == opencode_cli.SILENT_TOOL_STALE_FLOOR_S
    assert OpenCodeCliBackend(stale_after=9999)._stale_after() == 9999
    assert be.health() and be.diagnose() is None
    done = be._parse(_event("text", type="text", text="ok"), "", 0)
    assert done["status"] == "done" and done["text"] == "ok"
    failed = be._parse("", "boom\n", 1)
    assert failed["status"] == "failed" and failed["text"] == "boom"
    err = json.dumps({"type": "error", "error": "rate limited"})
    assert be._parse(err, "", 0) == {**be._parse(err, "", 0), "status": "failed", "text": "rate limited"}


_GO_STEP = _event(
    "step_finish",
    type="step-finish",
    cost=0,
    tokens={"input": 109, "output": 4, "reasoning": 11, "cache": {"read": 5440}},
)
_GO_PRICES = {"input": 1, "output": 3, "cache_read": 0.2}


def test_parse_prices_a_reported_zero_from_the_model_entry(conn):
    """Issue #289: opencode reports `cost: 0` for a custom-configured model (or Go within the plan limits);
    the connection's model entry prices the tokens — the list-price equivalent."""
    conn["conn"] = _conn(models=(connections.ModelSpec(id="qwen", pricing=_GO_PRICES),))
    res = OpenCodeCliBackend(model="lan/qwen")._parse(_GO_STEP, "", 0)
    assert res["cost"] == pytest.approx((109 * 1 + 5440 * 0.2 + 15 * 3) / 1_000_000)


def test_parse_prices_the_default_model_for_a_bare_connection_ref(conn):
    conn["conn"] = _conn(models=(connections.ModelSpec(id="qwen", pricing=_GO_PRICES),))
    assert OpenCodeCliBackend(model="lan")._parse(_GO_STEP, "", 0)["cost"] > 0


def test_parse_keeps_a_reported_cost(conn):
    """A cost the CLI reports (endpoint-charged or catalog-priced) wins over the entry's list price."""
    conn["conn"] = _conn(models=(connections.ModelSpec(id="qwen", pricing=_GO_PRICES),))
    out = _event("step_finish", type="step-finish", cost=0.5, tokens={"input": 10, "output": 1})
    assert OpenCodeCliBackend(model="lan/qwen")._parse(out, "", 0)["cost"] == 0.5


@pytest.mark.parametrize(
    "models",
    [(), (connections.ModelSpec(id="qwen"),), (connections.ModelSpec(id="other", pricing=_GO_PRICES),)],
)
def test_parse_without_a_price_leaves_the_cost_unknown(conn, models):
    """No entry, an entry without prices, or an entry for another model: cost stays 0 (→ NULL, unknown)."""
    conn["conn"] = _conn(models=models)
    assert OpenCodeCliBackend(model="lan/qwen")._parse(_GO_STEP, "", 0)["cost"] == 0.0


def test_parse_unknown_connection_leaves_the_cost_unknown(conn, monkeypatch):
    monkeypatch.setattr(connections, "get_connection", lambda name, kind, **_: None)
    assert OpenCodeCliBackend(model="nope/qwen")._parse(_GO_STEP, "", 0)["cost"] == 0.0


def test_parse_exit_1_with_prose_marks_prose_failure(conn):
    """Exit ≠ 0, but the model delivered prose and the CLI reports no error event: no
    backend error — `prose_failure` marks the case for the session retry (agent step, pr_review)."""
    prose_out = "\n".join([_event("text", type="text", text="I reviewed the diff, all okay.")])
    failed = OpenCodeCliBackend(model="lan/qwen")._parse(prose_out, "", 1)
    assert failed["status"] == "failed"
    assert failed["prose_failure"] is True
    assert "I reviewed the diff" in failed["model_output"]
    # With an error event (or stderr) it stays a real backend error:
    assert "prose_failure" not in OpenCodeCliBackend(model="lan/qwen")._parse(prose_out, "warn\n", 1)
    err_out = json.dumps({"type": "error", "error": "model not found"})
    assert "prose_failure" not in OpenCodeCliBackend(model="lan/qwen")._parse(err_out, "", 1)
    # Exit 0 with prose: done, no markers.
    done = OpenCodeCliBackend(model="lan/qwen")._parse(prose_out, "", 0)
    assert done["status"] == "done" and "prose_failure" not in done


def test_env_requires_create_task():
    with pytest.raises(RuntimeError, match="create_task"):
        OpenCodeCliBackend(model="lan/qwen")._env()


def test_create_switches_to_cli_in_sandbox(monkeypatch):
    monkeypatch.setenv(sandbox.ENABLE_VAR, "1")
    assert isinstance(create_backend("opencode", {}, "http://x", "lan/qwen", 900), OpenCodeCliBackend)
    assert type(create_backend("codex", {}, "", "m", 900)).__name__ == "CodexBackend"  # without a variant: unchanged
    monkeypatch.setenv(sandbox.ENABLE_VAR, "0")
    assert isinstance(create_backend("opencode", {}, "http://x", "lan/qwen", 900), OpenCodeBackend)


def test_parse_tool_calls_keeps_arguments_capped():
    """Tool parts → name, capped arguments, status, result size, start time; parallel to `tools`."""
    long = "x" * 1000
    out = "\n".join(
        [
            _event(
                "tool_use",
                type="tool",
                tool="bash",
                state={"status": "completed", "input": {"command": long}, "output": "ok\n", "time": {"start": 0}},
            ),
            _event("tool_use", type="tool", tool="read"),
            _event("text", type="text", text="x"),
        ]
    )
    calls = opencode_cli.parse_tool_calls(out)
    assert [c["tool"] for c in calls] == parse_events(out)[3] == ["bash", "read"]
    assert calls[0]["input"]["command"] == "x" * TOOL_ARG_MAX + "…"
    assert calls[0]["status"] == "completed" and calls[0]["output_chars"] == 3
    assert calls[0]["ts"] == "1970-01-01T00:00:00+00:00"
    assert calls[1] == {"tool": "read", "input": {}}


def test_parse_tool_calls_skips_malformed_and_odd_input():
    """Garbage lines, non-dict events/parts and nameless tools are skipped; odd field types are dropped."""
    out = "\n".join(
        [
            "not json",
            "",
            json.dumps([1, 2]),
            json.dumps("str"),
            json.dumps({"type": "tool_use", "part": "oops"}),
            _event("tool_use", type="tool"),  # no tool name
            _event("tool_use", type="tool", tool="a", state="running"),
            _event("tool_use", type="tool", tool="b", state={"input": ["x"], "time": 5, "output": 7}),
            _event("tool_use", type="tool", tool="c", state={"time": {"start": "soon"}, "output": ""}),
            _event("tool_use", type="tool", tool="d", state={"input": {"n": 3, "l": [1]}, "status": "error"}),
        ]
    )
    calls = opencode_cli.parse_tool_calls(out)
    assert calls == [
        {"tool": "a", "input": {}},
        {"tool": "b", "input": {}},
        {"tool": "c", "input": {}, "output_chars": 0},
        {"tool": "d", "input": {"n": 3, "l": [1]}, "status": "error"},
    ]
    assert [c["tool"] for c in calls] == parse_events(out)[3]


def test_parse_tool_calls_preserves_order_and_matches_parse_events():
    out = "\n".join(_event("tool_use", type="tool", tool=name) for name in ("b", "a", "b", "c"))
    assert [c["tool"] for c in opencode_cli.parse_tool_calls(out)] == ["b", "a", "b", "c"]
    assert [c["tool"] for c in opencode_cli.parse_tool_calls(out)] == parse_events(out)[3]
    assert opencode_cli.parse_tool_calls("") == []


def test_parse_carries_tool_calls_on_success_and_failure(monkeypatch):
    monkeypatch.setenv(sandbox.ENABLE_VAR, "1")
    be = OpenCodeCliBackend(model="lan/qwen")
    tool = _event("tool_use", type="tool", tool="bash", state={"input": {"command": "ls"}, "status": "completed"})
    expected = [{"tool": "bash", "input": {"command": "ls"}, "status": "completed"}]
    done = be._parse(tool + "\n" + _event("text", type="text", text="ok"), "", 0)
    assert done["status"] == "done" and done["tools"] == ["bash"] and done["tool_calls"] == expected
    crashed = be._parse(tool, "boom", 1)
    assert crashed["status"] == "failed" and crashed["tool_calls"] == expected
    err = tool + "\n" + json.dumps({"type": "error", "error": "rate limited"})
    errored = be._parse(err, "", 0)
    assert errored["status"] == "failed" and errored["text"] == "rate limited" and errored["tool_calls"] == expected


def test_failure_names_host_and_setting_on_proxy_refusal(conn):
    """Issue: a `403 Filtered` of a sandboxed session names the host and the setting that controls it.
    Appended once in `poll` (`_annotate_refusal`) — the adapters' `_parse` stays plain."""
    be = OpenCodeCliBackend(model="lan/qwen")
    be._config = OpenCodeConfig.from_connection("lan/qwen")  # the conn fixture: endpoint host llm.example
    res = be._annotate_refusal({"status": "failed", "text": "TypeError: ERR_PROXY_TUNNEL: 403 Filtered"})
    assert res["text"].startswith("TypeError: ERR_PROXY_TUNNEL: 403 Filtered")
    assert "llm.example" in res["text"]
    assert egress.ALLOWLIST_VAR in res["text"]
    # A failure without a proxy refusal passes through unchanged; a done result is never annotated.
    plain = {"status": "failed", "text": "boom"}
    assert be._annotate_refusal(plain) == plain
    assert be._annotate_refusal({"status": "done", "text": "boom"}) == {"status": "done", "text": "boom"}
    # The adapter's own parse stays plain: poll is the one annotation point (no double hint).
    assert egress.ALLOWLIST_VAR not in be._parse("", "TypeError: ERR_PROXY_TUNNEL: 403 Filtered\n", 1)["text"]


def test_builtin_provider_refusal_names_opencode_ai():
    """Issue (AC2): the built-in provider has no endpoint of its own — its refusal hint names the host it
    connects to (opencode.ai), not only the setting. Without a resolved connection no host is known."""
    be = OpenCodeCliBackend(model="opencode/deepseek-v4.1-flash-free")
    be._config = OpenCodeConfig(provider="opencode", model="deepseek-v4.1-flash-free", builtin=True)
    res = be._annotate_refusal({"status": "failed", "text": "TypeError: ERR_PROXY_TUNNEL: 403 Filtered"})
    assert OPENCODE_BUILTIN_HOST in res["text"] and egress.ALLOWLIST_VAR in res["text"]
    assert OpenCodeCliBackend()._egress_host() == ""  # no config yet: the hint names only the setting


def test_parse_partial_exposes_text_tools_and_tokens_while_running():
    """Live view (ADR 0088): text/tool parts and `step-finish` token sums so far."""
    out = "\n".join(
        [
            _event("step_start", type="step-start"),
            _event("tool_use", type="tool", tool="read"),
            _event("step_finish", type="step-finish", cost=0.25, tokens={"input": 100, "output": 5}),
            _event("text", type="text", text="working"),
        ]
    )
    partial = OpenCodeCliBackend(model="lan/qwen")._parse_partial(out, "")
    assert partial["text"] == "working"
    assert partial["tools"] == ["read"] and partial["tool_calls"][0]["tool"] == "read"
    assert partial["tokens"] == {"input": 100, "output": 5, "cache_read": 0, "cache_write": 0}
    assert partial["cost"] == 0.25 and partial["model_calls"] == 1
