"""The server Helm chart (``deploy/helm/fabrikant``): version, security context and environment of the pod.

The rendering tests need the ``helm`` binary and are skipped without it.
"""

from __future__ import annotations

import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest
import yaml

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
