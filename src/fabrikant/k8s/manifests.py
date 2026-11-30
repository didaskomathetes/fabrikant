"""The pod of one execution (a plain dict, no client types).

One container, ``sandbox``, only waits: the client process drives the execution over the Kubernetes API.
It streams the input in (bundle, stdin, helper files, then the environment into a memory-backed volume),
runs :data:`RUN_SCRIPT` over an exec stream whose stdout and stderr it forwards while the command runs,
copies the result bundle out and deletes the pod. The run script reads the environment and deletes it
before the sandbox entrypoint (ADR 0054) starts any untrusted code.

Meets the ``restricted`` Pod Security Standard: non-root, read-only root filesystem, no privilege
escalation, all capabilities dropped, ``RuntimeDefault`` seccomp, no ServiceAccount token, no service
links.
"""

from __future__ import annotations

import os
import re
from typing import Any

from .. import sandbox
from .request import PodRequest, pod_name, session_label
from .settings import K8sSettings

PREFIX = "fabrikant.dev/"
LABEL_INSTALLATION = f"{PREFIX}installation"
LABEL_COMPONENT = f"{PREFIX}component"  # selected by the NetworkPolicies of the chart
LABEL_SESSION = f"{PREFIX}session"
COMPONENT = "sandbox"

CONTAINER = "sandbox"
IN_DIR = os.path.dirname(sandbox.IN_BUNDLE)
SECRETS_DIR = "/secrets"
STDIN_FILE = f"{IN_DIR}/stdin"
ENV_FILE = f"{SECRETS_DIR}/env"
UNPRIVILEGED_ID = 10001  # as sandbox.UNPRIVILEGED_USER
SMALL_VOLUME = "256Mi"  # /tmp and HOME, as the Docker tmpfs sizes
IO_VOLUME = "1Gi"  # input bundle and result bundle (sandbox.MAX_BUNDLE_BYTES and below)
SECRETS_VOLUME_BYTES = 1024 * 1024  # memory-backed: the environment of one execution
RESOURCE_REQUESTS = {"cpu": "100m", "memory": "128Mi"}

# Keeps the pod alive until the client deletes it; ends at once on SIGTERM.
HOLD_SCRIPT = 'trap "exit 0" TERM; while :; do sleep 1; done'
# Exec'd by the client: $1 = sandbox entrypoint script, $2.. = its arguments (base ref, command). The
# environment file is sourced and deleted before any untrusted code runs.
RUN_SCRIPT = f"""\
set -u
entry="$1"; shift
set -a; . {ENV_FILE} || exit {sandbox.EX_EXCHANGE}; set +a
rm -f {ENV_FILE}
exec sh -c "$entry" fabrikant-sandbox "$@" <{STDIN_FILE}
"""
_DOCKER_SIZE_RE = re.compile(r"^(\d+)([kmgt])b?$", re.IGNORECASE)


def quantity(docker_size: str) -> str:
    """Docker size (``4g``, ``512m``) as a Kubernetes quantity (``4Gi``); other values unchanged."""
    m = _DOCKER_SIZE_RE.match(docker_size.strip())
    return f"{m.group(1)}{m.group(2).upper()}i" if m else docker_size.strip()


def labels(settings: K8sSettings, session_id: str | None = None) -> dict[str, str]:
    """Labels of execution pods; with ``session_id`` those of one execution."""
    out = {LABEL_INSTALLATION: settings.installation, LABEL_COMPONENT: COMPONENT}
    if session_id is not None:
        out[LABEL_SESSION] = session_label(session_id)
    return out


def selector(settings: K8sSettings, session_id: str | None = None) -> str:
    """Label selector of the installation's execution pods (of one session with ``session_id``)."""
    return ",".join(f"{k}={v}" for k, v in labels(settings, session_id).items())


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


def container_env(settings: K8sSettings) -> dict[str, str]:
    """Fixed, non-secret variables of the container (they win over the execution env, as in Docker)."""
    env = dict(sandbox.SANDBOX_ENV_OVERRIDES)
    if settings.proxy_url:
        for name, value in (
            ("HTTP_PROXY", settings.proxy_url),
            ("HTTPS_PROXY", settings.proxy_url),
            ("NO_PROXY", sandbox.NO_PROXY_HOSTS),
        ):
            env[name] = value
            env[name.lower()] = value
    return env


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
        "tmp": {"emptyDir": {"sizeLimit": SMALL_VOLUME}},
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
    container = {
        "name": CONTAINER,
        "image": req.image,
        "imagePullPolicy": settings.pull_policy,
        "command": ["sh", "-c", HOLD_SCRIPT],
        "workingDir": sandbox.WORK_DIR,
        "env": [{"name": k, "value": v} for k, v in container_env(settings).items()],
        "resources": {"requests": RESOURCE_REQUESTS, "limits": limits},
        "securityContext": {
            "allowPrivilegeEscalation": False,
            "readOnlyRootFilesystem": True,
            "capabilities": {"drop": ["ALL"]},
        },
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
        "containers": [container],
        "volumes": [{"name": name, **source} for name, source in volumes.items()],
    }
    if settings.runtime_class:
        spec["runtimeClassName"] = settings.runtime_class
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": pod_name(req.session_id), "labels": labels(settings, req.session_id)},
        "spec": spec,
    }
