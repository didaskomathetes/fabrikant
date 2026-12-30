"""The pod of one execution (a plain dict, no client types).

One container, ``sandbox``, only waits: the client process drives the execution over the Kubernetes API.
A pod that no client claims within :data:`CLAIM_TIMEOUT_S` of starting ends by itself (its client was
killed while the pod was being created, after a ``stop`` had already looked for it).
It streams the input in (bundle, stdin, helper files, then the environment into a memory-backed volume),
runs :data:`RUN_SCRIPT` over an exec stream whose stdout and stderr it forwards while the command runs,
copies the result bundle out and deletes the pod. The run script reads the environment and deletes it
before the sandbox entrypoint (ADR 0054) starts any untrusted code.

With network isolation (the default) the init container ``isolation-gate`` first proves that the
NetworkPolicies of the step namespace are in force (:mod:`fabrikant.k8s.netcheck`); otherwise the pod
fails before anything is streamed in. The pod reaches the outside only through the egress proxy.

Meets the ``restricted`` Pod Security Standard: non-root, read-only root filesystem, no privilege
escalation, all capabilities dropped, ``RuntimeDefault`` seccomp, no ServiceAccount token, no service
links.
"""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Mapping
from dataclasses import replace
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from .. import sandbox
from ..agentenv import EXTRA_ALLOWLIST_VAR, extra_allowlist_names
from ..i18n import t
from ..runrequest import RUN_REQUEST_ENV
from . import netcheck
from .request import PodRequest, dispatch_label, job_name, pod_name, run_label, session_label, step_label
from .settings import (
    RUN_JOB_CA_VOLUME,
    RUN_JOB_DATA_VOLUME,
    RUN_JOB_IMAGE_VAR,
    K8sSettings,
    SecretEnvRef,
    SettingsError,
    check_profile,
    proxy_address,
    run_job_env,
)

if TYPE_CHECKING:
    from ..runrequest import RunRequest

PREFIX = "fabrikant.dev/"
LABEL_INSTALLATION = f"{PREFIX}installation"
LABEL_COMPONENT = f"{PREFIX}component"  # selected by the NetworkPolicies of the chart
LABEL_SESSION = f"{PREFIX}session"
LABEL_RUN_ID = f"{PREFIX}run-id"
LABEL_STEP = f"{PREFIX}step"
LABEL_RUN_DISPATCH = f"{PREFIX}run-dispatch"
COMPONENT = "sandbox"
#: Chat execution pods (ADR 0078 "Chat copilot"): their own NetworkPolicy, only the chat egress proxy.
CHAT_COMPONENT = "chat-sandbox"
COMPONENTS = (COMPONENT, CHAT_COMPONENT)
#: Run orchestrator Jobs (ADR 0075 stage 3): trusted container running `fabrikant run-job`.
RUN_JOB_COMPONENT = "run-orchestrator"
RUN_JOB_CONTAINER = "orchestrator"
RUN_JOB_COMMAND = ["fabrikant"]
RUN_JOB_ARGS = ["run-job"]
#: Mount point of the database CA Secret of a run Job pod (mirrors the chart's ``PGSSLROOTCERT`` path).
RUN_JOB_CA_DIR = "/etc/fabrikant/db-ca"
#: Topology key of the run Job pod affinity: nodes are identified by hostname.
RUN_JOB_AFFINITY_TOPOLOGY_KEY = "kubernetes.io/hostname"

CONTAINER = "sandbox"
GATE = "isolation-gate"
GATE_RESOURCES = {"requests": {"cpu": "10m", "memory": "32Mi"}, "limits": {"cpu": "200m", "memory": "64Mi"}}
IN_DIR = os.path.dirname(sandbox.IN_BUNDLE)
SECRETS_DIR = "/secrets"
STDIN_FILE = f"{IN_DIR}/stdin"
CLAIM_FILE = f"{IN_DIR}/.claimed"  # created by the client's first upload
CLAIM_TIMEOUT_S = 120  # from the container's start; the client uploads as soon as it sees it running
ENV_FILE = f"{SECRETS_DIR}/env"
# `github_identity` (#573): the client keeps the token in GH_TOKEN_FILE fresh while the command runs; the `gh`
# wrapper in GH_BIN_DIR (first in PATH) reads it per call, so runs > 1h outlive their 1h installation token.
GH_TOKEN_FILE = f"{SECRETS_DIR}/gh-token"  # nosec B105 - a path, not a secret
GH_BIN_DIR = f"{SECRETS_DIR}/bin"
GH_WRAPPER = f"{GH_BIN_DIR}/gh"
UNPRIVILEGED_ID = 10001  # as sandbox.UNPRIVILEGED_USER
RUN_JOB_CONTAINER_SECURITY = {
    "allowPrivilegeEscalation": False,
    "capabilities": {"drop": ["ALL"]},
}
RUN_JOB_POD_SECURITY = {
    "runAsNonRoot": True,
    "runAsUser": UNPRIVILEGED_ID,
    "runAsGroup": UNPRIVILEGED_ID,
    "fsGroup": UNPRIVILEGED_ID,
    "seccompProfile": {"type": "RuntimeDefault"},
}
SMALL_VOLUME = "256Mi"  # /tmp and HOME, as the Docker tmpfs sizes
IO_VOLUME = "1Gi"  # input bundle and result bundle (sandbox.MAX_BUNDLE_BYTES and below)
SECRETS_VOLUME_BYTES = 1024 * 1024  # memory-backed: the environment of one execution
RESOURCE_REQUESTS = sandbox.RESOURCE_REQUESTS
CONTAINER_SECURITY = {
    "allowPrivilegeEscalation": False,
    "readOnlyRootFilesystem": True,
    "capabilities": {"drop": ["ALL"]},
}

# Keeps the pod alive until the client deletes it; ends at once on SIGTERM, and by itself when no client
# claims it in time.
HOLD_SCRIPT = (
    'trap "exit 0" TERM; i=0; '
    f"while [ ! -e {CLAIM_FILE} ]; do i=$((i+1)); [ $i -gt {CLAIM_TIMEOUT_S} ] && exit 0; sleep 1; done; "
    "while :; do sleep 1; done"
)
# Exec'd by the client: $1 = sandbox entrypoint script, $2.. = its arguments (base ref, command). The
# environment file is sourced and deleted before any untrusted code runs. When the entrypoint has ended,
# every process it left behind is killed (`kill -1` spares PID 1 and this shell), as `docker run --init`
# does when its main process exits: a background process would otherwise hold the exec stream open and
# could still change the result while it is copied out.
KILL_LEFTOVERS = "kill -9 -1 2>/dev/null"  # only inside the pod's own PID namespace
RUN_SCRIPT = f"""\
set -u
entry="$1"; shift
set -a; . {ENV_FILE} || exit {sandbox.EX_EXCHANGE}; set +a
rm -f {ENV_FILE}
if [ -x {GH_WRAPPER} ]; then PATH={GH_BIN_DIR}:$PATH; export PATH; fi
sh -c "$entry" fabrikant-sandbox "$@" <{STDIN_FILE}
code=$?
{KILL_LEFTOVERS}
exit $code
"""
_DOCKER_SIZE_RE = re.compile(r"^(\d+)([kKmMgGtT])([bB])?$")


def quantity(docker_size: str) -> str:
    """Docker size (``4g``, ``512m``) as a Kubernetes quantity (``4Gi``); other values unchanged.

    Only Docker forms are rewritten: lowercase bare suffixes (``4g``) and any form with a byte
    suffix (``2GB``, ``500MB``) are binary. An uppercase bare suffix (``500M``, ``2G``) is
    Kubernetes decimal SI and passes through, matching ``_memory_bytes``' decimal parsing —
    except bare ``K``, which Kubernetes does not accept (decimal kilo is lowercase ``k``),
    so it is lowered to ``k``."""
    m = _DOCKER_SIZE_RE.match(docker_size.strip())
    if m:
        if m[3] or m[2].islower():
            return f"{m[1]}{m[2].upper()}i"
        if m[2] == "K":
            return f"{m[1]}k"
    return docker_size.strip()


def component(profile: str) -> str:
    """The component label of an execution of egress ``profile``.

    Raises:
        ValueError: ``profile`` is not one of :data:`~fabrikant.k8s.settings.PROFILES`."""
    return CHAT_COMPONENT if check_profile(profile) == sandbox.EGRESS_CHAT else COMPONENT


def labels(
    settings: K8sSettings, session_id: str | None = None, profile: str = "", run_id: str = "", step_name: str = ""
) -> dict[str, str]:
    """Labels of execution pods; with ``session_id`` those of one execution, with ``run_id`` the run's pods."""
    out = {LABEL_INSTALLATION: settings.installation, LABEL_COMPONENT: component(profile)}
    if session_id is not None:
        out[LABEL_SESSION] = session_label(session_id)
    if run_id:
        out[LABEL_RUN_ID] = run_label(run_id)
    if step_name:
        out[LABEL_STEP] = step_label(step_name)
    return out


def selector(settings: K8sSettings, session_id: str | None = None) -> str:
    """Label selector of the installation's execution pods of every profile (of one session with ``session_id``)."""
    parts = [f"{LABEL_INSTALLATION}={settings.installation}", f"{LABEL_COMPONENT} in ({','.join(COMPONENTS)})"]
    if session_id is not None:
        parts.append(f"{LABEL_SESSION}={session_label(session_id)}")
    return ",".join(parts)


def _ids(user: str) -> tuple[int, int]:
    """``uid:gid`` (or ``uid``) → ids; anything else, and root, → the unprivileged default."""
    parts = user.split(":") if user else []
    try:
        uid = int(parts[0]) if parts else UNPRIVILEGED_ID
        gid = int(parts[1]) if len(parts) > 1 else uid
    except ValueError:
        return UNPRIVILEGED_ID, UNPRIVILEGED_ID
    return (uid, gid) if uid > 0 and gid > 0 else (UNPRIVILEGED_ID, UNPRIVILEGED_ID)


def helper_mounts(paths: tuple[str, ...]) -> list[str]:
    """Directories to mount for the helper paths: a directory itself, a file its parent; nested ones once."""
    dirs = {
        (path.rsplit("/", 1)[0] or "/") if os.path.isfile(path) else path for path in (p.rstrip("/") for p in paths)
    }
    kept: list[str] = []
    for d in sorted(dirs):
        if not any(d == k or d.startswith(k + "/") for k in kept):
            kept.append(d)
    return kept


def container_env(settings: K8sSettings, profile: str = "") -> dict[str, str]:
    """Fixed, non-secret variables of the container (they win over the execution env, as in Docker); the proxy is
    the one of the execution's egress profile."""
    env = dict(sandbox.SANDBOX_ENV_OVERRIDES)
    if proxy_url := settings.profile_proxy(profile):
        no_proxy = sandbox.NO_PROXY_HOSTS
        if settings.memory_gateway_url:
            gateway_host = urlsplit(settings.memory_gateway_url).hostname
            if gateway_host and gateway_host not in no_proxy.split(","):
                no_proxy = f"{no_proxy},{gateway_host}"
        for name, value in (
            ("HTTP_PROXY", proxy_url),
            ("HTTPS_PROXY", proxy_url),
            ("NO_PROXY", no_proxy),
        ):
            env[name] = value
            env[name.lower()] = value
    return env


# The steps chart's ConfigMap with the installation's one egress allowlist value (ADR 0051, amendment 2026-12-10).
# Its name mirrors the chart helper `steps.allowlistConfigMap`: an installation is a label value (may carry '_' and
# uppercase), so it is slugged to DNS-1123 and a short hash of the raw value keeps `Prod`/`prod` or `a_b`/`a.b` apart.
_CONFIGMAP_SLUG_RE = re.compile(r"[^a-z0-9]+")
_CONFIGMAP_HASH_LEN = 8


def _configmap_slug(installation: str) -> str:
    """installation → lowercase, every run outside ``[a-z0-9]`` one ``-``, then ``-`` + the first
    :data:`_CONFIGMAP_HASH_LEN` hex digits of the SHA-256 of the raw installation (mirrors the chart)."""
    digest = hashlib.sha256(installation.encode("utf-8")).hexdigest()[:_CONFIGMAP_HASH_LEN]
    return f"{_CONFIGMAP_SLUG_RE.sub('-', installation.lower())}-{digest}"


def allowlist_configmap(settings: K8sSettings) -> str:
    """Name of the steps chart's ConfigMap that holds the installation's one egress allowlist value
    (``egressProxy.allowlist``): the proxy's init container renders the filter from it, and the server's
    pre-flight check reads it through the API (:meth:`fabrikant.k8s.runtime.KubernetesRuntime.egress_allowlist_env`)."""
    return f"{_configmap_slug(settings.installation)}-egress-allowlist"


def gate_container(settings: K8sSettings, req: PodRequest | None = None) -> dict[str, Any]:
    """Init container that fails the pod unless network isolation is in force (``settings.isolated``).

    A chat pod's gate also proves that the step proxy is unreachable and the MCP endpoint reachable through the
    chat proxy."""
    profile = req.profile if req else ""
    host, port = proxy_address(settings.profile_proxy(profile))
    env = [{"name": netcheck.PROXY_ENV, "value": f"{host}:{port}"}]
    if profile == sandbox.EGRESS_CHAT:
        step_host, step_port = proxy_address(settings.proxy_url)
        env.append({"name": netcheck.UNREACHABLE_ENV, "value": f"{step_host}:{step_port}"})
        if req and req.mcp_url:
            env.append({"name": netcheck.MCP_ENV, "value": req.mcp_url})
            if req.mcp_ca:
                env.append({"name": netcheck.MCP_CA_ENV, "value": _env_value(req.mcp_ca)})
    return {
        "name": GATE,
        "image": settings.gate_image,
        "imagePullPolicy": settings.pull_policy,
        "command": netcheck.gate_command(),
        "env": env,
        "resources": GATE_RESOURCES,
        "securityContext": CONTAINER_SECURITY,
    }


def run_command(req: PodRequest) -> list[str]:
    """Argv of the exec that runs the execution in the pod (no secret in it: only the command)."""
    return ["sh", "-c", RUN_SCRIPT, "fabrikant-exec", sandbox.entrypoint_script(), req.ref, *req.cmd]


def _env_value(value: str) -> str:
    """Escape ``$`` as ``$$``: the kubelet expands ``$(VAR)`` in literal env values."""
    return value.replace("$", "$$")


def run_job_labels(settings: K8sSettings, run_id: str, dispatch_id: str = "") -> dict[str, str]:
    """Labels of a run orchestrator Job and its pod template.

    ``run-id`` always carries the run id (so every Job of one run is selectable by it); a resume's
    dispatch token goes into its own label."""
    labels = {
        LABEL_INSTALLATION: settings.installation,
        LABEL_COMPONENT: RUN_JOB_COMPONENT,
        LABEL_RUN_ID: run_label(run_id),
    }
    if dispatch_id:
        labels[LABEL_RUN_DISPATCH] = dispatch_label(dispatch_id)
    return labels


def run_job_selector(settings: K8sSettings, run_id: str) -> str:
    """Label selector of the run orchestrator Jobs of one run (every dispatch/resume of it)."""
    return ",".join(f"{key}={value}" for key, value in run_job_labels(settings, run_id).items())


def _run_job_resources(settings: K8sSettings) -> dict[str, dict[str, str]]:
    requests = {
        key: value
        for key, value in (("cpu", settings.run_job_cpu_request), ("memory", settings.run_job_memory_request))
        if value
    }
    limits = {
        key: value
        for key, value in (("cpu", settings.run_job_cpu_limit), ("memory", settings.run_job_memory_limit))
        if value
    }
    resources: dict[str, dict[str, str]] = {}
    if requests:
        resources["requests"] = requests
    if limits:
        resources["limits"] = limits
    return resources


def _agent_extra_refs(settings: K8sSettings, host: Mapping[str, str] | None) -> tuple[SecretEnvRef, ...]:
    """Secret refs for the variables named by `FABRIKANT_AGENT_ENV_EXTRA` (plus the list itself).

    The run Job's agent and sandboxed steps need the same extras as the server. Their values
    never enter the manifest: each name becomes a ``secretKeyRef`` to
    :attr:`K8sSettings.run_job_secret_name` (the deployment's secret). Names already configured
    in :attr:`K8sSettings.run_job_secret_env` keep their explicit reference. Without a configured
    secret name nothing is forwarded (there is no Secret to reference)."""
    if not settings.run_job_secret_name:
        return ()
    names = extra_allowlist_names(host)
    if not names:
        return ()
    existing = {ref.name for ref in settings.run_job_secret_env}
    wanted = [EXTRA_ALLOWLIST_VAR, *sorted(names)]
    return tuple(
        SecretEnvRef(name, settings.run_job_secret_name, name)
        for name in wanted
        if name not in existing and name != RUN_REQUEST_ENV
    )


def run_job(settings: K8sSettings, request: RunRequest, host: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Job manifest for one run orchestrator (ADR 0075 stage 3): a plain dict, no client types.

    The request travels as the JSON environment variable trailing its schema, with ``$`` escaped
    against the kubelet's ``$(VAR)`` expansion; the pod also carries the client's variables and the
    sandbox selection (:func:`~fabrikant.k8s.settings.run_job_env`, from ``host``, the server's own
    environment by default) and the configured plain environment variables, so the orchestrator can
    start executions of its own. Configured secret environment variables are included only as
    ``secretKeyRef`` references, never as values — including the variables named by
    ``FABRIKANT_AGENT_ENV_EXTRA`` when :attr:`~fabrikant.k8s.settings.K8sSettings.run_job_secret_name`
    names the Secret that carries them; :attr:`~fabrikant.k8s.settings.K8sSettings.run_job_ca`
    mounts the database CA certificate read-only, and :attr:`~fabrikant.k8s.settings.K8sSettings.run_job_volume`
    mounts the shared data PersistentVolumeClaim; :attr:`~fabrikant.k8s.settings.K8sSettings.run_job_extra_volumes`
    and :attr:`~fabrikant.k8s.settings.K8sSettings.run_job_extra_volume_mounts` add the chart's extra volumes
    and mounts (e.g. a GitHub App private key or env file).

    Raises:
        SettingsError: ``settings.run_job_image`` is empty."""
    if not settings.run_job_image:
        raise SettingsError(t("k8s.settings.run_job_image_missing", var=RUN_JOB_IMAGE_VAR))
    if request.lease_token:
        # A dispatcher's in-process lease token is meaningless in the Job pod; the orchestrator
        # acquires its own lease, while the dispatcher's claim on the running record stands.
        request = replace(request, lease_token="", record_claimed=True)  # nosec B106 - lease handoff, not a secret
    dispatch_id = request.dispatch_id
    labels = run_job_labels(settings, request.run_id, dispatch_id)
    env: list[dict[str, Any]] = [{"name": RUN_REQUEST_ENV, "value": _env_value(request.to_json())}]
    env.extend({"name": name, "value": _env_value(value)} for name, value in run_job_env(host).items())
    env.extend({"name": item.name, "value": _env_value(item.value)} for item in settings.run_job_env)
    env.extend(
        {"name": ref.name, "valueFrom": {"secretKeyRef": {"name": ref.secret, "key": ref.key}}}
        for ref in (*settings.run_job_secret_env, *_agent_extra_refs(settings, host))
    )
    container: dict[str, Any] = {
        "name": RUN_JOB_CONTAINER,
        "image": settings.run_job_image,
        "imagePullPolicy": settings.pull_policy,
        "command": list(RUN_JOB_COMMAND),
        "args": list(RUN_JOB_ARGS),
        "env": env,
        "resources": _run_job_resources(settings),
        "securityContext": dict(RUN_JOB_CONTAINER_SECURITY),
    }
    pod_spec: dict[str, Any] = {
        "restartPolicy": "Never",
        "serviceAccountName": settings.run_job_service_account,
        "securityContext": dict(RUN_JOB_POD_SECURITY),
        "containers": [container],
    }
    if settings.run_job_image_pull_secrets:
        pod_spec["imagePullSecrets"] = [{"name": name} for name in settings.run_job_image_pull_secrets]
    volume_mounts: list[dict[str, Any]] = []
    volumes: list[dict[str, Any]] = []
    if settings.run_job_volume:
        volume_mounts.append({"name": RUN_JOB_DATA_VOLUME, "mountPath": settings.run_job_volume.mount_path})
        volumes.append(
            {"name": RUN_JOB_DATA_VOLUME, "persistentVolumeClaim": {"claimName": settings.run_job_volume.claim}}
        )
    if settings.run_job_ca:
        volume_mounts.append({"name": RUN_JOB_CA_VOLUME, "mountPath": RUN_JOB_CA_DIR, "readOnly": True})
        volumes.append(
            {
                "name": RUN_JOB_CA_VOLUME,
                "secret": {
                    "secretName": settings.run_job_ca.secret,
                    "items": [{"key": settings.run_job_ca.key, "path": "ca.crt"}],
                },
            }
        )
    if settings.run_job_extra_volumes:
        volumes.extend(dict(volume) for volume in settings.run_job_extra_volumes)
    if settings.run_job_extra_volume_mounts:
        volume_mounts.extend(dict(mount) for mount in settings.run_job_extra_volume_mounts)
    if volume_mounts:
        container["volumeMounts"] = volume_mounts
        pod_spec["volumes"] = volumes
    if settings.run_job_affinity:
        pod_spec["affinity"] = {
            "podAffinity": {
                "requiredDuringSchedulingIgnoredDuringExecution": [
                    {
                        "labelSelector": {"matchLabels": dict(settings.run_job_affinity)},
                        "topologyKey": RUN_JOB_AFFINITY_TOPOLOGY_KEY,
                    }
                ]
            }
        }
    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {"name": job_name(request.run_id, dispatch_id), "labels": dict(labels)},
        "spec": {
            "backoffLimit": 0,
            "ttlSecondsAfterFinished": settings.run_job_ttl_seconds,
            "template": {
                "metadata": {"labels": dict(labels)},
                "spec": pod_spec,
            },
        },
    }


def execution_pod(settings: K8sSettings, req: PodRequest) -> dict[str, Any]:
    """Pod manifest for ``req`` (see module docstring)."""
    helpers = {f"helper-{i}": path for i, path in enumerate(helper_mounts(req.helper_paths))}
    volumes: dict[str, dict] = {
        "in": {"emptyDir": {"sizeLimit": IO_VOLUME}},
        "out": {"emptyDir": {"sizeLimit": IO_VOLUME}},
        "secrets": {"emptyDir": {"medium": "Memory", "sizeLimit": str(SECRETS_VOLUME_BYTES)}},
        "work": {"emptyDir": {"sizeLimit": quantity(req.work_size or sandbox.DEFAULT_WORK_SIZE)}},
        "home": {"emptyDir": {"sizeLimit": SMALL_VOLUME}},
        "tmp": {"emptyDir": {"sizeLimit": quantity(req.tmp_size or sandbox.DEFAULT_TMP_SIZE)}},
        **{vol: {"emptyDir": {"sizeLimit": SMALL_VOLUME}} for vol in helpers},
    }
    mounts = {
        "in": IN_DIR,
        "out": sandbox.OUT_DIR,
        "secrets": SECRETS_DIR,
        "work": sandbox.WORK_DIR,
        "home": sandbox.SANDBOX_ENV_OVERRIDES["HOME"],
        "tmp": "/tmp",  # NOSONAR # nosec B108 # per-pod emptyDir, not the host /tmp
        **helpers,
    }
    limits = {"memory": quantity(req.memory or sandbox.DEFAULT_MEMORY), "cpu": req.cpus or sandbox.DEFAULT_CPUS}
    requests = {
        "cpu": req.cpu_request or RESOURCE_REQUESTS["cpu"],
        "memory": quantity(req.memory_request or RESOURCE_REQUESTS["memory"]),
    }
    container: dict[str, Any] = {
        "name": CONTAINER,
        "image": req.image,
        "imagePullPolicy": settings.pull_policy,
        "command": ["sh", "-c", HOLD_SCRIPT],
        "workingDir": sandbox.WORK_DIR,
        "env": [{"name": k, "value": v} for k, v in container_env(settings, req.profile).items()],
        "resources": {"requests": requests, "limits": limits},
        "securityContext": CONTAINER_SECURITY,
        "volumeMounts": [{"name": vol, "mountPath": path} for vol, path in mounts.items()],
    }
    uid, gid = _ids(req.user)
    spec: dict[str, Any] = {
        "restartPolicy": "Never",
        "automountServiceAccountToken": False,
        "enableServiceLinks": False,
        "activeDeadlineSeconds": settings.max_seconds,
        "terminationGracePeriodSeconds": 1,
        "securityContext": {
            "runAsNonRoot": True,
            "runAsUser": uid,
            "runAsGroup": gid,
            "fsGroup": gid,
            "seccompProfile": {"type": "RuntimeDefault"},
        },
        **({"initContainers": [gate_container(settings, req)]} if settings.isolated else {}),
        "containers": [container],
        "volumes": [{"name": name, **source} for name, source in volumes.items()],
    }
    if settings.runtime_class:
        spec["runtimeClassName"] = settings.runtime_class
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": pod_name(req.session_id),
            "labels": labels(settings, req.session_id, req.profile, run_id=req.run_id, step_name=req.step_name),
        },
        "spec": spec,
    }
