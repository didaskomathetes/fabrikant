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
import logging
import os
import selectors
import ssl
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any, cast

import yaml
from kubernetes import client, config, watch
from kubernetes.client.exceptions import ApiException
from kubernetes.stream import stream, ws_client
from kubernetes.stream.ws_client import ERROR_CHANNEL, STDERR_CHANNEL, STDOUT_CHANNEL
from urllib3.exceptions import MaxRetryError, NewConnectionError
from urllib3.exceptions import TimeoutError as Urllib3TimeoutError
from websocket import ABNF, WebSocket, WebSocketConnectionClosedException

from ..i18n import t
from ..step_progress import parse_cpu_stat
from ..step_resources import parse_memory_peak
from .manifests import CONTAINER
from .settings import K8sSettings

log = logging.getLogger(__name__)

UPLOAD_CHUNK = 3 * 256 * 1024  # raw bytes per websocket frame; a multiple of 3 keeps base64 chunks joinable
_STATE_MESSAGE_MAX_CHARS = 500  # bound per container-state message in the status summary
READ_TIMEOUT_S = 1.0
WATCH_WINDOW_S = 30
METRICS_TIMEOUT_S = 5  # one usage sample; a hanging metrics API must not pile up
API_TIMEOUT_S = 30  # one API request (not a watch or an exec stream)
DIAGNOSE_CONNECT_TIMEOUT_S = 5.0  # server start: fail before the startup probe gives up
DIAGNOSE_READ_TIMEOUT_S = 5.0
DIAGNOSTICS_TIMEOUT_S = 5  # best-effort status read during a failure's teardown, which it must not delay
_CGROUP_MEMORY_EVENTS = "/sys/fs/cgroup/memory.events"  # cgroup v2 counters; oom_kill names a CLI-only OOM kill
_CGROUP_CPU_STAT = "/sys/fs/cgroup/cpu.stat"  # cgroup v2 CPU counters; usage_usec is cumulative
_CGROUP_MEMORY_PEAK = "/sys/fs/cgroup/memory.peak"  # cgroup v2 memory high-water mark
_MEMORY_EVENTS_LIMIT = 4096  # bound of the cgroup memory.events file read
_CGROUP_FILE_LIMIT = 4096  # bound of a cgroup usage file read
_CGROUP_READ_TIMEOUT_S = 2.0  # one cgroup usage sample may not delay the execution
SOCKET_TIMEOUT_S = 60  # one blocking websocket operation (connect, send, the rest of a started frame)
_EXEC_CONNECT_TIMEOUT_S = threading.local()  # per-thread connect timeout for diagnostics execs
_WS_CLASS_LOCK = threading.Lock()
TRANSFER_TIMEOUT_S = 15 * 60  # an upload or a copy-out as a whole (up to sandbox.MAX_BUNDLE_BYTES)
STDERR_LIMIT = 64 * 1024  # what a helper exec (upload, read) may write to stderr
STATUS_LIMIT = 64 * 1024  # the exec status document
HTTP_GONE = 410
HTTP_NOT_FOUND = 404
HTTP_FORBIDDEN = 403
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
_STATE_KINDS = ("terminated", "waiting", "running")  # summary order of a container's `state`
_LAST_STATE_KINDS = ("terminated", "waiting")  # what a restarted container's `lastState` can hold
_UNKNOWN = "?"  # phase/name of a pod status that lacks them
_SUCCESS = "Success"
_MISSING_FILE_EXIT = 3  # exit code of the copy-out script when the file does not exist
POD_ENDED_PHASES = ("Failed", "Succeeded")


class ClusterError(RuntimeError):
    """The cluster refused or failed an operation; the message is for the step log."""


class ClusterUnavailable(ClusterError):
    """The API server could not be reached or the connection to it was lost (ADR 0075: ``transient``)."""


class ClusterExecLost(ClusterUnavailable):
    """The execution pod or its exec session went away before delivering a result (ADR 0075: ``transient``)."""


class ClusterNotFound(ClusterError):
    """The requested cluster object does not exist; it was deleted or never created."""


def is_unreachable(error: BaseException) -> bool:
    """Whether ``error`` means the API server could not be reached (connection, timeout, unavailable status).

    The transport errors of ``urllib3`` and the client library are chained and wrapped differently per
    failure (``MaxRetryError.reason``, ``__cause__``), so the whole chain is inspected."""
    seen: set[int] = set()
    pending: list[BaseException] = [error]
    kinds = (TimeoutError, ConnectionError, Urllib3TimeoutError, MaxRetryError, NewConnectionError, ClusterUnavailable)
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, kinds):
            return True
        for nxt in (current.__cause__, current.__context__, getattr(current, "reason", None)):
            if isinstance(nxt, BaseException):
                pending.append(nxt)
    return False


def _api_error(operation: str, e: ApiException) -> ClusterError:
    if e.status in UNAVAILABLE_STATUSES:
        kind: type[ClusterError] = ClusterUnavailable
    elif e.status == HTTP_NOT_FOUND:
        kind = ClusterNotFound
    elif operation == "exec" and (e.status or 0) >= 500:
        kind = ClusterExecLost  # containerd/exec-setup internal error, e.g. a gone task
    else:
        kind = ClusterError
    return kind(t("k8s.cluster.api_error", operation=operation, status=e.status, reason=e.reason))


def cluster_client(settings: K8sSettings, temp_dir: str) -> Cluster:
    """Client for ``settings.namespace``: the kubeconfig context if one is set, in-cluster config inside a pod,
    else the current context.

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
    api_client = client.ApiClient(conf)
    return Cluster(
        client.CoreV1Api(api_client),
        settings.namespace,
        client.BatchV1Api(api_client),
        endpoint=str(getattr(conf, "host", "") or ""),
    )


def _api_endpoint(api: Any) -> str:
    """The API server URL configured on a raw ``CoreV1Api`` (empty when a fake has none)."""
    api_client = getattr(api, "api_client", None)
    conf = getattr(api_client, "configuration", None)
    return str(getattr(conf, "host", "") or "")


@dataclass(frozen=True)
class StateDetail:
    """One container state (`running`/`waiting`/`terminated`): the fields the adapter reads."""

    reason: str | None = None
    exit_code: int | None = None
    message: str | None = None

    def text(self) -> str:
        """`reason=… exitCode=… message=…` (each field only when set; message bounded)."""
        fields = []
        if self.reason:
            fields.append(f"reason={self.reason}")
        if self.exit_code is not None:
            fields.append(f"exitCode={self.exit_code}")
        if self.message:
            fields.append(f"message={self.message[:_STATE_MESSAGE_MAX_CHARS]}")
        return " ".join(fields)


@dataclass(frozen=True)
class ContainerStateView:
    """A container's `state` or `lastState`: at most one kind is set by the API server."""

    terminated: StateDetail | None = None
    waiting: StateDetail | None = None
    running: StateDetail | None = None

    def parts(self, kinds: tuple[str, ...]) -> list[tuple[str, StateDetail]]:
        """The set states among ``kinds``, in that order."""
        return [(kind, part) for kind in kinds if (part := getattr(self, kind)) is not None]


@dataclass(frozen=True)
class ContainerStatusView:
    """One init or regular container status of a pod."""

    name: str
    init: bool
    restart_count: int = 0
    state: ContainerStateView = ContainerStateView()
    last_state: ContainerStateView = ContainerStateView()


@dataclass(frozen=True)
class PodStatusView:
    """The parsed status of a pod; ``containers`` lists init containers first, then regular ones.

    ``phase`` is ``"?"`` when the pod has no status at all."""

    phase: str | None = _UNKNOWN
    reason: str | None = None
    message: str | None = None
    containers: tuple[ContainerStatusView, ...] = ()

    def waiting_failure(self) -> str | None:
        """Reason why a container will never start (image or configuration), else ``None``."""
        for st in self.containers:
            waiting = st.state.waiting
            if waiting is not None and waiting.reason in _TERMINAL_WAITING:
                return f"{st.name}: {waiting.reason}: {waiting.message or ''}".strip()
        return None

    def termination(self) -> str | None:
        """Why the pod is no longer running (termination reason and kubelet message), else ``None``.

        A completed init container of a still-running pod does not count as the pod ending."""
        regular_terminated = any(not st.init and st.state.terminated is not None for st in self.containers)
        ended = self.phase in POD_ENDED_PHASES or regular_terminated
        if not ended:
            return None
        parts = [f"phase={self.phase}"]
        if self.reason:
            parts.append(f"reason={self.reason}")
        if self.message:
            parts.append(f"message={self.message[:_STATE_MESSAGE_MAX_CHARS]}")
        return " ".join(parts)


def _parse_detail(part: Any) -> StateDetail | None:
    if not part:
        return None
    message = getattr(part, "message", None)
    return StateDetail(
        reason=getattr(part, "reason", None),
        exit_code=getattr(part, "exit_code", None),
        message=None if message is None else str(message),
    )


def _parse_state(state: Any) -> ContainerStateView:
    return ContainerStateView(**{kind: _parse_detail(getattr(state, kind, None)) for kind in _STATE_KINDS})


def _parse_container(st: Any, init: bool) -> ContainerStatusView:
    return ContainerStatusView(
        name=getattr(st, "name", _UNKNOWN),
        init=init,
        restart_count=getattr(st, "restart_count", 0) or 0,
        state=_parse_state(getattr(st, "state", None)),
        last_state=_parse_state(getattr(st, "last_state", None)),
    )


def parse_pod_status(pod: Any) -> PodStatusView:
    """Parse the untrusted pod object of the API (or a duck-typed fake) into a :class:`PodStatusView`.

    The only place that touches the raw object: a missing status, state, status list or restart
    count becomes the view's default."""
    status = getattr(pod, "status", None)
    statuses = [(st, True) for st in getattr(status, "init_container_statuses", None) or []]
    statuses += [(st, False) for st in getattr(status, "container_statuses", None) or []]
    message = getattr(status, "message", None)
    return PodStatusView(
        phase=getattr(status, "phase", _UNKNOWN),
        reason=getattr(status, "reason", None),
        message=None if message is None else str(message),
        containers=tuple(_parse_container(st, init) for st, init in statuses),
    )


def waiting_failure(pod: Any) -> str | None:
    """Reason why a container of ``pod`` will never start (image or configuration), else ``None``."""
    return parse_pod_status(pod).waiting_failure()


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
            ClusterExecLost: the exec session failed or ended without a status (pod/container gone,
                containerd exec error); a runtime-unavailable condition, not a command outcome."""
        status = yaml.safe_load(self._status.decode(errors="replace")) if self._status else None
        if not isinstance(status, dict):
            raise ClusterExecLost(t("k8s.cluster.exec_no_status"))
        if status.get("status") == _SUCCESS:
            return 0
        for cause in (status.get("details") or {}).get("causes") or []:
            if cause.get("reason") == "ExitCode":
                return int(cause.get("message", "1"))
        raise ClusterExecLost(t("k8s.cluster.exec_lost", message=str(status.get("message", ""))[:500]))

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


def _state_text(part: Any) -> str:
    """One raw container state (`running`/`waiting`/`terminated`) as `reason=… exitCode=… message=…`."""
    detail = _parse_detail(part)
    return detail.text() if detail else ""


def _oom_kill_count(memory_events: str) -> int | None:
    """The ``oom_kill`` counter of a cgroup v2 ``memory.events`` text, or ``None`` when missing/malformed."""
    for line in memory_events.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0] == "oom_kill":
            try:
                return int(parts[1])
            except ValueError:
                return None
    return None


def oom_kill_line(count: int | None) -> str:
    """Factual diagnostics line for a positive ``oom_kill`` count; ``""`` for zero/unknown."""
    if not count or count <= 0:
        return ""
    return f"oom_kill={count}: the kernel killed {count} processes in this container for memory"


def cgroup_usage_line(cpu_seconds: float | None, memory_peak_bytes: int | None) -> str:
    """Factual diagnostics line for the sampled cgroup usage; ``""`` when both values are unknown."""
    parts = []
    if cpu_seconds is not None:
        parts.append(f"cpu_seconds={cpu_seconds:g}")
    if memory_peak_bytes is not None:
        parts.append(f"memory_peak_bytes={memory_peak_bytes}")
    return f"cgroup usage: {' '.join(parts)}" if parts else ""


def pod_status_summary(pod: Any) -> str:
    """Bounded status summary of a pod for the run log (ADR 0081): phase plus, per container,
    restart count and state/lastState — the terminated reason names an `OOMKilled` container,
    `lastState` a restarted one. Parsed by :func:`parse_pod_status`."""
    view = parse_pod_status(pod)
    lines = [f"phase={view.phase}"]
    if view.reason:
        lines[0] += f" reason={view.reason}"
    if view.message:
        lines[0] += f" message={view.message[:_STATE_MESSAGE_MAX_CHARS]}"
    for st in view.containers:
        parts = [f"restartCount={st.restart_count}"]
        parts += [f"state.{kind} {part.text()}".strip() for kind, part in st.state.parts(_STATE_KINDS)]
        parts += [f"lastState.{kind} {part.text()}".strip() for kind, part in st.last_state.parts(_LAST_STATE_KINDS)]
        lines.append(f"{st.name}: " + "; ".join(parts))
    return "\n".join(lines)


class _TimedWebSocket(WebSocket):
    """WebSocket whose connect uses the per-thread timeout of a diagnostics exec, when set."""

    def connect(self, url: str, **options: Any) -> Any:
        timeout = getattr(_EXEC_CONNECT_TIMEOUT_S, "seconds", None)
        if timeout is not None:
            options.setdefault("timeout", timeout)
        return super().connect(url, **options)


def _install_timed_websocket() -> None:
    """Make the client library use :class:`_TimedWebSocket` (installed once; ordinary streams unchanged)."""
    with _WS_CLASS_LOCK:
        if getattr(ws_client, "WebSocket", None) is not _TimedWebSocket:
            setattr(ws_client, "WebSocket", _TimedWebSocket)  # noqa: B010 - private module attribute


class Cluster:
    """The cluster port of this adapter (ADR 0075): the Kubernetes API bound to one namespace.

    Every API call goes through :meth:`_mapped`, the one place an ``ApiException`` becomes a
    :class:`ClusterError` (:class:`ClusterUnavailable` for :data:`UNAVAILABLE_STATUSES`)."""

    def __init__(
        self, api: client.CoreV1Api, namespace: str, batch: client.BatchV1Api | None = None, endpoint: str = ""
    ) -> None:
        self._api = api
        self._batch_api = batch
        self._metrics_denied = False  # the missing grant is reported once
        self.namespace = namespace
        self.endpoint = endpoint or _api_endpoint(api)

    @property
    def api(self) -> client.CoreV1Api:
        """The raw client (for callers that need an API this port does not offer, e.g. cluster tests)."""
        return self._api

    @staticmethod
    @contextmanager
    def _mapped(operation: str, tolerated: int | None = None) -> Iterator[None]:
        """Map an ``ApiException`` of the block to a :class:`ClusterError`; status ``tolerated`` is swallowed."""
        try:
            yield
        except ApiException as e:
            if e.status != tolerated:
                raise _api_error(operation, e) from e

    def pod(self, name: str, container: str) -> Pod:
        """Handle on ``container`` of pod ``name`` (exec-based transfers and commands)."""
        return Pod(self, name, container)

    def create_pod(self, manifest: dict[str, Any]) -> None:
        """Create a pod from ``manifest``.

        Raises:
            ClusterError: the API refused it (``ClusterUnavailable``: the API server is not reachable)."""
        with self._mapped("create pod"):
            self._api.create_namespaced_pod(
                self.namespace, cast(Any, manifest), _request_timeout=API_TIMEOUT_S
            )  # a plain manifest dict is serialised as is

    def delete_pod(self, name: str) -> None:
        """Delete immediately; a pod that is already gone is fine."""
        with self._mapped("delete pod", tolerated=HTTP_NOT_FOUND):
            self._api.delete_namespaced_pod(
                name, self.namespace, grace_period_seconds=0, _request_timeout=API_TIMEOUT_S
            )

    def list_pods(self, label_selector: str) -> list[Any]:
        """The pod objects matching ``label_selector``."""
        with self._mapped("list pods"):
            return list(
                self._api.list_namespaced_pod(
                    self.namespace, label_selector=label_selector, _request_timeout=API_TIMEOUT_S
                ).items
            )

    def delete_pods(self, label_selector: str) -> int:
        """Delete every pod matching ``label_selector`` immediately; returns how many there were."""
        names = [pod.metadata.name for pod in self.list_pods(label_selector) if pod.metadata and pod.metadata.name]
        for name in names:
            self.delete_pod(name)
        return len(names)

    def pod_metrics(self, name: str) -> dict[str, Any] | None:
        """Current usage of pod ``name`` from ``pods.metrics.k8s.io`` (``None`` when unavailable/forbidden).

        Not through :meth:`_mapped`: a failed sample is unknown usage, never an error of the step."""
        api = client.CustomObjectsApi(self._api.api_client)
        try:
            data = api.get_namespaced_custom_object(
                "metrics.k8s.io",
                "v1beta1",
                self.namespace,
                "pods",
                name,
                _request_timeout=METRICS_TIMEOUT_S,
            )
        except ApiException as e:
            if e.status == HTTP_FORBIDDEN and not self._metrics_denied:
                self._metrics_denied = True
                log.warning(t("k8s.cluster.pod_metrics_forbidden", namespace=self.namespace))
            log.debug("no usage sample of pod %s: HTTP %s", name, e.status)
            return None
        except Exception:  # noqa: BLE001 - outage = unknown
            log.debug("no usage sample of pod %s", name, exc_info=True)
            return None
        return dict(data) if isinstance(data, dict) else None

    def pod_cgroup(self, name: str) -> dict[str, str]:
        """Best-effort bounded read of the sandbox container's cgroup v2 ``cpu.stat`` and ``memory.peak``.

        Each file is read over its own bounded exec on a private ApiClient; a failed or missing file is
        omitted so usage sampling degrades to unknown, never to an error of the step."""
        files: dict[str, str] = {}
        for key, path in (("cpu.stat", _CGROUP_CPU_STAT), ("memory.peak", _CGROUP_MEMORY_PEAK)):
            if (text := self._read_cgroup_file(name, key, path)) is not None:
                files[key] = text
        return files

    def _read_cgroup_file(self, name: str, key: str, path: str) -> str | None:
        """Read one container cgroup file over a bounded exec; ``None`` on any failure."""
        deadline = time.monotonic() + _CGROUP_READ_TIMEOUT_S
        try:
            resp = self._exec_private(name, CONTAINER, ["cat", path], timeout=_CGROUP_READ_TIMEOUT_S)
        except Exception:  # noqa: BLE001 - usage sampling is best effort
            log.debug("no cgroup %s sample of pod %s", key, name, exc_info=True)
            return None
        try:
            out = _Bounded(STDOUT_CHANNEL, _CGROUP_FILE_LIMIT, key)
            _pump(resp, out, deadline)
            if resp.exit_code() != 0:
                return None
            return out.data.decode(errors="replace")
        except Exception:  # noqa: BLE001 - usage sampling is best effort
            log.debug("no cgroup %s sample of pod %s", key, name, exc_info=True)
            return None
        finally:
            resp.close()

    def read_configmap(self, name: str) -> dict[str, str]:
        """The data of ConfigMap ``name`` (empty when it has none).

        Raises:
            ClusterError: the API refused or failed the request (also: the ConfigMap does not exist)."""
        with self._mapped("read configmap"):
            cm = self._api.read_namespaced_config_map(name, self.namespace, _request_timeout=API_TIMEOUT_S)
        return dict(cm.data or {})

    def can_list_pods(self) -> None:
        """Cheap reachability and permission check for ``diagnose()``, with startup connect/read timeouts.

        Raises:
            ClusterError: the API refused or failed the request."""
        timeout = (DIAGNOSE_CONNECT_TIMEOUT_S, DIAGNOSE_READ_TIMEOUT_S)
        with self._mapped("list pods"):
            self._api.list_namespaced_pod(self.namespace, limit=1, _request_timeout=timeout)

    @property
    def batch(self) -> client.BatchV1Api:
        """The Batch API client (Jobs); constructed from the core client when not injected."""
        if self._batch_api is None:
            self._batch_api = client.BatchV1Api(self._api.api_client)
        return self._batch_api

    def create_job(self, manifest: dict[str, Any]) -> Any:
        """Create a run orchestrator Job from ``manifest``.

        Raises:
            ClusterError: the API refused it (``ClusterUnavailable``: the API server is not reachable)."""
        with self._mapped("create job"):
            return self.batch.create_namespaced_job(self.namespace, cast(Any, manifest), _request_timeout=API_TIMEOUT_S)

    def list_jobs(self, label_selector: str) -> list[Any]:
        """The Job objects matching ``label_selector``.

        Raises:
            ClusterError: the API refused or failed the request."""
        with self._mapped("list jobs"):
            response = self.batch.list_namespaced_job(
                self.namespace, label_selector=label_selector, _request_timeout=API_TIMEOUT_S
            )
        return list(getattr(response, "items", None) or [])

    def read_job(self, name: str) -> Any:
        """The Job object ``name``.

        Raises:
            ClusterError: the API refused or failed the request (also: the Job does not exist)."""
        with self._mapped("read job"):
            return self.batch.read_namespaced_job(name, self.namespace, _request_timeout=API_TIMEOUT_S)

    def delete_job(self, name: str) -> None:
        """Delete Job ``name`` and its pods (background cascade); a Job already gone is fine."""
        with self._mapped("delete job", tolerated=HTTP_NOT_FOUND):
            self.batch.delete_namespaced_job(
                name,
                self.namespace,
                propagation_policy="Background",
                _request_timeout=API_TIMEOUT_S,
            )

    def watch_job(self, name: str, version: str, remaining: float) -> Iterator[Any]:
        """Watch Job ``name`` from ``version``; yields the Job object of each event.

        The watch ends at expiry or on HTTP 410 (resource version too old): the caller re-reads the Job.
        """
        w = watch.Watch()
        window = max(1, int(min(remaining, WATCH_WINDOW_S)))
        try:
            with self._mapped("watch job", tolerated=HTTP_GONE):
                for event in w.stream(
                    self.batch.list_namespaced_job,
                    self.namespace,
                    field_selector=f"metadata.name={name}",
                    resource_version=version,
                    timeout_seconds=window,
                    _request_timeout=window + API_TIMEOUT_S,
                ):
                    ev = cast(dict[str, Any], event)
                    if ev["type"] == "DELETED":
                        raise ClusterNotFound(t("k8s.cluster.job_gone", name=name))
                    yield ev["object"]
        finally:
            w.stop()

    def wait_pod(
        self, name: str, decide: Callable[[Any], Any], timeout: float, clock: Callable[[], float] = time.monotonic
    ) -> Any:
        """Watch pod ``name`` until ``decide(pod)`` returns something other than ``None``; returns that.

        Raises:
            ClusterError: the pod is gone, or ``timeout`` seconds passed."""
        deadline = clock() + timeout
        while True:
            pod = self._read(name)
            if (result := decide(pod)) is not None:
                return result
            remaining = deadline - clock()
            if remaining <= 0:
                raise ClusterError(t("k8s.cluster.timeout", name=name, seconds=int(timeout)))
            for event_pod in self._watch(name, pod.metadata.resource_version, remaining):
                if (result := decide(event_pod)) is not None:
                    return result

    def pod_status(self, name: str) -> PodStatusView:
        """The parsed current status of pod ``name`` (a bounded read for failure triage).

        Raises:
            ClusterError: the API refused or failed the read (``ClusterNotFound``: the pod is gone)."""
        return parse_pod_status(self._read(name, DIAGNOSTICS_TIMEOUT_S))

    def pod_diagnostics(self, name: str) -> str:
        """Status summary of a pod, captured before it is deleted (ADR 0081).

        Also names the sandbox container's cgroup v2 ``oom_kill`` count when positive and the sampled
        cgroup usage (``cpu.stat``/``memory.peak``): an OOM kill of only the CLI leaves the hold-loop
        container running, so the pod status shows no ``OOMKilled``. Not the container log: the
        container's main process is the hold loop, the CLI output arrives over the exec stream. Best
        effort by design: a failed read degrades to an ``… unavailable: …`` line (or omits the cgroup
        lines) instead of raising, so diagnostics never fail or mask the step/failure they diagnose."""
        try:
            summary = pod_status_summary(self._read(name, DIAGNOSTICS_TIMEOUT_S))
        except Exception as e:  # noqa: BLE001 - best effort, see docstring
            summary = f"pod status unavailable: {e}"
        else:
            if lines := self._cgroup_lines(name):
                summary = "\n".join([summary, *lines])
        return f"{name}:\n{summary}"

    def _cgroup_lines(self, name: str) -> list[str]:
        """Bounded best-effort cgroup lines of the sandbox container (``oom_kill``, usage); empty when unknown."""
        result: list[str] = []

        def read() -> None:
            try:
                if line := oom_kill_line(_oom_kill_count(self._read_memory_events(name))):
                    result.append(line)
            except Exception:  # noqa: BLE001 - best effort: never delay or hide the original failure
                pass
            try:
                data = self.pod_cgroup(name)
                line = cgroup_usage_line(
                    parse_cpu_stat(data.get("cpu.stat")),
                    parse_memory_peak(data.get("memory.peak")),
                )
                if line:
                    result.append(line)
            except Exception:  # noqa: BLE001 - best effort, see above
                pass

        worker = threading.Thread(target=read, name="fabrikant-cgroup-diagnostics", daemon=True)
        worker.start()
        worker.join(DIAGNOSTICS_TIMEOUT_S)
        return result if result and not worker.is_alive() else []

    def _read_memory_events(self, name: str) -> str:
        """Read the container's cgroup v2 ``memory.events`` over a bounded exec; raises on any failure."""
        deadline = time.monotonic() + DIAGNOSTICS_TIMEOUT_S
        resp = self._exec_diagnostics(name, CONTAINER, ["cat", _CGROUP_MEMORY_EVENTS])
        try:
            out = _Bounded(STDOUT_CHANNEL, _MEMORY_EVENTS_LIMIT, "memory.events")
            _pump(resp, out, deadline)
            if resp.exit_code() != 0:
                return ""
            return out.data.decode(errors="replace")
        finally:
            resp.close()

    def _exec_private(
        self, name: str, container: str, command: list[str], *, timeout: float, stdin: bool = False
    ) -> ExecStream:
        """Open an exec on a private ApiClient, never the shared cached one, with a connect timeout.

        ``kubernetes.stream.stream()`` temporarily replaces ``ApiClient.call_api`` on the client it
        is given: sharing the cached Cluster's client could hijack concurrent API calls during the
        handshake and leave the client patched if the handshake hangs. The websocket connect also
        gets ``timeout`` so a peer that accepts the connection but never finishes the handshake does
        not pin the worker thread and its socket."""
        _install_timed_websocket()
        previous = getattr(_EXEC_CONNECT_TIMEOUT_S, "seconds", None)
        _EXEC_CONNECT_TIMEOUT_S.seconds = timeout
        try:
            api = client.CoreV1Api(client.ApiClient(self._api.api_client.configuration))
            return Cluster(api, self.namespace)._exec(name, container, command, stdin=stdin)
        finally:
            _EXEC_CONNECT_TIMEOUT_S.seconds = previous

    def _exec_diagnostics(self, name: str, container: str, command: list[str]) -> ExecStream:
        """Open a bounded diagnostics exec on a private ApiClient, never the shared cached one."""
        return self._exec_private(name, container, command, timeout=DIAGNOSTICS_TIMEOUT_S)

    def _read(self, name: str, timeout: float = API_TIMEOUT_S) -> Any:
        with self._mapped("read pod"):
            return self._api.read_namespaced_pod(name, self.namespace, _request_timeout=timeout)

    def _watch(self, name: str, version: str, remaining: float) -> Iterator[Any]:
        w = watch.Watch()
        window = max(1, int(min(remaining, WATCH_WINDOW_S)))
        try:
            # 410: the resource version is too old, the caller re-reads the pod.
            with self._mapped("watch pod", tolerated=HTTP_GONE):
                for event in w.stream(
                    self._api.list_namespaced_pod,
                    self.namespace,
                    field_selector=f"metadata.name={name}",
                    resource_version=version,
                    timeout_seconds=window,
                    _request_timeout=window + API_TIMEOUT_S,  # the server ends the watch; this bounds a silent one
                ):
                    ev = cast(dict[str, Any], event)
                    if ev["type"] == "DELETED":
                        raise ClusterError(t("k8s.cluster.pod_gone", name=name))
                    yield ev["object"]
        finally:
            w.stop()

    def _exec(self, name: str, container: str, command: list[str], *, stdin: bool) -> ExecStream:
        """Open an exec stream with binary channels (the caller bounds what it reads)."""
        with self._mapped("exec"):
            resp = stream(
                self._api.connect_get_namespaced_pod_exec,
                name,
                self.namespace,
                container=container,
                command=command,
                stdin=stdin,
                stdout=True,
                stderr=True,
                tty=False,
                binary=True,
                _preload_content=False,
            )
        return ExecStream(resp)


class Pod:
    """One container of one pod in a :class:`Cluster`: bounded uploads, copy-outs and commands over exec."""

    def __init__(self, cluster: Cluster, name: str, container: str) -> None:
        self.cluster, self.name, self.container = cluster, name, container

    def _exec(self, command: list[str], *, stdin: bool) -> ExecStream:
        return self.cluster._exec(self.name, self.container, command, stdin=stdin)  # noqa: SLF001 - its own port

    def upload(self, source: IO[bytes], size: int, then: str) -> None:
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
        resp = self._exec(["sh", "-c", script], stdin=True)
        try:
            while chunk := source.read(UPLOAD_CHUNK):
                resp.write(base64.b64encode(chunk))
                _pump(resp, err, deadline, wait=0)
            _pump(resp, err, deadline)
            code = resp.exit_code()
        finally:
            resp.close()
        if code != 0:
            raise ClusterError(
                t("k8s.cluster.upload_failed", code=code, stderr=err.data.decode(errors="replace")[-500:])
            )

    def read_file(self, path: str, dest: Path, limit: int) -> bool:
        """Copy ``path`` in the container to the host file ``dest``, at most ``limit`` bytes; False if it does not exist.

        The content is written to disk frame by frame, never held in memory as a whole. ``dest`` appears only
        once the copy is complete (a partial copy is removed), so its existence means "a whole file came back".

        Raises:
            ClusterError: the file is larger than ``limit`` (reading stops there), the exec failed, or the
                copy took longer than :data:`TRANSFER_TIMEOUT_S`."""
        script = f'test -f "$1" || exit {_MISSING_FILE_EXIT}; exec cat "$1"'
        deadline = time.monotonic() + TRANSFER_TIMEOUT_S
        part = dest.with_name(dest.name + ".part")
        err = _Bounded(STDERR_CHANNEL, STDERR_LIMIT, "stderr")
        written = 0
        resp = self._exec(["sh", "-c", script, "read", path], stdin=False)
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
            if code == _MISSING_FILE_EXIT:
                return False
            raise ClusterError(t("k8s.cluster.read_failed", path=path, code=code))
        os.replace(part, dest)
        return True

    def run(self, command: list[str], sinks: dict[int, IO[bytes]], limit: int, *, timeout: float | None = None) -> int:
        """Run ``command`` in the container and forward stdout and stderr to ``sinks`` *as they arrive*.

        Every frame is written and flushed before the next one is read; the output bound is checked per
        frame. Returns the command's exit code. What was forwarded stays forwarded, also when the stream breaks.
        With ``timeout`` the exec opens on a private ApiClient with a websocket connect timeout and the
        pump stops at a deadline ``timeout`` seconds from now.

        Raises:
            ClusterError: more than ``limit`` bytes of output (stdout and stderr together), the timeout
                passed, or no exit status."""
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

        deadline = None if timeout is None else time.monotonic() + timeout
        resp = (
            self._exec(command, stdin=False)
            if timeout is None
            else self.cluster._exec_private(  # noqa: SLF001 - its own port
                self.name, self.container, command, timeout=timeout, stdin=False
            )
        )
        try:
            _pump(resp, forward, deadline)
            return resp.exit_code()
        finally:
            resp.close()
