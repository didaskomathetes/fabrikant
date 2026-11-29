"""Manifests of the run Job and the sandbox pods (plain dicts, no client types).

Both meet the ``restricted`` Pod Security Standard: non-root, read-only root filesystem, no
privilege escalation, all capabilities dropped, ``RuntimeDefault`` seccomp, no ServiceAccount token.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import urllib.parse
from typing import Any

from ..launcher.request import RunRequest
from ..remote.paths import IO_DIR_ENV
from ..remote.worker import INPUT_TIMEOUT_ENV, INTERVAL_ENV, RETENTION_ENV
from ..sandbox import ENABLE_VAR, NO_PROXY_HOSTS, PROXY_URL_VAR, RELAY_RUNTIME, RUNTIME_VAR
from . import netcheck
from .netcheck import PROXY_ENV
from .settings import RunnerSettings

PREFIX = "fabrikant.dev/"
LABEL_INSTALLATION = f"{PREFIX}installation"
LABEL_COMPONENT = f"{PREFIX}component"  # selected by the NetworkPolicies of the chart
LABEL_RUN = f"{PREFIX}run"
ANNOTATION_REQUEST = f"{PREFIX}request"
ANNOTATION_CANCEL = f"{PREFIX}cancel-requested"
WORKER_COMPONENT = "run-worker"
SANDBOX_COMPONENT = "sandbox"
WORKER_CONTAINER = "worker"
SANDBOX_CONTAINER = "sandbox"
WORKER_HOME = "/data"
IO_DIR = "/io"
TMP_DIR = "/tmp"  # nosec B108 - emptyDir of the run pod
# The sandbox pod's main process: wait for the uploaded files, run, keep the results readable.
SANDBOX_SCRIPT = """\
set -u
while [ ! -e "$1/start" ]; do sleep 0.2; done
cd "$2"
rc=0
sh "$1/cmd.sh" <"$1/stdin" >"$1/stdout" 2>"$1/stderr" || rc=$?
echo "$rc" >"$1/exit.tmp" && mv "$1/exit.tmp" "$1/exit"
exec sleep "$3"
"""
_TRIGGER_CAP = 256


def run_hash(settings: RunnerSettings, run_id: str) -> str:
    """Label-safe identifier of a run within an installation."""
    return hashlib.sha256(f"{settings.installation}/{run_id}".encode()).hexdigest()[:32]


def job_name(settings: RunnerSettings, run_id: str) -> str:
    """Deterministic Job name: a second dispatch of the same run finds the first."""
    return f"fab-run-{run_hash(settings, run_id)[:20]}"


def request_annotation(request: RunRequest) -> str:
    """What a restarted server needs to supervise the run again (no note, no free-form variables)."""
    kept = RunRequest(
        request.project,
        request.loop,
        trigger=request.trigger[:_TRIGGER_CAP],
        run_id=request.run_id,
        initial_vars=request.dedupe_vars() or None,
        actor=request.actor,
        attempt=request.attempt,
        retry_of=request.retry_of,
        chain_key=request.chain_key,
    )
    return json.dumps(kept.to_dict())


def labels(settings: RunnerSettings, component: str, run_id: str) -> dict[str, str]:
    return {
        LABEL_INSTALLATION: settings.installation,
        LABEL_COMPONENT: component,
        LABEL_RUN: run_hash(settings, run_id),
    }


def _env(values: dict[str, str]) -> list[dict[str, str]]:
    return [{"name": k, "value": v} for k, v in values.items()]


def _ip_literal(url: str) -> bool:
    try:
        ipaddress.ip_address(urllib.parse.urlsplit(url).hostname or "")
    except ValueError:
        return False
    return True


def _hardened(settings: RunnerSettings) -> dict[str, Any]:
    return {
        "imagePullPolicy": settings.image_pull_policy,
        "securityContext": {
            "allowPrivilegeEscalation": False,
            "readOnlyRootFilesystem": True,
            "capabilities": {"drop": ["ALL"]},
        },
    }


def _isolation_gate(settings: RunnerSettings, proxy_url: str) -> dict[str, Any]:
    """Init container that holds the pod until its NetworkPolicies are in force."""
    url = urllib.parse.urlsplit(proxy_url)
    env = {PROXY_ENV: f"{url.hostname}:{url.port}"} if url.hostname and url.port else {}
    return {
        "name": "isolation-gate",
        "image": settings.worker_image,
        "command": [*netcheck.COMMAND, netcheck.GATE_FLAG],
        "env": _env(env),
        "resources": {"requests": {"cpu": "10m", "memory": "32Mi"}, "limits": {"memory": "128Mi"}},
        **_hardened(settings),
    }


def _pod_spec(settings: RunnerSettings, proxy_url: str, container: dict, volumes: dict[str, str]) -> dict[str, Any]:
    """Pod spec around one hardened container; ``volumes`` is ``{name: mount path}`` of emptyDirs."""
    container = {
        **container,
        **_hardened(settings),
        "volumeMounts": [{"name": name, "mountPath": path} for name, path in volumes.items()],
    }
    spec: dict[str, Any] = {
        "restartPolicy": "Never",
        "automountServiceAccountToken": False,
        "enableServiceLinks": False,
        "securityContext": {
            "runAsNonRoot": True,
            "runAsUser": settings.run_as_user,
            "runAsGroup": settings.run_as_group,
            "fsGroup": settings.run_as_group,
            "seccompProfile": {"type": "RuntimeDefault"},
        },
        "containers": [container],
        "volumes": [{"name": name, "emptyDir": {"sizeLimit": settings.data_size_limit}} for name in volumes],
    }
    if settings.require_isolation:
        spec["initContainers"] = [_isolation_gate(settings, proxy_url)]
    if settings.service_account:
        spec["serviceAccountName"] = settings.service_account
    if settings.runtime_class_name:
        spec["runtimeClassName"] = settings.runtime_class_name
    if settings.node_selector:
        spec["nodeSelector"] = dict(settings.node_selector)
    if settings.tolerations:
        spec["tolerations"] = [dict(t) for t in settings.tolerations]
    if settings.image_pull_secrets:
        spec["imagePullSecrets"] = [{"name": n} for n in settings.image_pull_secrets]
    if _ip_literal(proxy_url):
        # The proxy is addressed by IP and resolves names itself: the pod needs no DNS at all.
        spec["dnsPolicy"] = "None"
        spec["dnsConfig"] = {"nameservers": ["127.0.0.1"]}
    return spec


def worker_env(settings: RunnerSettings, proxy_url: str) -> dict[str, str]:
    """Environment of the run pod (without the Secret). The runner's own values win over ``env``."""
    managed = {
        "FABRIKANT_HOME": WORKER_HOME,
        "HOME": WORKER_HOME,
        "FABRIKANT_RUN_STORE": "json",  # the pod's own throw-away store; the server imports it
        "FABRIKANT_NO_ENV_FILE": "1",
        "FABRIKANT_WORKTREES": f"{WORKER_HOME}/worktrees",
        IO_DIR_ENV: IO_DIR,
        ENABLE_VAR: "1",
        RUNTIME_VAR: RELAY_RUNTIME,
        INPUT_TIMEOUT_ENV: str(settings.startup_timeout_seconds),
        RETENTION_ENV: str(settings.result_retention_seconds),
        INTERVAL_ENV: str(settings.poll_interval_seconds),
    }
    if proxy_url:
        managed[PROXY_URL_VAR] = proxy_url
        for name, value in (("HTTP_PROXY", proxy_url), ("HTTPS_PROXY", proxy_url), ("NO_PROXY", NO_PROXY_HOSTS)):
            managed[name] = managed[name.lower()] = value
    return {**{str(k): str(v) for k, v in settings.env.items()}, **managed}


def worker_job(settings: RunnerSettings, request: RunRequest, proxy_url: str) -> dict[str, Any]:
    """One Job per run; Kubernetes never retries it (the retry policy is the server's, ADR 0036)."""
    container: dict[str, Any] = {
        "name": WORKER_CONTAINER,
        "image": settings.worker_image,
        "command": ["python", "-m", "fabrikant.remote.worker"],
        "workingDir": WORKER_HOME,
        "env": _env(worker_env(settings, proxy_url)),
        "resources": dict(settings.worker_resources),
    }
    if settings.existing_secret:
        container["envFrom"] = [{"secretRef": {"name": settings.existing_secret}}]
    pod = _pod_spec(settings, proxy_url, container, {"data": WORKER_HOME, "tmp": TMP_DIR, "io": IO_DIR})
    pod["terminationGracePeriodSeconds"] = 5
    metadata = labels(settings, WORKER_COMPONENT, request.run_id)
    deadline = settings.startup_timeout_seconds + settings.run_timeout_seconds + settings.result_retention_seconds
    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {
            "name": job_name(settings, request.run_id),
            "labels": metadata,
            "annotations": {ANNOTATION_REQUEST: request_annotation(request)},
        },
        "spec": {
            "backoffLimit": 0,
            "activeDeadlineSeconds": int(deadline),
            "ttlSecondsAfterFinished": int(settings.result_retention_seconds),
            "template": {"metadata": {"labels": metadata}, "spec": pod},
        },
    }


def sandbox_pod(
    settings: RunnerSettings,
    name: str,
    run_id: str,
    owner: tuple[str, str],
    proxy_url: str,
    io_dir: str,
    work_dir: str,
    mounts: dict[str, str],
) -> dict[str, Any]:
    """A pod for one sandboxed command; ``owner`` is (name, uid) of the run's Job (garbage collection)."""
    ttl = int(settings.run_timeout_seconds)
    container = {
        "name": SANDBOX_CONTAINER,
        "image": settings.sandbox_image,
        "command": ["sh", "-c", SANDBOX_SCRIPT, "fabrikant-sandbox-pod", io_dir, work_dir, str(ttl)],
        "resources": dict(settings.sandbox_resources),
    }
    spec = _pod_spec(settings, proxy_url, container, mounts)
    spec["activeDeadlineSeconds"] = ttl
    spec["terminationGracePeriodSeconds"] = 1
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": name,
            "labels": labels(settings, SANDBOX_COMPONENT, run_id),
            "ownerReferences": [{"apiVersion": "batch/v1", "kind": "Job", "name": owner[0], "uid": owner[1]}],
        },
        "spec": spec,
    }
