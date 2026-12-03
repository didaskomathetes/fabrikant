"""The server Helm chart (``deploy/helm/fabrikant``): version, security context and environment of the pod.

The rendering tests need the ``helm`` binary (the ``needs_helm`` fixture in ``conftest.py``: skipped without it,
or failed when ``FABRIKANT_TEST_HELM_REQUIRED`` is set, as in the CI jobs that install a pinned helm).
"""

from __future__ import annotations

import json
import socket
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
import yaml

from fabrikant import egress
from fabrikant.k8s.settings import RunnerSettings

REPO = Path(__file__).resolve().parents[1]
CHART = REPO / "deploy" / "helm" / "fabrikant"


def _helm(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["helm", *args], capture_output=True, text=True, check=False)


def _render(*args: str) -> dict[str, dict]:
    """``{kind: manifest}`` of the rendered chart."""
    result = _helm("template", "fabrikant", str(CHART), *args)
    assert result.returncode == 0, result.stderr
    return {doc["kind"]: doc for doc in yaml.safe_load_all(result.stdout) if doc}


def _render_all(*args: str) -> list[dict]:
    """Every rendered object (several of a kind possible)."""
    result = _helm("template", "fabrikant", str(CHART), *args)
    assert result.returncode == 0, result.stderr
    return [doc for doc in yaml.safe_load_all(result.stdout) if doc]


def _server(objects: dict[str, dict]) -> tuple[dict, dict, dict]:
    """Pod spec, server container and its environment (``value``, or ``valueFrom`` for Secret references)."""
    pod = objects["Deployment"]["spec"]["template"]["spec"]
    container = pod["containers"][0]
    return pod, container, {e["name"]: e.get("value", e.get("valueFrom")) for e in container["env"]}


def _all(*args: str) -> list[dict]:
    return _render_all(*args)


def _named(docs: list[dict], kind: str, suffix: str = "") -> dict:
    [found] = [d for d in docs if d["kind"] == kind and d["metadata"]["name"].endswith(suffix)]
    return found


def _of_kind(objects: list[dict], kind: str) -> dict[str, dict]:
    return {o["metadata"]["name"]: o for o in objects if o["kind"] == kind}


def container_image(objects: dict[str, dict]) -> str:
    return _server(objects)[1]["image"]


def test_app_version_matches_the_package():
    chart = yaml.safe_load((CHART / "Chart.yaml").read_text())
    project = tomllib.loads((REPO / "pyproject.toml").read_text())["project"]
    assert chart["appVersion"] == project["version"]


def test_pod_meets_the_restricted_standard(needs_helm):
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


def test_defaults_require_login_and_keep_data(needs_helm):
    objects = _render()
    pod, container, env = _server(objects)
    assert env == {
        "FABRIKANT_AUTH": "local",
        "FABRIKANT_COOKIE_SECURE": "1",
        "FABRIKANT_HOME": "/data",
        "FABRIKANT_PORT": "8321",
        "HOME": "/data",
        # The chart's PostgreSQL by default (run store database).
        "FABRIKANT_DB_URL": {"secretKeyRef": {"name": "fabrikant-postgresql", "key": "url"}},
    }
    # A Service named `fabrikant` would otherwise inject FABRIKANT_PORT=tcp://...
    assert pod["enableServiceLinks"] is False
    assert objects["Deployment"]["spec"]["replicas"] == 1
    assert objects["Deployment"]["spec"]["strategy"] == {"type": "Recreate"}
    assert objects["PersistentVolumeClaim"]["metadata"]["annotations"] == {"helm.sh/resource-policy": "keep"}
    assert "envFrom" not in container
    assert "Ingress" not in objects


def test_optional_values(needs_helm):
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


@pytest.mark.parametrize(
    ("setting", "message"),
    [
        ("auth.mode=none", "auth/mode"),
        ("ingress.enabled=true", "ingress.host is required"),
        ("env.FABRIKANT_AUTH=none", "set by the chart"),
        ("image.digest=latest", "image/digest"),
        ("env.FABRIKANT_DB_URL=x", "set by the chart"),
        ("postgresql.enabled=false", "needs database.existingSecret"),
        ("postgresql.image=postgres:17", "postgresql/image"),
    ],
)
def test_unsafe_or_incomplete_values_are_rejected(needs_helm, setting: str, message: str):
    result = _helm("template", "fabrikant", str(CHART), "--set", setting)
    assert result.returncode != 0
    assert message in result.stderr


RUNNER = "runner.enabled=true,runner.sandboxImage.repository=reg/sandbox,runner.sandboxImage.digest=sha256:" + "b" * 64


def test_runner_is_off_by_default(needs_helm):
    kinds = {d["kind"] for d in _all()}
    assert kinds == {"Deployment", "Service", "PersistentVolumeClaim", "StatefulSet", "Secret", "ServiceAccount"}


def test_runner_settings_are_what_the_runner_reads(needs_helm):
    docs = _all("--set", f"{RUNNER},runner.namespace=runs,runner.existingSecret=env,runner.runtimeClassName=gvisor")
    raw = json.loads(_named(docs, "ConfigMap")["data"]["runner.json"])
    settings = RunnerSettings.from_mapping(raw)
    assert settings.namespace == "runs" and settings.existing_secret == "env"
    assert settings.sandbox_image == "reg/sandbox@sha256:" + "b" * 64
    assert settings.runtime_class_name == "gvisor" and settings.require_isolation
    assert settings.proxy_service == _named(docs, "Service", "egress-proxy")["metadata"]["name"]
    assert settings.service_account == _named(docs, "ServiceAccount", "-run")["metadata"]["name"]


def test_server_with_runner_gets_a_limited_account(needs_helm):
    docs = _all("--set", f"{RUNNER},runner.namespace=runs")
    pod = _named(docs, "Deployment", "fabrikant")["spec"]["template"]["spec"]
    env = {e["name"]: e.get("value", e.get("valueFrom")) for e in pod["containers"][0]["env"]}
    assert env["FABRIKANT_LAUNCHER"] == "k8s" and env["FABRIKANT_WORKERS"] == "4"
    assert pod["serviceAccountName"] == "fabrikant-launcher" and pod["automountServiceAccountToken"] is True
    role = _named(docs, "Role")
    assert role["metadata"]["namespace"] == "runs"
    granted = {r for rule in role["rules"] for r in rule["resources"]}
    assert granted == {"jobs", "pods", "pods/exec", "pods/log", "services"}
    assert not [d for d in docs if d["kind"].startswith("ClusterRole")]
    assert all(d["automountServiceAccountToken"] is False for d in docs if d["kind"] == "ServiceAccount")


def test_server_can_be_left_out(needs_helm):
    kinds = {d["kind"] for d in _all("--set", f"{RUNNER},server.enabled=false")}
    assert "PersistentVolumeClaim" not in kinds and "ConfigMap" in kinds
    assert [
        d["metadata"]["name"] for d in _all("--set", f"{RUNNER},server.enabled=false") if d["kind"] == "Deployment"
    ] == ["fabrikant-egress-proxy"]


def test_network_is_default_deny_and_the_proxy_is_the_only_way_out(needs_helm):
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


def test_shared_namespace_denies_only_runner_pods(needs_helm):
    docs = _all("--set", RUNNER)
    deny = _named(docs, "NetworkPolicy", "default-deny")["spec"]["podSelector"]
    assert deny == {"matchLabels": {"fabrikant.dev/installation": "fabrikant"}}


@pytest.mark.parametrize(
    ("setting", "message"),
    [
        ("runner.enabled=true", "sandboxImage.repository is required"),
        ("runner.enabled=true,runner.sandboxImage.repository=x", "digest or a tag"),
        (f"{RUNNER},runner.egressProxy.image=tinyproxy:latest", "egressProxy/image"),
        (f"{RUNNER},runner.env.FABRIKANT_X=1,runner.workers=0", "workers"),
    ],
)
def test_incomplete_runner_values_are_rejected(needs_helm, setting: str, message: str):
    result = _helm("template", "fabrikant", str(CHART), "--set", setting)
    assert result.returncode != 0
    assert message in result.stderr


# ── database (run store) ──
def test_postgresql_by_default_keeps_password_and_volume(needs_helm):
    objects = _render_all()
    secret = _of_kind(objects, "Secret")["fabrikant-postgresql"]
    assert secret["metadata"]["annotations"] == {"helm.sh/resource-policy": "keep"}  # survives uninstall
    password = secret["stringData"]["password"]
    assert len(password) == 32 and password.isalnum()
    url = "postgresql+psycopg://fabrikant:" + password + "@fabrikant-postgresql:5432/fabrikant"
    assert secret["stringData"]["url"] == url
    sts = _of_kind(objects, "StatefulSet")["fabrikant-postgresql"]["spec"]
    assert sts["persistentVolumeClaimRetentionPolicy"] == {"whenDeleted": "Retain", "whenScaled": "Retain"}
    pod = sts["template"]["spec"]
    [container] = pod["containers"]
    assert container["image"].startswith("postgres:") and "@sha256:" in container["image"]
    assert pod["automountServiceAccountToken"] is False and pod["securityContext"]["runAsNonRoot"] is True
    assert container["securityContext"]["readOnlyRootFilesystem"] is True
    env = {e["name"]: e.get("value", e.get("valueFrom")) for e in container["env"]}
    assert env["POSTGRES_PASSWORD"] == {"secretKeyRef": {"name": "fabrikant-postgresql", "key": "password"}}


def test_database_pod_is_not_selected_by_the_server(needs_helm):
    objects = _render_all()
    server_selector = _of_kind(objects, "Deployment")["fabrikant"]["spec"]["selector"]["matchLabels"]
    db_labels = _of_kind(objects, "StatefulSet")["fabrikant-postgresql"]["spec"]["template"]["metadata"]["labels"]
    assert not server_selector.items() <= db_labels.items()
    server_service = _of_kind(objects, "Service")["fabrikant"]["spec"]["selector"]
    assert not server_service.items() <= db_labels.items()


@pytest.mark.parametrize(("ca", "root"), [("", "system"), ("db-ca", "/etc/fabrikant/db-ca/ca.crt")])
def test_external_database_is_verified(needs_helm, ca: str, root: str):
    objects = _render("--set", f"postgresql.enabled=false,database.existingSecret=db,database.tls.caSecret={ca}")
    assert "StatefulSet" not in objects
    pod, container, env = _server(objects)
    assert env["FABRIKANT_DB_URL"] == {"secretKeyRef": {"name": "db", "key": "url"}}
    assert env["PGSSLMODE"] == "verify-full" and env["PGSSLROOTCERT"] == root
    mounted = {m["name"] for m in container["volumeMounts"]}
    assert ("db-ca" in mounted) is bool(ca)


def test_server_waits_for_its_postgresql_only(needs_helm):
    """A fresh install: the server starts once its database answers, instead of crashing until it does."""
    pod, container, _ = _server(_render("--set", "postgresql.waitTimeoutSeconds=60"))
    [wait] = pod["initContainers"]
    assert wait["image"] == container["image"] and wait["securityContext"] == container["securityContext"]
    assert wait["command"][:2] == ["python", "-c"] and wait["command"][3:] == ["fabrikant-postgresql", "5432", "60"]
    pod, _, _ = _server(_render("--set", "postgresql.enabled=false,database.existingSecret=db"))
    assert "initContainers" not in pod  # an external database is the operator's to provide


def test_wait_script_returns_once_the_database_answers_and_gives_up_after_its_bound(needs_helm):
    """The init container's script, run here: a listening port ends the wait, a refusing one fails after the bound."""
    pod, _, _ = _server(_render())
    script = pod["initContainers"][0]["command"][2]

    def wait(port: int, limit: str) -> subprocess.CompletedProcess[str]:
        argv = [sys.executable, "-c", script, "127.0.0.1", str(port), limit]
        return subprocess.run(argv, capture_output=True, text=True, timeout=60, check=False)

    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        assert wait(server.getsockname()[1], "30").returncode == 0
    with socket.socket() as unused:
        unused.bind(("127.0.0.1", 0))  # bound, never listening: connections are refused
        result = wait(unused.getsockname()[1], "0")
    assert result.returncode == 1 and "not reachable after 0s" in result.stderr
