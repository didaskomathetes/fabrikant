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
from typing import Any

from .. import egress, sandbox
from . import netcheck
from .request import PodRequest, pod_name, session_label
from .settings import PROFILE_CHAT, K8sSettings, proxy_address

PREFIX = "fabrikant.dev/"
LABEL_INSTALLATION = f"{PREFIX}installation"
LABEL_COMPONENT = f"{PREFIX}component"  # selected by the NetworkPolicies of the chart
LABEL_SESSION = f"{PREFIX}session"
COMPONENT = "sandbox"
#: Chat execution pods (ADR 0078 "Chat copilot"): their own NetworkPolicy, only the chat egress proxy.
CHAT_COMPONENT = "chat-sandbox"
COMPONENTS = (COMPONENT, CHAT_COMPONENT)

CONTAINER = "sandbox"
GATE = "isolation-gate"
GATE_RESOURCES = {"requests": {"cpu": "10m", "memory": "32Mi"}, "limits": {"cpu": "200m", "memory": "64Mi"}}
IN_DIR = os.path.dirname(sandbox.IN_BUNDLE)
SECRETS_DIR = "/secrets"
STDIN_FILE = f"{IN_DIR}/stdin"
CLAIM_FILE = f"{IN_DIR}/.claimed"  # created by the client's first upload
CLAIM_TIMEOUT_S = 120  # from the container's start; the client uploads as soon as it sees it running
ENV_FILE = f"{SECRETS_DIR}/env"
UNPRIVILEGED_ID = 10001  # as sandbox.UNPRIVILEGED_USER
SMALL_VOLUME = "256Mi"  # /tmp and HOME, as the Docker tmpfs sizes
IO_VOLUME = "1Gi"  # input bundle and result bundle (sandbox.MAX_BUNDLE_BYTES and below)
SECRETS_VOLUME_BYTES = 1024 * 1024  # memory-backed: the environment of one execution
RESOURCE_REQUESTS = {"cpu": "100m", "memory": "128Mi"}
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
sh -c "$entry" fabrikant-sandbox "$@" <{STDIN_FILE}
code=$?
{KILL_LEFTOVERS}
exit $code
"""
_DOCKER_SIZE_RE = re.compile(r"^(\d+)([kmgt])b?$", re.IGNORECASE)


def quantity(docker_size: str) -> str:
    """Docker size (``4g``, ``512m``) as a Kubernetes quantity (``4Gi``); other values unchanged."""
    m = _DOCKER_SIZE_RE.match(docker_size.strip())
    return f"{m.group(1)}{m.group(2).upper()}i" if m else docker_size.strip()


def component(profile: str) -> str:
    """The component label of an execution of egress ``profile``."""
    return CHAT_COMPONENT if profile == PROFILE_CHAT else COMPONENT


def labels(settings: K8sSettings, session_id: str | None = None, profile: str = "") -> dict[str, str]:
    """Labels of execution pods; with ``session_id`` those of one execution."""
    out = {LABEL_INSTALLATION: settings.installation, LABEL_COMPONENT: component(profile)}
    if session_id is not None:
        out[LABEL_SESSION] = session_label(session_id)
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
        for name, value in (
            ("HTTP_PROXY", proxy_url),
            ("HTTPS_PROXY", proxy_url),
            ("NO_PROXY", sandbox.NO_PROXY_HOSTS),
        ):
            env[name] = value
            env[name.lower()] = value
    return env


# ConfigMap names are DNS-1123 subdomains (lowercase alphanumerics, '-', '.'), but an installation is a label
# value and may carry '_' and uppercase (K8sSettings._LABEL_VALUE_RE, the server chart's schema) — so the raw
# installation is not a valid ConfigMap name. The chart helper `steps.allowlistConfigMap` applies the SAME
# normalization (lowercase, every run outside [a-z0-9] → '-', then '-' + a short hash of the raw installation),
# so chart and server compute one name.
_CONFIGMAP_SLUG_RE = re.compile(r"[^a-z0-9]+")
#: Length of the hash suffix that keeps installations differing only in case/punctuation apart
#: (issue review round 3: `Prod`/`prod`, `a_b`/`a.b` would otherwise render the same ConfigMap).
_CONFIGMAP_HASH_LEN = 8


def _configmap_slug(installation: str) -> str:
    """installation → the DNS-1123-safe component of the allowlist ConfigMap name: lowercase, every run of
    characters outside ``[a-z0-9]`` becomes a single ``-``, then ``-`` + the first
    :data:`_CONFIGMAP_HASH_LEN` hex digits of the SHA-256 of the raw installation. An installation is
    validated to start and end with an alphanumeric (:data:`settings._LABEL_VALUE_RE`), so the slug never
    starts or ends with a dash and is never empty. Mirrored by the chart's ``steps.allowlistConfigMap``.

    The hash is what makes distinct installations stay distinct: the normalization alone is case- and
    punctuation-insensitive, so ``Prod``/``prod`` or ``a_b``/``a.b`` would otherwise resolve to the same
    ConfigMap (one egress allowlist shared by two installations, or `AlreadyExists` on the second Helm
    release)."""
    digest = hashlib.sha256(installation.encode("utf-8")).hexdigest()[:_CONFIGMAP_HASH_LEN]
    return f"{_CONFIGMAP_SLUG_RE.sub('-', installation.lower())}-{digest}"


def allowlist_configmap(settings: K8sSettings) -> str:
    """Name of the ConfigMap that holds the installation's single egress allowlist value
    (``deploy/helm/fabrikant-steps``, ``steps.allowlistConfigMap``): the chart renders
    ``egressProxy.allowlist`` into it once, and the proxy's init container and the execution pods read it
    from there — the worker's check and the proxy filter cannot disagree about the value. The installation is
    normalized to a valid DNS-1123 name plus a short hash of the installation (:func:`_configmap_slug`), so
    distinct installations cannot share one ConfigMap."""
    return f"{_configmap_slug(settings.installation)}-egress-allowlist"


def allowlist_env(settings: K8sSettings, profile: str = "") -> dict[str, Any] | None:
    """The container env entry that reads the single egress allowlist value from the steps chart's ConfigMap
    (:func:`allowlist_configmap`), or ``None`` for the chat profile: the chat proxy has its own list
    (``FABRIKANT_CHAT_EGRESS_ALLOWLIST``) and ignores this one (ADR 0078). Optional: a steps chart without
    the ConfigMap leaves the variable unset — the built-in allowlist, as that chart's proxy then renders."""
    if profile == PROFILE_CHAT:
        return None
    return {
        "name": egress.ALLOWLIST_VAR,
        "valueFrom": {
            "configMapKeyRef": {
                "name": allowlist_configmap(settings),
                "key": egress.ALLOWLIST_VAR,
                "optional": True,
            }
        },
    }


def fixed_env_names(settings: K8sSettings, profile: str = "") -> frozenset[str]:
    """Names the container env fixes for ``profile``: the fixed variables (:func:`container_env`) plus the
    single egress allowlist value when the profile's pod reads it from the ConfigMap (:func:`allowlist_env`).
    The client strips the execution env of these names, so neither a step's ``env:`` nor
    ``FABRIKANT_AGENT_ENV_EXTRA`` can overwrite the values the pod runs with (as in Docker)."""
    names = set(container_env(settings, profile))
    if entry := allowlist_env(settings, profile):
        names.add(entry["name"])
    return frozenset(names)


def gate_container(settings: K8sSettings, req: PodRequest | None = None) -> dict[str, Any]:
    """Init container that fails the pod unless network isolation is in force (``settings.isolated``).

    A chat pod's gate also proves that the step proxy is unreachable and the MCP endpoint reachable through the
    chat proxy."""
    profile = req.profile if req else ""
    host, port = proxy_address(settings.profile_proxy(profile))
    env = [{"name": netcheck.PROXY_ENV, "value": f"{host}:{port}"}]
    if profile == PROFILE_CHAT:
        step_host, step_port = proxy_address(settings.proxy_url)
        env.append({"name": netcheck.UNREACHABLE_ENV, "value": f"{step_host}:{step_port}"})
        if req and req.mcp_url:
            env.append({"name": netcheck.MCP_ENV, "value": req.mcp_url})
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
        "tmp": "/tmp",  # nosec B108 - emptyDir inside the pod
        **helpers,
    }
    limits = {"memory": quantity(req.memory or sandbox.DEFAULT_MEMORY), "cpu": req.cpus or sandbox.DEFAULT_CPUS}
    env: list[dict[str, Any]] = [{"name": k, "value": v} for k, v in container_env(settings, req.profile).items()]
    if entry := allowlist_env(settings, req.profile):
        # The single egress allowlist value (allowlist_env): the worker's env, the proxy filter and the
        # proxy init container all read the one value, so a host added there works in the check and in
        # the proxy.
        env.append(entry)
    container: dict[str, Any] = {
        "name": CONTAINER,
        "image": req.image,
        "imagePullPolicy": settings.pull_policy,
        "command": ["sh", "-c", HOLD_SCRIPT],
        "workingDir": sandbox.WORK_DIR,
        "env": env,
        "resources": {"requests": RESOURCE_REQUESTS, "limits": limits},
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
        "metadata": {"name": pod_name(req.session_id), "labels": labels(settings, req.session_id, req.profile)},
        "spec": spec,
    }
