"""Client process of the Kubernetes sandbox runtime: ``python -I -m fabrikant.k8s.client <request-json>``.

Behaves like ``docker run -i`` (the port contract in :mod:`fabrikant.execution.port`): it creates the
execution's pod, streams the input in (bundle, stdin, helper files, environment), runs the command over
an exec stream and forwards its stdout and stderr **while it runs**, copies the result bundle back,
deletes the pod and exits with the command's code. A failure of the runtime itself exits with
:data:`EX_RUNTIME` and writes no result bundle.

The execution environment comes from this process's environment (keys listed in the request), never
from the argv; it travels over the exec stream into a memory-backed volume and is never written to a
disk, neither here nor in the pod.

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

from kubernetes.stream.ws_client import STDERR_CHANNEL, STDOUT_CHANNEL

from .. import sandbox
from ..i18n import t
from . import cluster, manifests
from .request import PodRequest, pod_name
from .settings import K8sSettings, SettingsError

EX_RUNTIME = 125  # like `docker run` when the container cannot be run
MAX_OUTPUT_BYTES = 64 * 1024 * 1024  # stdout and stderr together; the Docker path has no tighter bound
_ENV_KEY_SAFE = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_")
_POD_ENDED = ("Failed", "Succeeded")
_EXTRACT = "tar -x -f - -C /"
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
    name, ns = pod_name(req.session_id), settings.namespace
    env = env_file(req.env_keys, environ, manifests.container_env(settings))
    if len(env) > manifests.SECRETS_VOLUME_BYTES:
        raise cluster.ClusterError(t("k8s.client.env_too_large", size=len(env), limit=manifests.SECRETS_VOLUME_BYTES))
    # Inside the exchange's private directory: removed with the exchange even when this process is killed.
    with tempfile.TemporaryDirectory(prefix="k8s-client-", dir=os.path.dirname(req.out_dir)) as tmp:
        api = cluster.core_api(settings, tmp)
        archive = Path(tmp) / "input.tar"
        build_input(req, stdin, archive)
        api.create_namespaced_pod(ns, cast(Any, manifests.execution_pod(settings, req)))
        try:
            cluster.wait_pod(api, ns, name, _started, settings.startup_timeout)
            with archive.open("rb") as f:
                cluster.upload(api, ns, name, manifests.CONTAINER, f, archive.stat().st_size, _EXTRACT)
            archive.unlink()
            cluster.upload(api, ns, name, manifests.CONTAINER, io.BytesIO(env), len(env), _STORE_ENV)
            code = cluster.run(api, ns, name, manifests.CONTAINER, manifests.run_command(req), sinks, MAX_OUTPUT_BYTES)
            bundle_path = f"{sandbox.OUT_DIR}/{sandbox.RESULT_BUNDLE_NAME}"
            bundle = cluster.read_file(api, ns, name, manifests.CONTAINER, bundle_path, sandbox.MAX_BUNDLE_BYTES)
            if bundle is not None:
                (Path(req.out_dir) / sandbox.RESULT_BUNDLE_NAME).write_bytes(bundle)
            return code
        finally:
            cluster.delete_pod(api, ns, name)


def _read_stdin() -> bytes:
    stream = sys.stdin
    if stream is None or stream.isatty():
        return b""
    return stream.buffer.read()


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    sinks: dict[int, IO[bytes]] = {STDOUT_CHANNEL: sys.stdout.buffer, STDERR_CHANNEL: sys.stderr.buffer}
    try:
        req = PodRequest.from_json(argv[0])
        settings = K8sSettings.from_env()
        return execute(req, settings, _read_stdin(), os.environ, sinks)
    except (cluster.ClusterError, SettingsError, OSError, ValueError, IndexError) as e:
        sys.stderr.write(f"fabrikant k8s: {e}\n")
    except Exception as e:  # noqa: BLE001 - kubernetes client errors (urllib3, websocket) of every kind
        sys.stderr.write(f"fabrikant k8s: {type(e).__name__}: {e}\n")
    return EX_RUNTIME


if __name__ == "__main__":  # pragma: no cover - entry point of the client process
    sys.exit(main())
