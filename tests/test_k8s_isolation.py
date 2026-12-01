"""Network isolation of execution pods without a cluster: settings, the gate container, the gate's logic.

Against a real cluster, ``tests/test_k8s_isolation_cluster.py`` (marker ``k8s``) proves that the gate
lets pods run only where the step namespace's NetworkPolicies are in force.
"""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

pytest.importorskip("kubernetes")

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
    monkeypatch.setattr(netcheck, "gate", lambda proxy, api: "")
    assert netcheck.main([netcheck.GATE_FLAG]) == 0
    monkeypatch.setattr(netcheck, "gate", lambda proxy, api: "open")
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
