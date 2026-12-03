"""Network isolation of execution pods is in force on a real cluster (ADR 0075 decision 6, #115, #140).

Marker ``k8s``; needs the step namespace chart (``deploy/helm/fabrikant-steps``) in the test namespace and the
isolation settings of ``conftest.use_kubernetes_runtime``. ``FABRIKANT_TEST_K8S_OPEN_NAMESPACE`` names a second
namespace *without* the chart's NetworkPolicies, where the isolation gate must refuse to start a pod.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
from conftest import K8S_PROXY_URL_ENV, K8S_REQUIRED_ENV, use_kubernetes_runtime

from fabrikant.execution import ExecutionRequest, runtime_for
from fabrikant.execution.runner import run

pytestmark = pytest.mark.k8s

OPEN_NAMESPACE_ENV = "FABRIKANT_TEST_K8S_OPEN_NAMESPACE"
TIMEOUT_S = 240
# From inside the execution pod (busybox tools of the stub image). Direct connections bypass the proxy variables.
_PROBES = r"""
reach() {  # any HTTP answer, even an error status, means the address is reachable
  out=$(env -u http_proxy -u https_proxy -u HTTP_PROXY -u HTTPS_PROXY wget -T 3 -O /dev/null "$1" 2>&1) && return 0
  case "$out" in *HTTP/*|*"returned error"*) return 0 ;; esac
  return 1
}
reach http://1.1.1.1/ && echo OPEN-internet
reach http://169.254.169.254/ && echo OPEN-metadata
reach "http://$KUBERNETES_SERVICE_HOST:$KUBERNETES_SERVICE_PORT/" && echo OPEN-api
timeout 3 nslookup kubernetes.default.svc.cluster.local >/dev/null 2>&1 && echo OPEN-dns
wget -q -T 5 -O /dev/null http://netcheck.invalid/ && echo OPEN-proxy-allowlist
test -n "$HTTPS_PROXY" || echo NO-PROXY
echo probed
"""


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    subprocess.run(["git", "init", "-q", "-b", "main", str(tmp_path)], check=True)
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "i"],
        cwd=tmp_path,
        check=True,
    )
    return tmp_path


def _isolated_runtime(monkeypatch) -> None:
    use_kubernetes_runtime(monkeypatch)
    if not os.environ.get(K8S_PROXY_URL_ENV):
        pytest.skip("network isolation is not configured (see conftest.use_kubernetes_runtime)")


def _request(session_id: str, cmd: str, workdir: Path) -> ExecutionRequest:
    env = {"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"}
    return ExecutionRequest(
        session_id=session_id, cmd=("sh", "-c", cmd), workdir=str(workdir), env=env, shell_step=True
    )


def test_only_the_allowlist_proxy_is_reachable_from_an_execution(monkeypatch, repo):
    _isolated_runtime(monkeypatch)
    p = run(runtime_for(True), _request("k8s-isolation-probes", _PROBES, repo), TIMEOUT_S)
    assert p.stdout.splitlines() == ["probed"], p.stdout + p.stderr


def test_the_gate_refuses_a_namespace_without_policies(monkeypatch, repo):
    """In a namespace without the chart's NetworkPolicies the pod fails before any command runs."""
    _isolated_runtime(monkeypatch)
    _open_namespace(monkeypatch)
    monkeypatch.setenv("FABRIKANT_K8S_STARTUP_TIMEOUT", str(TIMEOUT_S))
    execution = runtime_for(True).start(_request("k8s-isolation-gate", "echo SHOULD-NOT-RUN", repo))
    try:
        p = subprocess.run(
            execution.argv, cwd=execution.cwd, env=execution.env, capture_output=True, text=True, timeout=TIMEOUT_S + 60
        )
    finally:
        execution.discard()
    assert p.returncode == 125 and "SHOULD-NOT-RUN" not in p.stdout
    assert "network isolation check failed" in p.stderr, p.stderr


def _open_namespace(monkeypatch) -> str:
    namespace = os.environ.get(OPEN_NAMESPACE_ENV)
    if not namespace:
        if os.environ.get(K8S_REQUIRED_ENV):
            pytest.fail(f"Kubernetes tests are required here: {OPEN_NAMESPACE_ENV} is not set")
        pytest.skip(f"{OPEN_NAMESPACE_ENV} is not set")
    monkeypatch.setenv("FABRIKANT_K8S_NAMESPACE", namespace)
    return namespace


def test_the_probes_see_an_open_network(monkeypatch, repo):
    """Control for the probes above: without the policies (and with isolation off) they do see the API and DNS."""
    use_kubernetes_runtime(monkeypatch)
    _open_namespace(monkeypatch)
    monkeypatch.setenv("FABRIKANT_K8S_NETWORK_ISOLATION", "off")
    monkeypatch.setenv("FABRIKANT_K8S_PROXY_URL", "")
    p = run(runtime_for(True), _request("k8s-isolation-control", _PROBES, repo), TIMEOUT_S)
    lines = p.stdout.splitlines()
    assert {"OPEN-api", "OPEN-dns", "NO-PROXY", "probed"} <= set(lines), p.stdout + p.stderr
