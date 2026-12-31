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


def _env_of(container: dict) -> dict:
    """The container's environment as a dict (``value``, or ``valueFrom`` for Secret references)."""
    return {e["name"]: e.get("value", e.get("valueFrom")) for e in container["env"]}


def _server(objects: dict[str, dict]) -> tuple[dict, dict, dict]:
    """Pod spec, server container and its environment."""
    pod = objects["Deployment"]["spec"]["template"]["spec"]
    container = pod["containers"][0]
    return pod, container, _env_of(container)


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
        # Kubernetes execution ADR (#174), decision 10: the chart's PostgreSQL by default.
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
        ("dispatcher.enabled=true,env.FABRIKANT_EXECUTION=inprocess", "set by the chart"),
        # The keys reference `existingSecret`: without one they would be silently dropped and the
        # run Job pods would fail at run time — the render fails instead.
        ("dispatcher.enabled=true,dispatcher.runJobSecretKeys={FABRIKANT_SECRET_KEY}", "requires existingSecret"),
        # Each key becomes a pod env name: it must be a valid env name, and the database URL is
        # reserved for the chart's own reference (a duplicate env name would silently win).
        ("dispatcher.enabled=true,existingSecret=ops,dispatcher.runJobSecretKeys={my.key}", "runJobSecretKeys"),
        (
            "dispatcher.enabled=true,existingSecret=ops,dispatcher.runJobSecretKeys={FABRIKANT_DB_URL}",
            "runJobSecretKeys",
        ),
    ],
)
def test_unsafe_or_incomplete_values_are_rejected(needs_helm, setting: str, message: str):
    result = _helm("template", "fabrikant", str(CHART), "--set", setting)
    assert result.returncode != 0
    assert message in result.stderr


# ── database (Kubernetes execution ADR, #174, decision 10) ──
def _of_kind(objects: list[dict], kind: str) -> dict[str, dict]:
    return {o["metadata"]["name"]: o for o in objects if o["kind"] == kind}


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


def test_postgresql_container_declares_storage(needs_helm):
    """Sonar S6897/S6870: the database container declares ephemeral-storage requests and limits.

    The run store itself lives on the data volume (``persistence.size``); the ephemeral budget covers
    the run/tmp emptyDirs and the server logs (defaults in values.yaml)."""

    sts = _of_kind(_render_all(), "StatefulSet")["fabrikant-postgresql"]["spec"]
    [container] = sts["template"]["spec"]["containers"]
    resources = container["resources"]
    assert resources["requests"]["ephemeral-storage"]
    assert resources["limits"]["ephemeral-storage"]


def test_postgresql_scheduling_values(needs_helm, tmp_path):
    """Each database scheduling value, when set, lands on the PostgreSQL pod spec."""
    node_selector = {"disktype": "local"}
    tolerations = [{"key": "dedicated", "operator": "Equal", "value": "database", "effect": "NoSchedule"}]
    affinity = {
        "nodeAffinity": {
            "requiredDuringSchedulingIgnoredDuringExecution": {
                "nodeSelectorTerms": [{"matchExpressions": [{"key": "database", "operator": "In", "values": ["true"]}]}]
            }
        }
    }
    values = tmp_path / "values.yaml"
    values.write_text(
        yaml.safe_dump(
            {
                "postgresql": {
                    "nodeSelector": node_selector,
                    "tolerations": tolerations,
                    "affinity": affinity,
                }
            }
        )
    )
    pod = _of_kind(_render_all("-f", str(values)), "StatefulSet")["fabrikant-postgresql"]["spec"]["template"]["spec"]
    assert pod["nodeSelector"] == node_selector
    assert pod["tolerations"] == tolerations
    assert pod["affinity"] == affinity


def test_postgresql_ignores_top_level_scheduling(needs_helm, tmp_path):
    """The top-level scheduling values apply to the server and dispatcher, not to the database pod."""
    values = tmp_path / "values.yaml"
    values.write_text(
        yaml.safe_dump(
            {
                "nodeSelector": {"disktype": "local"},
                "tolerations": [{"key": "dedicated", "operator": "Exists", "effect": "NoSchedule"}],
                "affinity": {
                    "nodeAffinity": {
                        "requiredDuringSchedulingIgnoredDuringExecution": {
                            "nodeSelectorTerms": [{"matchExpressions": [{"key": "server", "operator": "Exists"}]}]
                        }
                    }
                },
            }
        )
    )
    for args in ((), ("-f", str(values))):
        pod = _of_kind(_render_all(*args), "StatefulSet")["fabrikant-postgresql"]["spec"]["template"]["spec"]
        assert "nodeSelector" not in pod
        assert "tolerations" not in pod
        assert "affinity" not in pod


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


# ── Kubernetes sandbox runtime (stage 1 of the Kubernetes execution ADR, #174) ──
K8S = "sandbox.kubernetes.enabled=true,sandbox.kubernetes.namespace=steps,sandbox.kubernetes.image=agent@sha256:1"


def test_server_token_only_with_the_kubernetes_runtime(needs_helm):
    pod, _, env = _server(_render())
    assert pod["automountServiceAccountToken"] is False and pod["serviceAccountName"] == "fabrikant"
    assert "FABRIKANT_SANDBOX_RUNTIME" not in env
    objects = _render("--set", K8S)
    pod, _, env = _server(objects)
    assert pod["automountServiceAccountToken"] is True
    assert objects["ServiceAccount"]["automountServiceAccountToken"] is False  # only this pod mounts it
    assert env["FABRIKANT_SANDBOX"] == "1" and env["FABRIKANT_SANDBOX_RUNTIME"] == "kubernetes"
    assert env["FABRIKANT_SANDBOX_IMAGE"] == "agent@sha256:1" and env["FABRIKANT_K8S_NAMESPACE"] == "steps"
    assert env["FABRIKANT_K8S_NETWORK_ISOLATION"] == "required"
    assert env["FABRIKANT_K8S_PROXY_URL"] == "http://steps-fabrikant-steps-egress-proxy.steps.svc:8888"
    assert env["FABRIKANT_K8S_GATE_IMAGE"] == container_image(objects)


def container_image(objects: dict[str, dict]) -> str:
    return _server(objects)[1]["image"]


def test_kubernetes_runtime_without_isolation_sets_no_proxy(needs_helm):
    _, _, env = _server(_render("--set", K8S + ",sandbox.kubernetes.networkIsolation=off"))
    assert env["FABRIKANT_K8S_NETWORK_ISOLATION"] == "off"
    assert "FABRIKANT_K8S_PROXY_URL" not in env and "FABRIKANT_K8S_GATE_IMAGE" not in env


@pytest.mark.parametrize(
    ("setting", "message"),
    [
        ("sandbox.kubernetes.enabled=true,sandbox.kubernetes.image=a", "sandbox.kubernetes.namespace is required"),
        ("sandbox.kubernetes.enabled=true,sandbox.kubernetes.namespace=s", "sandbox.kubernetes.image is required"),
        (K8S + ",env.FABRIKANT_K8S_NAMESPACE=x", "set by the chart"),
        ("env.FABRIKANT_DB_URL=x", "set by the chart"),
        ("postgresql.enabled=false", "needs database.existingSecret"),
        ("postgresql.image=postgres:17", "postgresql/image"),
        (K8S + ",sandbox.kubernetes.networkIsolation=maybe", "networkIsolation"),
    ],
)
def test_incomplete_database_or_runtime_values_are_rejected(needs_helm, setting: str, message: str):
    result = _helm("template", "fabrikant", str(CHART), "--set", setting)
    assert result.returncode != 0
    assert message in result.stderr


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


# ── the chat MCP listener (ADR 0078 "Chat copilot") ──
def test_chat_mcp_listener_is_off_by_default(needs_helm):
    names = {(o["kind"], o["metadata"]["name"]) for o in _render_all("--set", K8S)}
    assert not {n for n in names if "chat" in n[1]}
    _, container, env = _server(_render("--set", K8S))
    assert "FABRIKANT_CHAT_MCP_LISTEN" not in env and [p["name"] for p in container["ports"]] == ["http"]


def test_chat_mcp_listener_has_its_own_port_service_and_policy(needs_helm):
    by = {(o["kind"], o["metadata"]["name"]): o for o in _render_all("--set", K8S + ",chatMcp.enabled=true")}
    _, container, env = _server({"Deployment": by[("Deployment", "fabrikant")]})
    assert env["FABRIKANT_CHAT_MCP_LISTEN"] == "0.0.0.0:8766"
    assert env["FABRIKANT_CHAT_MCP_URL"] == "http://fabrikant-chat-mcp.default.svc:8766"
    assert env["FABRIKANT_K8S_CHAT_PROXY_URL"] == "http://steps-fabrikant-steps-chat-egress-proxy.steps.svc:8888"
    assert {"name": "chat-mcp", "containerPort": 8766} in container["ports"]
    service = by[("Service", "fabrikant-chat-mcp")]["spec"]
    assert service["ports"] == [{"name": "chat-mcp", "port": 8766, "targetPort": "chat-mcp"}]
    policy = by[("NetworkPolicy", "fabrikant-chat-mcp")]["spec"]
    http, chat = policy["ingress"]
    assert http == {"ports": [{"protocol": "TCP", "port": 8321}]}  # the HTTP API stays reachable as before
    peer = chat["from"][0]
    assert peer["namespaceSelector"]["matchLabels"] == {"kubernetes.io/metadata.name": "steps"}
    assert peer["podSelector"]["matchLabels"] == {
        "fabrikant.dev/installation": "default",
        "fabrikant.dev/component": "chat-egress-proxy",
    }
    assert chat["ports"] == [{"protocol": "TCP", "port": 8766}]


def test_chat_mcp_listener_over_tls(needs_helm):
    values = K8S + ",chatMcp.enabled=true,chatMcp.tls.secretName=chat-tls"
    by = {(o["kind"], o["metadata"]["name"]): o for o in _render_all("--set", values)}
    spec = by["Deployment", "fabrikant"]["spec"]["template"]["spec"]
    env = {e["name"]: e.get("value") for e in spec["containers"][0]["env"]}
    assert env["FABRIKANT_CHAT_MCP_URL"] == "https://fabrikant-chat-mcp.default.svc:8766"
    mount = next(m for m in spec["containers"][0]["volumeMounts"] if m["name"] == "chat-mcp-tls")
    volume = next(v for v in spec["volumes"] if v["name"] == "chat-mcp-tls")["secret"]
    files = {f"{mount['mountPath']}/{i['path']}" for i in volume["items"]}
    assert volume["secretName"] == "chat-tls" and mount["readOnly"]
    assert {env[f"FABRIKANT_CHAT_MCP_{n}"] for n in ("TLS_CERT", "TLS_KEY", "CA")} == files


def test_chat_mcp_listener_needs_authentication(needs_helm):
    result = _helm("template", "fabrikant", str(CHART), "--set", K8S + ",chatMcp.enabled=true,auth.mode=none")
    assert result.returncode != 0


def test_chat_mcp_listener_defaults_fields_missing_from_reused_values(needs_helm, tmp_path):
    """With `--reuse-values` a new section can lack its nested fields: fall back to the chart's defaults."""
    values = tmp_path / "values.yaml"
    values.write_text("chatMcp:\n  enabled: true\n  port: null\n  chatProxyPodSelector: null\n")
    by = {(o["kind"], o["metadata"]["name"]): o for o in _render_all("-f", str(values), "--set", K8S)}
    assert by[("Service", "fabrikant-chat-mcp")]["spec"]["ports"][0]["port"] == 8766
    _, container, env = _server({"Deployment": by[("Deployment", "fabrikant")]})
    assert {"name": "chat-mcp", "containerPort": 8766} in container["ports"]
    assert env["FABRIKANT_CHAT_MCP_LISTEN"] == "0.0.0.0:8766"
    policy = by[("NetworkPolicy", "fabrikant-chat-mcp")]["spec"]
    assert policy["ingress"][1]["from"][0]["podSelector"]["matchLabels"]["fabrikant.dev/component"] == (
        "chat-egress-proxy"
    )


# ── the dispatcher Deployment (ADR 0102, #165.5) ──
def _dispatcher(objects: list[dict]) -> dict:
    """The dispatcher Deployment; the chart renders it only when `dispatcher.enabled`."""
    [deployment] = [o for o in objects if o["kind"] == "Deployment" and o["metadata"]["name"].endswith("-dispatcher")]
    return deployment


def test_dispatcher_is_off_by_default(needs_helm):
    objects = _render_all()
    assert not [o for o in objects if "dispatcher" in o["metadata"]["name"]]
    _, _, env = _server({"Deployment": _of_kind(objects, "Deployment")["fabrikant"]})
    assert "FABRIKANT_EXECUTION" not in env  # the server executes runs itself


def test_renders_with_0_3_x_values_without_new_sections(needs_helm, tmp_path):
    """A 0.3.x release has no `dispatcher` or `chatMcp` section, and `helm upgrade --reuse-values` drops the
    new chart's defaults, so those sections are nil. The chart renders them as off, and the same values with
    `dispatcher.enabled: true` still render the dispatcher objects."""
    values = yaml.safe_load((CHART / "values.yaml").read_text())
    for section in ("dispatcher", "chatMcp"):
        values.pop(section)
    old_values = tmp_path / "values-0.3.x.yaml"
    old_values.write_text(yaml.safe_dump(values))
    # `dispatcher=null,chatMcp=null` drops the new chart's defaults, as --reuse-values does.
    result = _helm(
        "template",
        "fabrikant",
        str(CHART),
        "-f",
        str(old_values),
        "--set",
        "dispatcher=null,chatMcp=null,sandbox.kubernetes.enabled=true,"
        "sandbox.kubernetes.namespace=steps,sandbox.kubernetes.image=agent@sha256:1",
    )
    assert result.returncode == 0, result.stderr
    objects = [o for o in yaml.safe_load_all(result.stdout) if o]
    names = {o["metadata"]["name"] for o in objects}
    assert not [n for n in names if "dispatcher" in n or "chat-mcp" in n]
    result = _helm(
        "template",
        "fabrikant",
        str(CHART),
        "-f",
        str(old_values),
        "--set",
        "dispatcher.enabled=true,sandbox.kubernetes.enabled=true,"
        "sandbox.kubernetes.namespace=steps,sandbox.kubernetes.image=agent@sha256:1",
    )
    assert result.returncode == 0, result.stderr
    rendered = {(o["kind"], o["metadata"]["name"]) for o in yaml.safe_load_all(result.stdout) if o}
    assert ("Deployment", "fabrikant-dispatcher") in rendered
    assert ("ServiceAccount", "fabrikant-dispatcher") in rendered
    assert ("ServiceAccount", "fabrikant-run-job") in rendered
    assert ("NetworkPolicy", "fabrikant-dispatcher") in rendered


def test_dispatcher_defaults_accounts_when_reused_values_drop_them(needs_helm, tmp_path):
    """With `--reuse-values` and `dispatcher.enabled=true`, the nested account defaults are missing too:
    the chart still creates the dispatcher and run Job accounts unless explicitly disabled."""
    values = tmp_path / "values.yaml"
    values.write_text("dispatcher:\n  enabled: true\n  serviceAccount: null\n  runJobServiceAccount: null\n")
    rendered = {(o["kind"], o["metadata"]["name"]) for o in _render_all("-f", str(values))}
    assert ("Deployment", "fabrikant-dispatcher") in rendered
    assert ("ServiceAccount", "fabrikant-dispatcher") in rendered
    assert ("ServiceAccount", "fabrikant-run-job") in rendered
    assert ("NetworkPolicy", "fabrikant-dispatcher") in rendered


def test_dispatcher_has_no_service_no_ports_and_denied_ingress(needs_helm):
    objects = _render_all("--set", "dispatcher.enabled=true")
    # The chart's RBAC is the dispatcher's namespace Role (#653, least privilege asserted in its own test);
    # never cluster-wide.
    assert not {o["kind"] for o in objects} & {"ClusterRole", "ClusterRoleBinding"}
    deployment = _dispatcher(objects)
    pod = deployment["spec"]["template"]["spec"]
    [container] = pod["containers"]
    assert container["args"] == ["dispatch"]
    assert "ports" not in container  # no listening port, no probes
    assert container["securityContext"] == {
        "allowPrivilegeEscalation": False,
        "readOnlyRootFilesystem": True,
        "capabilities": {"drop": ["ALL"]},
    }
    assert pod["automountServiceAccountToken"] is True  # the Job launcher (#653) will need it
    assert pod["serviceAccountName"] == "fabrikant-dispatcher"
    assert "fabrikant-dispatcher" in _of_kind(objects, "ServiceAccount")
    # No Service of its own: none of the chart's Services selects the dispatcher's pods (the chart also
    # renders the database's Service when postgresql.enabled, which must not match them either).
    dispatcher_labels = deployment["spec"]["template"]["metadata"]["labels"]
    services = _of_kind(objects, "Service")
    assert "fabrikant-dispatcher" not in services
    assert all(not service["spec"]["selector"].items() <= dispatcher_labels.items() for service in services.values())
    env = _env_of(container)
    assert env["FABRIKANT_HOME"] == "/data" and env["HOME"] == "/data"
    assert env["FABRIKANT_EXECUTION"] == "dispatcher"
    assert env["FABRIKANT_DB_URL"] == {"secretKeyRef": {"name": "fabrikant-postgresql", "key": "url"}}
    policy = _of_kind(objects, "NetworkPolicy")["fabrikant-dispatcher"]["spec"]
    assert policy["policyTypes"] == ["Ingress"]
    assert "ingress" not in policy  # no rule: all ingress is denied
    assert policy["podSelector"]["matchLabels"] == {
        "app.kubernetes.io/name": "fabrikant",
        "app.kubernetes.io/instance": "fabrikant",  # the release name the tests render with
        "app.kubernetes.io/component": "dispatcher",
    }


def test_server_enqueues_only_with_the_dispatcher(needs_helm):
    # _render() maps kind to a single document; with the dispatcher on there are two Deployments, so
    # pick the server's one explicitly.
    objects = _render_all("--set", "dispatcher.enabled=true")
    pod, _, env = _server({"Deployment": _of_kind(objects, "Deployment")["fabrikant"]})
    assert env["FABRIKANT_EXECUTION"] == "dispatcher"
    # The server never executes runs in this mode: it needs no Kubernetes API access, so no token.
    assert pod["automountServiceAccountToken"] is False
    assert pod["serviceAccountName"] == "fabrikant"
    # The server's ServiceAccount has no Kubernetes API RBAC: the only Role/RoleBinding in the chart binds
    # the dispatcher's account (#653), and there is no ClusterRole/ClusterRoleBinding.
    assert not {o["kind"] for o in objects} & {"ClusterRole", "ClusterRoleBinding"}
    [role] = _of_kind(objects, "Role").values()
    assert role["metadata"]["name"] == "fabrikant-dispatcher"


def test_dispatcher_gets_the_sandbox_runtime_settings(needs_helm):
    """ADR 0102: the dispatcher executes the runs, so the Kubernetes sandbox runtime env belongs to it —
    sandboxed steps run in isolated pods, not silently in the dispatcher. The token-less server gets none."""
    objects = _render_all("--set", "dispatcher.enabled=true," + K8S)
    pod = _dispatcher(objects)["spec"]["template"]["spec"]
    [container] = pod["containers"]
    env = _env_of(container)
    assert env["FABRIKANT_SANDBOX"] == "1" and env["FABRIKANT_SANDBOX_RUNTIME"] == "kubernetes"
    assert env["FABRIKANT_SANDBOX_IMAGE"] == "agent@sha256:1" and env["FABRIKANT_K8S_NAMESPACE"] == "steps"
    assert env["FABRIKANT_K8S_PROXY_URL"] == "http://steps-fabrikant-steps-egress-proxy.steps.svc:8888"
    server_pod, _, server_env = _server({"Deployment": _of_kind(objects, "Deployment")["fabrikant"]})
    assert "FABRIKANT_SANDBOX_RUNTIME" not in server_env
    assert server_pod["automountServiceAccountToken"] is False  # the server still mounts no token


def test_server_and_dispatcher_do_not_select_each_other(needs_helm):
    objects = _render_all("--set", "dispatcher.enabled=true")
    deployments = _of_kind(objects, "Deployment")
    server_labels = deployments["fabrikant"]["spec"]["template"]["metadata"]["labels"]
    dispatcher_labels = deployments["fabrikant-dispatcher"]["spec"]["template"]["metadata"]["labels"]
    assert server_labels["app.kubernetes.io/component"] == "server"
    assert dispatcher_labels["app.kubernetes.io/component"] == "dispatcher"
    # The server's Deployment selector stays the pre-component one: a Deployment selector is immutable,
    # so helm upgrade must not change it. It still matches the server's own pods.
    server_selector = deployments["fabrikant"]["spec"]["selector"]["matchLabels"]
    assert server_selector == {
        "app.kubernetes.io/name": "fabrikant",
        "app.kubernetes.io/instance": "fabrikant",
    }
    assert server_selector.items() <= server_labels.items()
    # The dispatcher's Deployment is new: it keeps its own component selector.
    assert deployments["fabrikant-dispatcher"]["spec"]["selector"]["matchLabels"] == dispatcher_labels
    # The server's Service reaches the server pods only, never the dispatcher's.
    service_selector = _of_kind(objects, "Service")["fabrikant"]["spec"]["selector"]
    assert service_selector["app.kubernetes.io/component"] == "server"
    assert not service_selector.items() <= dispatcher_labels.items()


def test_dispatcher_service_account_can_be_existing(needs_helm):
    objects = _render_all("--set", "dispatcher.enabled=true,dispatcher.serviceAccount.create=false")
    assert "fabrikant-dispatcher" not in _of_kind(objects, "ServiceAccount")
    pod = _dispatcher(objects)["spec"]["template"]["spec"]
    assert pod["serviceAccountName"] == "fabrikant-dispatcher"  # the release's default name, not created
    objects = _render_all(
        "--set",
        "dispatcher.enabled=true,dispatcher.serviceAccount.create=false,dispatcher.serviceAccount.name=dispatch-sa",
    )
    pod = _dispatcher(objects)["spec"]["template"]["spec"]
    assert pod["serviceAccountName"] == "dispatch-sa"


def test_dispatcher_verifies_an_external_database(needs_helm):
    objects = _render_all("--set", "dispatcher.enabled=true,postgresql.enabled=false,database.existingSecret=db")
    pod = _dispatcher(objects)["spec"]["template"]["spec"]
    [container] = pod["containers"]
    env = _env_of(container)
    assert env["FABRIKANT_DB_URL"] == {"secretKeyRef": {"name": "db", "key": "url"}}
    assert env["PGSSLMODE"] == "verify-full" and env["PGSSLROOTCERT"] == "system"
    assert {m["mountPath"] for m in container["volumeMounts"]} == {"/data", "/tmp"}


# ── the dispatcher's RBAC and the run Job's ServiceAccount (#653) ──
def test_dispatcher_rbac_is_least_privilege_in_the_run_namespace(needs_helm):
    """#653: the Job launcher's RBAC — create/get/watch/delete the run Jobs and read pods, in the run
    namespace only. No ClusterRole and no other resource, and no Secrets: the run Job pods carry the
    database URL as a pod secretKeyRef, which the kubelet resolves without any RBAC."""
    objects = _render_all("--namespace", "fabrikant", "--set", "dispatcher.enabled=true")
    assert not {o["kind"] for o in objects} & {"ClusterRole", "ClusterRoleBinding"}
    [role] = _of_kind(objects, "Role").values()
    assert role["metadata"]["name"] == "fabrikant-dispatcher"
    assert {(tuple(rule["apiGroups"]), tuple(rule["resources"]), tuple(rule["verbs"])) for rule in role["rules"]} == {
        (("batch",), ("jobs",), ("create", "get", "watch", "delete")),
        (("",), ("pods",), ("get", "list", "watch")),
    }
    assert all("*" not in rule["verbs"] for rule in role["rules"])
    [binding] = _of_kind(objects, "RoleBinding").values()
    assert binding["roleRef"] == {
        "apiGroup": "rbac.authorization.k8s.io",
        "kind": "Role",
        "name": "fabrikant-dispatcher",
    }
    assert binding["subjects"] == [{"kind": "ServiceAccount", "name": "fabrikant-dispatcher", "namespace": "fabrikant"}]


def test_dispatcher_rbac_binding_follows_the_service_account(needs_helm):
    objects = _render_all(
        "--namespace",
        "run-ns",
        "--set",
        "dispatcher.enabled=true,dispatcher.serviceAccount.create=false,dispatcher.serviceAccount.name=dispatch-sa",
    )
    [binding] = _of_kind(objects, "RoleBinding").values()
    assert binding["subjects"] == [{"kind": "ServiceAccount", "name": "dispatch-sa", "namespace": "run-ns"}]


def test_run_job_service_account_and_environment(needs_helm):
    """#653: the run Job pods run under their own ServiceAccount and carry the database URL as a
    secretKeyRef of the pod spec (FABRIKANT_K8S_RUN_JOB_SECRET_ENV) — never as a Secret RBAC rule. The only
    Secret in the chart stays the database's."""
    objects = _render_all("--set", "dispatcher.enabled=true")
    assert "fabrikant-run-job" in _of_kind(objects, "ServiceAccount")
    assert {o["metadata"]["name"] for o in objects if o["kind"] == "Secret"} == {"fabrikant-postgresql"}
    [container] = _dispatcher(objects)["spec"]["template"]["spec"]["containers"]
    env = _env_of(container)
    assert env["FABRIKANT_K8S_RUN_JOB_SERVICE_ACCOUNT"] == "fabrikant-run-job"
    assert json.loads(env["FABRIKANT_K8S_RUN_JOB_SECRET_ENV"]) == [
        {"name": "FABRIKANT_DB_URL", "secret": "fabrikant-postgresql", "key": "url"}
    ]
    assert json.loads(env["FABRIKANT_K8S_RUN_JOB_VOLUME"]) == {
        "claim": "fabrikant-data",
        "mountPath": "/data",
    }
    assert json.loads(env["FABRIKANT_K8S_RUN_JOB_ENV"]) == [{"name": "FABRIKANT_HOME", "value": "/data"}]


def test_run_job_service_account_can_be_existing_or_renamed(needs_helm):
    objects = _render_all("--set", "dispatcher.enabled=true,dispatcher.runJobServiceAccount.create=false")
    assert "fabrikant-run-job" not in _of_kind(objects, "ServiceAccount")
    objects = _render_all("--set", "dispatcher.enabled=true,dispatcher.runJobServiceAccount.name=runner")
    assert "runner" in _of_kind(objects, "ServiceAccount")
    [container] = _dispatcher(objects)["spec"]["template"]["spec"]["containers"]
    assert _env_of(container)["FABRIKANT_K8S_RUN_JOB_SERVICE_ACCOUNT"] == "runner"


def test_run_job_secret_env_references_the_external_database(needs_helm):
    objects = _render_all(
        "--set", "dispatcher.enabled=true,postgresql.enabled=false,database.existingSecret=db,database.urlKey=dburl"
    )
    [container] = _dispatcher(objects)["spec"]["template"]["spec"]["containers"]
    env = _env_of(container)
    assert env["FABRIKANT_DB_URL"] == {"secretKeyRef": {"name": "db", "key": "dburl"}}
    assert json.loads(env["FABRIKANT_K8S_RUN_JOB_SECRET_ENV"]) == [
        {"name": "FABRIKANT_DB_URL", "secret": "db", "key": "dburl"}
    ]


def test_run_job_secret_keys_carry_the_existing_secret_keys(needs_helm):
    """`dispatcher.runJobSecretKeys`: the keys of `existingSecret` the run Job pods also carry — the runs
    execute agent steps that resolve their LLM connections from the store (Fernet-encrypted with
    `FABRIKANT_SECRET_KEY`) and host steps that resolve the GitHub tokens from the env file
    `FABRIKANT_ENV_FILE` names. Each key becomes a pod `secretKeyRef` under its own name (never a Secret
    value, never an RBAC Secret rule); the chart creates no Secret for them."""
    objects = _render_all(
        "--set",
        "dispatcher.enabled=true,existingSecret=ops-secrets,dispatcher.runJobSecretKeys={FABRIKANT_SECRET_KEY}",
    )
    assert {o["metadata"]["name"] for o in objects if o["kind"] == "Secret"} == {"fabrikant-postgresql"}
    [container] = _dispatcher(objects)["spec"]["template"]["spec"]["containers"]
    assert json.loads(_env_of(container)["FABRIKANT_K8S_RUN_JOB_SECRET_ENV"]) == [
        {"name": "FABRIKANT_DB_URL", "secret": "fabrikant-postgresql", "key": "url"},
        {"name": "FABRIKANT_SECRET_KEY", "secret": "ops-secrets", "key": "FABRIKANT_SECRET_KEY"},
    ]
    # The dispatcher names the secret so its run Job pods forward FABRIKANT_AGENT_ENV_EXTRA
    # names as secretKeyRefs without an operator-maintained key list.
    assert _env_of(container)["FABRIKANT_K8S_RUN_JOB_SECRET_NAME"] == "ops-secrets"
    # The server keeps the full secret via envFrom; the run Job pods only the listed keys.
    _, server_container, _ = _server({"Deployment": _of_kind(objects, "Deployment")["fabrikant"]})
    assert server_container["envFrom"] == [{"secretRef": {"name": "ops-secrets"}}]


def test_run_job_secret_keys_default_empty(needs_helm):
    """The default is empty: the run Job pods carry only the database URL. An `existingSecret` without
    `dispatcher.runJobSecretKeys` (and a 0.3.x values file without the section) changes nothing."""
    objects = _render_all("--set", "dispatcher.enabled=true,existingSecret=ops-secrets")
    [container] = _dispatcher(objects)["spec"]["template"]["spec"]["containers"]
    assert json.loads(_env_of(container)["FABRIKANT_K8S_RUN_JOB_SECRET_ENV"]) == [
        {"name": "FABRIKANT_DB_URL", "secret": "fabrikant-postgresql", "key": "url"}
    ]
    objects = _render_all("--set", "dispatcher.enabled=true,dispatcher.runJobSecretKeys=null")
    [container] = _dispatcher(objects)["spec"]["template"]["spec"]["containers"]
    assert json.loads(_env_of(container)["FABRIKANT_K8S_RUN_JOB_SECRET_ENV"]) == [
        {"name": "FABRIKANT_DB_URL", "secret": "fabrikant-postgresql", "key": "url"}
    ]


def test_run_jobs_are_created_in_the_release_namespace(needs_helm):
    """#653 review: the dispatcher's Role — and so the run Jobs — live in the release namespace, whatever
    the step namespace of the execution pods is (FABRIKANT_K8S_RUN_JOB_NAMESPACE)."""
    objects = _render_all("--namespace", "run-ns", "--set", "dispatcher.enabled=true")
    [container] = _dispatcher(objects)["spec"]["template"]["spec"]["containers"]
    assert _env_of(container)["FABRIKANT_K8S_RUN_JOB_NAMESPACE"] == "run-ns"


def test_dispatcher_launches_runs_as_jobs_with_the_kubernetes_runtime(needs_helm):
    """#653 review: with the Kubernetes sandbox runtime the dispatcher starts the runs as run Jobs
    (FABRIKANT_LAUNCHER=k8s-job) — the run Job pods create the execution pods under their own
    ServiceAccount, which the step namespace binds; the dispatcher's account may not."""
    objects = _render_all("--set", "dispatcher.enabled=true")
    [container] = _dispatcher(objects)["spec"]["template"]["spec"]["containers"]
    assert "FABRIKANT_LAUNCHER" not in _env_of(container)  # no sandbox runtime: the runs run in the dispatcher
    objects = _render_all("--set", "dispatcher.enabled=true," + K8S)
    [container] = _dispatcher(objects)["spec"]["template"]["spec"]["containers"]
    assert _env_of(container)["FABRIKANT_LAUNCHER"] == "k8s-job"


def test_run_job_image_defaults_to_the_chart_image(needs_helm):
    """The orchestrator is `fabrikant run-job`: the run Jobs run the chart's own image, unless the operator
    names another one via `env.FABRIKANT_K8S_RUN_JOB_IMAGE`."""
    objects = _render_all("--set", "dispatcher.enabled=true")
    [container] = _dispatcher(objects)["spec"]["template"]["spec"]["containers"]
    assert _env_of(container)["FABRIKANT_K8S_RUN_JOB_IMAGE"] == container["image"]
    objects = _render_all(
        "--set",
        "dispatcher.enabled=true",
        "--set-string",
        "env.FABRIKANT_K8S_RUN_JOB_IMAGE=registry.example/runner@sha256:9",
    )
    [container] = _dispatcher(objects)["spec"]["template"]["spec"]["containers"]
    assert _env_of(container)["FABRIKANT_K8S_RUN_JOB_IMAGE"] == "registry.example/runner@sha256:9"


@pytest.mark.parametrize(("ca", "ca_env"), [("", None), ("db-ca", {"secret": "db-ca", "key": "ca.crt"})])
def test_run_job_pods_verify_an_external_database(needs_helm, ca: str, ca_env):
    """The run Job pods reach the same external database as the dispatcher: the chart hands them the TLS
    settings it gives the dispatcher (FABRIKANT_K8S_RUN_JOB_ENV), and the CA Secret's reference
    (FABRIKANT_K8S_RUN_JOB_CA) when there is one — the manifest mounts it into the pod."""
    objects = _render_all(
        "--set",
        f"dispatcher.enabled=true,postgresql.enabled=false,database.existingSecret=db,database.tls.caSecret={ca}",
    )
    [container] = _dispatcher(objects)["spec"]["template"]["spec"]["containers"]
    env = _env_of(container)
    assert json.loads(env["FABRIKANT_K8S_RUN_JOB_ENV"]) == [
        {"name": "FABRIKANT_HOME", "value": "/data"},
        {"name": "PGSSLMODE", "value": "verify-full"},
        {"name": "PGSSLROOTCERT", "value": "/etc/fabrikant/db-ca/ca.crt" if ca else "system"},
    ]
    assert json.loads(env.get("FABRIKANT_K8S_RUN_JOB_CA", "null")) == ca_env


def test_run_job_ca_follows_the_configured_key(needs_helm):
    objects = _render_all(
        "--set",
        "dispatcher.enabled=true,postgresql.enabled=false,database.existingSecret=db,"
        "database.tls.caSecret=db-ca,database.tls.caKey=server-ca.pem",
    )
    [container] = _dispatcher(objects)["spec"]["template"]["spec"]["containers"]
    env = _env_of(container)
    assert json.loads(env["FABRIKANT_K8S_RUN_JOB_CA"]) == {"secret": "db-ca", "key": "server-ca.pem"}


def test_run_job_settings_are_set_by_the_chart(needs_helm):
    for name in (
        "FABRIKANT_K8S_RUN_JOB_SERVICE_ACCOUNT",
        "FABRIKANT_K8S_RUN_JOB_SECRET_ENV",
        "FABRIKANT_K8S_RUN_JOB_NAMESPACE",
        "FABRIKANT_K8S_RUN_JOB_VOLUME",
        "FABRIKANT_K8S_RUN_JOB_AFFINITY",
    ):
        result = _helm(
            "template", "fabrikant", str(CHART), "--set", "dispatcher.enabled=true", "--set-string", f"env.{name}=x"
        )
        assert result.returncode != 0
        assert "set by the chart" in result.stderr


def test_dispatcher_and_run_jobs_share_the_server_node(needs_helm):
    """#797.2: the dispatcher requires the server pod's node, hands the server labels to the run Job pods
    (FABRIKANT_K8S_RUN_JOB_AFFINITY), and the server prefers the release's running run Job pods' node."""
    objects = _render_all("--set", "dispatcher.enabled=true," + K8S + ",sandbox.kubernetes.installation=prod")
    dispatcher = _dispatcher(objects)
    pod = dispatcher["spec"]["template"]["spec"]
    assert pod["affinity"]["podAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"] == [
        {
            "labelSelector": {
                "matchLabels": {
                    "app.kubernetes.io/component": "server",
                    "app.kubernetes.io/instance": "fabrikant",
                    "app.kubernetes.io/name": "fabrikant",
                }
            },
            "topologyKey": "kubernetes.io/hostname",
        }
    ]
    [container] = pod["containers"]
    assert json.loads(_env_of(container)["FABRIKANT_K8S_RUN_JOB_AFFINITY"]) == {
        "app.kubernetes.io/component": "server",
        "app.kubernetes.io/instance": "fabrikant",
        "app.kubernetes.io/name": "fabrikant",
    }
    server_pod, _, _ = _server({"Deployment": _of_kind(objects, "Deployment")["fabrikant"]})
    assert server_pod["affinity"]["podAffinity"]["preferredDuringSchedulingIgnoredDuringExecution"] == [
        {
            "weight": 100,
            "podAffinityTerm": {
                "labelSelector": {
                    "matchLabels": {
                        "fabrikant.dev/component": "run-orchestrator",
                        "fabrikant.dev/installation": "prod",
                    }
                },
                "topologyKey": "kubernetes.io/hostname",
            },
        },
        {
            "weight": 100,
            "podAffinityTerm": {
                "labelSelector": {
                    "matchLabels": {
                        "app.kubernetes.io/component": "dispatcher",
                        "app.kubernetes.io/instance": "fabrikant",
                        "app.kubernetes.io/name": "fabrikant",
                    }
                },
                "topologyKey": "kubernetes.io/hostname",
            },
        },
    ]


def test_server_prefers_the_dispatcher_node_only_with_the_dispatcher(needs_helm):
    """#797.3: with dispatcher.enabled the server prefers the dispatcher's node; without it the term is absent."""
    run_job_term = {
        "weight": 100,
        "podAffinityTerm": {
            "labelSelector": {
                "matchLabels": {
                    "fabrikant.dev/component": "run-orchestrator",
                    "fabrikant.dev/installation": "default",
                }
            },
            "topologyKey": "kubernetes.io/hostname",
        },
    }
    enabled = _render_all("--set", "dispatcher.enabled=true," + K8S)
    server_enabled, _, _ = _server({"Deployment": _of_kind(enabled, "Deployment")["fabrikant"]})
    assert server_enabled["affinity"]["podAffinity"]["preferredDuringSchedulingIgnoredDuringExecution"] == [
        run_job_term,
        {
            "weight": 100,
            "podAffinityTerm": {
                "labelSelector": {
                    "matchLabels": {
                        "app.kubernetes.io/component": "dispatcher",
                        "app.kubernetes.io/instance": "fabrikant",
                        "app.kubernetes.io/name": "fabrikant",
                    }
                },
                "topologyKey": "kubernetes.io/hostname",
            },
        },
    ]
    disabled = _render_all("--set", "dispatcher.enabled=false," + K8S)
    server_disabled, _, _ = _server({"Deployment": _of_kind(disabled, "Deployment")["fabrikant"]})
    assert server_disabled["affinity"]["podAffinity"]["preferredDuringSchedulingIgnoredDuringExecution"] == [
        run_job_term
    ]


def test_chart_affinity_keeps_the_operators_affinity(needs_helm, tmp_path):
    """A user-set `affinity` is kept: the chart appends its pod affinity term to the user's terms."""
    user = {
        "nodeAffinity": {"preferredDuringSchedulingIgnoredDuringExecution": [{"weight": 1}]},
        "podAffinity": {
            "requiredDuringSchedulingIgnoredDuringExecution": [
                {"labelSelector": {"matchLabels": {"user": "required"}}, "topologyKey": "zone"}
            ],
            "preferredDuringSchedulingIgnoredDuringExecution": [
                {
                    "weight": 1,
                    "podAffinityTerm": {"labelSelector": {"matchLabels": {"user": "preferred"}}, "topologyKey": "zone"},
                }
            ],
        },
    }
    values = tmp_path / "values.yaml"
    values.write_text(yaml.safe_dump({"affinity": user}))
    objects = _render_all("-f", str(values), "--set", "dispatcher.enabled=true")
    server_pod, _, _ = _server({"Deployment": _of_kind(objects, "Deployment")["fabrikant"]})
    server_affinity = server_pod["affinity"]
    assert server_affinity["nodeAffinity"] == user["nodeAffinity"]
    server_pod_affinity = server_affinity["podAffinity"]
    assert (
        server_pod_affinity["requiredDuringSchedulingIgnoredDuringExecution"]
        == (user["podAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"])
    )
    preferred = server_pod_affinity["preferredDuringSchedulingIgnoredDuringExecution"]
    assert preferred[0] == user["podAffinity"]["preferredDuringSchedulingIgnoredDuringExecution"][0]
    assert len(preferred) == 3 and [
        term["podAffinityTerm"]["labelSelector"]["matchLabels"] for term in preferred[1:]
    ] == [
        {
            "fabrikant.dev/component": "run-orchestrator",
            "fabrikant.dev/installation": "default",
        },
        {
            "app.kubernetes.io/component": "dispatcher",
            "app.kubernetes.io/instance": "fabrikant",
            "app.kubernetes.io/name": "fabrikant",
        },
    ]
    dispatcher_affinity = _dispatcher(objects)["spec"]["template"]["spec"]["affinity"]
    assert dispatcher_affinity["nodeAffinity"] == user["nodeAffinity"]
    dispatcher_pod_affinity = dispatcher_affinity["podAffinity"]
    assert (
        dispatcher_pod_affinity["preferredDuringSchedulingIgnoredDuringExecution"]
        == (user["podAffinity"]["preferredDuringSchedulingIgnoredDuringExecution"])
    )
    required = dispatcher_pod_affinity["requiredDuringSchedulingIgnoredDuringExecution"]
    assert required[0] == user["podAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"][0]
    assert len(required) == 2 and required[1]["labelSelector"]["matchLabels"] == {
        "app.kubernetes.io/component": "server",
        "app.kubernetes.io/instance": "fabrikant",
        "app.kubernetes.io/name": "fabrikant",
    }


def test_service_node_port_is_pinned_only_when_set(needs_helm):
    default = _render()["Service"]["spec"]
    assert default["type"] == "ClusterIP" and "nodePort" not in default["ports"][0]
    pinned = _render("--set", "service.type=NodePort", "--set", "service.nodePort=30821")["Service"]["spec"]
    assert pinned["type"] == "NodePort" and pinned["ports"][0]["nodePort"] == 30821
    # A ClusterIP Service has no node port; a leftover value must not render an invalid one.
    cluster_ip = _render("--set", "service.nodePort=30821")["Service"]["spec"]
    assert "nodePort" not in cluster_ip["ports"][0]
    balancer = _render("--set", "service.type=LoadBalancer", "--set", "service.nodePort=32767")["Service"]["spec"]
    assert balancer["type"] == "LoadBalancer" and balancer["ports"][0]["nodePort"] == 32767
    # Only NodePort and LoadBalancer Services have node ports (not ExternalName, nor a misspelled type).
    external = _render("--set", "service.type=ExternalName", "--set", "service.nodePort=30821")["Service"]["spec"]
    assert "nodePort" not in external["ports"][0]


@pytest.mark.parametrize("port", ["29999", "32768"])
def test_service_node_port_outside_the_node_port_range_is_refused(needs_helm, port):
    result = _helm(
        "template", "fabrikant", str(CHART), "--set", "service.type=NodePort", "--set", f"service.nodePort={port}"
    )
    assert result.returncode != 0
    assert "nodePort" in result.stderr


# ── optional server NetworkPolicy (issue #566) ──
def _server_policy(objects: list[dict]) -> dict:
    [policy] = [
        o for o in objects if o["kind"] == "NetworkPolicy" and o["metadata"]["name"] == "fabrikant-network-policy"
    ]
    return policy["spec"]


def test_server_network_policy_is_off_by_default(needs_helm):
    names = {o["metadata"]["name"] for o in _render_all() if o["kind"] == "NetworkPolicy"}
    assert "fabrikant-network-policy" not in names


def test_server_network_policy_limits_ingress_and_egress(needs_helm):
    objects = _render_all(
        "--set",
        "networkPolicy.enabled=true",
        "--set",
        "networkPolicy.apiServerAddresses={172.20.0.1/32,10.0.0.5}",
        "--set",
        "networkPolicy.vpcCidr=10.0.0.0/16",
        "--set",
        "networkPolicy.extraAllowedCidrs={172.16.1.0/24}",
        "--namespace",
        "run-ns",
    )
    spec = _server_policy(objects)
    assert spec["podSelector"]["matchLabels"] == {
        "app.kubernetes.io/name": "fabrikant",
        "app.kubernetes.io/instance": "fabrikant",
        "app.kubernetes.io/component": "server",
    }
    assert spec["policyTypes"] == ["Ingress", "Egress"]
    # Ingress: the release namespace and the VPC on the server port only.
    assert spec["ingress"] == [
        {
            "from": [
                {"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "run-ns"}}},
                {"ipBlock": {"cidr": "10.0.0.0/16"}},
            ],
            "ports": [{"protocol": "TCP", "port": 8321}],
        }
    ]
    egress = spec["egress"]
    # Release namespace (database), DNS, VPC, API server (bare IP normalised), extra CIDRs, internet.
    assert egress[0]["to"] == [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "run-ns"}}}]
    assert egress[1]["to"][0]["podSelector"]["matchLabels"] == {"k8s-app": "kube-dns"}
    assert egress[1]["ports"] == [{"protocol": "UDP", "port": 53}, {"protocol": "TCP", "port": 53}]
    assert egress[2]["to"] == [{"ipBlock": {"cidr": "10.0.0.0/16"}}]
    assert [peer["ipBlock"]["cidr"] for peer in egress[3]["to"]] == ["10.0.0.5/32", "172.20.0.1/32"]
    assert egress[4]["to"] == [{"ipBlock": {"cidr": "172.16.1.0/24"}}]
    internet = egress[5]["to"][0]["ipBlock"]
    assert internet["cidr"] == "0.0.0.0/0"
    assert {"10.0.0.0/8", "169.254.0.0/16", "100.64.0.0/10", "172.16.0.0/12"} <= set(internet["except"])
    for rule in egress[2:]:
        assert rule["ports"] == [{"protocol": "TCP", "port": 443}]


def test_server_network_policy_defaults_without_api_server_addresses(needs_helm):
    spec = _server_policy(_render_all("--set", "networkPolicy.enabled=true"))
    # helm template has no cluster lookup: no API or VPC rules, but the internet rule blocks private ranges.
    ip_rules = [rule for rule in spec["egress"] if any("ipBlock" in peer for peer in rule.get("to", []))]
    assert [rule["to"] for rule in ip_rules] == [
        [{"ipBlock": {"cidr": "0.0.0.0/0", "except": ip_rules[0]["to"][0]["ipBlock"]["except"]}}]
    ]
    assert spec["ingress"][0]["from"] == [
        {"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "default"}}}
    ]
    assert spec["egress"][-1]["ports"] == [{"protocol": "TCP", "port": 443}]


def test_server_network_policy_allowed_ports_and_blocked_cidrs_are_configurable(needs_helm):
    spec = _server_policy(
        _render_all(
            "--set",
            "networkPolicy.enabled=true",
            "--set",
            "networkPolicy.allowedPorts={8443,443}",
            "--set",
            "networkPolicy.blockedCidrs={10.0.0.0/8}",
            "--set-string",
            "networkPolicy.dns.podSelector.coredns=yes",
        )
    )
    assert spec["egress"][1]["to"][0]["podSelector"]["matchLabels"] == {"coredns": "yes", "k8s-app": "kube-dns"}
    assert spec["egress"][-1]["to"][0]["ipBlock"]["except"] == ["10.0.0.0/8"]
    assert spec["egress"][-1]["ports"] == [{"protocol": "TCP", "port": 8443}, {"protocol": "TCP", "port": 443}]


def test_server_network_policy_rejects_invalid_allowed_ports(needs_helm):
    result = _helm(
        "template",
        "fabrikant",
        str(CHART),
        "--set",
        "networkPolicy.enabled=true",
        "--set",
        "networkPolicy.allowedPorts={70000}",
    )
    assert result.returncode != 0
    assert "allowedPorts" in result.stderr


# ── the memory gateway preview (ADR 0095, #671) ──
def test_memory_gateway_is_off_by_default(needs_helm):
    _, _, env = _server(_render())
    assert "FABRIKANT_MEMORY_GATEWAY_URL" not in env
    assert "FABRIKANT_MEMORY_GATEWAY_TOKEN" not in env
    objects = _render_all("--set", "dispatcher.enabled=true")
    [container] = _dispatcher(objects)["spec"]["template"]["spec"]["containers"]
    env = _env_of(container)
    assert "FABRIKANT_MEMORY_GATEWAY_URL" not in env
    assert "FABRIKANT_MEMORY_GATEWAY_TOKEN" not in env
    assert json.loads(env["FABRIKANT_K8S_RUN_JOB_ENV"]) == [{"name": "FABRIKANT_HOME", "value": "/data"}]
    assert json.loads(env["FABRIKANT_K8S_RUN_JOB_SECRET_ENV"]) == [
        {"name": "FABRIKANT_DB_URL", "secret": "fabrikant-postgresql", "key": "url"}
    ]


def test_memory_gateway_sets_url_and_token_secret_reference(needs_helm):
    objects = _render(
        "--set",
        K8S + ",memoryGateway.enabled=true,memoryGateway.tokenSecret=gw-token",
    )
    _, _, env = _server({"Deployment": objects["Deployment"]})
    assert env["FABRIKANT_MEMORY_GATEWAY_URL"] == "http://steps-fabrikant-steps-memory-gateway.steps.svc:8767"
    assert env["FABRIKANT_MEMORY_GATEWAY_TOKEN"] == {
        "secretKeyRef": {"name": "gw-token", "key": "FABRIKANT_MEMORY_GATEWAY_TOKEN"}
    }
    pod = objects["Deployment"]["spec"]["template"]["spec"]
    assert "gw-token" in json.dumps(pod)
    assert not any(v == "gw-token" for item in pod["containers"][0]["env"] for v in item.values())


def test_memory_gateway_token_can_come_from_existing_secret(needs_helm):
    objects = _render("--set", K8S + ",existingSecret=env-secret,memoryGateway.enabled=true")
    _, _, env = _server({"Deployment": objects["Deployment"]})
    assert env["FABRIKANT_MEMORY_GATEWAY_TOKEN"] == {
        "secretKeyRef": {"name": "env-secret", "key": "FABRIKANT_MEMORY_GATEWAY_TOKEN"}
    }


def test_memory_gateway_reaches_the_dispatcher_and_its_run_jobs(needs_helm):
    objects = _render_all(
        "--set",
        "dispatcher.enabled=true," + K8S + ",memoryGateway.enabled=true,memoryGateway.tokenSecret=gw-token",
    )
    [container] = _dispatcher(objects)["spec"]["template"]["spec"]["containers"]
    env = _env_of(container)
    url = "http://steps-fabrikant-steps-memory-gateway.steps.svc:8767"
    assert env["FABRIKANT_MEMORY_GATEWAY_URL"] == url
    assert env["FABRIKANT_MEMORY_GATEWAY_TOKEN"] == {
        "secretKeyRef": {"name": "gw-token", "key": "FABRIKANT_MEMORY_GATEWAY_TOKEN"}
    }
    assert json.loads(env["FABRIKANT_K8S_RUN_JOB_ENV"]) == [
        {"name": "FABRIKANT_HOME", "value": "/data"},
        {"name": "FABRIKANT_MEMORY_GATEWAY_URL", "value": url},
    ]
    assert json.loads(env["FABRIKANT_K8S_RUN_JOB_SECRET_ENV"]) == [
        {"name": "FABRIKANT_DB_URL", "secret": "fabrikant-postgresql", "key": "url"},
        {
            "name": "FABRIKANT_MEMORY_GATEWAY_TOKEN",
            "secret": "gw-token",
            "key": "FABRIKANT_MEMORY_GATEWAY_TOKEN",
        },
    ]
    # The token is a Secret reference, never a value in the dispatcher's pod spec.
    pod = _dispatcher(objects)["spec"]["template"]["spec"]
    assert "gw-token" in json.dumps(pod)
    assert not any(v == "gw-token" for item in container["env"] for v in item.values())


def test_memory_gateway_dispatcher_uses_the_configured_url_and_token_secret(needs_helm):
    objects = _render_all(
        "--set",
        "dispatcher.enabled=true,memoryGateway.enabled=true,memoryGateway.url=http://gw.example:9000,"
        "memoryGateway.tokenSecret=gw-token,memoryGateway.tokenKey=token",
    )
    [container] = _dispatcher(objects)["spec"]["template"]["spec"]["containers"]
    env = _env_of(container)
    assert env["FABRIKANT_MEMORY_GATEWAY_URL"] == "http://gw.example:9000"
    assert env["FABRIKANT_MEMORY_GATEWAY_TOKEN"] == {"secretKeyRef": {"name": "gw-token", "key": "token"}}
    assert {"name": "FABRIKANT_MEMORY_GATEWAY_URL", "value": "http://gw.example:9000"} in json.loads(
        env["FABRIKANT_K8S_RUN_JOB_ENV"]
    )
    assert {
        "name": "FABRIKANT_MEMORY_GATEWAY_TOKEN",
        "secret": "gw-token",
        "key": "token",
    } in json.loads(env["FABRIKANT_K8S_RUN_JOB_SECRET_ENV"])


def test_memory_gateway_dispatcher_env_cannot_be_overridden(needs_helm):
    for name in ("FABRIKANT_MEMORY_GATEWAY_URL", "FABRIKANT_MEMORY_GATEWAY_TOKEN"):
        result = _helm(
            "template",
            "fabrikant",
            str(CHART),
            "--set",
            "dispatcher.enabled=true," + K8S + ",memoryGateway.enabled=true,memoryGateway.tokenSecret=gw-token",
            "--set-string",
            f"env.{name}=x",
        )
        assert result.returncode != 0
        assert "set by the chart" in result.stderr


def test_memory_gateway_needs_a_secret_reference(needs_helm):
    result = _helm("template", "fabrikant", str(CHART), "--set", K8S + ",memoryGateway.enabled=true")
    assert result.returncode != 0 and "tokenSecret" in result.stderr


@pytest.mark.parametrize(
    "url",
    [
        "http://gw.example",
        "https://gw.example:9000",
        "gw.example:9000",
        "http://gw.example:9000/path",
        "http://user:pw@gw.example:9000",
    ],
)
def test_memory_gateway_url_must_be_http_host_port(needs_helm, url):
    result = _helm(
        "template",
        "fabrikant",
        str(CHART),
        "--set",
        K8S + f",memoryGateway.enabled=true,memoryGateway.url={url},memoryGateway.tokenSecret=gw-token",
    )
    assert result.returncode != 0 and "memoryGateway/url" in result.stderr


def test_memory_gateway_ignores_undocumented_aliases(needs_helm):
    """Only the documented keys (`url`, `tokenSecret`, `tokenKey`) are read: aliases neither substitute
    nor override them."""
    base = K8S + ",memoryGateway.enabled=true"
    for alias in ("url", "serverUrl", "serverURL", "fabrikantUrl", "fabrikantURL"):
        objects = _render(
            "--set",
            f"{base},memoryGateway.{alias}=http://alias.example:9000,memoryGateway.tokenSecret=gw-token",
        )
        _, _, env = _server({"Deployment": objects["Deployment"]})
        expected = (
            "http://alias.example:9000"
            if alias == "url"
            else "http://steps-fabrikant-steps-memory-gateway.steps.svc:8767"
        )
        assert env["FABRIKANT_MEMORY_GATEWAY_URL"] == expected
    for alias in ("tokenSecretName", "existingSecret", "secretName", "tokenSecretRef"):
        result = _helm(
            "template",
            "fabrikant",
            str(CHART),
            "--set",
            f"{base},memoryGateway.{alias}=alias-token",
        )
        assert result.returncode != 0 and "tokenSecret" in result.stderr
    for alias in ("tokenSecretKey", "secretKey"):
        objects = _render(
            "--set",
            f"{base},memoryGateway.url=http://gw.example:9000,memoryGateway.tokenSecret=gw-token,"
            f"memoryGateway.{alias}=alias-key",
        )
        _, _, env = _server({"Deployment": objects["Deployment"]})
        assert env["FABRIKANT_MEMORY_GATEWAY_TOKEN"] == {
            "secretKeyRef": {"name": "gw-token", "key": "FABRIKANT_MEMORY_GATEWAY_TOKEN"}
        }


def test_memory_gateway_admits_only_the_gateway_in_the_server_network_policy(needs_helm):
    objects = _render_all(
        "--set",
        K8S + ",networkPolicy.enabled=true,networkPolicy.apiServerAddresses={10.0.0.1},"
        "memoryGateway.enabled=true,memoryGateway.tokenSecret=gw-token",
    )
    [policy] = [o for o in objects if o["kind"] == "NetworkPolicy"]
    spec = policy["spec"]
    ingress = spec["ingress"]
    assert ingress[0]["from"] == [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "default"}}}]
    gateway = {
        "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "steps"}},
        "podSelector": {
            "matchLabels": {
                "fabrikant.dev/installation": "default",
                "fabrikant.dev/component": "memory-gateway",
            }
        },
    }
    assert ingress[1] == {"from": [gateway], "ports": [{"protocol": "TCP", "port": 8321}]}
    assert {"to": [gateway], "ports": [{"protocol": "TCP", "port": 8767}]} in spec["egress"]


def test_extra_volumes_and_mounts_are_empty_by_default(needs_helm):
    """The default render adds no extra volumes, mounts or run Job settings."""
    objects = _render_all()
    server = _of_kind(objects, "Deployment")["fabrikant"]
    pod, container, env = _server({"Deployment": server})
    assert {v["name"] for v in pod["volumes"]} == {"data", "tmp"}
    assert {m["name"] for m in container["volumeMounts"]} == {"data", "tmp"}
    objects = _render_all("--set", "dispatcher.enabled=true")
    dispatcher = _dispatcher(objects)["spec"]["template"]["spec"]
    [dispatcher_container] = dispatcher["containers"]
    assert {v["name"] for v in dispatcher["volumes"]} == {"data", "tmp"}
    assert {m["name"] for m in dispatcher_container["volumeMounts"]} == {"data", "tmp"}
    assert "FABRIKANT_K8S_RUN_JOB_EXTRA_VOLUMES" not in _env_of(dispatcher_container)
    assert "FABRIKANT_K8S_RUN_JOB_EXTRA_VOLUME_MOUNTS" not in _env_of(dispatcher_container)


def test_extra_volumes_and_mounts_render_into_server_dispatcher_and_run_job_env(needs_helm, tmp_path):
    """#358: extraVolumes/extraVolumeMounts mount key and env files into the server and dispatcher pods, and
    the dispatcher forwards them to the run Job pods. Nothing is rendered as a secret value."""
    values = tmp_path / "values.yaml"
    values.write_text(
        "extraVolumes:\n"
        "  - name: github-app-key\n"
        "    secret:\n"
        "      secretName: github-app-key\n"
        "      items:\n"
        "        - {key: app.pem, path: app.pem}\n"
        "extraVolumeMounts:\n"
        "  - name: github-app-key\n"
        "    mountPath: /etc/fabrikant/github-app\n"
        "    readOnly: true\n"
    )
    objects = _render_all("-f", str(values), "--set", "dispatcher.enabled=true")
    server = _of_kind(objects, "Deployment")["fabrikant"]
    pod, container, _ = _server({"Deployment": server})
    assert {
        "name": "github-app-key",
        "secret": {"secretName": "github-app-key", "items": [{"key": "app.pem", "path": "app.pem"}]},
    } in pod["volumes"]
    assert {"name": "github-app-key", "mountPath": "/etc/fabrikant/github-app", "readOnly": True} in container[
        "volumeMounts"
    ]
    dispatcher = _dispatcher(objects)["spec"]["template"]["spec"]
    [dispatcher_container] = dispatcher["containers"]
    assert {
        "name": "github-app-key",
        "secret": {"secretName": "github-app-key", "items": [{"key": "app.pem", "path": "app.pem"}]},
    } in dispatcher["volumes"]
    assert {"name": "github-app-key", "mountPath": "/etc/fabrikant/github-app", "readOnly": True} in (
        dispatcher_container["volumeMounts"]
    )
    env = _env_of(dispatcher_container)
    assert json.loads(env["FABRIKANT_K8S_RUN_JOB_EXTRA_VOLUMES"]) == [
        {
            "name": "github-app-key",
            "secret": {"secretName": "github-app-key", "items": [{"key": "app.pem", "path": "app.pem"}]},
        }
    ]
    assert json.loads(env["FABRIKANT_K8S_RUN_JOB_EXTRA_VOLUME_MOUNTS"]) == [
        {"name": "github-app-key", "mountPath": "/etc/fabrikant/github-app", "readOnly": True}
    ]


@pytest.mark.parametrize(
    "setting",
    [
        'extraVolumes=[{"name": "data", "emptyDir": {}}]',
        'extraVolumes=[{"name": "tmp", "emptyDir": {}}]',
        'extraVolumes=[{"name": "db-ca", "emptyDir": {}}]',
        'extraVolumeMounts=[{"name": "tmp", "mountPath": "/tmp/extra"}]',
        'extraVolumeMounts=[{"name": "key", "mountPath": "relative"}]',
        'extraVolumeMounts=[{"name": "key", "mountPath": "/"}]',
        'extraVolumeMounts=[{"name": "key", "mountPath": "/etc/../key"}]',
    ],
)
def test_extra_volumes_and_mounts_reject_reserved_or_invalid_values(needs_helm, setting: str):
    result = _helm("template", "fabrikant", str(CHART), "--set-json", setting)
    assert result.returncode != 0
    assert "values don't meet the specifications of the schema" in result.stderr
