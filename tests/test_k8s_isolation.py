"""Network isolation of execution pods without a cluster: settings, the gate container, the gate's logic.

Against a real cluster, ``tests/test_k8s_isolation_cluster.py`` (marker ``k8s``) proves that the gate
lets pods run only where the step namespace's NetworkPolicies are in force.
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("kubernetes")

from fabrikant import sandbox  # noqa: E402
from fabrikant.k8s import manifests, netcheck  # noqa: E402
from fabrikant.k8s.request import PodRequest  # noqa: E402
from fabrikant.k8s.settings import (  # noqa: E402
    GATE_IMAGE_VAR,
    ISOLATION_VAR,
    PROXY_URL_VAR,
    K8sSettings,
    SettingsError,
    proxy_address,
)

BASE = {"FABRIKANT_K8S_NAMESPACE": "ns", "FABRIKANT_K8S_INSTALLATION": "inst"}
ISOLATED = {**BASE, PROXY_URL_VAR: "http://10.0.0.5:8888", GATE_IMAGE_VAR: "python@sha256:1"}
REQ = PodRequest(session_id="s", image="img", ref="r", cmd=("true",), env_keys=(), in_bundle="/b", out_dir="/o")


# ── settings ──
def test_isolation_is_required_by_default_and_needs_proxy_and_gate_image():
    s = K8sSettings.from_env(ISOLATED)
    assert s.isolated and s.gate_image == "python@sha256:1"
    for missing in (PROXY_URL_VAR, GATE_IMAGE_VAR):
        env = {k: v for k, v in ISOLATED.items() if k != missing}
        with pytest.raises(SettingsError, match=missing):
            K8sSettings.from_env(env)


def test_isolation_can_be_turned_off_explicitly():
    s = K8sSettings.from_env({**BASE, ISOLATION_VAR: "OFF"})
    assert not s.isolated and s.proxy_url == ""
    with pytest.raises(SettingsError, match=ISOLATION_VAR):
        K8sSettings.from_env({**BASE, ISOLATION_VAR: "sometimes"})


@pytest.mark.parametrize(
    "url", ["10.0.0.5:8888", "https://proxy:8888", "http://proxy", "http://:8888", "http://[::1", "proxy"]
)
def test_proxy_url_must_be_http_host_port(url):
    with pytest.raises(SettingsError, match=PROXY_URL_VAR):
        proxy_address(url)


def test_proxy_address_and_resolution(monkeypatch):
    assert proxy_address("http://[fd00::1]:8888") == ("fd00::1", 8888)
    s = K8sSettings.from_env(ISOLATED)
    assert s.with_proxy_ip() is s  # already an address
    named = K8sSettings.from_env({**ISOLATED, PROXY_URL_VAR: "http://egress.steps.svc:8888"})
    monkeypatch.setattr("socket.getaddrinfo", lambda host, port, **kw: [(2, 1, 6, "", ("10.1.2.3", port))])
    assert named.with_proxy_ip().proxy_url == "http://10.1.2.3:8888"
    monkeypatch.setattr("socket.getaddrinfo", lambda host, port, **kw: [(10, 1, 6, "", ("fd00::2", port, 0, 0))])
    assert named.with_proxy_ip().proxy_url == "http://[fd00::2]:8888"

    def unresolvable(*a, **kw):
        raise OSError("no such host")

    monkeypatch.setattr("socket.getaddrinfo", unresolvable)
    with pytest.raises(SettingsError, match="no such host"):
        named.with_proxy_ip()
    assert K8sSettings(namespace="ns", isolation="off").with_proxy_ip().proxy_url == ""


def test_memory_gateway_url_is_validated_resolved_and_keeps_its_path(monkeypatch, caplog):
    from fabrikant.k8s.settings import MEMORY_GATEWAY_URL_VAR, resolve_memory_gateway_url

    with caplog.at_level("WARNING"):
        invalid = K8sSettings.from_env({**ISOLATED, MEMORY_GATEWAY_URL_VAR: "https://s3cr3t@gateway:9000"})
    assert invalid.memory_gateway_url == ""
    assert MEMORY_GATEWAY_URL_VAR in caplog.text and "s3cr3t" not in caplog.text
    with pytest.raises(SettingsError, match=MEMORY_GATEWAY_URL_VAR) as excinfo:
        resolve_memory_gateway_url("https://s3cr3t@gateway:9000")
    assert "s3cr3t" not in str(excinfo.value)
    assert resolve_memory_gateway_url("http://user:pw@10.1.2.3:8767/mcp") == "http://10.1.2.3:8767/mcp"

    settings = K8sSettings.from_env({**ISOLATED, MEMORY_GATEWAY_URL_VAR: "http://gateway.steps.svc:8767"})
    monkeypatch.setattr("socket.getaddrinfo", lambda host, port, **kw: [(2, 1, 6, "", ("10.1.2.3", port))])
    resolved = settings.with_proxy_ip()
    assert resolved.memory_gateway_url == "http://10.1.2.3:8767"
    assert resolved.proxy_url == settings.proxy_url
    assert resolve_memory_gateway_url("http://gateway.steps.svc:8767/mcp") == "http://10.1.2.3:8767/mcp"

    for error in (
        OSError("no such host"),
        socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution"),
        UnicodeError("label empty or too long"),
    ):

        def unresolvable(*a, _error=error, **kw):
            raise _error

        monkeypatch.setattr("socket.getaddrinfo", unresolvable)
        caplog.clear()
        with caplog.at_level("WARNING"):
            failed = settings.with_proxy_ip()
        assert failed.memory_gateway_url == ""
        assert failed.proxy_url == settings.proxy_url
        assert "gateway.steps.svc" in caplog.text and str(error) in caplog.text


def test_memory_gateway_ip_is_exempted_from_the_pod_proxy(monkeypatch):
    settings = K8sSettings.from_env({**ISOLATED, "FABRIKANT_MEMORY_GATEWAY_URL": "http://gateway.steps.svc:8767"})
    monkeypatch.setattr("socket.getaddrinfo", lambda host, port, **kw: [(2, 1, 6, "", ("10.9.8.7", port))])
    resolved = settings.with_proxy_ip()
    env = manifests.container_env(resolved)
    assert env["HTTP_PROXY"] == "http://10.0.0.5:8888"
    assert env["NO_PROXY"] == f"{sandbox.NO_PROXY_HOSTS},10.9.8.7"
    assert env["no_proxy"] == env["NO_PROXY"]
    pod = manifests.execution_pod(resolved, REQ)
    pod_env = {e["name"]: e["value"] for e in pod["spec"]["containers"][0]["env"]}
    assert pod_env["NO_PROXY"] == env["NO_PROXY"] and pod_env["no_proxy"] == env["no_proxy"]


# ── manifest ──
def test_isolated_pod_starts_with_the_gate():
    pod = manifests.execution_pod(K8sSettings.from_env(ISOLATED), REQ)
    [gate] = pod["spec"]["initContainers"]
    assert gate["name"] == manifests.GATE and gate["image"] == "python@sha256:1"
    assert gate["command"][:3] == ["python3", "-I", "-c"] and gate["command"][-1] == netcheck.GATE_FLAG
    assert gate["env"] == [{"name": netcheck.PROXY_ENV, "value": "10.0.0.5:8888"}]
    assert gate["securityContext"] == manifests.CONTAINER_SECURITY
    env = {e["name"]: e["value"] for e in pod["spec"]["containers"][0]["env"]}
    assert env["HTTPS_PROXY"] == "http://10.0.0.5:8888" and env["NO_PROXY"].startswith("localhost")


def test_pod_without_isolation_has_no_gate():
    pod = manifests.execution_pod(K8sSettings.from_env({**BASE, ISOLATION_VAR: "off"}), REQ)
    assert "initContainers" not in pod["spec"]


def test_gate_source_runs_inline_without_the_package(tmp_path):
    """The gate command is self-contained: it runs in a bare interpreter outside the project."""
    cmd = netcheck.gate_command()
    assert cmd[0] == "python3"
    out = subprocess.run([sys.executable, *cmd[1:]], cwd=tmp_path, capture_output=True, text=True, env={})
    assert out.returncode == 1 and "KUBERNETES_SERVICE_HOST is not set" in out.stderr
    assert netcheck.FAILURE_PREFIX in out.stderr


# ── gate logic ──
def _clock(times):
    it = iter(times)
    return lambda: next(it)


def test_wait_until_isolated_waits_for_the_policies():
    answers = iter(["", "refused"])  # first the API answers (not yet isolated), then it is blocked
    connects = lambda host, port, timeout: next(answers) if host == "api" else ""  # noqa: E731
    assert netcheck.wait_until_isolated(("proxy", 1), ("api", 2), connects=connects, sleep=lambda s: None) == ""


def test_wait_until_isolated_reports_open_api_and_missing_proxy():
    connects = lambda host, port, timeout: "" if host == "api" else "timed out"  # noqa: E731
    problem = netcheck.wait_until_isolated(
        ("proxy", 1), ("api", 2), timeout=1, connects=connects, clock=_clock([0, 0, 5]), sleep=lambda s: None
    )
    assert "Kubernetes API is reachable" in problem and "egress proxy is not reachable: timed out" in problem


def test_blocked_checks_and_gate():
    blocked = netcheck.blocked_checks(connects=lambda h, p: "timed out", resolves=lambda n: False)
    assert [c.ok for c in blocked] == [True, True, True]
    leaky = netcheck.blocked_checks(
        connects=lambda h, p: "" if h == netcheck.METADATA_ADDRESS else "timed out", resolves=lambda n: True
    )
    assert [c.name for c in leaky if not c.ok] == ["cloud metadata is blocked", "DNS is blocked"]
    assert netcheck.gate(("p", 1), None) == "KUBERNETES_SERVICE_HOST is not set"
    assert netcheck.gate(("p", 1), ("a", 2), wait=lambda p, a: "open", blocked=lambda: blocked) == "open"
    assert netcheck.gate(("p", 1), ("a", 2), wait=lambda p, a: "", blocked=lambda: blocked) == ""
    problem = netcheck.gate(("p", 1), ("a", 2), wait=lambda p, a: "", blocked=lambda: leaky)
    assert (
        "cloud metadata is blocked: no (connected to 169.254.169.254:80)" in problem and "DNS is blocked: no" in problem
    )


def test_run_checks_of_the_check_pod():
    checks = netcheck.run_checks(
        ("proxy", 8888),
        ("api", 443),
        connects=lambda h, p: "" if h == "proxy" else "timed out",
        resolves=lambda n: False,
        proxy_status=lambda proxy, target: "HTTP/1.0 403 Filtered",
    )
    assert all(c.ok for c in checks) and len(checks) == 7
    open_proxy = netcheck.run_checks(
        ("proxy", 8888), None, connects=lambda h, p: "", resolves=lambda n: True, proxy_status=lambda p, t: ""
    )
    assert [c.ok for c in open_proxy] == [True, False, False, False, False, False]


def test_main_modes(monkeypatch, capsys):
    monkeypatch.delenv(netcheck.PROXY_ENV, raising=False)
    monkeypatch.delenv("KUBERNETES_SERVICE_HOST", raising=False)
    assert netcheck.main([]) == 2
    monkeypatch.setenv(netcheck.PROXY_ENV, "proxy:8888")
    monkeypatch.setattr(netcheck, "run_checks", lambda proxy, api: [netcheck.Check("x", True)])
    assert netcheck.main([]) == 0 and "ok   x" in capsys.readouterr().out
    monkeypatch.setattr(netcheck, "gate", lambda proxy, api, **kw: "")
    assert netcheck.main([netcheck.GATE_FLAG]) == 0
    monkeypatch.setattr(netcheck, "gate", lambda proxy, api, **kw: "open")
    monkeypatch.setattr(netcheck, "TERMINATION_LOG", "/nonexistent/dir/log")
    assert netcheck.main([netcheck.GATE_FLAG]) == 1 and "open" in capsys.readouterr().err
    assert netcheck._address("[fd00::1]:8888") == ("fd00::1", 8888) and netcheck._address("x") is None


# ── proxy configuration of the step namespace chart ──
def test_proxy_config_logs_to_stdout_and_leaves_clients_to_the_policies(tmp_path, monkeypatch):
    from fabrikant import egress
    from fabrikant.k8s import proxyconfig

    monkeypatch.setenv("FABRIKANT_EGRESS_ALLOWLIST", "example.org")
    assert proxyconfig.main([str(tmp_path / "conf")]) == 0
    conf = (tmp_path / "conf" / "tinyproxy.conf").read_text()
    assert "LogFile" not in conf and "\nAllow " not in conf and "FilterDefaultDeny Yes" in conf
    assert f"Port {egress.PROXY_PORT_IN_CONTAINER}" in conf
    assert "example" in (tmp_path / "conf" / "filter.txt").read_text()
    assert proxyconfig.main([]) == 2


def test_proxy_config_reads_the_max_clients_env(tmp_path, monkeypatch):
    """The init container renders ``MaxClients`` from ``FABRIKANT_EGRESS_MAX_CLIENTS`` (chart
    ``egressProxy.maxClients``); an invalid value fails the pod instead of starting a capped proxy."""
    from fabrikant import egress
    from fabrikant.k8s import proxyconfig

    monkeypatch.setenv("FABRIKANT_EGRESS_ALLOWLIST", "example.org")
    monkeypatch.setenv(egress.MAX_CLIENTS_VAR, "256")
    assert proxyconfig.main([str(tmp_path / "conf")]) == 0
    assert "MaxClients 256" in (tmp_path / "conf" / "tinyproxy.conf").read_text()

    monkeypatch.setenv(egress.MAX_CLIENTS_VAR, "0")
    with pytest.raises(RuntimeError, match=egress.MAX_CLIENTS_VAR):
        proxyconfig.main([str(tmp_path / "conf2")])


def test_proxy_config_reads_the_idle_timeout_env(tmp_path, monkeypatch):
    """The init container renders ``Timeout`` from ``FABRIKANT_EGRESS_IDLE_TIMEOUT`` (chart
    ``egressProxy.idleTimeout``); an invalid value fails the pod."""
    from fabrikant import egress
    from fabrikant.k8s import proxyconfig

    monkeypatch.setenv("FABRIKANT_EGRESS_ALLOWLIST", "example.org")
    monkeypatch.setenv(egress.IDLE_TIMEOUT_VAR, "120")
    assert proxyconfig.main([str(tmp_path / "conf")]) == 0
    assert "Timeout 120" in (tmp_path / "conf" / "tinyproxy.conf").read_text()

    monkeypatch.setenv(egress.IDLE_TIMEOUT_VAR, "86401")
    with pytest.raises(RuntimeError, match=egress.IDLE_TIMEOUT_VAR):
        proxyconfig.main([str(tmp_path / "conf2")])


def test_proxy_config_reads_the_https_only_env(tmp_path, monkeypatch):
    """The init container renders only ``ConnectPort 443`` from ``FABRIKANT_EGRESS_HTTPS_ONLY`` (chart
    ``egressProxy.httpsOnly`` / ``chat.httpsOnly``); an invalid value fails the pod."""
    from fabrikant import egress
    from fabrikant.k8s import proxyconfig

    monkeypatch.setenv("FABRIKANT_EGRESS_ALLOWLIST", "example.org")
    monkeypatch.setenv(egress.HTTPS_ONLY_VAR, "true")
    assert proxyconfig.main([str(tmp_path / "conf")]) == 0
    conf = (tmp_path / "conf" / "tinyproxy.conf").read_text()
    assert "ConnectPort 443" in conf and "ConnectPort 80" not in conf

    monkeypatch.setenv(egress.HTTPS_ONLY_VAR, "maybe")
    with pytest.raises(RuntimeError, match=egress.HTTPS_ONLY_VAR):
        proxyconfig.main([str(tmp_path / "conf2")])


def test_netcheck_checks_connect_to_port_80_when_https_only(monkeypatch):
    """With ``FABRIKANT_NETCHECK_HTTPS_ONLY`` the check pod proves CONNECT to port 80 is refused: only an explicit
    403 passes; a 200 or no answer (timeout) fails the check."""
    calls: list[str] = []

    def status(proxy, target):
        calls.append(target)
        return "HTTP/1.1 403 Forbidden" if target.endswith(":80") else "HTTP/1.1 403 Filtered"

    checks = netcheck.run_checks(
        ("proxy", 8888),
        None,
        connects=lambda h, p: "refused",
        resolves=lambda n: False,
        proxy_status=status,
        https_only=True,
    )
    assert any(c.name == f"the proxy refuses {netcheck.HTTPS_ONLY_PROBE}" and c.ok for c in checks)
    leaked = netcheck.run_checks(
        ("proxy", 8888),
        None,
        connects=lambda h, p: "refused",
        resolves=lambda n: False,
        proxy_status=lambda p, t: "HTTP/1.1 200 Connection established",
        https_only=True,
    )
    assert not [c for c in leaked if c.name == f"the proxy refuses {netcheck.HTTPS_ONLY_PROBE}"][0].ok
    silent = netcheck.run_checks(
        ("proxy", 8888),
        None,
        connects=lambda h, p: "refused",
        resolves=lambda n: False,
        proxy_status=lambda p, t: "",
        https_only=True,
    )
    probe = [c for c in silent if c.name == f"the proxy refuses {netcheck.HTTPS_ONLY_PROBE}"][0]
    assert not probe.ok and probe.detail == netcheck.NO_ANSWER
    # The env flag reaches run_checks from main().
    seen: list[bool] = []
    monkeypatch.setenv(netcheck.PROXY_ENV, "proxy:8888")
    monkeypatch.setenv(netcheck.HTTPS_ONLY_ENV, "1")
    monkeypatch.setattr(netcheck, "run_checks", lambda p, a, **kw: seen.append(kw.get("https_only", False)) or [])
    assert netcheck.main([]) == 0 and seen == [True]


def test_the_execution_env_cannot_turn_isolation_off(monkeypatch):
    """A step's `env:` names the isolation setting: the client still reads the server's (review finding)."""
    from fabrikant.k8s.runtime import KubernetesRuntime
    from fabrikant.k8s.settings import ClientProcessEnv

    for key in list(os.environ):
        monkeypatch.delenv(key)
    for key, value in ISOLATED.items():
        monkeypatch.setenv(key, value)
    step_env = {ISOLATION_VAR: "off", PROXY_URL_VAR: "", GATE_IMAGE_VAR: "", "FABRIKANT_K8S_INSTALLATION": "x"}
    environ = KubernetesRuntime().process_env(step_env)
    settings = K8sSettings.from_env(ClientProcessEnv.from_environ(environ).client)
    assert settings.isolated and settings.proxy_url == ISOLATED[PROXY_URL_VAR] and settings.installation == "inst"


# ── the chat profile (ADR 0078 "Chat copilot") ──
CHAT_SETTINGS = {**ISOLATED, "FABRIKANT_K8S_CHAT_PROXY_URL": "http://10.0.0.9:8888"}


def _chat_request(**kw):
    from fabrikant.k8s.request import PodRequest

    base = {
        "session_id": "s1",
        "image": "img",
        "ref": "r",
        "cmd": ("claude",),
        "env_keys": ("FABRIKANT_CHAT_MCP_TOKEN",),
        "in_bundle": "/b",
        "out_dir": "/o",
        "profile": "chat",
        "mcp_url": "http://mcp.srv.svc:8766",
    }
    return PodRequest(**{**base, **kw})


def test_chat_pod_has_its_own_label_proxy_and_gate():
    from fabrikant.k8s import manifests

    settings = K8sSettings.from_env(CHAT_SETTINGS)
    pod = manifests.execution_pod(settings, _chat_request())
    assert pod["metadata"]["labels"][manifests.LABEL_COMPONENT] == manifests.CHAT_COMPONENT
    env = {e["name"]: e["value"] for e in pod["spec"]["containers"][0]["env"]}
    assert env["HTTPS_PROXY"] == "http://10.0.0.9:8888" and env["NO_PROXY"] == "localhost,127.0.0.1,::1"
    gate = {e["name"]: e["value"] for e in pod["spec"]["initContainers"][0]["env"]}
    step_host, step_port = proxy_address(settings.proxy_url)
    assert gate == {
        netcheck.PROXY_ENV: "10.0.0.9:8888",
        netcheck.UNREACHABLE_ENV: f"{step_host}:{step_port}",
        netcheck.MCP_ENV: "http://mcp.srv.svc:8766",
    }
    # The token travels in the memory-only env file (ADR 0075 §4): only its key is in the request, never in the pod.
    assert "FABRIKANT_CHAT_MCP_TOKEN" not in str(pod)
    assert "chat-sandbox" in manifests.selector(settings) and "sandbox" in manifests.selector(settings)


def test_step_pods_keep_the_step_proxy():
    from fabrikant.k8s import manifests

    settings = K8sSettings.from_env(CHAT_SETTINGS)
    pod = manifests.execution_pod(settings, _chat_request(profile="", mcp_url=""))
    assert pod["metadata"]["labels"][manifests.LABEL_COMPONENT] == manifests.COMPONENT
    gate = {e["name"] for e in pod["spec"]["initContainers"][0]["env"]}
    assert gate == {netcheck.PROXY_ENV}


def test_chat_gate_checks():
    def connects(host, port):
        return "" if (host, port) == ("step", 8888) else "refused"

    def via(proxy, url):
        return "HTTP/1.0 401 Unauthorized\r\nServer: fabrikant-chat-mcp Python/3.12"

    checks = netcheck.chat_checks(("chat", 8888), ("step", 8888), "http://mcp:8766", connects, via)
    assert [(c.name, c.ok) for c in checks] == [
        ("the step egress proxy is blocked", False),
        ("the chat MCP endpoint is reachable through the chat proxy", True),
    ]
    refused = netcheck.mcp_reachable(
        ("chat", 8888), "http://mcp:8766", lambda p, u: "HTTP/1.1 403 Filtered\r\nServer: tinyproxy"
    )
    assert not refused.ok and "403" in refused.detail
    problem = netcheck.gate(("chat", 8888), ("api", 443), wait=lambda p, a: "", blocked=list, extra=lambda: checks)
    assert "step egress proxy" in problem


def test_chat_proxy_config_renders_only_the_chat_allowlist(tmp_path, monkeypatch):
    from fabrikant.k8s import proxyconfig

    monkeypatch.setenv("FABRIKANT_CHAT_MCP_URL", "http://fab-chat-mcp.srv.svc:8766")
    monkeypatch.setenv("FABRIKANT_EGRESS_ALLOWLIST", "agents-only.example")
    assert proxyconfig.main(["--profile", "chat", str(tmp_path)]) == 0
    flt = (tmp_path / "filter.txt").read_text()
    assert "fab-chat-mcp" in flt and "api\\\\.anthropic\\\\.com" in flt.replace("\\", "\\\\")
    assert "agents-only" not in flt and "github" not in flt.replace("githubcopilot", "")
    assert proxyconfig.main(["--profile", "x", str(tmp_path)]) == 2


def test_chat_proxy_url_is_validated():
    with pytest.raises(SettingsError, match="FABRIKANT_K8S_CHAT_PROXY_URL"):
        K8sSettings.from_env({**ISOLATED, "FABRIKANT_K8S_CHAT_PROXY_URL": "https://x"})


def test_netcheck_knows_the_mcp_path_without_importing_it():
    from fabrikant.copilot import mcp_http

    assert netcheck.MCP_PATH == mcp_http.PATH
    seen = []
    netcheck.mcp_reachable(("p", 1), "http://mcp:8766/", lambda proxy, url: seen.append(url) or "")
    assert seen == ["http://mcp:8766/api/chat/mcp"]


def test_chat_command_takes_the_mcp_url_from_the_settings_snapshot(monkeypatch):
    """An explicitly constructed K8sSettings is honoured: the environment is not read again."""
    from fabrikant.k8s.runtime import KubernetesRuntime

    monkeypatch.delenv("FABRIKANT_CHAT_MCP_URL", raising=False)
    settings = K8sSettings(
        namespace="ns", chat_proxy_url="http://10.0.0.9:8888", chat_mcp_url="http://mcp.srv.svc:8766"
    )
    ex = sandbox.Exchange(tmpdir=Path("/x/ex"), base="b", ref="refs/x", session_id="s")
    rt = KubernetesRuntime(settings)
    chat = PodRequest.from_json(
        rt.command(sandbox.SandboxConfig(image="i", egress=sandbox.EGRESS_CHAT), "s", ["c"], ex, {})[-1]
    )
    assert (chat.profile, chat.mcp_url) == (sandbox.EGRESS_CHAT, "http://mcp.srv.svc:8766")
    agent = PodRequest.from_json(
        rt.command(sandbox.SandboxConfig(image="i", egress=sandbox.EGRESS_AGENT), "s", ["c"], ex, {})[-1]
    )
    assert (agent.profile, agent.mcp_url) == ("", "")


def test_unknown_profiles_fail_closed():
    settings = K8sSettings.from_env(CHAT_SETTINGS)
    with pytest.raises(SettingsError, match="agent"):
        settings.profile_proxy("agent")
    with pytest.raises(ValueError, match="Chat"):
        manifests.component("Chat")
    with pytest.raises(ValueError, match="bogus"):
        manifests.execution_pod(settings, _chat_request(profile="bogus"))
    with pytest.raises(ValueError, match="bogus"):
        PodRequest.from_json(_chat_request(profile="bogus").to_json())
    assert PodRequest.from_json(_chat_request().to_json()).profile == sandbox.EGRESS_CHAT
    assert settings.profile_proxy("") == settings.proxy_url


def test_memory_gateway_token_never_reaches_the_sandbox(monkeypatch):
    """The gateway credential stays server/gateway side: not in the pod, env file or agent env."""
    from fabrikant import agentenv
    from fabrikant.k8s import client

    token = "gateway-secret-value"
    monkeypatch.setenv("FABRIKANT_MEMORY_GATEWAY_TOKEN", token)
    monkeypatch.setenv("FABRIKANT_AGENT_ENV_EXTRA", "FABRIKANT_MEMORY_GATEWAY_TOKEN")
    settings = K8sSettings.from_env(ISOLATED)
    req = PodRequest(
        session_id="s",
        image="img",
        ref="r",
        cmd=("true",),
        env_keys=("FABRIKANT_MEMORY_GATEWAY_TOKEN", "TOKEN"),
        in_bundle="/b",
        out_dir="/o",
    )
    pod = manifests.execution_pod(settings, req)
    assert token not in str(pod)
    assert "FABRIKANT_MEMORY_GATEWAY_TOKEN" not in str(pod)
    assert token.encode() not in client.env_file(
        req.env_keys,
        {"FABRIKANT_MEMORY_GATEWAY_TOKEN": token, "TOKEN": "ok"},
        manifests.container_env(settings, req.profile),
    )
    assert "FABRIKANT_MEMORY_GATEWAY_TOKEN" not in agentenv.build_agent_env()
