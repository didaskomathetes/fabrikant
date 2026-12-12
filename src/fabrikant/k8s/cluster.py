"""Thin layer over the Kubernetes client: API construction, pod wait, exec with bounded output.

Everything read from a pod is untrusted and bounded *while* it is read, before it is held in memory
(the review of PR #136, finding F-3). Exec streams are therefore read one websocket frame at a time
(:class:`ExecStream`), never through the client library's ``update()``/``read_channel()``: ``update()``
reads every frame that is already available before it returns, appends them to one buffer per channel
and (``capture_all``, which ``stream()`` of ``kubernetes`` 37 does not let a caller turn off) copies all
output once more. Under fast output a single call would then hold everything in memory and forward
nothing until the stream pauses.
"""

from __future__ import annotations

import base64
import os
import selectors
import ssl
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import IO, Any, cast

import yaml
from kubernetes import client, config, watch
from kubernetes.client.exceptions import ApiException
from kubernetes.stream import stream
from kubernetes.stream.ws_client import ERROR_CHANNEL, STDERR_CHANNEL, STDOUT_CHANNEL
from websocket import ABNF, WebSocketConnectionClosedException

from ..i18n import t
from .settings import K8sSettings

UPLOAD_CHUNK = 3 * 256 * 1024  # raw bytes per websocket frame; a multiple of 3 keeps base64 chunks joinable
POD_LOG_TAIL_LINES = 50  # pod log lines captured as diagnostics before the pod is deleted (ADR 0081)
# Bound for the captured pod log tail. Deliberately well below the 4000-char stderr
# tail the diagnostics ride in (`backends._oneshot.STDERR_TAIL_CHARS`): marker + status
# summary + log must fit the tail, or the OOM/restart summary is cut off with it (ADR 0081).
POD_LOG_MAX_CHARS = 1000
_STATE_MESSAGE_MAX_CHARS = 500  # bound per container-state message in the status summary
READ_TIMEOUT_S = 1.0
WATCH_WINDOW_S = 30
API_TIMEOUT_S = 30  # one API request (not a watch or an exec stream)
SOCKET_TIMEOUT_S = 60  # one blocking websocket operation (connect, send, the rest of a started frame)
TRANSFER_TIMEOUT_S = 15 * 60  # an upload or a copy-out as a whole (up to sandbox.MAX_BUNDLE_BYTES)
STDERR_LIMIT = 64 * 1024  # what a helper exec (upload, read) may write to stderr
STATUS_LIMIT = 64 * 1024  # the exec status document
HTTP_GONE = 410
HTTP_NOT_FOUND = 404
# Statuses of an API server that is (temporarily) not reachable; 0 = no HTTP response at all.
UNAVAILABLE_STATUSES = frozenset({0, 502, 503, 504})
_DATA_OPCODES = (ABNF.OPCODE_BINARY, ABNF.OPCODE_TEXT)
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


class ClusterUnavailable(ClusterError):
    """The API server could not be reached or the connection to it was lost (ADR 0075: ``transient``)."""


def _api_error(operation: str, e: ApiException) -> ClusterError:
    kind = ClusterUnavailable if e.status in UNAVAILABLE_STATUSES else ClusterError
    return kind(t("k8s.cluster.api_error", operation=operation, status=e.status, reason=e.reason))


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
    window = max(1, int(min(remaining, WATCH_WINDOW_S)))
    try:
        for event in w.stream(
            api.list_namespaced_pod,
            namespace,
            field_selector=f"metadata.name={name}",
            resource_version=version,
            timeout_seconds=window,
            _request_timeout=window + API_TIMEOUT_S,  # the server ends the watch; this bounds a silent one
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


def _exec(api: Any, namespace: str, name: str, container: str, command: list[str], *, stdin: bool) -> ExecStream:
    """Open an exec stream with binary channels (the caller bounds what it reads)."""
    try:
        resp = stream(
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
    return ExecStream(resp)


class ExecStream:
    """One exec stream, read one websocket frame at a time (module docstring).

    Wraps the client library's stream object (``WSClient``) but uses only its socket: :meth:`next` returns
    at most one frame of stdout or stderr, so the caller forwards or bounds every frame as it arrives and
    never holds more than one frame plus what it keeps itself. The exec status (channel 3) is collected,
    bounded, for :meth:`exit_code`."""

    def __init__(self, resp: Any) -> None:
        self._resp = resp
        self._status = bytearray()
        self._selector = selectors.DefaultSelector()
        self._selector.register(resp.sock.sock, selectors.EVENT_READ)
        self.open = True

    def write(self, data: bytes) -> None:
        """Send ``data`` to the command's stdin."""
        self._resp.write_stdin(data)

    def next(self, timeout: float) -> tuple[int, bytes] | None:
        """The next frame of stdout or stderr as ``(channel, data)``.

        ``None`` when no such frame arrived within ``timeout`` seconds (status and control frames count
        as none) or the stream has ended (then :attr:`open` is False)."""
        if not self.open or not self._ready(timeout):
            return None
        try:
            opcode, frame = self._resp.sock.recv_data_frame(True)
        except WebSocketConnectionClosedException:
            opcode, frame = ABNF.OPCODE_CLOSE, None
        if opcode == ABNF.OPCODE_CLOSE:
            self.open = False
            return None
        data = frame.data if frame is not None and opcode in _DATA_OPCODES else b""
        if isinstance(data, str):
            data = data.encode()
        if len(data) < 2:
            return None
        channel, payload = data[0], bytes(data[1:])
        if channel == ERROR_CHANNEL:
            if len(self._status) + len(payload) > STATUS_LIMIT:
                raise ClusterError(t("k8s.cluster.too_large", path="exec status", limit=STATUS_LIMIT))
            self._status += payload
            return None
        if channel in (STDOUT_CHANNEL, STDERR_CHANNEL):
            return channel, payload
        return None  # e.g. the v5 protocol's "channel closed" signal

    def _ready(self, timeout: float) -> bool:
        sock = self._resp.sock.sock
        # TLS decrypts whole records: frames already decrypted are invisible to select().
        if isinstance(sock, ssl.SSLSocket) and sock.pending():
            return True
        return bool(self._selector.select(timeout))

    def exit_code(self) -> int:
        """Exit code of the finished exec from its status.

        Raises:
            ClusterUnavailable: the stream ended without a status (connection lost).
            ClusterError: the exec itself failed (e.g. the container is gone)."""
        status = yaml.safe_load(self._status.decode(errors="replace")) if self._status else None
        if not isinstance(status, dict):
            raise ClusterUnavailable(t("k8s.cluster.exec_no_status"))
        if status.get("status") == _SUCCESS:
            return 0
        for cause in (status.get("details") or {}).get("causes") or []:
            if cause.get("reason") == "ExitCode":
                return int(cause.get("message", "1"))
        raise ClusterError(t("k8s.cluster.exec_failed", message=str(status.get("message", ""))[:500]))

    def close(self) -> None:
        self._selector.close()
        self._resp.close()


def _pump(
    resp: ExecStream, handle: Callable[[int, bytes], None], deadline: float | None, wait: float = READ_TIMEOUT_S
) -> None:
    """Hand every frame to ``handle`` until the stream ends (``wait=0``: only those already there).

    Raises:
        ClusterError: ``deadline`` (``time.monotonic``) passed."""
    while resp.open:
        if deadline is not None and time.monotonic() > deadline:
            raise ClusterError(t("k8s.cluster.transfer_timeout", seconds=TRANSFER_TIMEOUT_S))
        frame = resp.next(wait)
        if frame is not None:
            handle(*frame)
        elif wait == 0:
            return


class _Bounded:
    """Collects one channel of a helper exec, at most ``limit`` bytes; the other channel is dropped."""

    def __init__(self, channel: int, limit: int, what: str) -> None:
        self.channel, self.limit, self.what = channel, limit, what
        self.data = bytearray()

    def __call__(self, channel: int, data: bytes) -> None:
        if channel != self.channel:
            return
        if len(self.data) + len(data) > self.limit:
            raise ClusterError(t("k8s.cluster.too_large", path=self.what, limit=self.limit))
        self.data += data


def upload(api: Any, namespace: str, name: str, container: str, source: IO[bytes], size: int, then: str) -> None:
    """Stream ``size`` bytes of ``source`` into the container, where the shell command ``then`` reads them on stdin.

    The data travels base64-encoded and the receiving side reads exactly its length (``head -c``): the
    exec channel cannot signal the end of stdin on older clusters.

    Raises:
        ClusterError: the command failed, wrote too much to stderr, or the transfer took longer than
            :data:`TRANSFER_TIMEOUT_S`."""
    encoded_len = 4 * ((size + 2) // 3)
    script = f"head -c {encoded_len} | base64 -d | {then}"
    deadline = time.monotonic() + TRANSFER_TIMEOUT_S
    err = _Bounded(STDERR_CHANNEL, STDERR_LIMIT, "stderr")
    resp = _exec(api, namespace, name, container, ["sh", "-c", script], stdin=True)
    try:
        while chunk := source.read(UPLOAD_CHUNK):
            resp.write(base64.b64encode(chunk))
            _pump(resp, err, deadline, wait=0)
        _pump(resp, err, deadline)
        code = resp.exit_code()
    finally:
        resp.close()
    if code != 0:
        raise ClusterError(t("k8s.cluster.upload_failed", code=code, stderr=err.data.decode(errors="replace")[-500:]))


def read_file(api: Any, namespace: str, name: str, container: str, path: str, dest: Path, limit: int) -> bool:
    """Copy ``path`` in the container to the host file ``dest``, at most ``limit`` bytes; False if it does not exist.

    The content is written to disk frame by frame, never held in memory as a whole. ``dest`` appears only
    once the copy is complete (a partial copy is removed), so its existence means "a whole file came back".

    Raises:
        ClusterError: the file is larger than ``limit`` (reading stops there), the exec failed, or the
            copy took longer than :data:`TRANSFER_TIMEOUT_S`."""
    script = 'test -f "$1" || exit 3; exec cat "$1"'
    deadline = time.monotonic() + TRANSFER_TIMEOUT_S
    part = dest.with_name(dest.name + ".part")
    err = _Bounded(STDERR_CHANNEL, STDERR_LIMIT, "stderr")
    written = 0
    resp = _exec(api, namespace, name, container, ["sh", "-c", script, "read", path], stdin=False)
    try:
        with part.open("xb") as f:

            def handle(channel: int, data: bytes) -> None:
                nonlocal written
                if channel != STDOUT_CHANNEL:
                    err(channel, data)
                    return
                written += len(data)
                if written > limit:
                    raise ClusterError(t("k8s.cluster.too_large", path=path, limit=limit))
                f.write(data)

            _pump(resp, handle, deadline)
        code = resp.exit_code()
    except BaseException:
        part.unlink(missing_ok=True)
        raise
    finally:
        resp.close()
    if code != 0:
        part.unlink(missing_ok=True)
        if code == 3:
            return False
        raise ClusterError(t("k8s.cluster.read_failed", path=path, code=code))
    os.replace(part, dest)
    return True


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

    Every frame is written and flushed before the next one is read; the output bound is checked per
    frame. Returns the command's exit code. What was forwarded stays forwarded, also when the stream breaks.

    Raises:
        ClusterError: more than ``limit`` bytes of output (stdout and stderr together), or no exit status."""
    total = 0

    def forward(channel: int, data: bytes) -> None:
        nonlocal total
        sink = sinks.get(channel)
        if sink is None:
            return
        total += len(data)
        if total > limit:
            raise ClusterError(t("k8s.cluster.too_large", path="output", limit=limit))
        sink.write(data)
        sink.flush()

    resp = _exec(api, namespace, name, container, command, stdin=False)
    try:
        _pump(resp, forward, deadline=None)
        return resp.exit_code()
    finally:
        resp.close()


def create_pod(api: Any, namespace: str, manifest: dict[str, Any]) -> None:
    """Create a pod from ``manifest``.

    Raises:
        ClusterError: the API refused it (``ClusterUnavailable``: the API server is not reachable)."""
    try:
        api.create_namespaced_pod(namespace, manifest, _request_timeout=API_TIMEOUT_S)
    except ApiException as e:
        raise _api_error("create pod", e) from e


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


def read_configmap(api: Any, namespace: str, name: str) -> dict[str, str]:
    """The data of ConfigMap ``name`` (empty when it has none).

    Raises:
        ClusterError: the API refused or failed the request (also: the ConfigMap does not exist)."""
    try:
        cm = api.read_namespaced_config_map(name, namespace, _request_timeout=API_TIMEOUT_S)
    except ApiException as e:
        raise _api_error("read configmap", e) from e
    return dict(cm.data or {})


def _state_text(part: Any) -> str:
    """One container state (`running`/`waiting`/`terminated`) as `reason=… exitCode=… message=…`."""
    fields = []
    if reason := getattr(part, "reason", None):
        fields.append(f"reason={reason}")
    if (exit_code := getattr(part, "exit_code", None)) is not None:
        fields.append(f"exitCode={exit_code}")
    if message := getattr(part, "message", None):
        fields.append(f"message={str(message)[:_STATE_MESSAGE_MAX_CHARS]}")
    return " ".join(fields)


def pod_status_summary(pod: Any) -> str:
    """Bounded status summary of a pod for the run log (ADR 0081): phase plus, per container,
    restart count and state/lastState — the terminated reason names an `OOMKilled` container,
    `lastState` a restarted one. Duck-typed like :func:`waiting_failure`."""
    status = getattr(pod, "status", None)
    lines = [f"phase={getattr(status, 'phase', '?')}"]
    if reason := getattr(status, "reason", None):
        lines[0] += f" reason={reason}"
    for st in (getattr(status, "init_container_statuses", None) or []) + (
        getattr(status, "container_statuses", None) or []
    ):
        parts = [f"restartCount={getattr(st, 'restart_count', 0) or 0}"]
        state = getattr(st, "state", None)
        for kind in ("terminated", "waiting", "running"):
            if part := getattr(state, kind, None):
                parts.append(f"state.{kind} {_state_text(part)}".strip())
        last = getattr(st, "last_state", None)
        for kind in ("terminated", "waiting"):
            if part := getattr(last, kind, None):
                parts.append(f"lastState.{kind} {_state_text(part)}".strip())
        lines.append(f"{getattr(st, 'name', '?')}: " + "; ".join(parts))
    return "\n".join(lines)


def pod_log_tail(api: Any, namespace: str, name: str, container: str) -> str:
    """The last :data:`POD_LOG_TAIL_LINES` lines of a pod's container log, capped to
    :data:`POD_LOG_MAX_CHARS` characters (ADR 0081).

    Raises:
        ClusterError: the API refused or failed the read (also: no `pods/log` permission)."""
    try:
        log = api.read_namespaced_pod_log(
            name,
            namespace,
            container=container,
            tail_lines=POD_LOG_TAIL_LINES,
            _request_timeout=API_TIMEOUT_S,
        )
    except ApiException as e:
        raise _api_error("read pod log", e) from e
    text = log.decode(errors="replace") if isinstance(log, bytes) else str(log or "")
    return text[-POD_LOG_MAX_CHARS:]


def pod_diagnostics(api: Any, namespace: str, name: str, container: str) -> str:
    """Status summary + log tail of a pod, captured before it is deleted (ADR 0081).

    Best effort by design: every part degrades to an `… unavailable: …` line instead of
    raising, so diagnostics never fail or mask the step/failure they diagnose."""
    try:
        summary = pod_status_summary(_read(api, namespace, name))
    except Exception as e:  # noqa: BLE001 - best effort, see docstring
        summary = f"pod status unavailable: {e}"
    try:
        log = pod_log_tail(api, namespace, name, container)
        log_text = f"pod log ({container}):\n{log}" if log else f"pod log ({container}): (empty)"
    except Exception as e:  # noqa: BLE001 - best effort, see docstring
        log_text = f"pod log unavailable: {e}"
    return f"{name}:\n{summary}\n{log_text}"


def can_list_pods(api: Any, namespace: str) -> None:
    """Cheap reachability and permission check for ``diagnose()``.

    Raises:
        ClusterError: the API refused or failed the request."""
    try:
        api.list_namespaced_pod(namespace, limit=1, _request_timeout=API_TIMEOUT_S)
    except ApiException as e:
        raise _api_error("list pods", e) from e
