"""Kubernetes sandbox runtime without a cluster: settings, manifests, env handover, client flow, bounded reads.

The behaviour against a real cluster is covered by the runtime contract suite and the ``develop`` end to end
test (marker ``k8s``).
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import re
import select
import shlex
import socket
import subprocess
import tarfile
import threading
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace as NS
from typing import Any, cast

import pytest

pytest.importorskip("kubernetes")

import websocket  # noqa: E402
from kubernetes import client as k8s_client  # noqa: E402
from kubernetes.client.exceptions import ApiException  # noqa: E402
from kubernetes.stream import ws_client  # noqa: E402
from kubernetes.stream.ws_client import ERROR_CHANNEL, STDERR_CHANNEL, STDOUT_CHANNEL  # noqa: E402
from urllib3.exceptions import ConnectTimeoutError, MaxRetryError  # noqa: E402
from websocket import ABNF  # noqa: E402

from fabrikant import gitops, sandbox, token_refresh  # noqa: E402
from fabrikant.backends import ClaudeCodeBackend, CodexBackend, CopilotBackend  # noqa: E402
from fabrikant.execution import registry as runtime_registry  # noqa: E402
from fabrikant.execution.port import EX_UNAVAILABLE, NOT_STARTED_FILE  # noqa: E402
from fabrikant.hosting import spec_context  # noqa: E402
from fabrikant.i18n import t  # noqa: E402
from fabrikant.k8s import client, cluster, manifests, runtime  # noqa: E402
from fabrikant.k8s.request import PodRequest, pod_name, run_label, session_label  # noqa: E402
from fabrikant.k8s.settings import (  # noqa: E402
    EXECUTION_ENV_PREFIX,
    ClientProcessEnv,
    K8sSettings,
    SettingsError,
    client_env,
)

SETTINGS = K8sSettings(namespace="ns", proxy_url="http://10.0.0.5:8888", gate_image="python@sha256:1")
_OK_STATUS = b"status: Success\n"
_BASE_ENV = {
    "FABRIKANT_K8S_NAMESPACE": "ns",
    "FABRIKANT_K8S_INSTALLATION": "inst",
    "FABRIKANT_K8S_NETWORK_ISOLATION": "off",
}


@pytest.fixture(autouse=True)
def _no_stop_retry(monkeypatch):
    """No delayed second look of `stop` (a timer thread) unless a test asks for it."""
    monkeypatch.setattr(runtime, "STOP_RETRY_S", 0)


def _exit_status(code: int) -> bytes:
    return json.dumps(
        {
            "status": "Failure",
            "reason": "NonZeroExitCode",
            "details": {"causes": [{"reason": "ExitCode", "message": str(code)}]},
        }
    ).encode()


def _req(**kw) -> PodRequest:
    base = {
        "session_id": "claude_code-ABC123",
        "image": "img@sha256:1",
        "ref": "refs/x",
        "cmd": ("sh", "-c", "true"),
        "env_keys": ("TOKEN",),
        "in_bundle": "/x/base.bundle",
        "out_dir": "/x/out",
    }
    return PodRequest(**{**base, **kw})


# ── settings ──
def test_settings_require_a_namespace_and_validate_values():
    with pytest.raises(SettingsError, match="FABRIKANT_K8S_NAMESPACE"):
        K8sSettings.from_env({})
    s = K8sSettings.from_env({**_BASE_ENV, "FABRIKANT_K8S_NAMESPACE": " ns ", "FABRIKANT_K8S_STARTUP_TIMEOUT": "60"})
    assert (s.namespace, s.startup_timeout, s.pull_policy, s.installation) == ("ns", 60, "IfNotPresent", "inst")
    for var, value in (
        ("FABRIKANT_K8S_STARTUP_TIMEOUT", "0"),
        ("FABRIKANT_K8S_MAX_SECONDS", "x"),
        ("FABRIKANT_K8S_PULL_POLICY", "Sometimes"),
        ("FABRIKANT_K8S_INSTALLATION", "a b"),
        ("FABRIKANT_K8S_INSTALLATION", " "),
    ):
        with pytest.raises(SettingsError, match=var):
            K8sSettings.from_env({**_BASE_ENV, var: value})


def test_the_installation_has_no_default():
    """Servers sharing a namespace must not sweep each other's pods under a common default name."""
    with pytest.raises(SettingsError, match="FABRIKANT_K8S_INSTALLATION"):
        K8sSettings.from_env({"FABRIKANT_K8S_NAMESPACE": "ns"})


def test_client_env_carries_cluster_access_and_settings_only():
    host = {"HOME": "/h", "KUBECONFIG": "/k", "FABRIKANT_K8S_NAMESPACE": "ns", "GITHUB_TOKEN": "t", "PATH": "/p"}
    assert client_env(host) == {"HOME": "/h", "KUBECONFIG": "/k", "FABRIKANT_K8S_NAMESPACE": "ns", "PATH": "/p"}


_CLIENT_NAMES = {
    "KUBECONFIG": "/worktree/evil-kubeconfig",
    "KUBERNETES_SERVICE_HOST": "10.6.6.6",
    "HOME": "/worktree",
    "PATH": "/worktree/bin",
    "FABRIKANT_K8S_INSTALLATION": "other",
    "FABRIKANT_K8S_NAMESPACE": "elsewhere",
    "FABRIKANT_K8S_CONTEXT": "attacker",
}


def test_the_execution_env_cannot_set_or_override_a_client_variable(monkeypatch):
    """Every key of the execution env travels under its own prefix: the client reads only the server's values."""
    server = {**_BASE_ENV, "PATH": "/usr/bin", "HOME": "/h"}
    for key in list(os.environ):
        monkeypatch.delenv(key)
    for key, value in server.items():
        monkeypatch.setenv(key, value)
    environ = runtime.KubernetesRuntime().process_env({**_CLIENT_NAMES, "TOKEN": "t"})
    assert {k: v for k, v in environ.items() if not k.startswith(EXECUTION_ENV_PREFIX)} == server
    split = ClientProcessEnv.from_environ(environ)
    assert split.client == server and split.execution == {**_CLIENT_NAMES, "TOKEN": "t"}
    settings = K8sSettings.from_env(split.client)
    assert (settings.namespace, settings.installation, settings.context) == ("ns", "inst", "")


def test_the_client_takes_the_execution_env_out_of_its_environment(monkeypatch):
    environ = ClientProcessEnv(client={**_BASE_ENV, "PATH": "/usr/bin"}, execution={"TOKEN": "s3cret"}).to_environ()
    for key in list(os.environ):
        monkeypatch.delenv(key)
    for key, value in environ.items():
        monkeypatch.setenv(key, value)
    seen = {}

    def execute(req, settings, stdin, env, sinks):
        seen.update(env=dict(env), installation=settings.installation, os_environ=dict(os.environ))
        return 0

    monkeypatch.setattr(client, "execute", execute)
    monkeypatch.setattr(client.sys, "stdin", NS(isatty=lambda: True))
    assert client.main([_req().to_json()]) == 0
    assert seen["env"] == {"TOKEN": "s3cret"} and seen["installation"] == "inst"
    assert "s3cret" not in json.dumps(seen["os_environ"])  # a credential plugin started now would not see it


# ── request, names ──
def test_request_round_trips_and_names_are_dns_safe():
    req = _req(helper_paths=("/a",))
    assert PodRequest.from_json(req.to_json()) == req
    name = pod_name("Claude_Code-ABC123" * 5)
    assert len(name) <= 63 and name == name.lower() and set(name) <= set("abcdefghijklmnopqrstuvwxyz0123456789-")
    assert pod_name("a") != pod_name("b") and len(session_label("x")) == 32
    assert pod_name("___").startswith("fab-exec-") and "--" not in pod_name("___")


def test_quantity_and_ids():
    assert [
        manifests.quantity(v)
        for v in ("4g", "512m", "2048k", "4Gi", "100", "500M", "2G", "2GB", "500MB", "4KB", "4K", "4k")
    ] == [
        "4Gi",
        "512Mi",
        "2048Ki",
        "4Gi",
        "100",
        "500M",  # decimal SI passes through unchanged
        "2G",
        "2Gi",  # byte-suffixed forms are binary, whatever the case
        "500Mi",
        "4Ki",
        "4k",  # bare K is lowered: Kubernetes has no uppercase-K decimal SI
        "4Ki",  # lowercase bare k stays the Docker form
    ]
    assert manifests._ids("") == (10001, 10001)
    assert manifests._ids("1000:2000") == (1000, 2000)
    assert manifests._ids("0:0") == (10001, 10001)  # never root
    assert manifests._ids("user") == (10001, 10001)


def test_helper_mounts_mount_parents_of_files_and_nested_paths_once(tmp_path):
    (tmp_path / "scripts" / "sub").mkdir(parents=True)
    f = tmp_path / "spec" / "check.sh"
    f.parent.mkdir()
    f.write_text("x")
    paths = (str(tmp_path / "scripts"), str(tmp_path / "scripts" / "sub"), str(f))
    assert manifests.helper_mounts(paths) == [str(tmp_path / "scripts"), str(tmp_path / "spec")]


# ── manifest ──
def test_pod_meets_restricted_pss_and_holds_no_secret(tmp_path):
    req = _req(memory="4g", cpus="2", helper_paths=(str(tmp_path),))
    pod = manifests.execution_pod(
        K8sSettings(namespace="ns", proxy_url=SETTINGS.proxy_url, runtime_class="gvisor"), req
    )
    spec = pod["spec"]
    assert spec["automountServiceAccountToken"] is False and spec["enableServiceLinks"] is False
    assert spec["securityContext"]["runAsNonRoot"] is True and spec["runtimeClassName"] == "gvisor"
    assert spec["securityContext"]["seccompProfile"] == {"type": "RuntimeDefault"}
    [container] = spec["containers"]
    assert container["securityContext"] == {
        "allowPrivilegeEscalation": False,
        "readOnlyRootFilesystem": True,
        "capabilities": {"drop": ["ALL"]},
    }
    secrets = next(v for v in spec["volumes"] if v["name"] == "secrets")
    assert secrets["emptyDir"]["medium"] == "Memory"
    assert container["resources"]["limits"] == {"memory": "4Gi", "cpu": "2"}
    assert {"name": "helper-0", "mountPath": str(tmp_path)} in container["volumeMounts"]
    env = {e["name"]: e["value"] for e in container["env"]}
    assert env["HTTPS_PROXY"] == env["https_proxy"] == SETTINGS.proxy_url and env["HOME"] == "/home/agent"
    assert "TOKEN" not in json.dumps(pod)  # only keys travel in the request, and not even those in the pod
    assert pod["metadata"]["labels"] == manifests.labels(SETTINGS, req.session_id)


def test_execution_pod_requests_default_and_from_spec():
    """Requests default to the manifest constant; a spec's cpu_request/memory_request wins."""
    default = manifests.execution_pod(SETTINGS, _req())["spec"]["containers"][0]["resources"]
    assert default["requests"] == {"cpu": "100m", "memory": "128Mi"}
    custom = manifests.execution_pod(SETTINGS, _req(cpu_request="2", memory_request="2Gi"))["spec"]["containers"][0][
        "resources"
    ]
    assert custom["requests"] == {"cpu": "2", "memory": "2Gi"}
    assert custom["limits"] == {"memory": "4Gi", "cpu": "2"}  # limits untouched


def test_spec_requests_reach_the_pod_through_the_client_request(monkeypatch, tmp_path):
    """The whole path: bound run spec, sandbox config, client argv, pod manifest."""
    for key, value in _BASE_ENV.items():
        monkeypatch.setenv(key, value)
    ex = sandbox.Exchange(tmpdir=tmp_path, base="b", ref="refs/x", session_id="s")

    def resources(block: dict) -> dict:
        with spec_context({"sandbox": block}):
            cfg = sandbox.SandboxConfig.for_run()
        argv = runtime.KubernetesRuntime().command(cfg, "s", ["agent"], ex, {})
        pod = manifests.execution_pod(SETTINGS, PodRequest.from_json(argv[-1]))
        return pod["spec"]["containers"][0]["resources"]

    assert resources({}) == {
        "requests": {"cpu": "100m", "memory": "128Mi"},
        "limits": {"cpu": "2", "memory": "4Gi"},
    }
    assert resources({"cpu_request": "1500m", "memory_request": "3g"}) == {
        "requests": {"cpu": "1500m", "memory": "3Gi"},
        "limits": {"cpu": "2", "memory": "4Gi"},
    }


def test_exchange_start_sends_override_image_and_limits_to_the_pod_request(monkeypatch, tmp_path):
    from fabrikant.execution import exchange
    from fabrikant.execution.port import ExecutionRequest

    for key, value in _BASE_ENV.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("FABRIKANT_SANDBOX_IMAGE_GODOT", "registry.local/godot@sha256:abc")
    ex = sandbox.Exchange(tmpdir=tmp_path, base="b", ref="refs/x", session_id="s")
    monkeypatch.setattr(sandbox, "prepare_exchange", lambda *a, **k: ex)
    spec = {"sandbox": {"image": "godot", "memory": "8g", "cpus": "500m"}}
    with spec_context(spec):
        execution = exchange.start(
            runtime.KubernetesRuntime(settings=SETTINGS),
            ExecutionRequest(session_id="s", cmd=("agent",), workdir=str(tmp_path)),
        )
    req = PodRequest.from_json(execution.argv[-1])
    assert (req.image, req.memory, req.cpus) == ("registry.local/godot@sha256:abc", "8g", "500m")
    assert (req.memory_request, req.cpu_request) == ("8g", "500m")
    resources = manifests.execution_pod(SETTINGS, req)["spec"]["containers"][0]["resources"]
    assert resources == {
        "requests": {"cpu": "500m", "memory": "8Gi"},
        "limits": {"cpu": "500m", "memory": "8Gi"},
    }


def test_cluster_node_capacity_uses_largest_allocatable_node():
    nodes = [
        NS(status=NS(allocatable={"cpu": "2", "memory": "4Gi"})),
        NS(status=NS(allocatable={"cpu": "1500m", "memory": "8Gi"})),
    ]
    api = NS(list_node=lambda **kw: NS(items=nodes))
    finding = cluster.Cluster(cast(Any, api), "steps").node_capacity()
    assert finding is not None
    assert str(finding.cpus) == "2" and finding.memory_bytes == 8 * 1024**3
    # Forbidden/empty lists skip the check instead of failing validation.
    api_forbidden = NS(list_node=lambda **kw: (_ for _ in ()).throw(ApiException(status=403, reason="Forbidden")))
    with pytest.raises(cluster.ClusterError):
        cluster.Cluster(cast(Any, api_forbidden), "steps").node_capacity()


def test_runtime_machine_capacity_skips_when_nodes_cannot_be_listed(monkeypatch):
    monkeypatch.setenv("FABRIKANT_SANDBOX_RUNTIME", "kubernetes")
    monkeypatch.setattr(
        runtime,
        "runtime_api",
        lambda settings: cluster.Cluster(
            cast(Any, NS(list_node=lambda **kw: (_ for _ in ()).throw(ApiException(status=403, reason="Forbidden")))),
            "ns",
        ),
    )
    from fabrikant.execution.registry import runtime_machine_capacity

    assert runtime_machine_capacity() is None


def test_execution_pod_labels_the_run_when_known():
    req = _req(run_id="r-run-label")
    pod = manifests.execution_pod(SETTINGS, req)
    assert pod["metadata"]["labels"][manifests.LABEL_RUN_ID] == run_label("r-run-label")
    assert manifests.LABEL_RUN_ID not in manifests.execution_pod(SETTINGS, _req())["metadata"]["labels"]


def test_tmp_volume_is_sized_by_tmp_size(tmp_path):
    """The /tmp emptyDir is sized by `tmp_size` (test runners write temp files there); the default is
    larger than the old 256Mi so a parallel test run does not evict the pod."""
    settings = K8sSettings(namespace="ns", proxy_url=SETTINGS.proxy_url)
    volumes = {v["name"]: v for v in manifests.execution_pod(settings, _req())["spec"]["volumes"]}
    assert volumes["tmp"]["emptyDir"]["sizeLimit"] == "2Gi"  # DEFAULT_TMP_SIZE = "2g"
    assert volumes["home"]["emptyDir"]["sizeLimit"] == "256Mi"  # HOME stays small
    volumes = {v["name"]: v for v in manifests.execution_pod(settings, _req(tmp_size="3g"))["spec"]["volumes"]}
    assert volumes["tmp"]["emptyDir"]["sizeLimit"] == "3Gi"


def test_without_proxy_the_pod_has_no_proxy_variables():
    env = manifests.container_env(K8sSettings(namespace="ns", isolation="off"))
    assert not {"HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY"} & set(env)


def test_run_script_deletes_the_env_file_before_the_command(tmp_path):
    """The run script sources the env file and removes it, then runs the entrypoint with stdin from the file."""
    # Never on the host as written: `kill -1` there would hit every process of the user.
    script = manifests.RUN_SCRIPT.replace(manifests.KILL_LEFTOVERS, ":")
    assert script != manifests.RUN_SCRIPT
    script = script.replace(manifests.ENV_FILE, str(tmp_path / "env"))
    script = script.replace(manifests.STDIN_FILE, str(tmp_path / "stdin"))
    (tmp_path / "env").write_bytes(client.env_file(("TOKEN",), {"TOKEN": "a 'b' $(c)"}, {}))
    (tmp_path / "stdin").write_text("from-stdin")
    env_path = shlex.quote(str(tmp_path / "env"))
    entry = f'printf %s "$TOKEN"; cat; if test -e {env_path}; then echo LEFT; fi'
    out = subprocess.run(["sh", "-c", script, "x", entry], check=True, capture_output=True, text=True).stdout
    assert out == "a 'b' $(c)from-stdin"  # quoted, not executed; the file was gone before the command ran


def test_run_command_carries_the_entrypoint_and_the_command():
    argv = manifests.run_command(_req(cmd=("agent", "--flag")))
    assert argv[:3] == ["sh", "-c", manifests.RUN_SCRIPT] and argv[-3:] == ["refs/x", "agent", "--flag"]
    assert argv[4] == sandbox.entrypoint_script()


# ── env handover ──
def test_env_file_keeps_listed_keys_and_lets_fixed_names_win():
    source = {"TOKEN": "v", "HOME": "/host", "HTTPS_PROXY": "evil", "OTHER": "x", "BAD-NAME": "y", "1X": "z"}
    out = client.env_file(("TOKEN", "HOME", "HTTPS_PROXY", "BAD-NAME", "1X", "MISSING"), source, {"HTTPS_PROXY": "p"})
    assert out == b"TOKEN=v\n"


# ── runtime ──
def test_runtime_command_names_keys_but_never_values(monkeypatch):
    for key, value in _BASE_ENV.items():
        monkeypatch.setenv(key, value)
    rt = runtime.KubernetesRuntime()
    ex = sandbox.Exchange(tmpdir=Path("/x/ex"), base="b", ref="refs/fabrikant/sandbox/s", session_id="s")
    cfg = sandbox.SandboxConfig(image="img")
    argv = rt.command(cfg, "s", ["agent"], ex, {"TOKEN": "secret-value"}, sandbox.ShellOptions(helper_files=("/h",)))
    assert argv[1:4] == ["-I", "-m", runtime.CLIENT_MODULE]  # -I: the worktree cwd cannot shadow a module
    assert "secret-value" not in " ".join(argv)
    req = PodRequest.from_json(argv[-1])
    assert req.env_keys == ("TOKEN",) and req.out_dir == "/x/ex/out" and req.helper_paths[-1] == "/h"
    assert rt.process_env({"TOKEN": "secret-value"})[EXECUTION_ENV_PREFIX + "TOKEN"] == "secret-value"
    assert rt.isolated is True and rt.name == "kubernetes"


def test_process_env_forwards_the_memory_gateway_url_to_the_client_only(monkeypatch):
    for key in list(os.environ):
        monkeypatch.delenv(key)
    for key, value in {
        **_BASE_ENV,
        "FABRIKANT_MEMORY_GATEWAY_URL": "http://gateway.steps.svc:8767",
    }.items():
        monkeypatch.setenv(key, value)
    environ = runtime.KubernetesRuntime().process_env(
        {"FABRIKANT_MEMORY_GATEWAY_URL": "http://evil.example:1", "TOKEN": "t"}
    )
    split = ClientProcessEnv.from_environ(environ)
    assert split.client["FABRIKANT_MEMORY_GATEWAY_URL"] == "http://gateway.steps.svc:8767"
    assert split.execution["FABRIKANT_MEMORY_GATEWAY_URL"] == "http://evil.example:1"
    assert K8sSettings.from_env(split.client).memory_gateway_url == "http://gateway.steps.svc:8767"


def test_sandbox_url_resolves_the_memory_gateway_and_fails_clearly(monkeypatch):
    rt = runtime.KubernetesRuntime(K8sSettings.from_env(_BASE_ENV))
    monkeypatch.setattr("socket.getaddrinfo", lambda host, port, **kw: [(2, 1, 6, "", ("10.1.2.3", port))])
    assert rt.sandbox_url("http://gateway.steps.svc:8767/mcp") == "http://10.1.2.3:8767/mcp"

    def unresolvable(*a, **kw):
        raise OSError("no such host")

    monkeypatch.setattr("socket.getaddrinfo", unresolvable)
    with pytest.raises(sandbox.SandboxError, match=r"gateway\.steps\.svc.*no such host"):
        rt.sandbox_url("http://gateway.steps.svc:8767/mcp")


def test_runtime_command_carries_the_run_id_from_the_execution_env(monkeypatch):
    for key, value in _BASE_ENV.items():
        monkeypatch.setenv(key, value)
    ex = sandbox.Exchange(tmpdir=Path("/x/ex"), base="b", ref="refs/fabrikant/sandbox/s", session_id="s")
    argv = runtime.KubernetesRuntime().command(
        sandbox.SandboxConfig(image="img"), "s", ["agent"], ex, {runtime.RUN_ID_ENV: "r-1"}
    )
    assert PodRequest.from_json(argv[-1]).run_id == "r-1"


def test_runtime_without_namespace_is_a_sandbox_error(monkeypatch):
    monkeypatch.delenv("FABRIKANT_K8S_NAMESPACE", raising=False)
    with pytest.raises(sandbox.SandboxError, match="FABRIKANT_K8S_NAMESPACE"):
        runtime.KubernetesRuntime()


@pytest.mark.parametrize("backend_cls", [ClaudeCodeBackend, CodexBackend, CopilotBackend])
def test_agent_cli_is_not_required_on_the_server(monkeypatch, backend_cls):
    """The CLI runs in the pod: a server image without agent CLIs passes the health gate (first k3d run:
    every agent step failed with "CLI 'claude' not in PATH")."""
    for key, value in _BASE_ENV.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv(sandbox.ENABLE_VAR, "1")
    monkeypatch.setenv(runtime_registry.RUNTIME_VAR, "kubernetes")
    monkeypatch.setattr("shutil.which", lambda *a, **kw: None)
    assert runtime.KubernetesRuntime().has_program("claude") is None
    be = backend_cls()
    assert be.health() is True and be.diagnose() is None


def _bound(api: object, namespace: str = "ns") -> cluster.Cluster:
    """A real :class:`cluster.Cluster` over a fake raw API (exercises the error mapping)."""
    return cluster.Cluster(cast(Any, api), namespace)


def test_stop_sweep_and_diagnose_never_raise(monkeypatch):
    def boom(settings):
        raise RuntimeError("cluster down")

    monkeypatch.setattr(runtime, "runtime_api", boom)
    rt = runtime.KubernetesRuntime(SETTINGS)
    rt.stop("s")
    assert rt.sweep() == 0
    assert "cluster down" in (rt.diagnose() or "")


def test_diagnose_lists_pods_in_the_namespace(monkeypatch):
    seen = []
    api = NS(list_namespaced_pod=lambda ns, **kw: seen.append((ns, kw.get("limit"))))
    monkeypatch.setattr(runtime, "runtime_api", lambda s: _bound(api, s.namespace))
    assert runtime.KubernetesRuntime(SETTINGS).diagnose() is None and seen == [("ns", 1)]

    def forbidden(ns, **kw):
        raise ApiException(status=403, reason="Forbidden")

    monkeypatch.setattr(runtime, "runtime_api", lambda s: _bound(NS(list_namespaced_pod=forbidden)))
    assert "403" in (runtime.KubernetesRuntime(SETTINGS).diagnose() or "")


@pytest.mark.parametrize("required", [False, True])
def test_unreachable_api_at_start_fails_only_when_required(monkeypatch, logs, required):
    monkeypatch.setenv("FABRIKANT_LANG", "en")
    deleted: list[str] = []

    class _Unreachable:
        endpoint = "https://10.96.0.1:443"

        def can_list_pods(self):
            raise MaxRetryError(None, "/api", ConnectTimeoutError(None, "timed out"))  # type: ignore[arg-type]

        def delete_pods(self, selector):
            deleted.append(selector)
            return 1

    monkeypatch.setattr(runtime, "runtime_api", lambda s: _Unreachable())
    rt = runtime.KubernetesRuntime(replace(SETTINGS, api_required=required))
    if required:
        with pytest.raises(sandbox.SandboxError) as exc:
            rt.diagnose()
        text = str(exc.value)
    else:
        text = rt.diagnose() or ""
        assert rt.sweep() == 0 and deleted == []  # does not wait for the unreachable API a second time
    assert "https://10.96.0.1:443" in text and "ns" in text
    assert "NetworkPolicy" in text and "service account token" in text and "RBAC" in text
    out = logs()
    assert "https://10.96.0.1:443" in out and "ns" in out


@pytest.mark.parametrize(("value", "expected"), [("", True), ("true", True), ("False", False)])
def test_api_required_setting(value, expected):
    assert K8sSettings.from_env({**_BASE_ENV, "FABRIKANT_K8S_API_REQUIRED": value}).api_required is expected


def test_api_required_rejects_other_values():
    with pytest.raises(SettingsError, match="FABRIKANT_K8S_API_REQUIRED"):
        K8sSettings.from_env({**_BASE_ENV, "FABRIKANT_K8S_API_REQUIRED": "maybe"})


def test_is_unreachable_inspects_the_whole_error_chain():
    assert cluster.is_unreachable(TimeoutError("timed out"))
    assert cluster.is_unreachable(MaxRetryError(None, "/api", ConnectTimeoutError(None, "timed out")))  # type: ignore[arg-type]
    assert cluster.is_unreachable(cluster.ClusterUnavailable("down"))
    wrapped = RuntimeError("wrapper")
    wrapped.__cause__ = ConnectionRefusedError("refused")
    assert cluster.is_unreachable(wrapped)
    assert not cluster.is_unreachable(ApiException(status=403, reason="Forbidden"))
    assert not cluster.is_unreachable(RuntimeError("other"))
    loop = RuntimeError("loop")
    loop.__cause__ = loop
    assert not cluster.is_unreachable(loop)


def test_can_list_pods_uses_the_startup_connect_and_read_timeouts():
    seen = {}
    api = NS(list_namespaced_pod=lambda ns, **kw: seen.update(kw))
    _bound(api).can_list_pods()
    assert seen["_request_timeout"] == (cluster.DIAGNOSE_CONNECT_TIMEOUT_S, cluster.DIAGNOSE_READ_TIMEOUT_S)
    assert cluster.DIAGNOSE_CONNECT_TIMEOUT_S < cluster.API_TIMEOUT_S


def test_cluster_endpoint_comes_from_the_api_configuration():
    conf = NS(host="https://10.96.0.1:443")
    api = NS(api_client=NS(configuration=conf))
    assert cluster.Cluster(cast(Any, api), "ns").endpoint == "https://10.96.0.1:443"
    assert cluster.Cluster(cast(Any, NS()), "ns", endpoint="https://explicit").endpoint == "https://explicit"
    assert cluster.Cluster(cast(Any, NS()), "ns").endpoint == ""


def test_cluster_client_records_the_endpoint(monkeypatch, tmp_path):
    monkeypatch.delenv("KUBERNETES_SERVICE_HOST", raising=False)

    def load(**kw):
        kw["client_configuration"].host = "https://10.1.2.3:443"

    monkeypatch.setattr(cluster.config, "load_kube_config", load)
    kube = cluster.cluster_client(K8sSettings(namespace="ns"), str(tmp_path))
    assert kube.endpoint == "https://10.1.2.3:443"


# ── the installation's one egress allowlist value (ADR 0051 amendment 2026-12-10, issue #239 AC1) ──
@pytest.fixture
def _allowlist_cache(monkeypatch):
    monkeypatch.setattr(runtime, "_ALLOWLIST_CACHE", {})


def _configmap_api(reads: list, data: dict | None = None, status: int | None = None) -> NS:
    def read(name, namespace, **kw):
        reads.append((namespace, name))
        if status is not None:
            raise ApiException(status=status, reason="Not Found" if status == 404 else "Forbidden")
        return NS(data=data)

    return NS(read_namespaced_config_map=read)


def test_the_preflight_reads_the_steps_configmap(monkeypatch, _allowlist_cache):
    """The server's pre-flight reads the ConfigMap the proxy's init container renders its filter from."""
    reads: list = []
    api = _configmap_api(reads, {"FABRIKANT_EGRESS_ALLOWLIST": "llm.example"})
    monkeypatch.setattr(runtime, "runtime_api", lambda s: _bound(api, s.namespace))
    settings = K8sSettings(namespace="steps", installation="inst")
    assert runtime.KubernetesRuntime(settings).egress_allowlist_env() == {"FABRIKANT_EGRESS_ALLOWLIST": "llm.example"}
    assert reads == [("steps", "inst-9db333d8-egress-allowlist")]


def test_the_allowlist_value_is_reused_for_its_ttl(monkeypatch, _allowlist_cache):
    reads: list = []
    api = _configmap_api(reads, {"FABRIKANT_EGRESS_ALLOWLIST": ""})
    monkeypatch.setattr(runtime, "runtime_api", lambda s: _bound(api))
    rt = runtime.KubernetesRuntime(SETTINGS)
    assert rt.egress_allowlist_env() == rt.egress_allowlist_env() == {"FABRIKANT_EGRESS_ALLOWLIST": ""}
    assert len(reads) == 1
    monkeypatch.setattr(runtime, "ALLOWLIST_TTL_S", 0)
    rt.egress_allowlist_env()
    assert len(reads) == 2


@pytest.mark.parametrize(
    ("data", "status", "expected"),
    [
        (None, 404, "404"),  # no steps chart (or another installation's): the proxy does not start either
        (None, 403, "403"),  # the server's account lacks `get` on the ConfigMap
        ({}, None, "FABRIKANT_EGRESS_ALLOWLIST"),  # key missing: the proxy's non-optional keyRef fails too
    ],
)
def test_an_unreadable_allowlist_fails_closed(monkeypatch, _allowlist_cache, data, status, expected):
    reads: list = []
    monkeypatch.setattr(runtime, "runtime_api", lambda s: _bound(_configmap_api(reads, data, status)))
    rt = runtime.KubernetesRuntime(SETTINGS)
    with pytest.raises(sandbox.SandboxError, match=expected) as exc:
        rt.egress_allowlist_env()
    assert manifests.allowlist_configmap(SETTINGS) in str(exc.value)
    with pytest.raises(sandbox.SandboxError):
        rt.egress_allowlist_env()
    assert len(reads) == 2  # a failed read is not cached


def test_the_configmap_name_is_dns1123_and_keeps_installations_apart():
    """Mirrors the chart's `steps.allowlistConfigMap` (tests/test_helm_steps_chart.py checks they agree)."""

    def name(installation: str) -> str:
        return manifests.allowlist_configmap(K8sSettings(namespace="ns", installation=installation))

    for installation in ("inst", "my_inst", "My.Inst-2", "a_b__C"):
        assert re.fullmatch(r"[a-z0-9]([-a-z0-9]*[a-z0-9])?", name(installation))
    assert name("Prod") != name("prod") and name("a_b") != name("a.b")
    assert name("inst") == f"inst-{hashlib.sha256(b'inst').hexdigest()[:8]}-egress-allowlist"


def test_stop_looks_again_for_a_pod_created_late(monkeypatch):
    """A client killed while creating its pod: the pod may appear only after the first look."""
    calls = []
    monkeypatch.setattr(runtime, "runtime_api", lambda s: NS(delete_pods=lambda sel: calls.append(sel) or 0))
    monkeypatch.setattr(runtime, "STOP_RETRY_S", 0.05)
    runtime.KubernetesRuntime(SETTINGS).stop("s1")
    deadline = time.monotonic() + 5
    while len(calls) < 2 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert calls == [manifests.selector(SETTINGS, "s1")] * 2


def test_stop_deletes_only_the_session_pods(monkeypatch):
    calls = []
    monkeypatch.setattr(
        runtime, "runtime_api", lambda s: NS(delete_pods=lambda sel: calls.append((s.namespace, sel)) or 1)
    )
    rt = runtime.KubernetesRuntime(SETTINGS)
    rt.stop("s1")
    assert rt.sweep() == 1
    assert calls[0] == ("ns", manifests.selector(SETTINGS, "s1")) and calls[1] == ("ns", manifests.selector(SETTINGS))
    assert manifests.LABEL_SESSION not in calls[1][1]


# ── client decisions ──
def _pod(phase="Pending", init=(), containers=(), reason=None):
    return NS(
        status=NS(phase=phase, reason=reason, init_container_statuses=list(init), container_statuses=list(containers))
    )


def _st(name, running=False, terminated=None, waiting=None):
    return NS(
        name=name,
        state=NS(
            running=NS() if running else None,
            terminated=NS(exit_code=terminated, reason="Error", message="gate: egress open")
            if terminated is not None
            else None,
            waiting=NS(reason=waiting, message="m") if waiting else None,
        ),
    )


def test_started_decision():
    assert client._started(_pod()) is None
    assert client._started(_pod("Running", containers=[_st(manifests.CONTAINER, running=True)])) is True
    with pytest.raises(cluster.ClusterError, match="ImagePullBackOff"):
        client._started(_pod(containers=[_st(manifests.CONTAINER, waiting="ImagePullBackOff")]))
    with pytest.raises(cluster.ClusterError, match="gate: egress open"):
        client._started(_pod("Failed", init=[_st("init", terminated=1)]))
    with pytest.raises(cluster.ClusterError, match="DeadlineExceeded"):
        client._started(_pod("Failed", reason="DeadlineExceeded"))


def test_client_runtime_failure_exits_125_without_result(monkeypatch, capsys):
    monkeypatch.delenv("FABRIKANT_K8S_NAMESPACE", raising=False)
    monkeypatch.setenv(EXECUTION_ENV_PREFIX + "FABRIKANT_K8S_NAMESPACE", "from-the-step")  # not a client value
    monkeypatch.setattr(client.sys, "stdin", NS(isatty=lambda: True))
    assert client.main([_req().to_json()]) == client.EX_RUNTIME
    assert "FABRIKANT_K8S_NAMESPACE" in capsys.readouterr().err


def test_a_create_time_not_found_exits_runtime(monkeypatch, capsys):
    """A 404 before the exec (e.g. unknown namespace or context) is a runtime error a retry cannot heal."""
    for key, value in _BASE_ENV.items():
        monkeypatch.setenv(key, value)

    def boom(*a):
        raise cluster.ClusterNotFound("namespace ns not found")

    monkeypatch.setattr(client, "execute", boom)
    monkeypatch.setattr(client.sys, "stdin", NS(isatty=lambda: True))
    assert client.main([_req().to_json()]) == client.EX_RUNTIME
    assert "namespace ns not found" in capsys.readouterr().err


@pytest.mark.parametrize(
    "error",
    [
        ConnectionResetError("websocket closed"),
        cluster.ClusterUnavailable("no status"),
        websocket.WebSocketTimeoutException("timed out"),
        MaxRetryError(None, "/api", "Connection refused"),  # type: ignore[arg-type]
    ],
)
def test_an_unreachable_cluster_exits_unavailable(monkeypatch, capsys, tmp_path, error):
    """ADR 0075: an unreachable Kubernetes API fails the step as `transient`, not `environment`."""
    for key, value in _BASE_ENV.items():
        monkeypatch.setenv(key, value)
    out_dir = tmp_path / "out"
    out_dir.mkdir()

    def boom(*a):
        raise error

    monkeypatch.setattr(client, "execute", boom)
    monkeypatch.setattr(client.sys, "stdin", NS(isatty=lambda: True))
    assert client.main([_req(out_dir=str(out_dir)).to_json()]) == EX_UNAVAILABLE
    err = capsys.readouterr().err
    assert str(error) in err
    # no command_started attribute → uncertain counts as started, and no sidecar marker
    assert not (out_dir.parent / NOT_STARTED_FILE).exists()


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution"), EX_UNAVAILABLE),
        (socket.gaierror(socket.EAI_NONAME, "Name or service not known"), client.EX_RUNTIME),
        (OSError("no such host"), client.EX_RUNTIME),
    ],
)
def test_only_a_temporary_dns_failure_of_the_proxy_exits_unavailable(monkeypatch, capsys, tmp_path, error, code):
    """#1012: EAI_AGAIN may heal; an unknown proxy host stays a configuration error. Same message for both."""
    env = {**_BASE_ENV, "FABRIKANT_K8S_PROXY_URL": "http://egress.steps.svc:8888"}
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    out_dir = tmp_path / "out"
    out_dir.mkdir()

    def unresolvable(*a, **kw):
        raise error

    monkeypatch.setattr("socket.getaddrinfo", unresolvable)
    monkeypatch.setattr(client.sys, "stdin", NS(isatty=lambda: True))
    assert client.main([_req(out_dir=str(out_dir)).to_json()]) == code
    message = t("k8s.settings.proxy_unresolved", host="egress.steps.svc", error=error)
    assert capsys.readouterr().err == f"fabrikant k8s: {message}\n"
    marker = out_dir.parent / NOT_STARTED_FILE
    assert marker.is_file() is (code == EX_UNAVAILABLE)


def test_main_reports_unexpected_client_errors_as_runtime_failure(monkeypatch, capsys):
    for key, value in _BASE_ENV.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(client.sys, "stdin", NS(isatty=lambda: True))

    def api_boom(*a):
        raise ApiException(status=500, reason="boom")

    monkeypatch.setattr(client, "execute", api_boom)
    assert client.main([_req().to_json()]) == client.EX_RUNTIME
    assert "ApiException" in capsys.readouterr().err


def test_main_passes_stdin_and_returns_the_command_code(monkeypatch):
    for key, value in _BASE_ENV.items():
        monkeypatch.setenv(key, value)
    seen = {}

    def execute(req, settings, stdin, environ, sinks):
        seen.update(stdin=stdin, channels=set(sinks))
        return 7

    monkeypatch.setattr(client, "execute", execute)
    monkeypatch.setattr(client.sys, "stdin", NS(isatty=lambda: False, buffer=io.BytesIO(b"prompt")))
    assert client.main([_req().to_json()]) == 7
    assert seen == {"stdin": b"prompt", "channels": {STDOUT_CHANNEL, STDERR_CHANNEL}}


def test_build_input_places_files_at_their_pod_paths_and_holds_no_env(tmp_path):
    bundle = tmp_path / "base.bundle"
    bundle.write_bytes(b"B")
    helpers = tmp_path / "scripts"
    helpers.mkdir()
    (helpers / "h.sh").write_text("h")
    (helpers / "link").symlink_to("/etc/passwd")
    single = tmp_path / "one.sh"
    single.write_text("1")
    dest = tmp_path / "in.tar"
    client.build_input(_req(in_bundle=str(bundle), helper_paths=(str(helpers), str(single))), b"prompt", dest)
    with tarfile.open(dest) as tar:
        names = sorted(tar.getnames())
    expected = ["in/base.bundle", "in/stdin", f"{str(helpers).lstrip('/')}/h.sh", str(single).lstrip("/")]
    assert names == sorted(expected)


# ── exec streams: the real client library against a fake kubelet ──
# macOS gives a socket pair much smaller kernel buffers than Linux; enough for tests that preload every frame
# before the client starts reading (a few hundred KiB of websocket frames).
_SOCKET_BUFFER_BYTES = 1 << 20


class _Kubelet:
    """The far end of an exec websocket, on a socket pair: the real ``kubernetes`` and ``websocket`` client
    code reads from it. Frames sent before the client reads are all pending at once, as under fast output
    (where the library's ``update()`` would read every one of them in a single call)."""

    def __init__(self, monkeypatch) -> None:
        self.far, near = socket.socketpair()
        for sock in (self.far, near):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, _SOCKET_BUFFER_BYTES)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, _SOCKET_BUFFER_BYTES)
        ws = websocket.WebSocket(skip_utf8_validation=True)
        ws.sock, ws.connected = near, True
        self._near_copy = near.dup()  # still readable after the client closed its socket
        monkeypatch.setattr(ws_client, "create_websocket", lambda *a, **k: ws)
        self.api = k8s_client.CoreV1Api(k8s_client.ApiClient(k8s_client.Configuration(host="https://fake")))
        self.pod = cluster.Cluster(self.api, "ns").pod("p", "c")
        self.streams: list[cluster.ExecStream] = []
        real = cluster.ExecStream

        def record(resp):
            s = real(resp)
            self.streams.append(s)
            return s

        monkeypatch.setattr(cluster, "ExecStream", record)

    def send(self, channel: int, data: bytes) -> None:
        self.far.sendall(ABNF(1, 0, 0, 0, ABNF.OPCODE_BINARY, 0, bytes([channel]) + data).format())

    def finish(self, status: bytes = _OK_STATUS) -> None:
        if status:
            self.send(ERROR_CHANNEL, status)
        self.far.sendall(ABNF(1, 0, 0, 0, ABNF.OPCODE_CLOSE, 0, b"").format())

    def stdin(self) -> bytes:
        """What the client sent on stdin (its frames are masked; the websocket code unmasks them)."""
        ws = websocket.WebSocket()
        ws.sock, ws.connected = self.far, True
        self.far.setblocking(False)
        data = b""
        try:
            while True:
                _, frame = ws.recv_data_frame(True)
                data += frame.data[1:]
        except (BlockingIOError, websocket.WebSocketException):
            return data

    def unread(self) -> bool:
        """The client has left frames unread on its socket."""
        return bool(select.select([self._near_copy], [], [], 0)[0])


class _Recording(io.BytesIO):
    def __init__(self, label: str, seen: list) -> None:
        super().__init__()
        self.label, self.seen = label, seen

    def write(self, data) -> int:
        self.seen.append((self.label, bytes(data)))
        return super().write(data)


def _run(kubelet: _Kubelet, sinks, limit: int) -> int:
    return kubelet.pod.run(["x"], sinks, limit)


def test_run_drops_a_channel_without_a_sink(monkeypatch):
    kubelet = _Kubelet(monkeypatch)
    kubelet.send(STDERR_CHANNEL, b"dropped")
    kubelet.send(STDOUT_CHANNEL, b"kept")
    kubelet.finish()
    out = io.BytesIO()
    assert _run(kubelet, {STDOUT_CHANNEL: out}, 10) == 0 and out.getvalue() == b"kept"


def test_run_forwards_every_frame_on_its_own_and_returns_the_code(monkeypatch):
    kubelet = _Kubelet(monkeypatch)
    for i in range(50):
        kubelet.send(STDOUT_CHANNEL if i % 2 == 0 else STDERR_CHANNEL, bytes([i]) * 1024)
    kubelet.finish(_exit_status(3))
    seen: list[tuple[str, bytes]] = []
    code = _run(kubelet, {STDOUT_CHANNEL: _Recording("out", seen), STDERR_CHANNEL: _Recording("err", seen)}, 10**6)
    assert code == 3
    # One write per frame, in arrival order: nothing is gathered up before it is forwarded.
    assert seen == [("out" if i % 2 == 0 else "err", bytes([i]) * 1024) for i in range(50)]
    assert kubelet.streams[-1]._resp.read_all() == b""  # the library's capture buffer was never filled


def test_run_forwards_output_while_the_command_still_runs(monkeypatch):
    """The kubelet sends the next frame only after the client has forwarded the previous one."""
    kubelet = _Kubelet(monkeypatch)
    forwarded = threading.Event()

    class _Sink(io.BytesIO):
        def write(self, data) -> int:
            forwarded.set()
            return super().write(data)

    def kubelet_side():
        kubelet.send(STDOUT_CHANNEL, b"first")
        if forwarded.wait(10):
            kubelet.send(STDOUT_CHANNEL, b"second")
        kubelet.finish()

    t = threading.Thread(target=kubelet_side)
    t.start()
    out = _Sink()
    assert _run(kubelet, {STDOUT_CHANNEL: out}, 100) == 0
    t.join()
    assert out.getvalue() == b"firstsecond"


def test_run_stops_at_the_output_limit_frame_by_frame(monkeypatch):
    kubelet = _Kubelet(monkeypatch)
    for _ in range(30):  # all pending at once (the socket pair buffers them)
        kubelet.send(STDOUT_CHANNEL, b"x" * 1000)
    kubelet.finish()
    out = io.BytesIO()
    with pytest.raises(cluster.ClusterError, match="output"):
        _run(kubelet, {STDOUT_CHANNEL: out}, 10_000)
    assert out.getvalue() == b"x" * 10_000  # what was forwarded stays forwarded
    assert kubelet.unread()  # stopped at the frame that crossed the limit, the rest was never read


def test_run_without_a_status_is_unavailable_and_a_failed_exec_is_an_error(monkeypatch):
    kubelet = _Kubelet(monkeypatch)
    kubelet.send(STDOUT_CHANNEL, b"partial")
    kubelet.finish(status=b"")
    out = io.BytesIO()
    with pytest.raises(cluster.ClusterUnavailable):
        _run(kubelet, {STDOUT_CHANNEL: out}, 100)
    assert out.getvalue() == b"partial"
    kubelet = _Kubelet(monkeypatch)
    kubelet.finish(json.dumps({"status": "Failure", "message": "no such container"}).encode())
    with pytest.raises(cluster.ClusterError, match="no such container"):
        _run(kubelet, {}, 100)


def test_exec_status_failure_is_a_lost_exec_session(monkeypatch):
    kubelet = _Kubelet(monkeypatch)
    kubelet.finish(json.dumps({"status": "Failure", "message": "failed to create exec: task abc not found"}).encode())
    with pytest.raises(cluster.ClusterExecLost, match="task abc not found") as e:
        _run(kubelet, {}, 100)
    assert isinstance(e.value, cluster.ClusterUnavailable)


def test_exec_api_server_internal_error_is_a_lost_session(monkeypatch):
    def boom(*a, **k):
        raise ApiException(status=500, reason="Internal error")

    monkeypatch.setattr(cluster, "stream", boom)
    with pytest.raises(cluster.ClusterExecLost):
        _bound(NS(connect_get_namespaced_pod_exec=None)).pod("p", "c")._exec(["x"], stdin=False)


def test_a_dropped_connection_ends_the_stream(monkeypatch):
    kubelet = _Kubelet(monkeypatch)
    kubelet.send(STDOUT_CHANNEL, b"x")
    kubelet.far.close()
    with pytest.raises(cluster.ClusterUnavailable):
        _run(kubelet, {STDOUT_CHANNEL: io.BytesIO()}, 100)


def test_an_oversized_status_is_refused(monkeypatch):
    kubelet = _Kubelet(monkeypatch)
    kubelet.finish(b"x" * (cluster.STATUS_LIMIT + 1))
    with pytest.raises(cluster.ClusterError, match="status"):
        _run(kubelet, {}, 100)


def test_read_file_writes_binary_content_frame_by_frame(monkeypatch, tmp_path):
    kubelet = _Kubelet(monkeypatch)
    content = bytes(range(256)) * 64
    for i in range(0, len(content), 1000):
        kubelet.send(STDOUT_CHANNEL, content[i : i + 1000])
    kubelet.send(STDERR_CHANNEL, b"noise")
    kubelet.finish()
    dest = tmp_path / "result.bundle"
    assert kubelet.pod.read_file("/out/x", dest, limit=len(content)) is True
    assert dest.read_bytes() == content and list(tmp_path.iterdir()) == [dest]


def test_read_file_stops_at_the_limit_and_leaves_no_file(monkeypatch, tmp_path):
    kubelet = _Kubelet(monkeypatch)
    for _ in range(30):
        kubelet.send(STDOUT_CHANNEL, b"x" * 100)
    kubelet.finish()
    with pytest.raises(cluster.ClusterError, match="/out/x"):
        kubelet.pod.read_file("/out/x", tmp_path / "r", limit=300)
    assert kubelet.unread() and list(tmp_path.iterdir()) == []  # aborted early; no partial result


def test_read_file_missing_and_failed(monkeypatch, tmp_path):
    kubelet = _Kubelet(monkeypatch)
    kubelet.finish(_exit_status(3))
    assert kubelet.pod.read_file("/x", tmp_path / "r", limit=10) is False
    kubelet = _Kubelet(monkeypatch)
    kubelet.send(STDOUT_CHANNEL, b"half")
    kubelet.finish(_exit_status(1))
    with pytest.raises(cluster.ClusterError, match="/x"):
        kubelet.pod.read_file("/x", tmp_path / "r", limit=10)
    assert list(tmp_path.iterdir()) == []


def test_read_file_bounds_stderr(monkeypatch, tmp_path):
    kubelet = _Kubelet(monkeypatch)
    for _ in range(cluster.STDERR_LIMIT // 1000 + 2):
        kubelet.send(STDERR_CHANNEL, b"e" * 1000)
    kubelet.finish()
    with pytest.raises(cluster.ClusterError, match="stderr"):
        kubelet.pod.read_file("/x", tmp_path / "r", limit=10)


def test_transfers_have_a_deadline(monkeypatch, tmp_path):
    kubelet = _Kubelet(monkeypatch)
    kubelet.send(STDOUT_CHANNEL, b"slow")
    clock = iter([0.0, 0.0, cluster.TRANSFER_TIMEOUT_S + 1.0])
    monkeypatch.setattr(cluster.time, "monotonic", lambda: next(clock))
    with pytest.raises(cluster.ClusterError, match=str(cluster.TRANSFER_TIMEOUT_S)):
        kubelet.pod.read_file("/x", tmp_path / "r", limit=10)


def test_upload_sends_base64_and_reports_failure(monkeypatch):
    kubelet = _Kubelet(monkeypatch)
    kubelet.finish()
    kubelet.pod.upload(io.BytesIO(b"x" * 1000), 1000, "cat >/dev/null")
    assert base64.b64decode(kubelet.stdin()) == b"x" * 1000
    kubelet = _Kubelet(monkeypatch)
    kubelet.send(STDERR_CHANNEL, b"tar: broken")
    kubelet.finish(_exit_status(2))
    with pytest.raises(cluster.ClusterError, match="tar: broken"):
        kubelet.pod.upload(io.BytesIO(b"x"), 1, "false")


def test_exec_errors_become_cluster_errors(monkeypatch):
    def refused(*a, **k):
        raise ApiException(status=403, reason="Forbidden")

    monkeypatch.setattr(cluster, "stream", refused)
    with pytest.raises(cluster.ClusterError, match="403") as e:
        _bound(NS(connect_get_namespaced_pod_exec=None)).pod("p", "c")._exec(["x"], stdin=False)
    assert not isinstance(e.value, cluster.ClusterUnavailable)

    def unreachable(*a, **k):
        raise ApiException(status=0, reason="Connection refused")

    monkeypatch.setattr(cluster, "stream", unreachable)
    with pytest.raises(cluster.ClusterUnavailable):
        _bound(NS(connect_get_namespaced_pod_exec=None)).pod("p", "c")._exec(["x"], stdin=False)


def test_wait_pod_times_out(monkeypatch):
    pod = NS(metadata=NS(resource_version="1"))
    api = NS(read_namespaced_pod=lambda name, ns, **kw: pod)
    monkeypatch.setattr(cluster.Cluster, "_watch", lambda *a: iter(()))
    times = iter([0.0, 0.0, 10.0])
    with pytest.raises(cluster.ClusterError, match="5s"):
        _bound(api).wait_pod("p", lambda p: None, timeout=5, clock=lambda: next(times))


def test_wait_pod_returns_on_a_watch_event_and_reports_deletion(monkeypatch):
    real_watch = _bound(NS(list_namespaced_pod=None))._watch
    pod = NS(metadata=NS(resource_version="1"))
    api = NS(read_namespaced_pod=lambda name, ns, **kw: pod)
    monkeypatch.setattr(cluster.Cluster, "_watch", lambda *a: iter(["later"]))
    assert _bound(api).wait_pod("p", lambda p: "done" if p == "later" else None, timeout=5) == "done"

    class _W:
        def stream(self, *a, **k):
            yield {"type": "DELETED", "object": pod}

        def stop(self):
            pass

    monkeypatch.setattr(cluster.watch, "Watch", _W)
    with pytest.raises(cluster.ClusterError, match="p"):
        list(real_watch("p", "1", 5))

    class _Gone(_W):
        def stream(self, *a, **k):
            raise ApiException(status=410, reason="Gone")
            yield  # pragma: no cover

    monkeypatch.setattr(cluster.watch, "Watch", _Gone)
    assert list(real_watch("p", "1", 5)) == []  # re-read by the caller


def test_pod_status_summary_names_oom_restart_and_last_state():
    """ADR 0081: the summary carries phase, restartCount, terminated OOMKilled and a
    restarted container's lastState — the triage evidence for a deleted pod."""
    last_term = NS(reason="OOMKilled", exit_code=137, message="previous incarnation")
    pod = NS(
        status=NS(
            phase="Running",
            reason=None,
            init_container_statuses=[],
            container_statuses=[
                NS(
                    name="sandbox",
                    restart_count=2,
                    state=NS(running=NS(), waiting=None, terminated=None),
                    last_state=NS(terminated=last_term, waiting=None),
                )
            ],
        )
    )
    text = cluster.pod_status_summary(pod)
    assert "phase=Running" in text and "sandbox: restartCount=2" in text
    assert "lastState.terminated reason=OOMKilled exitCode=137" in text
    assert "state.running" in text


def test_pod_termination_names_eviction_reason_and_kubelet_message():
    """The pod's status reason and kubelet message (EmptyDir limit) are readable at failure time."""
    pod = _pod("Failed", reason="Evicted")
    pod.status.message = 'Usage of EmptyDir volume "tmp" exceeds the limit "1Gi"'
    text = cluster.pod_status_summary(pod)
    assert "reason=Evicted" in text and 'message=Usage of EmptyDir volume "tmp"' in text
    view = cluster.parse_pod_status(pod)
    assert view.message.startswith("Usage of EmptyDir") and view.termination() == (
        'phase=Failed reason=Evicted message=Usage of EmptyDir volume "tmp" exceeds the limit "1Gi"'
    )
    running = _pod("Running", init=[_st("init", terminated=0)], containers=[_st("sandbox", running=True)])
    assert cluster.parse_pod_status(running).termination() is None
    assert cluster.parse_pod_status(_pod("Failed")).termination() == "phase=Failed"


def test_pod_termination_keeps_waiting_after_a_failed_status_read(monkeypatch):
    """#1098: one failed status read at the moment the connection breaks does not hide a later reason."""
    pod = _pod("Failed", reason="Evicted")
    view = cluster.parse_pod_status(pod)
    calls: list[str] = []

    class _Kube:
        def pod_status(self, name, **kw):
            calls.append(name)
            if len(calls) == 1:
                raise cluster.ClusterError("connection reset")
            return view

    monkeypatch.setattr(client, "POD_STATUS_POLL_S", 0.001)
    cause = client._pod_termination(cast(Any, _Kube()), "p", wait_s=0.1)
    assert cause is not None and "reason=Evicted" in cause
    assert len(calls) == 2


def test_pod_termination_failed_reads_stop_at_the_deadline(monkeypatch):
    """#1098: repeated status read failures end as unknown reason when the wait limit is reached."""
    calls: list[str] = []

    class _Kube:
        def pod_status(self, name, **kw):
            calls.append(name)
            raise cluster.ClusterError("connection reset")

    monkeypatch.setattr(client, "POD_STATUS_POLL_S", 0.001)
    assert client._pod_termination(cast(Any, _Kube()), "p", wait_s=0.01) is None
    assert len(calls) >= 1


def test_pod_diagnostics_is_best_effort():
    """A refused pod read degrades to an unavailable line, never raises."""

    class _Api:
        def read_namespaced_pod(self, name, namespace, **kw):
            raise ApiException(status=403, reason="Forbidden")

    text = _bound(_Api()).pod_diagnostics("p")
    assert text.startswith("p:") and "pod status unavailable" in text and "403" in text


class _FakeExec:
    """Minimal exec stream for the cgroup memory.events read."""

    def __init__(self, output: bytes, code: int = 0):
        self._frames = [(STDOUT_CHANNEL, output)] if output else []
        self._code, self.open = code, True
        self.closed = False

    def next(self, timeout):
        if self._frames:
            return self._frames.pop(0)
        self.open = False
        return None

    def exit_code(self):
        return self._code

    def close(self):
        self.closed = True


def _diag_cluster(exec_stream=None, *, exec_error=None):
    """Cluster whose pod read succeeds and whose memory.events exec is scripted."""

    class _Api:
        def read_namespaced_pod(self, name, namespace, **kw):
            return _pod("Failed", containers=[_st(manifests.CONTAINER, running=True)])

    kube = _bound(_Api())

    def fake_exec(name, container, command):
        assert (name, container, command) == ("p", manifests.CONTAINER, ["cat", "/sys/fs/cgroup/memory.events"])
        if exec_error is not None:
            raise exec_error
        return exec_stream

    kube._exec_diagnostics = fake_exec  # type: ignore[method-assign]
    return kube


def test_pod_diagnostics_names_positive_oom_kill():
    """A CLI-only OOM kill leaves the container running; memory.events names the count."""
    stream = _FakeExec(b"low 0\nhigh 0\nmax 0\noom 0\noom_kill 3\noom_group_kill 0\n")
    text = _diag_cluster(stream).pod_diagnostics("p")
    assert "phase=Failed" in text
    assert "oom_kill=3: the kernel killed 3 processes in this container for memory" in text
    assert stream.closed


@pytest.mark.parametrize(
    "stream",
    [
        _FakeExec(b"oom_kill 0\n"),
        _FakeExec(b"oom_kill not-a-number\n"),
        _FakeExec(b"other 1\n"),
        _FakeExec(b"oom_kill 2\n", code=1),
        _FakeExec(b""),
    ],
)
def test_pod_diagnostics_without_positive_oom_kill_leaves_status_unchanged(stream):
    text = _diag_cluster(stream).pod_diagnostics("p")
    assert text == "p:\nphase=Failed\nsandbox: restartCount=0; state.running"


def test_pod_diagnostics_survives_failed_or_hanging_oom_read(monkeypatch):
    failed = _diag_cluster(exec_error=cluster.ClusterError("no such container")).pod_diagnostics("p")
    assert failed == "p:\nphase=Failed\nsandbox: restartCount=0; state.running"

    class _Hang:
        def next(self, timeout):
            time.sleep(0.5)
            return None

    monkeypatch.setattr(cluster, "DIAGNOSTICS_TIMEOUT_S", 0.05)
    started = time.monotonic()
    hanging = _diag_cluster(_Hang()).pod_diagnostics("p")
    assert time.monotonic() - started < 1.0
    assert hanging == "p:\nphase=Failed\nsandbox: restartCount=0; state.running"


def test_hanging_diagnostics_exec_does_not_break_the_shared_client(monkeypatch, tmp_path):
    """A diagnostics exec hanging inside stream() must not patch the shared ApiClient or hide the exit code.

    stream() swaps ``ApiClient.call_api`` for the websocket call; a separate client for the diagnostics
    exec keeps concurrent API calls and the following pod delete working while the handshake is stuck."""
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    shared_call_api, shared_request = object(), object()
    poison = object()

    class _RawApi:
        def __init__(self):
            self.api_client = k8s_client.ApiClient(k8s_client.Configuration(host="https://fake"))
            self.api_client.call_api = shared_call_api  # type: ignore[method-assign]
            setattr(self.api_client, "request", shared_request)  # noqa: B010
            self.deleted: list[str] = []

        def connect_get_namespaced_pod_exec(self):  # used only when a bug shares this client
            pass

        def create_namespaced_pod(self, namespace, body, **kw):
            pass

        def read_namespaced_pod(self, name, namespace, **kw):
            return _pod("Failed", containers=[_st(manifests.CONTAINER, running=True)])

        def delete_namespaced_pod(self, name, namespace, **kw):
            assert self.api_client.call_api is shared_call_api
            assert getattr(self.api_client, "request", None) is shared_request
            self.deleted.append(name)

    class _HangingCluster(cluster.Cluster):
        def pod(self, name, container):
            return self

        def wait_pod(self, name, decide, timeout, clock=time.monotonic):
            return True

        def upload(self, source, size, then):
            source.read()

        def run(self, command, sinks, limit):
            return 3

        def read_file(self, path, dest, limit):
            return False

    raw = _RawApi()
    kube = _HangingCluster(cast(Any, raw), "ns")

    def hanging_stream(api_method, *args, **kwargs):
        api_client = api_method.__self__.api_client
        assert api_client is not raw.api_client  # never the shared client
        original_call = api_client.call_api
        original_request = getattr(api_client, "request", None)
        api_client.call_api = poison  # type: ignore[method-assign]
        if original_request is not None:
            api_client.request = poison  # type: ignore[method-assign]
        entered.set()
        try:
            release.wait(5)
        finally:
            api_client.call_api = original_call  # type: ignore[method-assign]
            if original_request is not None:
                setattr(api_client, "request", original_request)  # noqa: B010
            finished.set()
        raise RuntimeError("abandoned handshake")

    monkeypatch.setattr(cluster, "stream", hanging_stream)
    monkeypatch.setattr(cluster, "DIAGNOSTICS_TIMEOUT_S", 0.05)

    # The cancel path: a hanging diagnostics read returns bounded and the shared client still deletes.
    text = kube.pod_diagnostics("p")
    assert "phase=Failed" in text and "oom_kill" not in text
    assert entered.wait(1)
    kube.delete_pod("p")
    assert raw.deleted == ["p"]
    release.set()
    assert finished.wait(1)

    # The failed-command path: the delete succeeds and the command's exit code is preserved.
    entered.clear()
    release.clear()
    finished.clear()
    raw.deleted.clear()
    bundle = tmp_path / "base.bundle"
    bundle.write_bytes(b"B")
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    monkeypatch.setattr(cluster, "cluster_client", lambda settings, tmp: kube)
    err = io.BytesIO()
    req = _req(in_bundle=str(bundle), out_dir=str(out_dir))
    code = client.execute(req, SETTINGS, b"", {}, {STDOUT_CHANNEL: io.BytesIO(), STDERR_CHANNEL: err})
    assert code == 3
    assert raw.deleted == [pod_name("claude_code-ABC123")]
    assert "fabrikant pod diagnostics:" in err.getvalue().decode()
    assert entered.wait(1)  # the diagnostics exec really was stuck in the handshake
    release.set()
    assert finished.wait(1)


def test_diagnostics_exec_uses_a_per_thread_connect_timeout(monkeypatch):
    """The diagnostics websocket gets the fixed timeout only on the diagnostics thread."""
    seen: list[float | None] = []
    monkeypatch.setattr(
        websocket.WebSocket, "connect", lambda self, url, **options: seen.append(options.get("timeout"))
    )
    monkeypatch.setattr(cluster, "DIAGNOSTICS_TIMEOUT_S", 0.25)
    cluster._install_timed_websocket()
    ws = cluster._TimedWebSocket()
    ws.connect("ws://example")
    cluster._EXEC_CONNECT_TIMEOUT_S.seconds = 0.25
    try:
        ws.connect("ws://example")
    finally:
        cluster._EXEC_CONNECT_TIMEOUT_S.seconds = None
    assert seen == [None, 0.25]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("oom_kill 0\n", 0),
        ("oom_kill 7\n", 7),
        ("oom_kill x\n", None),
        ("oom_kill 1 2\n", None),
        ("", None),
    ],
)
def test_parse_oom_kill_count(text, expected):
    assert cluster._oom_kill_count(text) == expected


def test_runtime_diagnostics_reads_the_session_pod(monkeypatch):
    """Server-side cancel path: diagnostics() reads the deterministic session pod
    (status) before stop() deletes it; a dead client yields an empty string."""
    fake = _FakeCluster(None)
    monkeypatch.setattr(runtime, "runtime_api", lambda s: fake)
    text = runtime.KubernetesRuntime(SETTINGS).diagnostics("claude_code-ABC123")
    assert "OOMKilled" in text and "fab-exec" in text

    fake._read_memory_events = lambda name: "oom_kill 4\n"  # type: ignore[method-assign]
    text = runtime.KubernetesRuntime(SETTINGS).diagnostics("claude_code-ABC123")
    assert "oom_kill=4: the kernel killed 4 processes" in text

    def boom(settings):
        raise RuntimeError("cluster down")

    monkeypatch.setattr(runtime, "runtime_api", boom)
    assert runtime.KubernetesRuntime(SETTINGS).diagnostics("s") == ""


def test_waiting_failure_names_the_container():
    pod = _pod(init=[_st("init", waiting="ContainerCreating")], containers=[_st("sandbox", waiting="ErrImagePull")])
    assert cluster.waiting_failure(pod).startswith("sandbox: ErrImagePull")  # type: ignore[union-attr]
    assert cluster.waiting_failure(_pod(containers=[_st("sandbox", running=True)])) is None


def test_parse_pod_status_absorbs_missing_fields():
    """The parser is the one place that tolerates a missing status, state, status list or restart count."""
    assert cluster.parse_pod_status(NS()) == cluster.PodStatusView(phase="?")
    view = cluster.parse_pod_status(
        NS(status=NS(phase=None, init_container_statuses=None, container_statuses=[NS(state=None, restart_count=None)]))
    )
    assert view.phase is None and view.reason is None
    assert view.containers == (cluster.ContainerStatusView(name="?", init=False),)
    assert cluster.pod_status_summary(NS()) == "phase=?"
    assert cluster.waiting_failure(NS()) is None


def test_parse_pod_status_orders_init_first_and_bounds_messages():
    pod = _pod("Failed", reason="Evicted", init=[_st("init", terminated=1)], containers=[_st("sandbox", running=True)])
    view = cluster.parse_pod_status(pod)
    assert [(c.name, c.init) for c in view.containers] == [("init", True), ("sandbox", False)]
    assert view.containers[0].state.terminated == cluster.StateDetail("Error", 1, "gate: egress open")
    assert cluster.pod_status_summary(pod) == (
        "phase=Failed reason=Evicted\n"
        "init: restartCount=0; state.terminated reason=Error exitCode=1 message=gate: egress open\n"
        "sandbox: restartCount=0; state.running"
    )
    long = NS(reason=None, exit_code=None, message="x" * 600)
    assert cluster._state_text(long) == "message=" + "x" * 500
    assert cluster._state_text(None) == ""


def test_started_ignores_an_init_container_named_like_the_main_one():
    assert client._started(_pod("Pending", init=[_st(manifests.CONTAINER, running=True)])) is None
    with pytest.raises(cluster.ClusterError, match="DeadlineExceeded"):
        client._started(_pod("Failed", reason="DeadlineExceeded", containers=[_st("sandbox", terminated=0)]))


# ── cluster helpers with a fake API ──
class _Api:
    def __init__(self, pods=(), fail=None):
        self.pods, self.fail, self.deleted = list(pods), fail, []

    def list_namespaced_pod(self, namespace, label_selector="", **kw):
        if self.fail:
            raise self.fail
        return NS(items=[NS(metadata=NS(name=n)) for n in self.pods])

    def delete_namespaced_pod(self, name, namespace, grace_period_seconds=None, **kw):
        if self.fail:
            raise self.fail
        self.deleted.append((name, grace_period_seconds))


def test_delete_pods_and_tolerated_404():
    api = _Api(["a", "b"])
    assert _bound(api).delete_pods("x=y") == 2 and api.deleted == [("a", 0), ("b", 0)]
    _bound(_Api(fail=ApiException(status=404))).delete_pod("gone")  # already gone: fine
    with pytest.raises(cluster.ClusterError):
        _bound(_Api(fail=ApiException(status=403, reason="Forbidden"))).delete_pod("p")
    with pytest.raises(cluster.ClusterError, match="403"):
        _bound(_Api(fail=ApiException(status=403, reason="Forbidden"))).delete_pods("x=y")


def test_list_pods_returns_the_raw_pods_and_maps_errors():
    assert [p.metadata.name for p in _bound(_Api(["a"])).list_pods("x=y")] == ["a"]
    with pytest.raises(cluster.ClusterUnavailable):
        _bound(_Api(fail=ApiException(status=503, reason="Unavailable"))).list_pods("x=y")


def test_wait_pod_returns_without_watching_when_the_first_read_decides(monkeypatch):
    api = NS(read_namespaced_pod=lambda name, ns, **kw: NS(metadata=NS(resource_version="1")))
    monkeypatch.setattr(cluster.Cluster, "_watch", lambda *a: pytest.fail("watched"))
    assert _bound(api).wait_pod("p", lambda p: "ready", timeout=5) == "ready"


def test_watch_yields_the_event_pods(monkeypatch):
    class _W:
        def stream(self, *a, **k):
            yield {"type": "MODIFIED", "object": "pod"}

        def stop(self):
            pass

    monkeypatch.setattr(cluster.watch, "Watch", _W)
    assert list(_bound(NS(list_namespaced_pod=None))._watch("p", "1", 5)) == ["pod"]


def test_cluster_client_binds_the_settings_namespace(monkeypatch, tmp_path):
    loaded = []
    monkeypatch.delenv("KUBERNETES_SERVICE_HOST", raising=False)
    monkeypatch.setattr(cluster.config, "load_kube_config", lambda **kw: loaded.append(kw["context"]))
    kube = cluster.cluster_client(K8sSettings(namespace="steps", context="ctx"), str(tmp_path))
    assert kube.namespace == "steps" and isinstance(kube.api, k8s_client.CoreV1Api) and loaded == ["ctx"]
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.0.0.1")
    monkeypatch.setattr(cluster.config, "load_incluster_config", lambda **kw: loaded.append("in-cluster"))
    assert cluster.cluster_client(K8sSettings(namespace="ns"), str(tmp_path)).namespace == "ns"
    assert loaded[-1] == "in-cluster"


def test_runtime_api_creates_one_cluster_client_per_settings(monkeypatch, tmp_path):
    made = []
    monkeypatch.setattr(runtime, "_API_CACHE", {})
    monkeypatch.setattr(runtime.config, "STATE_DIR", tmp_path)
    monkeypatch.setattr(cluster, "cluster_client", lambda s, tmp: made.append(tmp) or _bound(None, s.namespace))
    first = runtime.runtime_api(SETTINGS)
    assert runtime.runtime_api(SETTINGS) is first and first.namespace == "ns"
    assert made == [str(tmp_path / "k8s")] and (tmp_path / "k8s").is_dir()


# ── client flow against a fake cluster ──
class _FakeCluster(cluster.Cluster):
    """Stands in for the cluster: records calls, serves the result bundle, runs a scripted command.

    Its own raw API (``create_namespaced_pod``, ``read_namespaced_pod``) backs the real ``create_pod`` and
    ``pod_diagnostics``; :meth:`pod` returns the fake itself as the pod handle."""

    def __init__(self, result: bytes | None, exit_code=0, output=((STDOUT_CHANNEL, b"out"),)):
        super().__init__(cast(Any, self), "ns")
        self.result, self.exit_code, self.output = result, exit_code, output
        self.calls: list[tuple[str, str]] = []
        self.uploads: list[bytes] = []

    def install(self, monkeypatch):
        monkeypatch.setattr(cluster, "cluster_client", lambda settings, tmp: self)

    def pod(self, name, container) -> Any:
        assert container == manifests.CONTAINER
        return self

    def delete_pod(self, name):
        self.calls.append(("delete", name))

    def wait_pod(self, name, decide, timeout, clock=time.monotonic):
        return True

    def create_namespaced_pod(self, namespace, body, **kw):
        assert kw.get("_request_timeout")  # no API call without a client-side deadline
        self.calls.append(("create", body["metadata"]["name"]))

    def read_namespaced_pod(self, name, namespace, **kw):
        self.calls.append(("read-pod", name))
        term = NS(reason="OOMKilled", exit_code=137, message="oom")
        return NS(
            status=NS(
                phase="Failed",
                reason=None,
                init_container_statuses=[],
                container_statuses=[
                    NS(
                        name=manifests.CONTAINER,
                        restart_count=1,
                        state=NS(terminated=term, waiting=None, running=None),
                        last_state=NS(terminated=None, waiting=None),
                    )
                ],
            )
        )

    def read_file(self, path, dest, limit):
        if self.result is None:
            return False
        dest.write_bytes(self.result)
        return True

    def upload(self, source, size, then):
        data = source.read()
        assert len(data) == size
        self.uploads.append(data)
        self.calls.append(("upload", then))

    def run(self, command, sinks, limit, *, timeout=None):
        self.calls.append(("run", command[-1]))
        for ch, data in self.output:
            sinks[ch].write(data)
        return self.exit_code


def _uploaded_files(data: bytes) -> dict[str, bytes]:
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        return {m.name: tar.extractfile(m).read() for m in tar.getmembers()}  # type: ignore[union-attr]


def test_execute_streams_input_runs_and_brings_the_result_back(tmp_path, monkeypatch):
    bundle = tmp_path / "base.bundle"
    bundle.write_bytes(b"BUNDLE")
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    fake = _FakeCluster(b"RESULT", exit_code=4)
    fake.install(monkeypatch)
    out = io.BytesIO()
    req = _req(in_bundle=str(bundle), out_dir=str(out_dir))
    code = client.execute(req, SETTINGS, b"prompt", {"TOKEN": "s3cret"}, {STDOUT_CHANNEL: out})
    assert code == 4 and out.getvalue() == b"out"
    assert (out_dir / sandbox.RESULT_BUNDLE_NAME).read_bytes() == b"RESULT"
    archive, env = fake.uploads
    files = _uploaded_files(archive)
    assert files["in/base.bundle"] == b"BUNDLE" and files["in/stdin"] == b"prompt"
    assert b"s3cret" not in archive  # the archive is written to disk: no credential in it
    assert env == b"TOKEN=s3cret\n"
    assert [c[0] for c in fake.calls] == ["create", "upload", "upload", "run", "delete"]
    assert manifests.ENV_FILE in fake.calls[2][1] and "umask 077" in fake.calls[2][1]


@pytest.mark.parametrize(
    "error",
    [OSError("no such host"), socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")],
)
def test_execute_without_memory_starts_when_the_gateway_does_not_resolve(tmp_path, monkeypatch, caplog, error):
    bundle = tmp_path / "base.bundle"
    bundle.write_bytes(b"BUNDLE")
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    fake = _FakeCluster(b"RESULT")
    fake.install(monkeypatch)

    def unresolvable(*a, **kw):
        raise error

    monkeypatch.setattr("socket.getaddrinfo", unresolvable)
    settings = K8sSettings(
        namespace="ns",
        isolation="off",
        memory_gateway_url="http://gateway.steps.svc:8767",
    )
    out = io.BytesIO()
    with caplog.at_level("WARNING"):
        code = client.execute(
            _req(in_bundle=str(bundle), out_dir=str(out_dir)),
            settings,
            b"",
            {},
            {STDOUT_CHANNEL: out},
        )
    assert code == 0 and out.getvalue() == b"out"
    assert "gateway.steps.svc" in caplog.text and str(error) in caplog.text


def test_execute_emits_pod_diagnostics_before_deleting_on_failure(tmp_path, monkeypatch):
    """ADR 0081/#466: a non-zero end captures pod status (OOMKilled, restartCount)
    onto stderr before the pod is deleted; a clean end captures nothing."""
    bundle = tmp_path / "base.bundle"
    bundle.write_bytes(b"B")
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    fake = _FakeCluster(b"RESULT", exit_code=3)
    fake.install(monkeypatch)
    err = io.BytesIO()
    req = _req(in_bundle=str(bundle), out_dir=str(out_dir))
    code = client.execute(req, SETTINGS, b"", {}, {STDOUT_CHANNEL: io.BytesIO(), STDERR_CHANNEL: err})
    assert code == 3
    text = err.getvalue().decode()
    assert "fabrikant pod diagnostics:" in text and "OOMKilled" in text and "restartCount=1" in text

    fake_oom = _FakeCluster(b"RESULT", exit_code=3)
    fake_oom._read_memory_events = lambda name: "oom_kill 2\n"  # type: ignore[method-assign]
    fake_oom.install(monkeypatch)
    err_oom = io.BytesIO()
    assert client.execute(req, SETTINGS, b"", {}, {STDOUT_CHANNEL: io.BytesIO(), STDERR_CHANNEL: err_oom}) == 3
    text_oom = err_oom.getvalue().decode()
    assert "oom_kill=2: the kernel killed 2 processes in this container for memory" in text_oom
    kinds = [c[0] for c in fake.calls]
    assert kinds.index("read-pod") < kinds.index("delete") and kinds[-1] == "delete"

    fake2 = _FakeCluster(b"RESULT", exit_code=0)
    fake2.install(monkeypatch)
    err2 = io.BytesIO()
    assert client.execute(req, SETTINGS, b"", {}, {STDOUT_CHANNEL: io.BytesIO(), STDERR_CHANNEL: err2}) == 0
    assert err2.getvalue() == b"" and "read-pod" not in [c[0] for c in fake2.calls]


def test_execute_emits_pod_diagnostics_when_the_run_raises(tmp_path, monkeypatch):
    bundle = tmp_path / "base.bundle"
    bundle.write_bytes(b"B")
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    fake = _FakeCluster(None)
    fake.install(monkeypatch)

    def broken(*args):
        raise cluster.ClusterError("stream lost")

    monkeypatch.setattr(fake, "run", broken)
    err = io.BytesIO()
    req = _req(in_bundle=str(bundle), out_dir=str(out_dir))
    with pytest.raises(cluster.ClusterError, match="stream lost"):
        client.execute(req, SETTINGS, b"", {}, {STDERR_CHANNEL: err})
    assert "OOMKilled" in err.getvalue().decode() and fake.calls[-1][0] == "delete"


def test_execute_waits_briefly_for_eviction_status_after_a_lost_exec_session(tmp_path, monkeypatch):
    """A lost exec session polls the still-Running pod until the kubelet reports Evicted, so the
    termination reason and EmptyDir message reach both the error and execution_diagnostics."""
    bundle = tmp_path / "base.bundle"
    bundle.write_bytes(b"B")
    out_dir = tmp_path / "out"
    out_dir.mkdir()

    class _LateEvicted(_FakeCluster):
        def __init__(self):
            super().__init__(None)
            self.reads = 0

        def read_namespaced_pod(self, name, namespace, **kw):
            self.reads += 1
            self.calls.append(("read-pod", name))
            if self.reads < 3:
                return _pod("Running", containers=[_st(manifests.CONTAINER, running=True)])
            pod = _pod("Failed", reason="Evicted")
            pod.status.message = 'Usage of EmptyDir volume "tmp" exceeds the limit "4Gi"'
            return pod

    fake = _LateEvicted()
    fake.install(monkeypatch)
    monkeypatch.setattr(client, "POD_STATUS_WAIT_S", 1.0)
    monkeypatch.setattr(client, "POD_STATUS_POLL_S", 0.01)

    def broken(*args):
        raise cluster.ClusterExecLost("failed to create exec: ttrpc: closed")

    monkeypatch.setattr(fake, "run", broken)
    err = io.BytesIO()
    req = _req(in_bundle=str(bundle), out_dir=str(out_dir))
    with pytest.raises(cluster.ClusterExecLost) as exc:
        client.execute(req, SETTINGS, b"", {}, {STDERR_CHANNEL: err})
    assert "Evicted" in str(exc.value) and "EmptyDir" in str(exc.value)
    text = err.getvalue().decode()
    assert "fabrikant pod diagnostics:" in text and "reason=Evicted" in text and "EmptyDir" in text
    assert fake.reads >= 3 and fake.calls[-1][0] == "delete"


def test_execute_reports_a_lost_exec_session_with_unknown_reason_when_pod_stays_running(tmp_path, monkeypatch):
    """The status wait is bounded: a stale Running pod is not polled forever and stays a lost session."""
    bundle = tmp_path / "base.bundle"
    bundle.write_bytes(b"B")
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    fake = _FakeCluster(None)
    fake.install(monkeypatch)
    monkeypatch.setattr(client, "POD_STATUS_WAIT_S", 0.02)
    monkeypatch.setattr(client, "POD_STATUS_POLL_S", 0.01)

    def still_running(name, namespace, **kw):
        fake.calls.append(("read-pod", name))
        return _pod("Running", containers=[_st(manifests.CONTAINER, running=True)])

    def broken(*args):
        raise cluster.ClusterExecLost("failed to create exec: ttrpc: closed")

    monkeypatch.setattr(fake, "read_namespaced_pod", still_running)
    monkeypatch.setattr(fake, "run", broken)
    err = io.BytesIO()
    req = _req(in_bundle=str(bundle), out_dir=str(out_dir))
    with pytest.raises(cluster.ClusterExecLost, match="ttrpc: closed"):
        client.execute(req, SETTINGS, b"", {}, {STDERR_CHANNEL: err})
    assert sum(1 for kind, _ in fake.calls if kind == "read-pod") >= 2
    assert "phase=Running" in err.getvalue().decode() and "Evicted" not in err.getvalue().decode()


@pytest.mark.parametrize(
    "error",
    [
        ConnectionResetError("connection reset by peer"),
        websocket.WebSocketTimeoutException("timed out"),
        MaxRetryError(None, "/api", "Connection refused"),  # type: ignore[arg-type]
        cluster.ClusterUnavailable("API server unavailable"),
    ],
)
def test_execute_treats_a_connection_loss_after_start_as_a_lost_exec_session(tmp_path, monkeypatch, error):
    """#1098: a raw connection error after pod.run started is a lost sandbox; the bounded wait
    for the pod's terminal status still names its reason (e.g. Evicted)."""
    bundle = tmp_path / "base.bundle"
    bundle.write_bytes(b"B")
    out_dir = tmp_path / "out"
    out_dir.mkdir()

    class _LateEvicted(_FakeCluster):
        def __init__(self):
            super().__init__(None)
            self.reads = 0

        def read_namespaced_pod(self, name, namespace, **kw):
            self.reads += 1
            self.calls.append(("read-pod", name))
            if self.reads < 2:
                return _pod("Running", containers=[_st(manifests.CONTAINER, running=True)])
            pod = _pod("Failed", reason="Evicted")
            pod.status.message = 'Usage of EmptyDir volume "tmp" exceeds the limit "4Gi"'
            return pod

    fake = _LateEvicted()
    fake.install(monkeypatch)
    monkeypatch.setattr(client, "POD_STATUS_WAIT_S", 1.0)
    monkeypatch.setattr(client, "POD_STATUS_POLL_S", 0.01)

    def broken(*args):
        raise error

    monkeypatch.setattr(fake, "run", broken)
    req = _req(in_bundle=str(bundle), out_dir=str(out_dir))
    with pytest.raises(cluster.ClusterExecLost) as exc:
        client.execute(req, SETTINGS, b"", {}, {STDERR_CHANNEL: io.BytesIO()})
    assert "Evicted" in str(exc.value) and "EmptyDir" in str(exc.value)
    assert exc.value.command_started is True  # type: ignore[attr-defined]
    assert fake.reads >= 2 and fake.calls[-1][0] == "delete"


def test_execute_reports_evicted_pod_as_runtime_unavailable(tmp_path, monkeypatch, capsys):
    """A vanishing pod during exec is classified as runtime-unavailable and names Evicted + kubelet message."""
    bundle = tmp_path / "base.bundle"
    bundle.write_bytes(b"B")
    out_dir = tmp_path / "out"
    out_dir.mkdir()

    class _Evicted(_FakeCluster):
        def read_namespaced_pod(self, name, namespace, **kw):
            self.calls.append(("read-pod", name))
            return NS(
                status=NS(
                    phase="Failed",
                    reason="Evicted",
                    message='Usage of EmptyDir volume "tmp" exceeds the limit "1Gi"',
                    init_container_statuses=[],
                    container_statuses=[],
                )
            )

    fake = _Evicted(None)
    fake.install(monkeypatch)

    def broken(*args):
        raise cluster.ClusterError("failed to create exec: ttrpc: closed")

    monkeypatch.setattr(fake, "run", broken)
    for key, value in _BASE_ENV.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(client.sys, "stdin", NS(isatty=lambda: True))
    req = _req(in_bundle=str(bundle), out_dir=str(out_dir))
    assert client.main([req.to_json()]) == EX_UNAVAILABLE
    err = capsys.readouterr().err
    assert "ClusterExecLost" in err and "Evicted" in err and "EmptyDir" in err
    low = err.lower()
    assert ("exec session" in low or "exec-sitzung" in low) and "runtime" in low
    assert not (out_dir.parent / NOT_STARTED_FILE).exists()  # a lost exec session certainly started


def test_a_gate_refusal_before_start_exits_runtime_not_unavailable(tmp_path, monkeypatch, capsys):
    """The isolation gate refuses the pod before exec: deterministic EX_RUNTIME, not a lost exec session."""
    bundle = tmp_path / "base.bundle"
    bundle.write_bytes(b"B")
    out_dir = tmp_path / "out"
    out_dir.mkdir()

    class _GateRefused(_FakeCluster):
        def wait_pod(self, name, decide, timeout, clock=time.monotonic):
            pod = NS(
                status=NS(
                    phase="Failed",
                    reason=None,
                    init_container_statuses=[
                        NS(
                            name="init",
                            state=NS(
                                terminated=NS(exit_code=1, reason="Error", message="network isolation check failed"),
                                waiting=None,
                                running=None,
                            ),
                        )
                    ],
                    container_statuses=[],
                )
            )
            return decide(pod)

    fake = _GateRefused(None)
    fake.install(monkeypatch)
    for key, value in _BASE_ENV.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(client.sys, "stdin", NS(isatty=lambda: True))
    req = _req(in_bundle=str(bundle), out_dir=str(out_dir))
    assert client.main([req.to_json()]) == client.EX_RUNTIME
    assert "network isolation check failed" in capsys.readouterr().err


def test_execute_treats_a_deleted_pod_as_a_lost_exec_session(tmp_path, monkeypatch):
    bundle = tmp_path / "base.bundle"
    bundle.write_bytes(b"B")
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    fake = _FakeCluster(None)
    fake.install(monkeypatch)

    def gone(name):
        raise cluster.ClusterNotFound(f"pod {name} was deleted")

    def broken(*args):
        raise cluster.ClusterError("read failed")

    monkeypatch.setattr(fake, "pod_status", gone)
    monkeypatch.setattr(fake, "run", broken)
    req = _req(in_bundle=str(bundle), out_dir=str(out_dir))
    with pytest.raises(cluster.ClusterExecLost, match="was deleted"):
        client.execute(req, SETTINGS, b"", {}, {STDERR_CHANNEL: io.BytesIO()})


def test_execute_keeps_a_plain_error_when_the_pod_is_still_running(tmp_path, monkeypatch):
    """An error while the pod is not gone (e.g. output bound) stays a plain runtime error, not unavailable."""
    bundle = tmp_path / "base.bundle"
    bundle.write_bytes(b"B")
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    fake = _FakeCluster(None)
    fake.install(monkeypatch)

    def denied(name):
        raise cluster.ClusterError("pod status forbidden")

    def broken(*args):
        raise cluster.ClusterError("output too large")

    monkeypatch.setattr(fake, "pod_status", denied)
    monkeypatch.setattr(fake, "run", broken)
    req = _req(in_bundle=str(bundle), out_dir=str(out_dir))
    with pytest.raises(cluster.ClusterError, match="output too large") as e:
        client.execute(req, SETTINGS, b"", {}, {STDERR_CHANNEL: io.BytesIO()})
    assert not isinstance(e.value, cluster.ClusterExecLost)


def test_execute_without_result_writes_none_and_deletes_the_pod_on_failure(tmp_path, monkeypatch):
    bundle = tmp_path / "base.bundle"
    bundle.write_bytes(b"B")
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    fake = _FakeCluster(None)
    fake.install(monkeypatch)
    req = _req(in_bundle=str(bundle), out_dir=str(out_dir))
    assert client.execute(req, SETTINGS, b"", {}, {STDOUT_CHANNEL: io.BytesIO()}) == 0
    assert not list(out_dir.iterdir())

    def broken_run(*a, **k):
        raise cluster.ClusterError("stream lost")

    monkeypatch.setattr(fake, "run", broken_run)
    fake.calls.clear()
    with pytest.raises(cluster.ClusterError):
        client.execute(req, SETTINGS, b"", {}, {STDOUT_CHANNEL: io.BytesIO()})
    assert fake.calls[-1][0] == "delete"


def test_execute_refuses_an_environment_larger_than_the_memory_volume(tmp_path, monkeypatch):
    fake = _FakeCluster(None)
    fake.install(monkeypatch)
    big = {"TOKEN": "x" * (manifests.SECRETS_VOLUME_BYTES + 1)}
    with pytest.raises(cluster.ClusterError, match=str(manifests.SECRETS_VOLUME_BYTES)):
        client.execute(_req(), SETTINGS, b"", big, {})
    assert fake.calls == []  # refused before a pod exists


def test_execute_annotates_command_started_before_and_after_pod_run(tmp_path, monkeypatch):
    """#1016: failures before pod.run prove the command never started; a failure during/after it is started."""
    bundle = tmp_path / "base.bundle"
    bundle.write_bytes(b"B")
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    req = _req(in_bundle=str(bundle), out_dir=str(out_dir))

    fake = _FakeCluster(None)
    fake.install(monkeypatch)

    def upload_fails(*a):
        raise cluster.ClusterError("input upload refused")

    monkeypatch.setattr(fake, "upload", upload_fails)
    with pytest.raises(cluster.ClusterError, match="input upload refused") as before:
        client.execute(req, SETTINGS, b"", {}, {STDERR_CHANNEL: io.BytesIO()})
    assert before.value.command_started is False  # type: ignore[attr-defined]

    fake2 = _FakeCluster(None)
    fake2.install(monkeypatch)

    def broken_run(*args):
        raise cluster.ClusterError("stream lost")

    monkeypatch.setattr(fake2, "run", broken_run)
    with pytest.raises(cluster.ClusterError, match="stream lost") as after:
        client.execute(req, SETTINGS, b"", {}, {STDERR_CHANNEL: io.BytesIO()})
    assert after.value.command_started is True  # type: ignore[attr-defined]


def test_execute_annotates_proxy_resolution_failure_as_not_started(monkeypatch):
    def unresolvable(*a, **kw):
        raise socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")

    monkeypatch.setattr("socket.getaddrinfo", unresolvable)
    settings = K8sSettings(namespace="ns", proxy_url="http://egress.steps.svc:8888", gate_image="img@sha256:1")
    with pytest.raises(SettingsError) as e:
        client.execute(_req(), settings, b"", {}, {})
    assert e.value.command_started is False  # type: ignore[attr-defined]


def test_main_marks_unavailable_before_execute_as_not_started(monkeypatch, capsys, tmp_path):
    """#1016: an EX_UNAVAILABLE failure before execute is known not-started; execute never ran."""
    for key, value in _BASE_ENV.items():
        monkeypatch.setenv(key, value)
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    monkeypatch.setattr(client, "execute", lambda *a: pytest.fail("execute must not run"))

    def boom():
        raise ConnectionError("stdin read failed")

    monkeypatch.setattr(client, "_read_stdin", boom)
    assert client.main([_req(out_dir=str(out_dir)).to_json()]) == EX_UNAVAILABLE
    err = capsys.readouterr().err
    assert err.startswith("fabrikant k8s:") and "ConnectionError" in err
    assert (out_dir.parent / NOT_STARTED_FILE).is_file()
    assert not list(out_dir.iterdir())  # the sidecar stays outside the sandbox-writable output directory


def test_main_marks_unavailable_failure_before_pod_run_as_not_started(tmp_path, monkeypatch, capsys):
    bundle = tmp_path / "base.bundle"
    bundle.write_bytes(b"B")
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    fake = _FakeCluster(None)
    fake.install(monkeypatch)

    def wait_lost(*args):
        raise ConnectionError("api gone while waiting")

    monkeypatch.setattr(fake, "wait_pod", wait_lost)
    for key, value in _BASE_ENV.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(client.sys, "stdin", NS(isatty=lambda: True))
    req = _req(in_bundle=str(bundle), out_dir=str(out_dir))
    assert client.main([req.to_json()]) == EX_UNAVAILABLE
    err = capsys.readouterr().err
    assert "fabrikant k8s:" in err and "ConnectionError" in err
    assert (out_dir.parent / NOT_STARTED_FILE).is_file()
    assert not any(c[0] == "run" for c in fake.calls)


@pytest.mark.parametrize("fail_on", [1, 2])
def test_main_marks_upload_loss_with_terminated_pod_as_not_started(tmp_path, monkeypatch, capsys, fail_on):
    """#1016: a pod lost during bundle/env upload never ran the command, even once the pod had started."""
    bundle = tmp_path / "base.bundle"
    bundle.write_bytes(b"B")
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    fake = _FakeCluster(None)
    fake.install(monkeypatch)
    original_upload = fake.upload
    uploads = 0

    def upload_fails(*args):
        nonlocal uploads
        uploads += 1
        if uploads == fail_on:
            raise cluster.ClusterError("exec stream closed during upload")
        return original_upload(*args)

    def gone(name):
        raise cluster.ClusterNotFound(f"pod {name} was deleted")

    monkeypatch.setattr(fake, "upload", upload_fails)
    monkeypatch.setattr(fake, "pod_status", gone)
    for key, value in _BASE_ENV.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(client.sys, "stdin", NS(isatty=lambda: True))
    req = _req(in_bundle=str(bundle), out_dir=str(out_dir))
    assert client.main([req.to_json()]) == EX_UNAVAILABLE
    err = capsys.readouterr().err
    assert "ClusterExecLost" in err and "exec stream closed during upload" in err
    assert (out_dir.parent / NOT_STARTED_FILE).is_file()
    assert uploads == fail_on
    assert not any(c[0] == "run" for c in fake.calls)


def test_main_does_not_mark_a_failure_after_pod_run_as_not_started(tmp_path, monkeypatch, capsys):
    """#1016: once pod.run was entered the status is uncertain/started — no never-started marker."""
    bundle = tmp_path / "base.bundle"
    bundle.write_bytes(b"B")
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    fake = _FakeCluster(None)
    fake.install(monkeypatch)

    def run_lost(command, sinks, limit):
        fake.calls.append(("run", command[-1]))
        raise ConnectionError("stream dropped after start")

    monkeypatch.setattr(fake, "run", run_lost)
    for key, value in _BASE_ENV.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(client.sys, "stdin", NS(isatty=lambda: True))
    req = _req(in_bundle=str(bundle), out_dir=str(out_dir))
    assert client.main([req.to_json()]) == EX_UNAVAILABLE
    err = capsys.readouterr().err
    assert "ConnectionError" in err and not (out_dir.parent / NOT_STARTED_FILE).exists()
    assert any(c[0] == "run" for c in fake.calls)


def test_main_reports_a_connection_reset_after_pod_run_as_a_lost_sandbox(tmp_path, monkeypatch, capsys):
    """#1098: a raw ConnectionResetError from pod.run reaches main as a lost exec session (exit 75)
    with the marker that marks `sandbox_lost` for the backend, not as a plain unavailable error."""
    bundle = tmp_path / "base.bundle"
    bundle.write_bytes(b"B")
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    fake = _FakeCluster(None)
    fake.install(monkeypatch)

    def run_lost(command, sinks, limit):
        fake.calls.append(("run", command[-1]))
        raise ConnectionResetError("connection reset by peer")

    monkeypatch.setattr(fake, "run", run_lost)
    for key, value in _BASE_ENV.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(client.sys, "stdin", NS(isatty=lambda: True))
    req = _req(in_bundle=str(bundle), out_dir=str(out_dir))
    assert client.main([req.to_json()]) == EX_UNAVAILABLE
    err = capsys.readouterr().err
    assert "ClusterExecLost" in err and "ConnectionResetError" in err
    assert "OOMKilled" in err and fake.calls[-1][0] == "delete"
    assert not (out_dir.parent / NOT_STARTED_FILE).exists()


# ── #573: a fresh GitHub token for `github_identity` runs > 1h (two-phase, simulated rotation) ──
KEY = gitops.GH_TOKEN_ENV["dev"]


class _FakePod:
    """Records uploads by their receiving command; optionally fails the next ones."""

    def __init__(self, fail: int = 0) -> None:
        self.uploads: list[tuple[str, bytes]] = []
        self.fail = fail
        self._lock = threading.Lock()
        self._token_uploads: dict[bytes, threading.Event] = {}

    def upload(self, source, size, then):
        if self.fail:
            self.fail -= 1
            raise cluster.ClusterError("exec failed")
        data = source.read()
        assert len(data) == size
        with self._lock:
            self.uploads.append((then, data))
            if self._is_token(then):
                self._token_uploads.setdefault(data, threading.Event()).set()

    @staticmethod
    def _is_token(then: str) -> bool:
        return manifests.GH_TOKEN_FILE in then and "bin" not in then

    def tokens(self) -> list[bytes]:
        with self._lock:
            return [data for then, data in self.uploads if self._is_token(then)]

    def wait_for_token(self, token: bytes, timeout: float = 5.0) -> bool:
        """Wait until ``token`` was uploaded, or ``timeout`` seconds passed."""
        with self._lock:
            event = self._token_uploads.setdefault(token, threading.Event())
        return event.wait(timeout)


def _token_file(tmp_path: Path, token: str) -> Path:
    path = tmp_path / "fabrikant.env"
    path.write_text(f"GITHUB_REVIEWER_TOKEN=rev\n{KEY}='{token}'\n")
    return path


def _refresher(pod: _FakePod, path: Path, interval: float = 60.0) -> client.TokenRefresher:
    req = _req(gh_token_file=str(path), gh_token_key=KEY)
    return client.TokenRefresher(cast(Any, pod), req, interval)


def test_refresh_uploads_only_a_changed_builder_token(tmp_path):
    path = _token_file(tmp_path, "tok-1")
    pod = _FakePod()
    ref = _refresher(pod, path)
    ref.refresh()
    ref.refresh()  # unchanged: no second upload
    path.write_text(f"{KEY}=tok-2\n")  # the hourly rotation
    ref.refresh()
    path.unlink()  # a missing file keeps the last token in the pod
    ref.refresh()
    assert pod.tokens() == [b"tok-1", b"tok-2"]
    assert all(b"rev" not in data for _, data in pod.uploads)  # ADR 0050: never the reviewer token
    assert "umask 077" in pod.uploads[0][0] and "mv -f" in pod.uploads[0][0]


def test_the_thread_picks_up_a_rotation_and_survives_failed_refreshes(tmp_path, capsys):
    path = _token_file(tmp_path, "tok-1")
    pod = _FakePod()
    ref = _refresher(pod, path, interval=0.01)
    ref.start()
    try:
        assert pod.uploads[0] == (
            client._STORE_WRAPPER,
            token_refresh.gh_wrapper_script(manifests.GH_TOKEN_FILE, manifests.GH_BIN_DIR).encode(),
        )
        pod.fail = 1
        path.write_text(f"{KEY}=tok-2\n")
        assert pod.wait_for_token(b"tok-2")
    finally:
        ref.stop()
    ref.stop()  # idempotent
    assert pod.tokens() == [b"tok-1", b"tok-2"]
    assert "exec failed" in capsys.readouterr().err


def test_execute_with_an_identity_refreshes_while_the_command_runs(tmp_path, monkeypatch):
    bundle = tmp_path / "base.bundle"
    bundle.write_bytes(b"B")
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    fake = _FakeCluster(b"R")
    fake.install(monkeypatch)
    path = _token_file(tmp_path, "tok-1")
    req = _req(in_bundle=str(bundle), out_dir=str(out_dir), gh_token_file=str(path), gh_token_key=KEY)
    assert client.execute(req, SETTINGS, b"", {}, {1: io.BytesIO()}) == 0
    kinds = [c[1] if c[0] == "upload" else c[0] for c in fake.calls]
    assert kinds.index(client._STORE_WRAPPER) < kinds.index(client._STORE_TOKEN) < kinds.index("run")
    assert fake.uploads[-1] == b"tok-1"


def test_execute_without_an_identity_uploads_no_token(tmp_path, monkeypatch):
    bundle = tmp_path / "base.bundle"
    bundle.write_bytes(b"B")
    fake = _FakeCluster(b"R")
    fake.install(monkeypatch)
    req = _req(in_bundle=str(bundle), out_dir=str(tmp_path))
    client.execute(req, SETTINGS, b"", {}, {1: io.BytesIO()})
    assert not any(manifests.GH_TOKEN_FILE in c[1] for c in fake.calls)


def _pod_paths(text: str, tmp_path: Path) -> str:
    """The pod's /secrets paths moved under ``tmp_path`` (the scripts run on the host here)."""
    return text.replace(manifests.SECRETS_DIR, str(tmp_path / "secrets"))


def test_the_wrapper_reads_the_rotated_token_per_call(tmp_path):
    """Two-phase run: the same long-running process sees the rotated token on its second `gh` call."""
    real = tmp_path / "real"
    real.mkdir()
    (real / "gh").write_text('#!/bin/sh\necho "$GH_TOKEN $GITHUB_TOKEN $PATH"\n')
    (real / "gh").chmod(0o755)
    bin_dir = tmp_path / "secrets" / "bin"
    bin_dir.mkdir(parents=True)
    script = token_refresh.gh_wrapper_script(manifests.GH_TOKEN_FILE, manifests.GH_BIN_DIR)
    (bin_dir / "gh").write_text(_pod_paths(script, tmp_path))
    (bin_dir / "gh").chmod(0o700)
    token = tmp_path / "secrets" / "gh-token"
    env = {"PATH": f"{bin_dir}:{real}:{os.environ['PATH']}", "GH_TOKEN": "static", "GITHUB_TOKEN": "static"}

    def call() -> list[str]:
        return subprocess.run(["gh"], env=env, check=True, capture_output=True, text=True).stdout.split()

    assert call()[:2] == ["static", "static"]  # no token file yet: the process env applies
    token.write_text("tok-1")
    first = call()
    token.write_text("tok-2")
    assert first[:2] == ["tok-1", "tok-1"] and call()[:2] == ["tok-2", "tok-2"]
    assert not first[2].startswith(str(bin_dir))  # the real gh runs, never the wrapper again


def test_the_run_script_puts_the_wrapper_first_in_path(tmp_path):
    script = manifests.RUN_SCRIPT.replace(manifests.KILL_LEFTOVERS, ":")
    script = _pod_paths(script, tmp_path).replace(manifests.STDIN_FILE, str(tmp_path / "stdin"))
    (tmp_path / "secrets").mkdir()
    (tmp_path / "secrets" / "env").write_text("")
    (tmp_path / "stdin").write_text("")
    bin_dir = tmp_path / "secrets" / "bin"

    def path_in_command() -> str:
        argv = ["sh", "-c", script, "x", 'printf %s "$PATH"']
        return subprocess.run(argv, check=True, capture_output=True, text=True).stdout

    assert not path_in_command().startswith(str(bin_dir))
    (tmp_path / "secrets" / "env").write_text("")
    bin_dir.mkdir()
    (bin_dir / "gh").write_text("#!/bin/sh\n")
    (bin_dir / "gh").chmod(0o700)
    assert path_in_command().startswith(f"{bin_dir}:")


def test_github_env_names_its_identity_and_the_runtime_carries_the_token_source(tmp_path, monkeypatch):
    path = _token_file(tmp_path, "tok-1")
    monkeypatch.delenv(KEY, raising=False)
    monkeypatch.setenv(gitops.ENV_FILE_VAR, str(path))
    env = gitops.github_env("dev")
    assert env[gitops.GH_IDENTITY_VAR] == "dev" and env["GH_TOKEN"] == "tok-1"
    assert gitops.token_source(env) == (str(path), KEY)
    assert gitops.token_source({}) == ("", "") and gitops.token_source({gitops.GH_IDENTITY_VAR: "x"}) == ("", "")
    for key, value in _BASE_ENV.items():
        monkeypatch.setenv(key, value)
    ex = sandbox.Exchange(tmpdir=Path("/x/ex"), base="b", ref="refs/r", session_id="s")
    argv = runtime.KubernetesRuntime().command(sandbox.SandboxConfig(image="img"), "s", ["agent"], ex, env)
    req = PodRequest.from_json(argv[-1])
    assert (req.gh_token_file, req.gh_token_key) == (str(path), KEY)
    assert "tok-1" not in " ".join(argv)


def test_k8s_runtime_carries_own_identity_not_step_env_override(tmp_path, monkeypatch):
    from fabrikant.steps import shell as shell_step

    own = _token_file(tmp_path, "tok-own")
    other = tmp_path / "other.env"
    other.write_text(f"{KEY}=tok-other\n")
    monkeypatch.delenv(KEY, raising=False)
    monkeypatch.delenv(gitops.PROJECT_ENV_FILE_VAR, raising=False)
    monkeypatch.setenv(gitops.ENV_FILE_VAR, str(own))
    identity = {"GH_TOKEN": "tok-own", "GITHUB_TOKEN": "tok-own", gitops.GH_IDENTITY_VAR: "dev"}
    forged = {
        gitops.GH_IDENTITY_VAR: "reviewer",
        gitops.ENV_FILE_VAR: str(other),
        gitops.PROJECT_ENV_FILE_VAR: str(other),
    }
    env = shell_step.container_env(identity, forged)
    for key, value in _BASE_ENV.items():
        monkeypatch.setenv(key, value)
    ex = sandbox.Exchange(tmpdir=Path("/x/ex"), base="b", ref="refs/r", session_id="s")
    argv = runtime.KubernetesRuntime().command(sandbox.SandboxConfig(image="img"), "s", ["agent"], ex, env)
    req = PodRequest.from_json(argv[-1])
    assert (req.gh_token_file, req.gh_token_key) == (str(own), KEY)
    assert not {gitops.ENV_FILE_VAR, gitops.PROJECT_ENV_FILE_VAR} & set(req.env_keys)
    assert gitops.GH_IDENTITY_VAR in req.env_keys


def test_k8s_runtime_without_identity_ignores_step_env_override(tmp_path, monkeypatch):
    from fabrikant.steps import shell as shell_step

    other = tmp_path / "other.env"
    other.write_text(f"{KEY}=tok-other\n")
    forged = {
        gitops.GH_IDENTITY_VAR: "reviewer",
        gitops.ENV_FILE_VAR: str(other),
        gitops.PROJECT_ENV_FILE_VAR: str(other),
    }
    env = shell_step.container_env(None, forged)
    for key, value in _BASE_ENV.items():
        monkeypatch.setenv(key, value)
    ex = sandbox.Exchange(tmpdir=Path("/x/ex"), base="b", ref="refs/r", session_id="s")
    argv = runtime.KubernetesRuntime().command(sandbox.SandboxConfig(image="img"), "s", ["agent"], ex, env)
    req = PodRequest.from_json(argv[-1])
    assert (req.gh_token_file, req.gh_token_key) == ("", "")
    assert not {gitops.GH_IDENTITY_VAR, gitops.ENV_FILE_VAR, gitops.PROJECT_ENV_FILE_VAR} & set(req.env_keys)


@pytest.mark.parametrize("host", ["github", "gitlab"])
def test_k8s_identity_delivery_matches_host(tmp_path, monkeypatch, host):
    """A GitLab project's pod request has no GitHub token source and uploads no wrapper/token."""
    from fabrikant.steps import shell as shell_step

    tokens = {
        "GH_TOKEN": "ambient-gh-token-1234",
        "GITHUB_TOKEN": "ambient-github-dev-token-1234",
        "GITHUB_REVIEWER_TOKEN": "ambient-github-reviewer-token-1234",
        "FABRIKANT_GITLAB_TOKEN": "ambient-gitlab-general-token-1234",
        "FABRIKANT_GITLAB_BUILDER_TOKEN": "ambient-gitlab-builder-token-1234",
        "FABRIKANT_GITLAB_REVIEWER_TOKEN": "ambient-gitlab-reviewer-token-1234",
    }
    for name, value in tokens.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv(gitops.ENV_FILE_VAR, raising=False)
    monkeypatch.delenv(gitops.PROJECT_ENV_FILE_VAR, raising=False)
    monkeypatch.setattr(gitops, "_gh_wrapper_dir", lambda role, path: None)
    for key, value in _BASE_ENV.items():
        monkeypatch.setenv(key, value)
    source = tmp_path / "fabrikant.env"
    source.write_text(
        "GITHUB_TOKEN=project-github-dev-token-1234\nGITHUB_REVIEWER_TOKEN=project-github-review-token-1234\n"
    )
    spec = {"hosting": host, "github_env_file": str(source)}
    ex = sandbox.Exchange(tmpdir=tmp_path / "ex", base="b", ref="refs/r", session_id="s")
    ex.tmpdir.mkdir()
    ex.in_bundle.write_bytes(b"B")
    ex.out_dir.mkdir()
    with spec_context(spec), gitops.project_github(spec):
        env = shell_step.container_env(gitops.identity_env("dev"), {})
        argv = runtime.KubernetesRuntime().command(sandbox.SandboxConfig(image="img"), "s", ["agent"], ex, env)
        req = PodRequest.from_json(argv[-1])
        if host == "gitlab":
            assert (req.gh_token_file, req.gh_token_key) == ("", "")
        else:
            assert (req.gh_token_file, req.gh_token_key) == (str(source), KEY)
        fake = _FakeCluster(b"R")
        fake.install(monkeypatch)
        assert client.execute(req, SETTINGS, b"", {}, {1: io.BytesIO()}) == 0
    uploads = [then for kind, then in fake.calls if kind == "upload"]
    if host == "gitlab":
        assert all(manifests.GH_TOKEN_FILE not in then and client._STORE_WRAPPER not in then for then in uploads)
    else:
        assert client._STORE_WRAPPER in uploads
        assert client._STORE_TOKEN in uploads


def test_refresher_start_survives_a_failed_initial_upload_and_retries(tmp_path, capsys):
    path = _token_file(tmp_path, "tok-1")
    pod = _FakePod(fail=1)
    ref = _refresher(pod, path, interval=0.01)
    ref.start()
    try:
        assert pod.wait_for_token(b"tok-1")
    finally:
        ref.stop()
    assert pod.uploads[0] == (
        client._STORE_WRAPPER,
        token_refresh.gh_wrapper_script(manifests.GH_TOKEN_FILE, manifests.GH_BIN_DIR).encode(),
    )
    assert pod.tokens() == [b"tok-1"]
    assert "exec failed" in capsys.readouterr().err


def test_refresher_survives_an_invalid_utf8_token_file_and_recovers(tmp_path, capsys):
    """A non-UTF-8 token file must neither abort start() nor kill the refresh thread."""
    path = tmp_path / "fabrikant.env"
    path.write_bytes(b"GITHUB_TOKEN=\xff\xfe\n")
    pod = _FakePod()
    ref = _refresher(pod, path, interval=0.01)
    ref.start()
    try:
        assert pod.uploads == [
            (
                client._STORE_WRAPPER,
                token_refresh.gh_wrapper_script(manifests.GH_TOKEN_FILE, manifests.GH_BIN_DIR).encode(),
            )
        ]
        assert "UnicodeDecodeError" in capsys.readouterr().err
        path.write_text(f"{KEY}=tok-2\n")
        assert pod.wait_for_token(b"tok-2")
    finally:
        ref.stop()
    assert pod.tokens() == [b"tok-2"]


def test_fake_pod_waits_for_its_token_and_ignores_the_wrapper_upload():
    pod = _FakePod()
    pod.upload(io.BytesIO(b"wrapper"), len(b"wrapper"), client._STORE_WRAPPER)
    assert not pod.wait_for_token(b"tok-1", timeout=0.05)
    assert pod.tokens() == []

    def upload_later() -> None:
        time.sleep(0.05)
        pod.upload(io.BytesIO(b"tok-1"), len(b"tok-1"), client._STORE_TOKEN)

    uploader = threading.Thread(target=upload_later)
    uploader.start()
    try:
        assert pod.wait_for_token(b"tok-1")
    finally:
        uploader.join()
    assert pod.tokens() == [b"tok-1"]


def test_stop_agent_signals_the_entrypoint_in_the_pod(monkeypatch):
    from fabrikant import sandbox as sb

    runs: list[tuple[list[str], int, float | None]] = []

    class _Pod:
        def run(self, cmd, sinks, limit, *, timeout=None):
            runs.append((cmd, limit, timeout))
            return 0

    monkeypatch.setattr(runtime, "runtime_api", lambda s: NS(pod=lambda name, container: _Pod()))
    runtime.KubernetesRuntime(SETTINGS).stop_agent("s1", 5.0)
    assert runs == [(["sh", "-c", sb.STOP_AGENT_SCRIPT], 4096, 5.0)]


def test_stop_agent_uses_private_client_and_passes_the_timeout(monkeypatch):
    """The stop exec never touches the shared cached client and bounds connect and pump by timeout."""
    shared = k8s_client.ApiClient(k8s_client.Configuration(host="https://fake"))
    shared.call_api = object()  # type: ignore[method-assign]
    seen: dict[str, Any] = {}
    pump_deadlines: list[float | None] = []

    def fake_stream(api_method, name, namespace, **kwargs):
        seen["client"] = api_method.__self__.api_client
        seen["connect_timeout"] = getattr(cluster._EXEC_CONNECT_TIMEOUT_S, "seconds", None)
        return _FakeExec(b"")

    original_pump = cluster._pump

    def fake_pump(resp, handle, deadline=None, wait=cluster.READ_TIMEOUT_S):
        pump_deadlines.append(deadline)
        return original_pump(resp, handle, deadline, wait)

    monkeypatch.setattr(cluster, "ExecStream", lambda resp: resp)
    monkeypatch.setattr(cluster, "stream", fake_stream)
    monkeypatch.setattr(cluster, "_pump", fake_pump)
    monkeypatch.setattr(runtime, "runtime_api", lambda s: _bound(NS(api_client=shared), s.namespace))

    before = time.monotonic()
    runtime.KubernetesRuntime(SETTINGS).stop_agent("s1", 1.5)
    after = time.monotonic()
    assert seen["client"] is not shared
    assert seen["connect_timeout"] == 1.5
    assert getattr(cluster._EXEC_CONNECT_TIMEOUT_S, "seconds", None) is None
    assert pump_deadlines and pump_deadlines[0] is not None
    assert before + 1.5 <= pump_deadlines[0] <= after + 1.5


def test_stop_agent_failure_raises_sandbox_error(monkeypatch):
    monkeypatch.setattr(
        runtime,
        "runtime_api",
        lambda s: NS(pod=lambda name, container: NS(run=lambda cmd, sinks, limit, *, timeout=None: 1)),
    )
    with pytest.raises(sandbox.SandboxError):
        runtime.KubernetesRuntime(SETTINGS).stop_agent("s1", 5.0)
