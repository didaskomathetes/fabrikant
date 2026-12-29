"""Egress proxy lifecycle: state/health, ensuring before runs, server start + health, step preflight."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from fabrikant import egress, sandbox
from fabrikant.backends._oneshot import OneShotCliBackend
from fabrikant.execution import registry
from fabrikant.runmodel import FailureKind
from fabrikant.server import FabrikantHandler, endpoints_auth
from fabrikant.server import handler as server
from fabrikant.steps import agent_session, shell


def _state(profile=egress.AGENT_PROFILE, *, running=False, port_open=False, error=""):
    return egress.ProxyState(profile.name, profile.container, profile.port, running, port_open, error)


# ---------------------------------------------------------------- proxy state / health
def test_proxy_state_healthy_and_to_dict(monkeypatch):
    monkeypatch.setattr(egress, "is_running", lambda profile: True)
    monkeypatch.setattr(egress, "_port_open", lambda port: True)
    state = egress.proxy_state(env={})
    assert state.healthy is True
    assert state.to_dict() == {
        "profile": "agent",
        "container": egress.PROXY_CONTAINER,
        "port": egress.DEFAULT_PORT,
        "running": True,
        "port_open": True,
        "ok": True,
        "error": "",
    }


def test_proxy_state_invalid_port_is_reported_without_probing(monkeypatch):
    monkeypatch.setattr(egress, "_port_open", lambda port: pytest.fail("must not probe an invalid port"))
    state = egress.proxy_state(env={egress.PORT_VAR: "0"})
    assert state.running is False and state.port_open is False and state.healthy is False
    assert state.port == 0 and egress.PORT_VAR in state.error


def test_proxy_state_running_check_error_is_reported_without_port_probe(monkeypatch):
    def boom(profile):
        raise RuntimeError("docker unavailable")

    monkeypatch.setattr(egress, "is_running", boom)
    monkeypatch.setattr(egress, "_port_open", lambda port: pytest.fail("must not probe when docker failed"))
    state = egress.proxy_state(env={})
    assert state.running is False and state.port_open is False
    assert state.error == "docker unavailable" and state.healthy is False


def test_proxy_state_stopped_and_port_closed(monkeypatch):
    monkeypatch.setattr(egress, "is_running", lambda profile: False)
    monkeypatch.setattr(egress, "_port_open", lambda port: False)
    state = egress.proxy_state(env={})
    assert state.running is False and state.port_open is False and state.healthy is False
    assert state.error == ""


def test_proxy_states_includes_chat_only_when_configured(monkeypatch):
    monkeypatch.setattr(egress, "proxy_state", lambda profile, env=None: _state(profile, running=True, port_open=True))
    assert list(egress.proxy_states(env={})) == ["agent"]
    states = egress.proxy_states(env={egress.CHAT_MCP_URL_VAR: "https://fabrikant.example"})
    assert list(states) == ["agent", "chat"]
    assert states["chat"].container == egress.CHAT_PROXY_CONTAINER


@pytest.mark.parametrize(
    ("agent_healthy", "chat_healthy", "ok"),
    [(True, True, True), (True, False, False), (False, True, False)],
)
def test_health_ok_only_when_all_configured_proxies_are_healthy(monkeypatch, agent_healthy, chat_healthy, ok):
    monkeypatch.setattr(
        egress,
        "proxy_states",
        lambda env=None: {
            "agent": _state(egress.AGENT_PROFILE, running=agent_healthy, port_open=agent_healthy),
            "chat": _state(egress.CHAT_PROFILE, running=chat_healthy, port_open=chat_healthy),
        },
    )
    payload = egress.health(env={})
    assert payload["ok"] is ok and payload["degraded"] is (not ok)
    assert set(payload["proxies"]) == {"agent", "chat"}
    assert payload["proxies"]["agent"]["ok"] is agent_healthy


# ---------------------------------------------------------------- ensure_running
def test_ensure_running_keeps_healthy_proxy_untouched(monkeypatch):
    monkeypatch.setattr(egress, "proxy_state", lambda profile, env=None: _state(running=True, port_open=True))
    monkeypatch.setattr(egress, "start", lambda cfg: pytest.fail("healthy proxy must not be started"))
    assert egress.ensure_running(env={}) == "running"


def test_ensure_running_refuses_to_recreate_running_proxy_with_closed_port(monkeypatch):
    monkeypatch.setattr(egress, "proxy_state", lambda profile, env=None: _state(running=True, port_open=False))
    monkeypatch.setattr(egress, "start", lambda cfg: pytest.fail("running proxy must not be recreated"))
    with pytest.raises(egress.EgressProxyError) as exc_info:
        egress.ensure_running(env={})
    assert egress.PROXY_CONTAINER in str(exc_info.value)
    assert str(egress.DEFAULT_PORT) in str(exc_info.value)


def test_ensure_running_reports_running_proxy_error(monkeypatch):
    monkeypatch.setattr(egress, "proxy_state", lambda profile, env=None: _state(running=True, error="inspect failed"))
    monkeypatch.setattr(egress, "start", lambda cfg: pytest.fail("running proxy must not be recreated"))
    with pytest.raises(egress.EgressProxyError, match="inspect failed"):
        egress.ensure_running(env={})


def test_ensure_running_starts_stopped_proxy_once(monkeypatch):
    seen = []
    monkeypatch.setattr(egress, "proxy_state", lambda profile, env=None: _state())
    monkeypatch.setattr(egress, "start", lambda cfg: seen.append(cfg) or cfg.profile.container)
    env = {egress.PORT_VAR: "9911"}
    assert egress.ensure_running(env=env) == "started"
    assert len(seen) == 1
    assert seen[0].profile is egress.AGENT_PROFILE and seen[0].port == 9911


@pytest.mark.parametrize("error", [RuntimeError("boom"), OSError("no socket")])
def test_ensure_running_wraps_start_failure(monkeypatch, error):
    monkeypatch.setattr(egress, "proxy_state", lambda profile, env=None: _state())
    monkeypatch.setattr(egress, "start", lambda cfg: (_ for _ in ()).throw(error))
    with pytest.raises(egress.EgressProxyError) as exc_info:
        egress.ensure_running(env={})
    text = str(exc_info.value)
    assert egress.PROXY_CONTAINER in text and str(error) in text


def test_ensure_running_wraps_invalid_config_failure(monkeypatch):
    monkeypatch.setattr(egress, "proxy_state", lambda profile, env=None: _state())
    monkeypatch.setattr(egress, "start", lambda cfg: pytest.fail("invalid config must not start"))
    with pytest.raises(egress.EgressProxyError, match=egress.PORT_VAR):
        egress.ensure_running(env={egress.PORT_VAR: "bad"})


# ---------------------------------------------------------------- server start + health
class _LocalRuntime:
    name = "docker"
    isolated = True

    def __init__(self, problem=None):
        self.problem = problem

    def diagnose(self):
        return self.problem

    def sweep(self):
        return 0


def test_server_start_ensures_local_proxy(monkeypatch, logs):
    monkeypatch.delenv(egress.CHAT_MCP_URL_VAR, raising=False)
    monkeypatch.setattr(server, "create_runtime", lambda: _LocalRuntime())
    calls = []
    monkeypatch.setattr(egress, "ensure_running", lambda profile: calls.append(profile) or "started")
    server._check_sandbox_runtime()
    assert calls == [egress.AGENT_PROFILE]
    out = logs()
    assert egress.PROXY_CONTAINER in out and "started" in out


def test_server_start_logs_proxy_problem_and_continues(monkeypatch, logs):
    monkeypatch.delenv(egress.CHAT_MCP_URL_VAR, raising=False)
    monkeypatch.setattr(server, "create_runtime", lambda: _LocalRuntime())
    monkeypatch.setattr(
        egress, "ensure_running", lambda profile: (_ for _ in ()).throw(egress.EgressProxyError("down"))
    )
    server._check_sandbox_runtime()
    out = logs()
    assert egress.PROXY_CONTAINER in out and "down" in out


def test_server_start_includes_configured_chat_proxy(monkeypatch, logs):
    monkeypatch.setenv(egress.CHAT_MCP_URL_VAR, "https://fabrikant.example")
    monkeypatch.setattr(server, "create_runtime", lambda: _LocalRuntime())
    calls = []

    def ensure(profile):
        calls.append(profile)
        if profile is egress.CHAT_PROFILE:
            raise egress.EgressProxyError("chat down")
        return "running"

    monkeypatch.setattr(egress, "ensure_running", ensure)
    server._check_sandbox_runtime()
    assert calls == [egress.AGENT_PROFILE, egress.CHAT_PROFILE]
    out = logs()
    assert egress.PROXY_CONTAINER in out and egress.CHAT_PROXY_CONTAINER in out and "chat down" in out


def test_server_start_skips_proxy_ensure_when_runtime_has_problem(monkeypatch, logs):
    monkeypatch.setattr(server, "create_runtime", lambda: _LocalRuntime("no docker"))
    monkeypatch.setattr(egress, "ensure_running", lambda profile: pytest.fail("must not ensure with runtime problem"))
    server._check_sandbox_runtime()
    assert "no docker" in logs()


def test_server_start_skips_proxy_ensure_for_non_local_runtime(monkeypatch, logs):
    class _K8s:
        name = "kubernetes"
        isolated = True

        def diagnose(self):
            return None

        def sweep(self):
            return 0

    monkeypatch.setattr(server, "create_runtime", lambda: _K8s())
    monkeypatch.setattr(egress, "ensure_running", lambda profile: pytest.fail("k8s has no local proxy"))
    server._check_sandbox_runtime()
    assert logs() == ""


def _health_payload(monkeypatch, health, *, runtime="docker"):
    monkeypatch.setenv(registry.RUNTIME_VAR, runtime)
    monkeypatch.setattr(endpoints_auth.egress, "health", lambda: health)
    handler = object.__new__(FabrikantHandler)
    sent = []
    handler._json = lambda obj, code=200, headers=None: sent.append((obj, code))
    handler._get_health()
    assert sent[0][1] == 200
    return sent[0][0]


def test_health_endpoint_reports_proxy_degradation(monkeypatch):
    proxies = {"agent": {"ok": False, "running": False, "port_open": False}}
    payload = _health_payload(monkeypatch, {"ok": False, "degraded": True, "proxies": proxies})
    assert payload["ok"] is True and payload["time"]
    assert payload["status"] == "degraded" and payload["degraded"] is True
    assert payload["egress"] == proxies


def test_health_endpoint_reports_ok_proxy_state(monkeypatch):
    proxies = {"agent": {"ok": True, "running": True, "port_open": True}}
    payload = _health_payload(monkeypatch, {"ok": True, "degraded": False, "proxies": proxies})
    assert payload["status"] == "ok" and payload["degraded"] is False
    assert payload["egress"] == proxies


def test_health_endpoint_skips_local_proxy_probe_on_kubernetes(monkeypatch):
    monkeypatch.setenv(registry.RUNTIME_VAR, "kubernetes")
    monkeypatch.setattr(endpoints_auth.egress, "health", lambda: pytest.fail("must not probe local proxy on k8s"))
    handler = object.__new__(FabrikantHandler)
    sent = []
    handler._json = lambda obj, code=200, headers=None: sent.append((obj, code))
    handler._get_health()
    payload = sent[0][0]
    assert payload["status"] == "ok" and payload["degraded"] is False and payload["egress"] == {}


# ---------------------------------------------------------------- step preflight
class _FakeBackend:
    name = "fake"

    def health(self):
        return False

    def diagnose(self):
        return "backend reached"

    def unhealthy_kind(self):
        return FailureKind.ENVIRONMENT


def _fake_agent_module(create_backend):
    return SimpleNamespace(create_backend=create_backend, OneShotCliBackend=OneShotCliBackend)


@pytest.mark.parametrize("runtime", ["docker", "podman", "kubernetes"])
def test_agent_step_ensures_proxy_only_on_local_runtime(monkeypatch, runtime):
    monkeypatch.setenv("FABRIKANT_SANDBOX", "1")
    monkeypatch.setenv(registry.RUNTIME_VAR, runtime)
    calls = []
    monkeypatch.setattr(agent_session.egress, "ensure_running", lambda profile: calls.append(profile) or "running")
    monkeypatch.setattr(
        agent_session,
        "_a",
        lambda: _fake_agent_module(lambda *a, **k: _FakeBackend()),
    )
    result = agent_session._step_agent_backend(
        {"workdir": "/tmp"}, {"name": "a", "backend": "claude_code", "model": "m"}, lambda m: None, "claude_code", "p"
    )
    assert result["ok"] is False and result["summary"] == "backend reached"
    assert calls == ([egress.AGENT_PROFILE] if runtime in egress.LOCAL_RUNTIMES else [])


def test_agent_step_proxy_failure_is_environment_before_backend(monkeypatch):
    monkeypatch.setenv("FABRIKANT_SANDBOX", "1")
    monkeypatch.setenv(registry.RUNTIME_VAR, "docker")
    monkeypatch.setattr(
        agent_session.egress,
        "ensure_running",
        lambda profile: (_ for _ in ()).throw(egress.EgressProxyError("proxy unavailable")),
    )

    def boom(*a, **k):
        raise pytest.fail("create_backend must not be called")

    monkeypatch.setattr(agent_session, "_a", lambda: _fake_agent_module(boom))
    emits = []
    result = agent_session._step_agent_backend(
        {"workdir": "/tmp"}, {"name": "a", "backend": "claude_code", "model": "m"}, emits.append, "claude_code", "p"
    )
    assert result["ok"] is False and result["failure_kind"] == FailureKind.ENVIRONMENT.value
    assert "proxy unavailable" in result["summary"]
    assert any("proxy unavailable" in line for line in emits)


def test_agent_step_skips_proxy_when_sandbox_off(monkeypatch):
    monkeypatch.delenv("FABRIKANT_SANDBOX", raising=False)
    monkeypatch.setenv(registry.RUNTIME_VAR, "docker")
    monkeypatch.setattr(agent_session.egress, "ensure_running", lambda profile: pytest.fail("sandbox off"))
    monkeypatch.setattr(
        agent_session,
        "_a",
        lambda: _fake_agent_module(lambda *a, **k: _FakeBackend()),
    )
    result = agent_session._step_agent_backend(
        {"workdir": "/tmp"},
        {"name": "a", "backend": "opencode", "model": "m", "endpoint": "http://e"},
        lambda m: None,
        "opencode",
        "p",
    )
    assert result["summary"] == "backend reached"


def _fake_run_shell(monkeypatch):
    calls = []

    def run(session_id, cmd, workdir, env, timeout, helper_files=()):
        calls.append(cmd)
        return SimpleNamespace(returncode=0, stdout="ok\n", stderr="")

    monkeypatch.setattr(sandbox, "run_shell", run)
    return calls


@pytest.mark.parametrize("runtime", ["docker", "podman", "kubernetes"])
def test_shell_step_ensures_proxy_only_on_local_runtime(tmp_path, monkeypatch, runtime):
    monkeypatch.setenv("FABRIKANT_SANDBOX", "1")
    monkeypatch.setenv(registry.RUNTIME_VAR, runtime)
    calls = []
    monkeypatch.setattr(shell.egress, "ensure_running", lambda profile: calls.append(profile) or "running")
    ran = _fake_run_shell(monkeypatch)
    result = shell._step_shell(
        {"workdir": str(tmp_path)}, {"type": "shell", "cmd": "echo hi", "sandboxed": True}, lambda m: None
    )
    assert result["ok"] is True and ran == ["echo hi"]
    assert calls == ([egress.AGENT_PROFILE] if runtime in egress.LOCAL_RUNTIMES else [])


def test_shell_step_proxy_failure_is_environment_before_command(tmp_path, monkeypatch):
    monkeypatch.setenv("FABRIKANT_SANDBOX", "1")
    monkeypatch.setenv(registry.RUNTIME_VAR, "docker")
    monkeypatch.setattr(
        shell.egress,
        "ensure_running",
        lambda profile: (_ for _ in ()).throw(egress.EgressProxyError("proxy unavailable")),
    )
    monkeypatch.setattr(sandbox, "run_shell", lambda *a, **k: pytest.fail("command must not run"))
    emits = []
    result = shell._step_shell(
        {"workdir": str(tmp_path)}, {"type": "shell", "cmd": "echo hi", "sandboxed": True}, emits.append
    )
    assert result["ok"] is False and result["failure_kind"] == FailureKind.ENVIRONMENT.value
    assert result["reason"] == "egress-proxy" and result["exit_code"] == 1
    assert "proxy unavailable" in result["summary"]
    assert any("proxy unavailable" in line for line in emits)


def test_shell_step_skips_proxy_when_not_sandboxed_or_sandbox_off(tmp_path, monkeypatch):
    monkeypatch.delenv("FABRIKANT_SANDBOX", raising=False)
    monkeypatch.setenv(registry.RUNTIME_VAR, "docker")
    monkeypatch.setattr(shell.egress, "ensure_running", lambda profile: pytest.fail("no sandbox proxy check"))
    result = shell._step_shell(
        {"workdir": str(tmp_path)}, {"type": "shell", "cmd": "echo hi", "sandboxed": True}, lambda m: None
    )
    assert result["ok"] is True
