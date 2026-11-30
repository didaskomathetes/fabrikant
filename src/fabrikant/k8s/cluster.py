"""The few cluster operations the runner needs (port), and their adapter on the official client."""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol, cast

EXEC_TIMEOUT_S = 120.0
API_TIMEOUT_S = 30
_STDIN_FRAME = 64 * 1024


class ClusterError(RuntimeError):
    """A cluster operation failed (possibly transiently)."""


class AlreadyExists(ClusterError):
    """An object with this name already exists."""


@dataclass(frozen=True)
class JobState:
    name: str
    uid: str = ""
    annotations: dict[str, str] = field(default_factory=dict)
    failed: str = ""  # reason, if the Job has failed
    created: datetime | None = None


@dataclass(frozen=True)
class PodState:
    name: str
    phase: str  # Pending, Running, Succeeded, Failed, Unknown
    reason: str = ""  # why it is not running: waiting/terminated reason and message

    @property
    def ended(self) -> bool:
        return self.phase in ("Succeeded", "Failed")


@dataclass(frozen=True)
class ExecResult:
    code: int
    stdout: bytes = b""
    stderr: str = ""


class Cluster(Protocol):
    """Operations in the runner's namespace. Every method raises :class:`ClusterError` on API failures."""

    def create_job(self, manifest: dict) -> JobState: ...

    def get_job(self, name: str) -> JobState | None: ...

    def list_jobs(self, selector: str) -> list[JobState]: ...

    def annotate_job(self, name: str, annotations: dict[str, str]) -> None: ...

    def delete_job(self, name: str) -> None: ...

    def job_pod(self, job: str) -> PodState | None: ...

    def create_pod(self, manifest: dict) -> None: ...

    def get_pod(self, name: str) -> PodState | None: ...

    def delete_pod(self, name: str) -> None: ...

    def pod_log(self, name: str, lines: int) -> str: ...

    def service_ip(self, name: str) -> str: ...

    def exec(self, pod: str, container: str, argv: list[str], stdin: bytes = b"") -> ExecResult: ...


def _pod_state(pod: Any) -> PodState:
    status = pod.status
    reasons = [r for r in (status.reason, status.message) if r]
    for container in [*(status.init_container_statuses or []), *(status.container_statuses or [])]:
        state = container.state.waiting or container.state.terminated
        if state and getattr(state, "exit_code", None) != 0:  # a succeeded init container is no reason
            reasons += [r for r in (state.reason, state.message) if r]
    for condition in status.conditions or []:
        if condition.status == "False" and condition.message:
            reasons.append(condition.message)
    return PodState(pod.metadata.name, status.phase or "Unknown", ": ".join(dict.fromkeys(reasons)))


def _job_state(job: Any) -> JobState:
    failed = next(
        (
            c.reason or c.message or "failed"
            for c in job.status.conditions or []
            if c.type == "Failed" and c.status == "True"
        ),
        "",
    )
    meta = job.metadata
    return JobState(meta.name, meta.uid or "", dict(meta.annotations or {}), failed, meta.creation_timestamp)


class KubernetesCluster:
    """:class:`Cluster` on the official ``kubernetes`` client.

    Credentials: ``KUBECONFIG`` / ``~/.kube/config`` (optionally ``context``), or the pod's
    ServiceAccount when running in a cluster without ``KUBECONFIG``."""

    def __init__(self, namespace: str, context: str = ""):
        try:
            from kubernetes import client, config
        except ImportError as e:
            raise ClusterError("the Kubernetes runner needs the extra: pip install 'fabrikant[k8s]'") from e
        self.namespace = namespace
        self._client = client
        self._configuration = client.Configuration()
        try:
            if os.environ.get("KUBERNETES_SERVICE_HOST") and not os.environ.get("KUBECONFIG") and not context:
                config.load_incluster_config(client_configuration=self._configuration)
            else:
                config.load_kube_config(context=context or None, client_configuration=self._configuration)
        except Exception as e:
            raise ClusterError(f"no cluster credentials: {e}") from e
        api = client.ApiClient(self._configuration)
        self._core = client.CoreV1Api(api)
        self._batch = client.BatchV1Api(api)

    @contextmanager
    def _errors(self, action: str) -> Iterator[None]:
        try:
            yield
        except ClusterError:
            raise
        except Exception as e:  # ApiException, urllib3 and websocket errors
            status = getattr(e, "status", None)
            body = getattr(e, "body", None)
            detail = getattr(e, "reason", None) or str(e)
            if body:
                with suppress(ValueError, AttributeError):
                    detail = json.loads(body).get("message", detail)
            kind = AlreadyExists if status == 409 else ClusterError
            raise kind(f"{action} failed ({status or type(e).__name__}): {detail}") from e

    def _optional(self, action: str, call: Callable[[], Any]) -> Any:
        """Result of ``call``, or None for 404."""
        with self._errors(action):
            try:
                return call()
            except self._client.ApiException as e:
                if e.status == 404:
                    return None
                raise

    def create_job(self, manifest: dict) -> JobState:
        with self._errors("create job"):
            return _job_state(
                self._batch.create_namespaced_job(self.namespace, cast(Any, manifest), _request_timeout=API_TIMEOUT_S)
            )

    def get_job(self, name: str) -> JobState | None:
        job = self._optional(
            "get job",
            lambda: self._batch.read_namespaced_job(name, self.namespace, _request_timeout=API_TIMEOUT_S),
        )
        return None if job is None else _job_state(job)

    def list_jobs(self, selector: str) -> list[JobState]:
        with self._errors("list jobs"):
            found = self._batch.list_namespaced_job(
                self.namespace, label_selector=selector, _request_timeout=API_TIMEOUT_S
            )
        return [_job_state(j) for j in found.items]

    def annotate_job(self, name: str, annotations: dict[str, str]) -> None:
        with self._errors("annotate job"):
            self._batch.patch_namespaced_job(
                name, self.namespace, {"metadata": {"annotations": annotations}}, _request_timeout=API_TIMEOUT_S
            )

    def delete_job(self, name: str) -> None:
        self._optional(
            "delete job",
            lambda: self._batch.delete_namespaced_job(
                name, self.namespace, propagation_policy="Background", _request_timeout=API_TIMEOUT_S
            ),
        )

    def job_pod(self, job: str) -> PodState | None:
        with self._errors("list pods"):
            found = self._core.list_namespaced_pod(
                self.namespace, label_selector=f"batch.kubernetes.io/job-name={job}", _request_timeout=API_TIMEOUT_S
            )
        return _pod_state(found.items[0]) if found.items else None

    def create_pod(self, manifest: dict) -> None:
        with self._errors("create pod"):
            self._core.create_namespaced_pod(self.namespace, cast(Any, manifest), _request_timeout=API_TIMEOUT_S)

    def get_pod(self, name: str) -> PodState | None:
        pod = self._optional(
            "get pod", lambda: self._core.read_namespaced_pod(name, self.namespace, _request_timeout=API_TIMEOUT_S)
        )
        return None if pod is None else _pod_state(pod)

    def delete_pod(self, name: str) -> None:
        self._optional(
            "delete pod",
            lambda: self._core.delete_namespaced_pod(name, self.namespace, _request_timeout=API_TIMEOUT_S),
        )

    def pod_log(self, name: str, lines: int) -> str:
        text = self._optional(
            "read pod log",
            lambda: self._core.read_namespaced_pod_log(
                name, self.namespace, tail_lines=lines, _request_timeout=API_TIMEOUT_S
            ),
        )
        return text or ""

    def service_ip(self, name: str) -> str:
        service = self._optional(
            "get service",
            lambda: self._core.read_namespaced_service(name, self.namespace, _request_timeout=API_TIMEOUT_S),
        )
        if service is None or not service.spec.cluster_ip or service.spec.cluster_ip == "None":
            raise ClusterError(f"service {name} has no cluster IP")
        return service.spec.cluster_ip

    def exec(self, pod: str, container: str, argv: list[str], stdin: bytes = b"") -> ExecResult:
        from kubernetes.stream import stream

        # `stream` swaps the client's request function: every exec gets a client of its own.
        core = self._client.CoreV1Api(self._client.ApiClient(self._configuration))
        out, err = bytearray(), bytearray()
        with self._errors("exec"):
            ws = stream(
                core.connect_get_namespaced_pod_exec,
                pod,
                self.namespace,
                container=container,
                command=argv,
                stdin=bool(stdin),
                stdout=True,
                stderr=True,
                tty=False,
                binary=True,
                _preload_content=False,
                _request_timeout=API_TIMEOUT_S,
            )
            try:
                for start in range(0, len(stdin), _STDIN_FRAME):
                    ws.write_stdin(stdin[start : start + _STDIN_FRAME])
                deadline = time.monotonic() + EXEC_TIMEOUT_S
                while True:
                    connected = ws.is_open()
                    if connected:
                        ws.update(timeout=1)
                    out += ws.read_stdout(timeout=0) if ws.peek_stdout() else b""
                    err += ws.read_stderr(timeout=0) if ws.peek_stderr() else b""
                    if not connected:
                        break
                    if time.monotonic() > deadline:
                        raise ClusterError(f"exec in {pod} timed out after {EXEC_TIMEOUT_S:.0f}s")
                code = ws.returncode
            finally:
                ws.close()
        if code is None:
            raise ClusterError(f"exec in {pod} ended without an exit code")
        return ExecResult(code, bytes(out), err.decode(errors="replace"))
