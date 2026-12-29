"""The step namespace chart (``deploy/helm/fabrikant-steps``): what it renders, and that it agrees with the code.

The labels its NetworkPolicies select, the proxy port and the check pod's module must match
:mod:`fabrikant.k8s.manifests`, :mod:`fabrikant.egress` and :mod:`fabrikant.k8s.netcheck`. Whether a cluster
enforces the policies is tested in ``tests/test_k8s_isolation_cluster.py``. Rendering needs the ``helm``
binary (the ``needs_helm`` fixture in ``conftest.py``: skipped without it, or failed when
``FABRIKANT_TEST_HELM_REQUIRED`` is set, as in the CI jobs that install a pinned helm).
"""

from __future__ import annotations

import re
import subprocess
import tomllib
from pathlib import Path

import yaml

from fabrikant import egress
from fabrikant.k8s import manifests
from fabrikant.k8s.settings import K8sSettings

REPO = Path(__file__).resolve().parents[1]
CHART = REPO / "deploy" / "helm" / "fabrikant-steps"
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


def test_no_secret_and_default_deny_for_the_whole_namespace(needs_helm):
    objects = _render(*EXECUTOR)
    assert not [o for o in objects if o["kind"] == "Secret"]
    deny = _by_name(objects, "NetworkPolicy")["steps-fabrikant-steps-default-deny"]["spec"]
    assert deny == {"podSelector": {}, "policyTypes": ["Ingress", "Egress"]}


def test_policies_select_the_execution_pods_of_the_installation(needs_helm):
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


def test_proxy_and_check_pods_meet_the_restricted_standard(needs_helm):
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


def test_proxy_and_check_pods_declare_storage(needs_helm):
    """Sonar S6897/S6870: every container of the step namespace declares ephemeral-storage.

    The proxy writes its rendered config and logs probes to emptyDir volumes; the netcheck pod runs the
    same image. The proxy's values come from ``egressProxy.resources``; the netcheck pod declares only
    the request (the one storage finding Sonar reports for it)."""

    objects = _render()
    proxy = _by_name(objects, "Deployment")["steps-fabrikant-steps-egress-proxy"]["spec"]["template"]["spec"]
    for c in proxy["initContainers"] + proxy["containers"]:
        assert c["resources"]["requests"]["ephemeral-storage"], c["name"]
        assert c["resources"]["limits"]["ephemeral-storage"], c["name"]
    netcheck = _by_name(objects, "Pod")["steps-fabrikant-steps-netcheck"]["spec"]
    assert netcheck["containers"][0]["resources"]["requests"]["ephemeral-storage"]


def test_proxy_init_container_carries_the_max_clients_value(needs_helm):
    """``egressProxy.maxClients`` reaches the proxy's init container as ``FABRIKANT_EGRESS_MAX_CLIENTS``
    (default 50 = the former hardcoded value), for both the agent and the chat proxy."""

    def _max_clients(args: tuple[str, ...], deployment: str) -> str:
        spec = _by_name(_render(*args), "Deployment")[deployment]["spec"]["template"]["spec"]
        env = {e["name"]: e.get("value") for e in spec["initContainers"][0]["env"]}
        return env["FABRIKANT_EGRESS_MAX_CLIENTS"]

    agent = "steps-fabrikant-steps-egress-proxy"
    assert _max_clients((), agent) == "50"
    assert _max_clients(("--set", "egressProxy.maxClients=256"), agent) == "256"
    chat = "steps-fabrikant-steps-chat-egress-proxy"
    assert _max_clients(tuple(CHAT), chat) == "50"
    assert _max_clients((*CHAT, "--set", "egressProxy.maxClients=256"), chat) == "256"


def test_proxy_init_container_carries_the_idle_timeout_value(needs_helm):
    """``egressProxy.idleTimeout`` reaches both proxies' init containers as ``FABRIKANT_EGRESS_IDLE_TIMEOUT``
    (default 600 = the former hardcoded tinyproxy ``Timeout``)."""

    def _timeout(args: tuple[str, ...], deployment: str) -> str:
        spec = _by_name(_render(*args), "Deployment")[deployment]["spec"]["template"]["spec"]
        env = {e["name"]: e.get("value") for e in spec["initContainers"][0]["env"]}
        return env["FABRIKANT_EGRESS_IDLE_TIMEOUT"]

    agent = "steps-fabrikant-steps-egress-proxy"
    assert _timeout((), agent) == "600"
    assert _timeout(("--set", "egressProxy.idleTimeout=120"), agent) == "120"
    chat = "steps-fabrikant-steps-chat-egress-proxy"
    assert _timeout(tuple(CHAT), chat) == "600"
    assert _timeout((*CHAT, "--set", "egressProxy.idleTimeout=120"), chat) == "120"


def test_executor_role_is_limited_to_pods_exec_and_the_allowlist(needs_helm):
    assert not _by_name(_render(), "Role")  # no account named: no Role
    objects = _render(*EXECUTOR)
    [role] = _by_name(objects, "Role").values()
    assert {tuple(r["resources"]) for r in role["rules"]} == {("pods",), ("pods/exec",), ("configmaps",)}
    # The server's pre-flight reads the one allowlist value (ADR 0051 amendment 2026-12-10): `get` on that
    # ConfigMap only, never other ConfigMaps or `list`.
    [cm_rule] = [r for r in role["rules"] if r["resources"] == ["configmaps"]]
    assert cm_rule["verbs"] == ["get"] and cm_rule["resourceNames"] == [_allowlist_configmap_name("inst")]
    assert all("*" not in r["verbs"] for r in role["rules"])
    [binding] = _by_name(objects, "RoleBinding").values()
    assert binding["subjects"] == [{"kind": "ServiceAccount", "name": "fabrikant", "namespace": "srv"}]


def test_optional_limit_range_caps_the_namespace(needs_helm):
    assert "LimitRange" not in {o["kind"] for o in _render()}
    objects = _render(
        "--set",
        "limitRange.enabled=true",
        "--set",
        "limitRange.max.cpu=2",
        "--set",
        "limitRange.max.memory=4Gi",
    )
    [limit_range] = _by_name(objects, "LimitRange").values()
    assert limit_range["metadata"]["name"] == "steps-fabrikant-steps-limits"
    assert limit_range["metadata"]["labels"][manifests.LABEL_INSTALLATION] == "inst"
    assert limit_range["spec"]["limits"] == [{"type": "Container", "max": {"cpu": "2", "memory": "4Gi"}}]


def test_a_limit_range_without_any_maximum_is_refused(needs_helm, tmp_path):
    result = _render_raw({"limitRange": {"enabled": True, "max": {"cpu": "", "memory": ""}}}, tmp_path)
    assert result.returncode != 0 and "limitRange.max.cpu or limitRange.max.memory" in result.stderr


def test_image_digest_wins_over_the_tag(needs_helm):
    objects = _render("--set", "image.digest=sha256:abc", "--set", "image.tag=x")
    pod = _by_name(objects, "Pod")["steps-fabrikant-steps-netcheck"]["spec"]
    assert pod["containers"][0]["image"] == "ghcr.io/didaskomathetes/fabrikant@sha256:abc"


def test_the_proxy_cannot_reach_special_purpose_ranges_by_default(needs_helm):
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


# ── the installation's one egress allowlist value (ADR 0051 amendment 2026-12-10) ──
def _allowlist_configmap_name(installation: str) -> str:
    """The server's name of the ConfigMap (fabrikant.k8s.manifests.allowlist_configmap): the chart's
    `steps.allowlistConfigMap` must render the same, or the server's pre-flight reads another (or no) value."""
    return manifests.allowlist_configmap(K8sSettings(namespace="steps", installation=installation))


def test_the_allowlist_configmap_carries_the_one_value(needs_helm):
    """`egressProxy.allowlist` lands in the ConfigMap once; the proxy's init container reads it from there, under
    the key fabrikant.egress reads, and not optionally (a missing ConfigMap keeps the proxy down: fail-closed)."""
    assert egress.ALLOWLIST_VAR == "FABRIKANT_EGRESS_ALLOWLIST"  # the key the code reads (chart literal)
    objects = _render("--set", "egressProxy.allowlist[0]=llm.example", "--set", "egressProxy.allowlist[1]=hf.co")
    [cm] = _by_name(objects, "ConfigMap").values()
    assert cm["metadata"]["name"] == _allowlist_configmap_name("inst")
    assert cm["data"] == {"FABRIKANT_EGRESS_ALLOWLIST": "llm.example,hf.co"}
    init = _by_name(objects, "Deployment")["steps-fabrikant-steps-egress-proxy"]["spec"]["template"]["spec"][
        "initContainers"
    ][0]
    [entry] = [e for e in init["env"] if e["name"] == egress.ALLOWLIST_VAR]
    assert entry["valueFrom"]["configMapKeyRef"] == {"name": cm["metadata"]["name"], "key": egress.ALLOWLIST_VAR}


def test_the_allowlist_configmap_is_empty_by_default(needs_helm):
    [cm] = _by_name(_render(), "ConfigMap").values()
    assert cm["data"] == {"FABRIKANT_EGRESS_ALLOWLIST": ""}  # the built-in allowlist only


def test_the_configmap_name_is_dns1123_for_an_underscored_installation(needs_helm):
    """`installation` is a label value and may carry '_' and uppercase; the ConfigMap name must be DNS-1123."""
    [cm] = _by_name(_render("--set", "installation=My_Inst"), "ConfigMap").values()
    assert cm["metadata"]["name"] == _allowlist_configmap_name("My_Inst")
    assert re.fullmatch(r"[a-z0-9]([-a-z0-9]*[a-z0-9])?", cm["metadata"]["name"])


def test_the_configmap_name_separates_installations_that_slug_alike(needs_helm):
    """`Prod`/`prod` and `a_b`/`a.b` are distinct accepted installations: the hash keeps their ConfigMaps apart."""
    for a, b in (("Prod", "prod"), ("a_b", "a.b")):
        [cm_a] = _by_name(_render("--set", f"installation={a}"), "ConfigMap").values()
        [cm_b] = _by_name(_render("--set", f"installation={b}"), "ConfigMap").values()
        assert cm_a["metadata"]["name"] != cm_b["metadata"]["name"]
        assert cm_a["metadata"]["name"] == _allowlist_configmap_name(a)


# ── the chat profile (ADR 0078 "Chat copilot") ──
CHAT = ["--set", "chat.enabled=true", "--set", "chat.mcpUrl=http://fab-chat-mcp.srv.svc:8766"]


def test_https_only_removes_port_80_from_policies_config_and_check(needs_helm):
    """``egressProxy.httpsOnly`` / ``chat.httpsOnly`` drop TCP 80 from the proxy NetworkPolicies, pass the
    flag to the init container and make the helm test pod assert port 80 is refused; the default is unchanged."""
    default = _by_name(_render(*CHAT), "NetworkPolicy")
    for name in ("steps-fabrikant-steps-proxy", "steps-fabrikant-steps-chat-proxy"):
        internet = default[name]["spec"]["egress"][1]["ports"]
        assert {"protocol": "TCP", "port": 80} in internet and {"protocol": "TCP", "port": 443} in internet

    agent = _by_name(_render("--set", "egressProxy.httpsOnly=true"), "NetworkPolicy")
    agent_ports = agent["steps-fabrikant-steps-proxy"]["spec"]["egress"][1]["ports"]
    assert {"protocol": "TCP", "port": 80} not in agent_ports
    assert {"protocol": "TCP", "port": 443} in agent_ports
    # The chat proxy keeps its own default (chat.httpsOnly is separate).
    chat_ports = _by_name(_render(*CHAT, "--set", "egressProxy.httpsOnly=true"), "NetworkPolicy")[
        "steps-fabrikant-steps-chat-proxy"
    ]["spec"]["egress"][1]["ports"]
    assert {"protocol": "TCP", "port": 80} in chat_ports

    chat_only = _by_name(_render(*CHAT, "--set", "chat.httpsOnly=true"), "NetworkPolicy")
    chat_only_ports = chat_only["steps-fabrikant-steps-chat-proxy"]["spec"]["egress"][1]["ports"]
    assert {"protocol": "TCP", "port": 80} not in chat_only_ports
    assert {"protocol": "TCP", "port": 80} in chat_only["steps-fabrikant-steps-proxy"]["spec"]["egress"][1]["ports"]

    def init_env(args, deployment):
        spec = _by_name(_render(*args), "Deployment")[deployment]["spec"]["template"]["spec"]
        return {e["name"]: e.get("value") for e in spec["initContainers"][0]["env"]}

    agent_name = "steps-fabrikant-steps-egress-proxy"
    chat_name = "steps-fabrikant-steps-chat-egress-proxy"
    assert init_env((), agent_name)["FABRIKANT_EGRESS_HTTPS_ONLY"] == "false"
    assert init_env(("--set", "egressProxy.httpsOnly=true"), agent_name)["FABRIKANT_EGRESS_HTTPS_ONLY"] == "true"
    assert init_env(CHAT, chat_name)["FABRIKANT_EGRESS_HTTPS_ONLY"] == "false"
    assert init_env((*CHAT, "--set", "chat.httpsOnly=true"), chat_name)["FABRIKANT_EGRESS_HTTPS_ONLY"] == "true"

    def check_env(args, pod):
        spec = _by_name(_render(*args), "Pod")[pod]["spec"]
        return {e["name"]: e.get("value") for e in spec["containers"][0]["env"]}

    assert "FABRIKANT_NETCHECK_HTTPS_ONLY" not in check_env((), "steps-fabrikant-steps-netcheck")
    assert (
        check_env(("--set", "egressProxy.httpsOnly=true"), "steps-fabrikant-steps-netcheck")[
            "FABRIKANT_NETCHECK_HTTPS_ONLY"
        ]
        == "1"
    )
    assert (
        check_env((*CHAT, "--set", "chat.httpsOnly=true"), "steps-fabrikant-steps-chat-netcheck")[
            "FABRIKANT_NETCHECK_HTTPS_ONLY"
        ]
        == "1"
    )


def test_chat_profile_is_off_by_default(needs_helm):
    names = {o["metadata"]["name"] for o in _render()}
    assert not {n for n in names if "chat" in n}


def test_chat_pods_reach_only_the_chat_proxy(needs_helm):
    policies = _by_name(_render(*CHAT), "NetworkPolicy")
    chat_label = manifests.labels(K8sSettings(namespace="steps", installation="inst"), profile="chat")
    to_proxy = policies["steps-fabrikant-steps-chat-to-proxy"]["spec"]
    components = to_proxy["podSelector"]["matchExpressions"][0]["values"]
    assert chat_label[manifests.LABEL_COMPONENT] in components
    assert to_proxy["egress"] == [
        {
            "to": [
                {
                    "podSelector": {
                        "matchLabels": {
                            manifests.LABEL_INSTALLATION: "inst",
                            manifests.LABEL_COMPONENT: "chat-egress-proxy",
                        }
                    }
                }
            ],
            "ports": [{"protocol": "TCP", "port": egress.PROXY_PORT_IN_CONTAINER}],
        }
    ]
    # The steps' policies never select chat pods, so chat pods cannot reach the step proxy (default deny) ...
    step_components = policies["steps-fabrikant-steps-to-proxy"]["spec"]["podSelector"]["matchExpressions"][0]["values"]
    assert manifests.CHAT_COMPONENT not in step_components
    step_proxy_in = policies["steps-fabrikant-steps-proxy"]["spec"]["ingress"][0]["from"][0]["podSelector"]
    assert manifests.CHAT_COMPONENT not in step_proxy_in["matchExpressions"][0]["values"]
    # ... and the step proxy cannot reach the MCP listener (only public ranges on 80/443).
    assert all(
        "ipBlock" in peer or "namespaceSelector" in peer
        for rule in policies["steps-fabrikant-steps-proxy"]["spec"]["egress"]
        for peer in rule["to"]
    )


def test_chat_proxy_reaches_the_mcp_listener_and_nothing_private(needs_helm):
    spec = _by_name(_render(*CHAT), "NetworkPolicy")["steps-fabrikant-steps-chat-proxy"]["spec"]
    ingress_components = spec["ingress"][0]["from"][0]["podSelector"]["matchExpressions"][0]["values"]
    assert set(ingress_components) == {"chat-sandbox", "chat-netcheck"}
    dns, internet, mcp = spec["egress"]
    assert "169.254.0.0/16" in internet["to"][0]["ipBlock"]["except"]
    assert mcp["ports"] == [{"protocol": "TCP", "port": 8766}]
    assert mcp["to"][0]["podSelector"]["matchLabels"] == {"app.kubernetes.io/name": "fabrikant"}


def test_chat_proxy_renders_the_chat_allowlist(needs_helm):
    deployment = _by_name(_render(*CHAT, "--set", "chat.allowlist[0]=api.business.githubcopilot.com"), "Deployment")[
        "steps-fabrikant-steps-chat-egress-proxy"
    ]
    init = deployment["spec"]["template"]["spec"]["initContainers"][0]
    assert init["command"][-3:] == ["--profile", "chat", "/etc/tinyproxy"]
    env = {e["name"]: e.get("value") for e in init["env"]}
    assert env["FABRIKANT_CHAT_MCP_URL"] == "http://fab-chat-mcp.srv.svc:8766"
    assert env["FABRIKANT_CHAT_EGRESS_ALLOWLIST"] == "api.business.githubcopilot.com"
    assert "FABRIKANT_EGRESS_ALLOWLIST" not in env


def test_chat_helm_test_checks_the_chat_profile(needs_helm):
    pod = _by_name(_render(*CHAT), "Pod")["steps-fabrikant-steps-chat-netcheck"]
    assert pod["metadata"]["labels"][manifests.LABEL_COMPONENT] == "chat-netcheck"
    env = {e["name"]: e["value"] for e in pod["spec"]["containers"][0]["env"]}
    assert "CHAT_EGRESS_PROXY_SERVICE_HOST" in env["FABRIKANT_NETCHECK_PROXY"]
    assert "STEPS_EGRESS_PROXY_SERVICE_HOST" in env["FABRIKANT_NETCHECK_UNREACHABLE"]
    assert env["FABRIKANT_NETCHECK_MCP"] == "http://fab-chat-mcp.srv.svc:8766"


def test_chat_profile_needs_the_mcp_url(needs_helm):
    result = subprocess.run(
        ["helm", "template", "steps", str(CHART), "--set", "chat.enabled=true"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0 and "chat.mcpUrl" in result.stderr


# ── egressProxy.privateHosts: the opt-in for a private-network LLM host ──
PRIVATE_HOSTS = {
    "egressProxy": {
        "privateHosts": [
            {"cidr": "192.168.0.10/32", "ports": [443]},
            {"cidr": "10.20.0.0/24", "ports": [80, 8443]},
            {"cidr": "172.20.0.0/24", "ports": [443]},
        ]
    }
}


def _render_raw(data: dict, tmp_path, *args: str) -> subprocess.CompletedProcess:
    """`helm template` with a values file (--set would stringify the ports, which the schema rejects)."""
    values_file = tmp_path / "values.yaml"
    values_file.write_text(yaml.safe_dump(data), encoding="utf-8")
    return subprocess.run(
        [
            "helm",
            "template",
            "steps",
            str(CHART),
            "--namespace",
            "steps",
            "--set",
            "installation=inst",
            "-f",
            str(values_file),
            *args,
        ],
        capture_output=True,
        text=True,
        check=False,
    )


def test_no_private_hosts_policy_by_default(needs_helm):
    """Without the value the default-deny behaviour is unchanged: no additive policy, nothing private reachable."""
    names = {o["metadata"]["name"] for o in _render(*EXECUTOR)}
    assert not {n for n in names if "private" in n}


def test_private_hosts_add_only_the_listed_cidrs_and_ports_to_the_proxy(needs_helm, tmp_path):
    result = _render_raw(PRIVATE_HOSTS, tmp_path)
    assert result.returncode == 0, result.stderr
    policies = _by_name([doc for doc in yaml.safe_load_all(result.stdout) if doc], "NetworkPolicy")
    policy = policies["steps-fabrikant-steps-proxy-private-hosts"]["spec"]
    # The proxy pods only, never execution or sandbox pods: no matchExpressions, one component label.
    assert policy["podSelector"] == {
        "matchLabels": {"fabrikant.dev/installation": "inst", "fabrikant.dev/component": "egress-proxy"}
    }
    assert policy["policyTypes"] == ["Egress"]
    assert policy["egress"] == [
        {"to": [{"ipBlock": {"cidr": "192.168.0.10/32"}}], "ports": [{"protocol": "TCP", "port": 443}]},
        {
            "to": [{"ipBlock": {"cidr": "10.20.0.0/24"}}],
            "ports": [{"protocol": "TCP", "port": 80}, {"protocol": "TCP", "port": 8443}],
        },
        {"to": [{"ipBlock": {"cidr": "172.20.0.0/24"}}], "ports": [{"protocol": "TCP", "port": 443}]},
    ]
    # The additive policy renders with the root context (the `with` block must not hide it): same labels as the
    # default-deny policy.
    assert (
        policies["steps-fabrikant-steps-proxy-private-hosts"]["metadata"]["labels"]
        == (policies["steps-fabrikant-steps-default-deny"]["metadata"]["labels"])
    )
    # Additive: the default-deny and the other policies stay as they are, execution pods reach only the proxy.
    assert "steps-fabrikant-steps-default-deny" in policies
    assert (
        "169.254.0.0/16" in policies["steps-fabrikant-steps-proxy"]["spec"]["egress"][1]["to"][0]["ipBlock"]["except"]
    )
    assert policies["steps-fabrikant-steps-to-proxy"]["spec"]["egress"] == [
        {
            "to": [
                {
                    "podSelector": {
                        "matchLabels": {
                            manifests.LABEL_INSTALLATION: "inst",
                            manifests.LABEL_COMPONENT: "egress-proxy",
                        }
                    }
                }
            ],
            "ports": [{"protocol": "TCP", "port": egress.PROXY_PORT_IN_CONTAINER}],
        }
    ]


def test_private_hosts_reject_invalid_entries(needs_helm, tmp_path):
    """The schema (values.schema.json) keeps the value narrow: a /32 or a small prefix within the private ranges
    (10/8, 172.16/12, 192.168/16), explicit ports. Loopback, link-local (cloud metadata) and other
    special-purpose ranges are rejected, so the opt-in cannot pierce what the default policy excepts."""
    bad = {
        "whole internet": {"cidr": "0.0.0.0/0", "ports": [443]},
        "wider than /24": {"cidr": "10.0.0.0/8", "ports": [443]},
        "no prefix": {"cidr": "192.168.0.10", "ports": [443]},
        "not a CIDR": {"cidr": "llm.example", "ports": [443]},
        "no ports": {"cidr": "192.168.0.10/32"},
        "empty ports": {"cidr": "192.168.0.10/32", "ports": []},
        "port out of range": {"cidr": "192.168.0.10/32", "ports": [0]},
        "unknown key": {"cidr": "192.168.0.10/32", "ports": [443], "host": "llm.example"},
        "link-local (cloud metadata)": {"cidr": "169.254.169.254/32", "ports": [443]},
        "loopback": {"cidr": "127.0.0.1/32", "ports": [443]},
        "carrier-grade NAT": {"cidr": "100.64.0.0/24", "ports": [443]},
        "public range (needs no opt-in)": {"cidr": "8.8.8.8/32", "ports": [443]},
    }
    for name, entry in bad.items():
        result = _render_raw({"egressProxy": {"privateHosts": [entry]}}, tmp_path)
        assert result.returncode != 0, f"{name} must be rejected"


# ── the memory gateway preview (ADR 0095, #671) ──
MEM = [
    "--set",
    "memoryGateway.enabled=true",
    "--set",
    "memoryGateway.serverUrl=http://fabrikant.fabrikant.svc:8321",
    "--set",
    "memoryGateway.tokenSecret=gw-token",
]


def test_memory_gateway_is_off_by_default(needs_helm):
    names = {o["metadata"]["name"] for o in _render()}
    assert not {n for n in names if "memory-gateway" in n}
    [rule] = _by_name(_render(), "NetworkPolicy")["steps-fabrikant-steps-to-proxy"]["spec"]["egress"]
    assert rule["ports"] == [{"protocol": "TCP", "port": egress.PROXY_PORT_IN_CONTAINER}]


def test_memory_gateway_deploys_next_to_the_proxy_with_a_secret_reference(needs_helm):
    objects = _render(*MEM)
    assert not [o for o in objects if o["kind"] == "Secret"]
    deployment = _by_name(objects, "Deployment")["steps-fabrikant-steps-memory-gateway"]
    pod = deployment["spec"]["template"]["spec"]
    assert pod["automountServiceAccountToken"] is False
    assert pod["securityContext"]["runAsNonRoot"] is True
    [container] = pod["containers"]
    assert container["securityContext"] == manifests.CONTAINER_SECURITY
    assert container["command"] == ["fabrikant", "memory-gateway", "serve"]
    env = {e["name"]: e.get("value", e.get("valueFrom")) for e in container["env"]}
    assert env["FABRIKANT_MEMORY_GATEWAY_SERVER_URL"] == "http://fabrikant.fabrikant.svc:8321"
    assert env["FABRIKANT_MEMORY_GATEWAY_LISTEN"] == "0.0.0.0:8767"
    assert env["FABRIKANT_MEMORY_GATEWAY_TOKEN"] == {
        "secretKeyRef": {"name": "gw-token", "key": "FABRIKANT_MEMORY_GATEWAY_TOKEN"}
    }
    service = _by_name(objects, "Service")["steps-fabrikant-steps-memory-gateway"]["spec"]
    assert service["ports"] == [{"name": "mcp", "port": 8767, "targetPort": "mcp"}]


def test_memory_gateway_policies_admit_sandbox_and_engine_and_reach_server_with_dns(needs_helm):
    policies = _by_name(_render(*MEM), "NetworkPolicy")
    to_proxy = policies["steps-fabrikant-steps-to-proxy"]["spec"]["egress"]
    assert len(to_proxy) == 2
    assert to_proxy[1] == {
        "to": [
            {
                "podSelector": {
                    "matchLabels": {"fabrikant.dev/installation": "inst", "fabrikant.dev/component": "memory-gateway"}
                }
            }
        ],
        "ports": [{"protocol": "TCP", "port": 8767}],
    }
    gateway = policies["steps-fabrikant-steps-memory-gateway"]["spec"]
    assert gateway["podSelector"]["matchLabels"] == {
        "fabrikant.dev/installation": "inst",
        "fabrikant.dev/component": "memory-gateway",
    }
    server_peer = {
        "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "fabrikant"}},
        "podSelector": {"matchLabels": {"app.kubernetes.io/name": "fabrikant"}},
    }
    assert gateway["ingress"] == [
        {
            "from": [
                {
                    "podSelector": {
                        "matchLabels": {"fabrikant.dev/installation": "inst", "fabrikant.dev/component": "sandbox"}
                    }
                },
                server_peer,
                {
                    "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "fabrikant"}},
                    "podSelector": {"matchLabels": {"app.kubernetes.io/component": "dispatcher"}},
                },
                {
                    "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "fabrikant"}},
                    "podSelector": {
                        "matchLabels": {
                            "fabrikant.dev/installation": "inst",
                            "fabrikant.dev/component": "run-orchestrator",
                        }
                    },
                },
            ],
            "ports": [{"protocol": "TCP", "port": 8767}],
        }
    ]
    assert gateway["egress"] == [
        {"to": [server_peer], "ports": [{"protocol": "TCP", "port": 8321}]},
        {
            "to": [
                {
                    "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "kube-system"}},
                    "podSelector": {"matchLabels": {"k8s-app": "kube-dns"}},
                }
            ],
            "ports": [{"protocol": "UDP", "port": 53}, {"protocol": "TCP", "port": 53}],
        },
    ]


def test_memory_gateway_dns_egress_follows_network_policy_dns(needs_helm):
    gateway = _by_name(_render(*MEM, "--set", "networkPolicy.dns.podSelector.coredns=yes"), "NetworkPolicy")[
        "steps-fabrikant-steps-memory-gateway"
    ]["spec"]
    assert gateway["egress"][1]["to"] == [
        {
            "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "kube-system"}},
            "podSelector": {"matchLabels": {"coredns": "yes", "k8s-app": "kube-dns"}},
        }
    ]


def test_memory_gateway_ignores_undocumented_aliases(needs_helm):
    """Only the documented keys (`serverUrl`, `tokenSecret`, `tokenKey`) are read: aliases neither
    substitute nor override them."""
    base = "memoryGateway.enabled=true,memoryGateway.tokenSecret=gw-token"
    for alias in ("url", "serverURL", "fabrikantUrl", "fabrikantURL"):
        result = subprocess.run(
            [
                "helm",
                "template",
                "steps",
                str(CHART),
                "--namespace",
                "steps",
                "--set",
                "installation=inst",
                "--set",
                f"{base},memoryGateway.{alias}=http://alias:1",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode != 0 and "memoryGateway.serverUrl" in result.stderr
    base = "memoryGateway.enabled=true,memoryGateway.serverUrl=http://fabrikant.fabrikant.svc:8321"
    for alias in ("tokenSecretName", "existingSecret", "secretName", "tokenSecretRef"):
        result = subprocess.run(
            [
                "helm",
                "template",
                "steps",
                str(CHART),
                "--namespace",
                "steps",
                "--set",
                "installation=inst",
                "--set",
                f"{base},memoryGateway.{alias}=alias-token",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode != 0 and "memoryGateway.tokenSecret" in result.stderr
    for alias in ("tokenSecretKey", "secretKey"):
        objects = _render(
            "--set",
            f"{base},memoryGateway.tokenSecret=gw-token,memoryGateway.{alias}=alias-key",
        )
        container = _by_name(objects, "Deployment")["steps-fabrikant-steps-memory-gateway"]["spec"]["template"]["spec"][
            "containers"
        ][0]
        env = {e["name"]: e.get("value", e.get("valueFrom")) for e in container["env"]}
        assert env["FABRIKANT_MEMORY_GATEWAY_TOKEN"] == {
            "secretKeyRef": {"name": "gw-token", "key": "FABRIKANT_MEMORY_GATEWAY_TOKEN"}
        }


def test_memory_gateway_requires_server_url_and_token_secret(needs_helm):
    for setting, message in (
        ("memoryGateway.enabled=true,memoryGateway.tokenSecret=gw-token", "memoryGateway.serverUrl"),
        (
            "memoryGateway.enabled=true,memoryGateway.serverUrl=http://fabrikant.fabrikant.svc:8321",
            "memoryGateway.tokenSecret",
        ),
    ):
        result = subprocess.run(
            ["helm", "template", "steps", str(CHART), "--set", setting],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode != 0 and message in result.stderr


def test_metrics_grant_is_off_by_default(needs_helm):
    objects = _render(*EXECUTOR)
    assert not [o for o in objects if o["kind"] in ("Role", "RoleBinding") and "metrics" in o["metadata"]["name"]]


def test_metrics_grant_adds_get_list_pods_metrics(needs_helm):
    objects = _render(*EXECUTOR, "--set", "metrics.enabled=true")
    role = _by_name(objects, "Role")["steps-fabrikant-steps-metrics"]
    assert role["rules"] == [{"apiGroups": ["metrics.k8s.io"], "resources": ["pods"], "verbs": ["get", "list"]}]
    binding = _by_name(objects, "RoleBinding")["steps-fabrikant-steps-metrics"]
    assert binding["roleRef"]["name"] == "steps-fabrikant-steps-metrics"
    assert binding["subjects"] == [{"kind": "ServiceAccount", "name": "fabrikant", "namespace": "srv"}]


def test_metrics_grant_needs_an_executor_service_account(needs_helm):
    assert not [o for o in _render("--set", "metrics.enabled=true") if o["metadata"]["name"].endswith("-metrics")]
