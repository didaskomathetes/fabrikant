"""Client process of the Kubernetes sandbox runtime: ``python -I -m fabrikant.k8s.client <request-json>``.

Behaves like ``docker run -i`` (the port contract in :mod:`fabrikant.execution.port`): it creates the
execution's pod, streams the input in (bundle, stdin, helper files, environment), runs the command over
an exec stream and forwards its stdout and stderr **while it runs**, copies the result bundle back,
deletes the pod and exits with the command's code. A failure of the runtime itself exits with
:data:`EX_RUNTIME` and writes no result bundle; when the cluster could not be reached, with
:data:`~fabrikant.execution.port.EX_UNAVAILABLE` (the step is ``transient``, ADR 0075).

The execution environment comes from this process's environment under its own prefix
(:class:`~fabrikant.k8s.settings.ClientProcessEnv`, keys listed in the request), never from the argv and
never mixed with what this process reads itself. It travels over the exec stream into a memory-backed
volume and is never written to a disk, neither here nor in the pod.

Stdin is read to its end before the pod is created (the callers write it and close it, as
``docker run -i`` sees it); it reaches the command as a file.
"""

from __future__ import annotations

import io
import os
import shlex
import sys
import tarfile
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import IO, Any, cast

import websocket
from kubernetes.stream.ws_client import STDERR_CHANNEL, STDOUT_CHANNEL
from urllib3.exceptions import HTTPError as Urllib3Error

from .. import sandbox
from ..execution.port import EX_UNAVAILABLE
from ..i18n import t
from . import cluster, manifests
from .request import PodRequest, pod_name
from .settings import ClientProcessEnv, K8sSettings, SettingsError

EX_RUNTIME = 125  # like `docker run` when the container cannot be run
MAX_OUTPUT_BYTES = 64 * 1024 * 1024  # stdout and stderr together; the Docker path has no tighter bound
_ENV_KEY_SAFE = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_")
_POD_ENDED = ("Failed", "Succeeded")
# Claims the pod first (manifests.HOLD_SCRIPT ends a pod nobody claims), then unpacks the input.
_EXTRACT = f"{{ : >{manifests.CLAIM_FILE} && tar -x -f - -C /; }}"
# Errors of the connection to the API server (not of the cluster's answer): the step may succeed later.
_UNAVAILABLE_ERRORS = (
    cluster.ClusterUnavailable,
    Urllib3Error,
    ConnectionError,
    TimeoutError,
    websocket.WebSocketException,
)
_STORE_ENV = f"(umask 077 && cat > {manifests.ENV_FILE})"


def env_file(keys: tuple[str, ...], source: Mapping[str, str], fixed: Mapping[str, str]) -> bytes:
    """Shell assignments for the execution env: only ``keys`` present in ``source``, never a host path
    variable (``SANDBOX_ENV_STRIP``) and never a name the container fixes (``fixed`` wins, as in Docker)."""
    lines = []
    for key in sorted(set(keys)):
        if key in sandbox.SANDBOX_ENV_STRIP or key in fixed or key not in source:
            continue
        if not key or key[0].isdigit() or not set(key) <= _ENV_KEY_SAFE:
            continue  # not a shell name: cannot be exported, and must not inject code
        lines.append(f"{key}={shlex.quote(source[key])}\n")
    return "".join(lines).encode()


def _add(tar: tarfile.TarFile, name: str, data: bytes) -> None:
    info = tarfile.TarInfo(name.lstrip("/"))
    info.size = len(data)
    info.mode = 0o644
    tar.addfile(info, io.BytesIO(data))


def build_input(req: PodRequest, stdin: bytes, dest: Path) -> None:
    """The input archive (no secret in it): bundle, stdin and helper files, at their paths in the pod."""
    with tarfile.open(dest, "w") as tar:
        tar.add(req.in_bundle, arcname=sandbox.IN_BUNDLE.lstrip("/"), recursive=False)
        _add(tar, manifests.STDIN_FILE, stdin)
        for path in req.helper_paths:
            if os.path.isdir(path):
                for f in sorted(Path(path).rglob("*")):
                    if f.is_file() and not f.is_symlink():
                        tar.add(str(f), arcname=str(f).lstrip("/"), recursive=False)
            elif os.path.isfile(path):
                tar.add(path, arcname=path.lstrip("/"), recursive=False)


def _started(pod: Any) -> bool | None:
    """True once the container runs; raises when the pod cannot start or has ended."""
    if reason := cluster.waiting_failure(pod):
        raise cluster.ClusterError(t("k8s.client.cannot_start", reason=reason))
    if pod.status.phase in _POD_ENDED:
        raise cluster.ClusterError(t("k8s.client.pod_ended", phase=pod.status.phase, reason=_ended_reason(pod)))
    for st in pod.status.container_statuses or []:
        if st.name == manifests.CONTAINER and st.state and st.state.running:
            return True
    return None


def _ended_reason(pod: Any) -> str:
    """Why the pod ended before it ran: the first terminated container's reason and message."""
    for st in (pod.status.init_container_statuses or []) + (pod.status.container_statuses or []):
        term = st.state.terminated if st.state else None
        if term is not None and term.exit_code:
            return f"{st.name}: {term.reason or ''} {term.message or ''}".strip()
    return pod.status.reason or ""


def execute(
    req: PodRequest, settings: K8sSettings, stdin: bytes, environ: Mapping[str, str], sinks: dict[int, IO[bytes]]
) -> int:
    """Run ``req`` in a pod, forwarding its output to ``sinks``; returns the command's exit code.

    The result bundle lands in ``req.out_dir``. The pod is deleted whatever happens."""
    settings = settings.with_proxy_ip()  # the pod has no DNS
    name, ns = pod_name(req.session_id), settings.namespace
    env = env_file(req.env_keys, environ, manifests.container_env(settings, req.profile))
    if len(env) > manifests.SECRETS_VOLUME_BYTES:
        raise cluster.ClusterError(t("k8s.client.env_too_large", size=len(env), limit=manifests.SECRETS_VOLUME_BYTES))
    # Inside the exchange's private directory: removed with the exchange even when this process is killed.
    with tempfile.TemporaryDirectory(prefix="k8s-client-", dir=os.path.dirname(req.out_dir)) as tmp:
        api = cluster.core_api(settings, tmp)
        archive = Path(tmp) / "input.tar"
        build_input(req, stdin, archive)
        cluster.create_pod(api, ns, cast(Any, manifests.execution_pod(settings, req)))
        failed = True  # until the command finished successfully: capture diagnostics before deleting the pod
        try:
            cluster.wait_pod(api, ns, name, _started, settings.startup_timeout)
            with archive.open("rb") as f:
                cluster.upload(api, ns, name, manifests.CONTAINER, f, archive.stat().st_size, _EXTRACT)
            archive.unlink()
            cluster.upload(api, ns, name, manifests.CONTAINER, io.BytesIO(env), len(env), _STORE_ENV)
            code = cluster.run(api, ns, name, manifests.CONTAINER, manifests.run_command(req), sinks, MAX_OUTPUT_BYTES)
            bundle_path = f"{sandbox.OUT_DIR}/{sandbox.RESULT_BUNDLE_NAME}"
            dest = Path(req.out_dir) / sandbox.RESULT_BUNDLE_NAME
            cluster.read_file(api, ns, name, manifests.CONTAINER, bundle_path, dest, sandbox.MAX_BUNDLE_BYTES)
            failed = code != 0
            return code
        finally:
            if failed:
                _emit_diagnostics(api, ns, name, sinks)
            cluster.delete_pod(api, ns, name)


def _emit_diagnostics(api: Any, namespace: str, name: str, sinks: dict[int, IO[bytes]]) -> None:
    """Pod status/log onto the stderr sink before the pod is deleted (ADR 0081, #466).

    The sink is the caller's pipe: the lines land in the drain snapshot/`stderr_tail` and
    thus the run log on failure. Best effort — never masks the original outcome."""
    sink = sinks.get(STDERR_CHANNEL)
    if sink is None:
        return
    text = cluster.pod_diagnostics(api, namespace, name, manifests.CONTAINER)
    if not text:
        return
    try:
        # Marker literal must match `backends._oneshot.POD_DIAGNOSTICS_MARKER` (no import:
        # this client process must not pull the backend registry in).
        sink.write(f"fabrikant pod diagnostics:\n{text}\n".encode(errors="replace"))
        sink.flush()
    except OSError:
        pass


def _read_stdin() -> bytes:
    stream = sys.stdin
    if stream is None or stream.isatty():
        return b""
    return stream.buffer.read()


def _take_environment() -> ClientProcessEnv:
    """Split this process's environment and remove the execution part from it.

    Afterwards ``os.environ`` holds only what the client reads itself, so neither the client library nor
    a kubeconfig credential plugin it starts sees the execution's values."""
    env = ClientProcessEnv.from_environ(os.environ)
    for key in [k for k in os.environ if k not in env.client]:
        del os.environ[key]
    return env


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    sinks: dict[int, IO[bytes]] = {STDOUT_CHANNEL: sys.stdout.buffer, STDERR_CHANNEL: sys.stderr.buffer}
    env = _take_environment()
    # This process serves one execution: bound every blocking websocket operation (connect included).
    websocket.setdefaulttimeout(cluster.SOCKET_TIMEOUT_S)
    try:
        req = PodRequest.from_json(argv[0])
        settings = K8sSettings.from_env(env.client)
        return execute(req, settings, _read_stdin(), env.execution, sinks)
    except _UNAVAILABLE_ERRORS as e:
        sys.stderr.write(f"fabrikant k8s: {t('k8s.client.unavailable', error=_describe(e))}\n")
        return EX_UNAVAILABLE
    except (cluster.ClusterError, SettingsError, OSError, ValueError, IndexError) as e:
        sys.stderr.write(f"fabrikant k8s: {e}\n")
    except Exception as e:  # noqa: BLE001 - kubernetes client errors of every other kind
        sys.stderr.write(f"fabrikant k8s: {_describe(e)}\n")
    return EX_RUNTIME


def _describe(e: BaseException) -> str:
    return str(e) if isinstance(e, cluster.ClusterError) else f"{type(e).__name__}: {e}"


if __name__ == "__main__":  # pragma: no cover - entry point of the client process
    sys.exit(main())
