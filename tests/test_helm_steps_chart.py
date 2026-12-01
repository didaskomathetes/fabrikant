"""The step namespace chart (``deploy/helm/fabrikant-steps``): what it renders, and that it agrees with the code.

The labels its NetworkPolicies select, the proxy port and the check pod's module must match
:mod:`fabrikant.k8s.manifests`, :mod:`fabrikant.egress` and :mod:`fabrikant.k8s.netcheck`. Whether a cluster
enforces the policies is tested in ``tests/test_k8s_isolation_cluster.py``. Rendering needs the ``helm``
binary; those tests are skipped without it.
"""

from __future__ import annotations

import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest
import yaml

from fabrikant import egress
from fabrikant.k8s import manifests
from fabrikant.k8s.settings import K8sSettings

REPO = Path(__file__).resolve().parents[1]
CHART = REPO / "deploy" / "helm" / "fabrikant-steps"
needs_helm = pytest.mark.skipif(shutil.which("helm") is None, reason="helm not installed")
EXECUTOR = ["--set", "executor.serviceAccounts[0].name=fabrikant", "--set", "executor.serviceAccounts[0].namespace=srv"]


def _render(*args: str) -> list[dict]:
    result = subprocess.run(
        ["helm", "template", "steps", str(CHART), "--namespace", "steps", "--set", "installation=inst", *args],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return [doc for doc in yaml.safe_load_all(result.stdout) if doc]


def _by_name(objects: list[dict], kind: str) -> dict[str, dict]:
    return {o["metadata"]["name"]: o for o in objects if o["kind"] == kind}


def test_app_version_matches_the_package():
    chart = yaml.safe_load((CHART / "Chart.yaml").read_text())
    project = tomllib.loads((REPO / "pyproject.toml").read_text())["project"]
    assert chart["appVersion"] == project["version"]


@needs_helm
def test_no_secret_and_default_deny_for_the_whole_namespace():
    objects = _render(*EXECUTOR)
    assert not [o for o in objects if o["kind"] == "Secret"]
    deny = _by_name(objects, "NetworkPolicy")["steps-fabrikant-steps-default-deny"]["spec"]
    assert deny == {"podSelector": {}, "policyTypes": ["Ingress", "Egress"]}


@needs_helm
def test_policies_select_the_execution_pods_of_the_installation():
    policies = _by_name(_render(), "NetworkPolicy")
    to_proxy = policies["steps-fabrikant-steps-to-proxy"]["spec"]
    labels = manifests.labels(K8sSettings(namespace="steps", installation="inst"))
    selector = to_proxy["podSelector"]
    assert selector["matchLabels"] == {manifests.LABEL_INSTALLATION: labels[manifests.LABEL_INSTALLATION]}
    [expression] = selector["matchExpressions"]
    assert expression["key"] == manifests.LABEL_COMPONENT and labels[manifests.LABEL_COMPONENT] in expression["values"]
    [rule] = to_proxy["egress"]
    assert rule["ports"] == [{"protocol": "TCP", "port": egress.PROXY_PORT_IN_CONTAINER}]
    proxy = policies["steps-fabrikant-steps-proxy"]["spec"]
    blocked = proxy["egress"][1]["to"][0]["ipBlock"]["except"]
    assert "169.254.0.0/16" in blocked and "10.0.0.0/8" in blocked


@needs_helm
def test_proxy_and_check_pods_meet_the_restricted_standard():
    objects = _render()
    pods = [_by_name(objects, "Deployment")["steps-fabrikant-steps-egress-proxy"]["spec"]["template"]["spec"]]
    pods.append(_by_name(objects, "Pod")["steps-fabrikant-steps-netcheck"]["spec"])
    for pod in pods:
        assert pod["automountServiceAccountToken"] is False
        assert pod["securityContext"]["runAsNonRoot"] is True
        assert pod["securityContext"]["seccompProfile"] == {"type": "RuntimeDefault"}
        for c in pod.get("initContainers", []) + pod["containers"]:
            assert c["securityContext"] == manifests.CONTAINER_SECURITY
    proxy = pods[0]
    assert proxy["initContainers"][0]["command"][:3] == ["python", "-m", "fabrikant.k8s.proxyconfig"]
    assert proxy["containers"][0]["image"] == egress.DEFAULT_IMAGE
    assert pods[1]["containers"][0]["command"] == ["python", "-I", "-m", "fabrikant.k8s.netcheck"]


@needs_helm
def test_executor_role_is_limited_to_pods_and_exec():
    assert not _by_name(_render(), "Role")  # no account named: no Role
    objects = _render(*EXECUTOR)
    [role] = _by_name(objects, "Role").values()
    assert {tuple(r["resources"]) for r in role["rules"]} == {("pods",), ("pods/exec",)}
    assert all("*" not in r["verbs"] for r in role["rules"])
    [binding] = _by_name(objects, "RoleBinding").values()
    assert binding["subjects"] == [{"kind": "ServiceAccount", "name": "fabrikant", "namespace": "srv"}]


@needs_helm
def test_image_digest_wins_over_the_tag():
    objects = _render("--set", "image.digest=sha256:abc", "--set", "image.tag=x")
    pod = _by_name(objects, "Pod")["steps-fabrikant-steps-netcheck"]["spec"]
    assert pod["containers"][0]["image"] == "ghcr.io/didaskomathetes/fabrikant@sha256:abc"


@needs_helm
def test_the_proxy_cannot_reach_special_purpose_ranges_by_default():
    """Private, loopback, link-local (metadata), benchmarking, multicast and reserved IPv4 ranges are excepted."""
    policies = _by_name(_render(), "NetworkPolicy")
    excepted = {
        cidr
        for policy in policies.values()
        for rule in policy["spec"].get("egress") or []
        for peer in rule.get("to") or []
        for cidr in (peer.get("ipBlock") or {}).get("except") or []
    }
    expected = {"10.0.0.0/8", "127.0.0.0/8", "169.254.0.0/16", "172.16.0.0/12", "192.168.0.0/16"}
    assert expected | {"198.18.0.0/15", "224.0.0.0/4", "240.0.0.0/4"} <= excepted
