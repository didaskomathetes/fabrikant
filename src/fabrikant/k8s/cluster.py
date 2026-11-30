"""Thin layer over the Kubernetes client: API construction, pod wait, exec with bounded output.

Everything read from a pod is untrusted and bounded *while* it is read, before it is held in memory
(the review of PR #136, finding F-3).
"""

from __future__ import annotations

import base64
import os
import time
from collections.abc import Callable, Iterator
from typing import IO, Any, cast

import yaml
from kubernetes import client, config, watch
from kubernetes.client.exceptions import ApiException
from kubernetes.stream import stream
from kubernetes.stream.ws_client import ERROR_CHANNEL, STDERR_CHANNEL, STDOUT_CHANNEL

from ..i18n import t
from .settings import K8sSettings

UPLOAD_CHUNK = 3 * 256 * 1024  # raw bytes per websocket frame; a multiple of 3 keeps base64 chunks joinable
READ_TIMEOUT_S = 1.0
WATCH_WINDOW_S = 30
API_TIMEOUT_S = 30  # one API request (not a watch or an exec stream)
STDERR_LIMIT = 64 * 1024  # what a helper exec (upload, read) may write to stderr
HTTP_GONE = 410
HTTP_NOT_FOUND = 404
_TERMINAL_WAITING = frozenset(
    {
        "ErrImagePull",
        "ErrImageNeverPull",
        "ImagePullBackOff",
        "InvalidImageName",
        "CreateContainerConfigError",
        "CreateContainerError",
    }
)
_SUCCESS = "Success"


class ClusterError(RuntimeError):
    """The cluster refused or failed an operation; the message is for the step log."""


def _api_error(operation: str, e: ApiException) -> ClusterError:
    return ClusterError(t("k8s.cluster.api_error", operation=operation, status=e.status, reason=e.reason))


def core_api(settings: K8sSettings, temp_dir: str) -> client.CoreV1Api:
    """API client: the kubeconfig context if one is set, in-cluster config inside a pod, else the current context.

    ``temp_dir`` receives the certificate files the client library writes for inline kubeconfig data
    (it keeps them until the process exits); callers pass a private directory they own. The global
    default configuration of the library is left untouched."""
    conf = client.Configuration()
    if not settings.context and os.environ.get("KUBERNETES_SERVICE_HOST"):
        config.load_incluster_config(client_configuration=conf)
    else:
        config.load_kube_config(
            context=settings.context or None, client_configuration=conf, persist_config=False, temp_file_path=temp_dir
        )
    return client.CoreV1Api(client.ApiClient(conf))


def waiting_failure(pod: Any) -> str | None:
    """Reason why a container of ``pod`` will never start (image or configuration), else ``None``."""
    statuses = (pod.status.init_container_statuses or []) + (pod.status.container_statuses or [])
    for st in statuses:
        waiting = st.state.waiting if st.state else None
        if waiting is not None and waiting.reason in _TERMINAL_WAITING:
            return f"{st.name}: {waiting.reason}: {waiting.message or ''}".strip()
    return None


def wait_pod(
    api: Any,
    namespace: str,
    name: str,
    decide: Callable[[Any], Any],
    timeout: float,
    clock: Callable[[], float] = time.monotonic,
) -> Any:
    """Watch pod ``name`` until ``decide(pod)`` returns something other than ``None``; returns that.

    Raises:
        ClusterError: the pod is gone, or ``timeout`` seconds passed."""
    deadline = clock() + timeout
    while True:
        pod = _read(api, namespace, name)
        if (result := decide(pod)) is not None:
            return result
        remaining = deadline - clock()
        if remaining <= 0:
            raise ClusterError(t("k8s.cluster.timeout", name=name, seconds=int(timeout)))
        for event_pod in _watch(api, namespace, name, pod.metadata.resource_version, remaining):
            if (result := decide(event_pod)) is not None:
                return result


def _read(api: Any, namespace: str, name: str) -> Any:
    try:
        return api.read_namespaced_pod(name, namespace, _request_timeout=API_TIMEOUT_S)
    except ApiException as e:
        raise _api_error("read pod", e) from e


def _watch(api: Any, namespace: str, name: str, version: str, remaining: float) -> Iterator[Any]:
    w = watch.Watch()
    try:
        for event in w.stream(
            api.list_namespaced_pod,
            namespace,
            field_selector=f"metadata.name={name}",
            resource_version=version,
            timeout_seconds=max(1, int(min(remaining, WATCH_WINDOW_S))),
        ):
            ev = cast(dict[str, Any], event)
            if ev["type"] == "DELETED":
                raise ClusterError(t("k8s.cluster.pod_gone", name=name))
            yield ev["object"]
    except ApiException as e:
        if e.status != HTTP_GONE:  # resource version too old: the caller re-reads the pod
            raise _api_error("watch pod", e) from e
    finally:
        w.stop()


def _exec(api: Any, namespace: str, name: str, container: str, command: list[str], *, stdin: bool) -> Any:
    """Open an exec stream with binary channels (the caller bounds what it reads)."""
    try:
        return stream(
            api.connect_get_namespaced_pod_exec,
            name,
            namespace,
            container=container,
            command=command,
            stdin=stdin,
            stdout=True,
            stderr=True,
            tty=False,
            binary=True,
            _preload_content=False,
        )
    except ApiException as e:
        raise _api_error("exec", e) from e


def exit_code(resp: Any) -> int:
    """Exit code of a finished exec from its status channel.

    Raises:
        ClusterError: the stream ended without a status (connection lost, container gone)."""
    raw = resp.read_channel(ERROR_CHANNEL)
    status = yaml.safe_load(raw.decode(errors="replace") if isinstance(raw, bytes) else raw) if raw else None
    if not isinstance(status, dict):
        raise ClusterError(t("k8s.cluster.exec_no_status"))
    if status.get("status") == _SUCCESS:
        return 0
    for cause in (status.get("details") or {}).get("causes") or []:
        if cause.get("reason") == "ExitCode":
            return int(cause.get("message", "1"))
    raise ClusterError(t("k8s.cluster.exec_failed", message=str(status.get("message", ""))[:500]))


def upload(api: Any, namespace: str, name: str, container: str, source: IO[bytes], size: int, then: str) -> None:
    """Stream ``size`` bytes of ``source`` into the container, where the shell command ``then`` reads them on stdin.

    The data travels base64-encoded and the receiving side reads exactly its length (``head -c``): the
    exec channel cannot signal the end of stdin on older clusters."""
    encoded_len = 4 * ((size + 2) // 3)
    script = f"head -c {encoded_len} | base64 -d | {then}"
    resp = _exec(api, namespace, name, container, ["sh", "-c", script], stdin=True)
    try:
        while chunk := source.read(UPLOAD_CHUNK):
            resp.write_stdin(base64.b64encode(chunk))
            resp.update(timeout=0)
        err = _drain(resp, STDERR_LIMIT, STDERR_CHANNEL)
        code = exit_code(resp)
    finally:
        resp.close()
    if code != 0:
        raise ClusterError(t("k8s.cluster.upload_failed", code=code, stderr=err.decode(errors="replace")[-500:]))


def read_file(api: Any, namespace: str, name: str, container: str, path: str, limit: int) -> bytes | None:
    """Content of ``path`` in the container (``None`` if it does not exist), at most ``limit`` bytes.

    Raises:
        ClusterError: the file is larger than ``limit`` (reading stops there), or the exec failed."""
    script = 'test -f "$1" || exit 3; base64 "$1"'
    resp = _exec(api, namespace, name, container, ["sh", "-c", script, "read", path], stdin=False)
    try:
        text = _drain(resp, 4 * (limit // 3 + 1) + limit // 32 + 64, STDOUT_CHANNEL)
        code = exit_code(resp)
    finally:
        resp.close()
    if code == 3:
        return None
    if code != 0:
        raise ClusterError(t("k8s.cluster.read_failed", path=path, code=code))
    data = base64.b64decode(text)
    if len(data) > limit:
        raise ClusterError(t("k8s.cluster.too_large", path=path, limit=limit))
    return data


def _drain(resp: Any, limit: int, channel: int) -> bytes:
    """Read one channel until the exec ends; abort as soon as more than ``limit`` bytes arrived."""
    buf = bytearray()
    while resp.is_open():
        resp.update(timeout=READ_TIMEOUT_S)
        for ch in (STDOUT_CHANNEL, STDERR_CHANNEL):
            data = resp.read_channel(ch) if resp.peek_channel(ch) else b""
            if ch == channel:
                buf += data  # the other channel is discarded
        if len(buf) > limit:
            raise ClusterError(t("k8s.cluster.too_large", path=f"channel {channel}", limit=limit))
    return bytes(buf)


def run(
    api: Any,
    namespace: str,
    name: str,
    container: str,
    command: list[str],
    sinks: dict[int, IO[bytes]],
    limit: int,
) -> int:
    """Run ``command`` in the container and forward stdout and stderr to ``sinks`` *as they arrive*.

    Returns the command's exit code. What was forwarded stays forwarded, also when the stream breaks.

    Raises:
        ClusterError: more than ``limit`` bytes of output (stdout and stderr together), or no exit status."""
    resp = _exec(api, namespace, name, container, command, stdin=False)
    total = 0
    try:
        while resp.is_open():
            resp.update(timeout=READ_TIMEOUT_S)
            for ch, sink in sinks.items():
                if not resp.peek_channel(ch):
                    continue
                data = resp.read_channel(ch)
                total += len(data)
                if total > limit:
                    raise ClusterError(t("k8s.cluster.too_large", path="output", limit=limit))
                sink.write(data)
                sink.flush()
        return exit_code(resp)
    finally:
        resp.close()


def delete_pod(api: Any, namespace: str, name: str) -> None:
    """Delete immediately; a pod that is already gone is fine."""
    try:
        api.delete_namespaced_pod(name, namespace, grace_period_seconds=0, _request_timeout=API_TIMEOUT_S)
    except ApiException as e:
        if e.status != HTTP_NOT_FOUND:
            raise _api_error("delete pod", e) from e


def delete_pods(api: Any, namespace: str, label_selector: str) -> int:
    """Delete every pod matching ``label_selector`` immediately; returns how many there were."""
    try:
        pods = api.list_namespaced_pod(namespace, label_selector=label_selector, _request_timeout=API_TIMEOUT_S).items
    except ApiException as e:
        raise _api_error("list pods", e) from e
    names = [pod.metadata.name for pod in pods if pod.metadata and pod.metadata.name]
    for name in names:
        delete_pod(api, namespace, name)
    return len(names)


def can_list_pods(api: Any, namespace: str) -> None:
    """Cheap reachability and permission check for ``diagnose()``.

    Raises:
        ClusterError: the API refused or failed the request."""
    try:
        api.list_namespaced_pod(namespace, limit=1, _request_timeout=API_TIMEOUT_S)
    except ApiException as e:
        raise _api_error("list pods", e) from e
