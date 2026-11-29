"""The server Helm chart (``deploy/helm/fabrikant``): version, security context and environment of the pod.

The rendering tests need the ``helm`` binary and are skipped without it.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest
import yaml

from fabrikant import egress
from fabrikant.k8s.settings import RunnerSettings

REPO = Path(__file__).resolve().parents[1]
CHART = REPO / "deploy" / "helm" / "fabrikant"
needs_helm = pytest.mark.skipif(shutil.which("helm") is None, reason="helm not installed")


def _helm(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["helm", *args], capture_output=True, text=True, check=False)


def _render(*args: str) -> dict[str, dict]:
    """``{kind: manifest}`` of the rendered chart."""
    result = _helm("template", "fabrikant", str(CHART), *args)
    assert result.returncode == 0, result.stderr
    return {doc["kind"]: doc for doc in yaml.safe_load_all(result.stdout) if doc}


def _server(objects: dict[str, dict]) -> tuple[dict, dict, dict[str, str]]:
    """Pod spec, server container and its environment."""
    pod = objects["Deployment"]["spec"]["template"]["spec"]
    container = pod["containers"][0]
    return pod, container, {e["name"]: e["value"] for e in container["env"]}


def test_app_version_matches_the_package():
    chart = yaml.safe_load((CHART / "Chart.yaml").read_text())
    project = tomllib.loads((REPO / "pyproject.toml").read_text())["project"]
    assert chart["appVersion"] == project["version"]


@needs_helm
def test_pod_meets_the_restricted_standard():
    pod, container, _ = _server(_render())
    assert pod["automountServiceAccountToken"] is False
    assert pod["securityContext"]["runAsNonRoot"] is True
    assert pod["securityContext"]["runAsUser"] == 10001
    assert pod["securityContext"]["seccompProfile"] == {"type": "RuntimeDefault"}
    assert container["securityContext"] == {
        "allowPrivilegeEscalation": False,
        "readOnlyRootFilesystem": True,
        "capabilities": {"drop": ["ALL"]},
    }
    assert {m["mountPath"] for m in container["volumeMounts"]} == {"/data", "/tmp"}


@needs_helm
def test_defaults_require_login_and_keep_data():
    objects = _render()
    pod, container, env = _server(objects)
    assert env == {
        "FABRIKANT_AUTH": "local",
        "FABRIKANT_COOKIE_SECURE": "1",
        "FABRIKANT_HOME": "/data",
        "FABRIKANT_PORT": "8321",
        "HOME": "/data",
    }
    # A Service named `fabrikant` would otherwise inject FABRIKANT_PORT=tcp://...
    assert pod["enableServiceLinks"] is False
    assert objects["Deployment"]["spec"]["replicas"] == 1
    assert objects["Deployment"]["spec"]["strategy"] == {"type": "Recreate"}
    assert objects["PersistentVolumeClaim"]["metadata"]["annotations"] == {"helm.sh/resource-policy": "keep"}
    assert "envFrom" not in container
    assert "Ingress" not in objects


@needs_helm
def test_optional_values():
    digest = "sha256:" + "a" * 64
    objects = _render(
        "--set",
        f"image.digest={digest},image.repository=registry.example/fabrikant,existingSecret=env-secret",
        "--set",
        "persistence.existingClaim=mine,ingress.enabled=true,ingress.host=f.example",
        "--set",
        "ingress.tls.enabled=true,ingress.tls.secretName=tls,persistence.storageClass=fast",
        "--set-string",
        "env.FABRIKANT_WORKERS=2",
    )
    pod, container, env = _server(objects)
    assert container["image"] == f"registry.example/fabrikant@{digest}"
    assert container["envFrom"] == [{"secretRef": {"name": "env-secret"}}]
    assert env["FABRIKANT_WORKERS"] == "2"
    assert pod["volumes"][0]["persistentVolumeClaim"]["claimName"] == "mine"
    assert "PersistentVolumeClaim" not in objects
    assert objects["Ingress"]["spec"]["tls"] == [{"hosts": ["f.example"], "secretName": "tls"}]


@needs_helm
@pytest.mark.parametrize(
    ("setting", "message"),
    [
        ("auth.mode=none", "auth/mode"),
        ("ingress.enabled=true", "ingress.host is required"),
        ("env.FABRIKANT_AUTH=none", "set by the chart"),
        ("image.digest=latest", "image/digest"),
    ],
)
def test_unsafe_or_incomplete_values_are_rejected(setting: str, message: str):
    result = _helm("template", "fabrikant", str(CHART), "--set", setting)
    assert result.returncode != 0
    assert message in result.stderr


RUNNER = "runner.enabled=true,runner.sandboxImage.repository=reg/sandbox,runner.sandboxImage.digest=sha256:" + "b" * 64


def _all(*args: str) -> list[dict]:
    result = _helm("template", "fabrikant", str(CHART), *args)
    assert result.returncode == 0, result.stderr
    return [doc for doc in yaml.safe_load_all(result.stdout) if doc]


def _named(docs: list[dict], kind: str, suffix: str = "") -> dict:
    [found] = [d for d in docs if d["kind"] == kind and d["metadata"]["name"].endswith(suffix)]
    return found


@needs_helm
def test_runner_is_off_by_default():
    kinds = {d["kind"] for d in _all()}
    assert kinds == {"Deployment", "Service", "PersistentVolumeClaim"}


@needs_helm
def test_runner_settings_are_what_the_runner_reads():
    docs = _all("--set", f"{RUNNER},runner.namespace=runs,runner.existingSecret=env,runner.runtimeClassName=gvisor")
    raw = json.loads(_named(docs, "ConfigMap")["data"]["runner.json"])
    settings = RunnerSettings.from_mapping(raw)
    assert settings.namespace == "runs" and settings.existing_secret == "env"
    assert settings.sandbox_image == "reg/sandbox@sha256:" + "b" * 64
    assert settings.runtime_class_name == "gvisor" and settings.require_isolation
    assert settings.proxy_service == _named(docs, "Service", "egress-proxy")["metadata"]["name"]
    assert settings.service_account == _named(docs, "ServiceAccount", "-run")["metadata"]["name"]


@needs_helm
def test_server_with_runner_gets_a_limited_account():
    docs = _all("--set", f"{RUNNER},runner.namespace=runs")
    pod = _named(docs, "Deployment", "fabrikant")["spec"]["template"]["spec"]
    env = {e["name"]: e["value"] for e in pod["containers"][0]["env"]}
    assert env["FABRIKANT_LAUNCHER"] == "k8s" and env["FABRIKANT_WORKERS"] == "4"
    assert pod["serviceAccountName"] == "fabrikant-launcher" and pod["automountServiceAccountToken"] is True
    role = _named(docs, "Role")
    assert role["metadata"]["namespace"] == "runs"
    granted = {r for rule in role["rules"] for r in rule["resources"]}
    assert granted == {"jobs", "pods", "pods/exec", "pods/log", "services"}
    assert not [d for d in docs if d["kind"].startswith("ClusterRole")]
    assert all(d["automountServiceAccountToken"] is False for d in docs if d["kind"] == "ServiceAccount")


@needs_helm
def test_server_can_be_left_out():
    kinds = {d["kind"] for d in _all("--set", f"{RUNNER},server.enabled=false")}
    assert "PersistentVolumeClaim" not in kinds and "ConfigMap" in kinds
    assert [
        d["metadata"]["name"] for d in _all("--set", f"{RUNNER},server.enabled=false") if d["kind"] == "Deployment"
    ] == ["fabrikant-egress-proxy"]


@needs_helm
def test_network_is_default_deny_and_the_proxy_is_the_only_way_out():
    docs = _all("--set", f"{RUNNER},runner.namespace=runs,runner.egressProxy.allowlist={{pypi.org}}")
    policies = {
        d["metadata"]["name"].removeprefix("fabrikant-"): d["spec"] for d in docs if d["kind"] == "NetworkPolicy"
    }
    assert policies["default-deny"] == {"podSelector": {}, "policyTypes": ["Ingress", "Egress"]}
    runs = policies["to-proxy"]
    assert runs["policyTypes"] == ["Egress"] and len(runs["egress"]) == 1
    assert runs["egress"][0]["to"][0]["podSelector"]["matchLabels"]["fabrikant.dev/component"] == "egress-proxy"
    internet = policies["proxy"]["egress"][1]["to"][0]["ipBlock"]
    assert "169.254.0.0/16" in internet["except"] and "10.0.0.0/8" in internet["except"]
    proxy = _named(docs, "Deployment", "egress-proxy")["spec"]["template"]["spec"]
    assert proxy["containers"][0]["image"] == egress.DEFAULT_IMAGE
    assert proxy["initContainers"][0]["command"][:3] == ["python", "-m", "fabrikant.k8s.proxyconfig"]
    assert {"name": "FABRIKANT_EGRESS_ALLOWLIST", "value": "pypi.org"} in proxy["initContainers"][0]["env"]
    check = _named(docs, "Pod", "netcheck")
    assert check["metadata"]["annotations"]["helm.sh/hook"] == "test"
    assert check["metadata"]["labels"]["fabrikant.dev/component"] == "netcheck"


@needs_helm
def test_shared_namespace_denies_only_runner_pods():
    docs = _all("--set", RUNNER)
    deny = _named(docs, "NetworkPolicy", "default-deny")["spec"]["podSelector"]
    assert deny == {"matchLabels": {"fabrikant.dev/installation": "fabrikant"}}


@needs_helm
@pytest.mark.parametrize(
    ("setting", "message"),
    [
        ("runner.enabled=true", "sandboxImage.repository is required"),
        ("runner.enabled=true,runner.sandboxImage.repository=x", "digest or a tag"),
        (f"{RUNNER},runner.egressProxy.image=tinyproxy:latest", "egressProxy/image"),
        (f"{RUNNER},runner.env.FABRIKANT_X=1,runner.workers=0", "workers"),
    ],
)
def test_incomplete_runner_values_are_rejected(setting: str, message: str):
    result = _helm("template", "fabrikant", str(CHART), "--set", setting)
    assert result.returncode != 0
    assert message in result.stderr
