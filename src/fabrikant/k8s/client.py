"""Client process of the Kubernetes sandbox runtime: ``python -I -m fabrikant.k8s.client <request-json>``.

Behaves like ``docker run -i`` (the port contract in :mod:`fabrikant.execution.port`): it creates the
execution's pod, streams the input in (bundle, stdin, helper files, environment), runs the command over
an exec stream and forwards its stdout and stderr **while it runs**, copies the result bundle back,
deletes the pod and exits with the command's code. A failure of the runtime itself exits with
:data:`EX_RUNTIME` and writes no result bundle; when the cluster could not be reached, the pod was lost
or the egress proxy's name could not be resolved for the moment, with
:data:`~fabrikant.execution.port.EX_UNAVAILABLE` (the step is ``transient``, ADR 0075).

The execution environment comes from this process's environment under its own prefix
(:class:`~fabrikant.k8s.settings.ClientProcessEnv`, keys listed in the request), never from the argv and
never mixed with what this process reads itself. It travels over the exec stream into a memory-backed
volume and is never written to a disk, neither here nor in the pod.

With ``github_identity`` (``PodRequest.gh_token_file``) the client also uploads a ``gh`` wrapper and the
identity's token into that volume and re-uploads the token whenever the server's token file rotates, for as
long as the command runs (:class:`TokenRefresher`): the 1h installation token would otherwise expire mid-run.

Stdin is read to its end before the pod is created (the callers write it and close it, as
``docker run -i`` sees it); it reaches the command as a file.
"""

from __future__ import annotations

import contextlib
import io
import os
import shlex
import sys
import tarfile
import tempfile
import time
from collections.abc import Mapping
from pathlib import Path
from typing import IO, Any

import websocket
from kubernetes.stream.ws_client import STDERR_CHANNEL, STDOUT_CHANNEL
from urllib3.exceptions import HTTPError as Urllib3Error

from .. import sandbox, token_refresh
from ..execution.port import DIAGNOSTICS_MARKER, EX_UNAVAILABLE, NOT_STARTED_FILE
from ..i18n import t
from . import cluster, manifests
from .request import PodRequest, pod_name
from .settings import ClientProcessEnv, K8sSettings, ProxyTemporarilyUnresolved, SettingsError

EX_RUNTIME = 125  # like `docker run` when the container cannot be run
MAX_OUTPUT_BYTES = 64 * 1024 * 1024  # stdout and stderr together; the Docker path has no tighter bound
# A lost exec session is followed by a short, bounded wait for the kubelet's terminal pod status
# (e.g. `Evicted` with the EmptyDir-limit message), which can arrive after the exec failed.
POD_STATUS_WAIT_S = 5.0
POD_STATUS_POLL_S = 0.25
_ENV_KEY_SAFE = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_")
_POD_ENDED = cluster.POD_ENDED_PHASES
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
# Atomic replace: the wrapper never reads a half-written token.
_STORE_TOKEN = f"(umask 077 && cat > {manifests.GH_TOKEN_FILE}.new && mv -f {manifests.GH_TOKEN_FILE}.new {manifests.GH_TOKEN_FILE})"
_STORE_WRAPPER = f"(umask 077 && mkdir -p {manifests.GH_BIN_DIR} && cat > {manifests.GH_WRAPPER} && chmod 700 {manifests.GH_WRAPPER})"
TOKEN_REFRESH_S = token_refresh.TOKEN_REFRESH_S


class TokenRefresher(token_refresh.TokenRefresher):
    """Keeps the identity token in the pod fresh while the command runs (``github_identity``, #573).

    :meth:`start` uploads the ``gh`` wrapper and the current token, then a daemon thread re-reads the server's
    token file every ``interval`` seconds and uploads the token when it changed. A failed refresh is reported on
    stderr and retried at the next check; it never ends the execution."""

    def __init__(self, pod: cluster.Pod, req: PodRequest, interval: float = TOKEN_REFRESH_S) -> None:
        self._pod = pod
        self._wrapper = False
        super().__init__(
            Path(req.gh_token_file),
            req.gh_token_key,
            publish=self._publish,
            warn=self._warn,
            interval=interval,
            extra_errors=(cluster.ClusterError, *_UNAVAILABLE_ERRORS),
            thread_name="gh-token-refresh",
            prepare=self._upload_wrapper,
        )

    def _upload_wrapper(self) -> None:
        if self._wrapper:
            return
        script = token_refresh.gh_wrapper_script(manifests.GH_TOKEN_FILE, manifests.GH_BIN_DIR)
        wrapper = script.encode()
        self._pod.upload(io.BytesIO(wrapper), len(wrapper), _STORE_WRAPPER)
        self._wrapper = True

    def _publish(self, token: str) -> None:
        data = token.encode()
        self._pod.upload(io.BytesIO(data), len(data), _STORE_TOKEN)

    def _warn(self, e: BaseException) -> None:
        print(t("k8s.client.token_refresh_failed", error=token_refresh.describe_error(e)), file=sys.stderr)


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
    view = cluster.parse_pod_status(pod)
    if reason := view.waiting_failure():
        raise cluster.ClusterError(t("k8s.client.cannot_start", reason=reason))
    if view.phase in _POD_ENDED:
        raise cluster.ClusterError(t("k8s.client.pod_ended", phase=view.phase, reason=_ended_reason(view)))
    for st in view.containers:
        if not st.init and st.name == manifests.CONTAINER and st.state.running is not None:
            return True
    return None


def _ended_reason(view: cluster.PodStatusView) -> str:
    """Why the pod ended before it ran: the first terminated container's reason and message."""
    for st in view.containers:
        term = st.state.terminated
        if term is not None and term.exit_code:
            return f"{st.name}: {term.reason or ''} {term.message or ''}".strip()
    return view.termination() or ""


def execute(
    req: PodRequest, settings: K8sSettings, stdin: bytes, environ: Mapping[str, str], sinks: dict[int, IO[bytes]]
) -> int:
    """Run ``req`` in a pod, forwarding its output to ``sinks``; returns the command's exit code.

    The result bundle lands in ``req.out_dir``. The pod is deleted whatever happens. Every exception
    carries ``command_started``: ``False`` when the failure happened before ``pod.run`` (the command
    certainly never started, #1016), ``True`` once the command was launched (conservative)."""
    command_started = False
    try:
        settings = settings.with_proxy_ip()  # the pod has no DNS
        name = pod_name(req.session_id)
        env = env_file(req.env_keys, environ, manifests.container_env(settings, req.profile))
        if len(env) > manifests.SECRETS_VOLUME_BYTES:
            raise cluster.ClusterError(
                t("k8s.client.env_too_large", size=len(env), limit=manifests.SECRETS_VOLUME_BYTES)
            )
        # Inside the exchange's private directory: removed with the exchange even when this process is killed.
        with tempfile.TemporaryDirectory(prefix="k8s-client-", dir=os.path.dirname(req.out_dir)) as tmp:
            kube = cluster.cluster_client(settings, tmp)
            pod = kube.pod(name, manifests.CONTAINER)
            archive = Path(tmp) / "input.tar"
            build_input(req, stdin, archive)
            kube.create_pod(manifests.execution_pod(settings, req))
            failed = True  # until the command finished successfully: capture diagnostics before deleting the pod
            started = False  # only after _started succeeded can a vanished pod be an exec-session loss
            try:
                kube.wait_pod(name, _started, settings.startup_timeout)
                started = True
                with archive.open("rb") as f:
                    pod.upload(f, archive.stat().st_size, _EXTRACT)
                archive.unlink()
                pod.upload(io.BytesIO(env), len(env), _STORE_ENV)
                refresher = TokenRefresher(pod, req) if req.gh_token_file and req.gh_token_key else None
                if refresher:
                    refresher.start()
                command_started = True
                try:
                    try:
                        code = pod.run(manifests.run_command(req), sinks, MAX_OUTPUT_BYTES)
                    finally:
                        if refresher:
                            refresher.stop()
                    bundle_path = f"{sandbox.OUT_DIR}/{sandbox.RESULT_BUNDLE_NAME}"
                    dest = Path(req.out_dir) / sandbox.RESULT_BUNDLE_NAME
                    pod.read_file(bundle_path, dest, sandbox.MAX_BUNDLE_BYTES)
                    failed = code != 0
                    return code
                except _UNAVAILABLE_ERRORS as e:
                    if isinstance(e, cluster.ClusterExecLost):
                        raise
                    raise _lost_exec(e) from e
            except cluster.ClusterError as e:
                # A refusal before start (isolation gate, image/config failure) is a deterministic runtime error.
                # A lost exec session gets a short bounded wait for the kubelet's status update (e.g. Evicted).
                wait_s = POD_STATUS_WAIT_S if isinstance(e, cluster.ClusterExecLost) else 0.0
                if started and (cause := _pod_termination(kube, name, wait_s=wait_s)):
                    raise cluster.ClusterExecLost(t("k8s.client.pod_terminated", cause=cause, error=e)) from e
                raise
            finally:
                if failed:
                    _emit_diagnostics(kube, name, sinks)
                kube.delete_pod(name)
    except BaseException as e:
        if command_started and isinstance(e, _UNAVAILABLE_ERRORS) and not isinstance(e, cluster.ClusterExecLost):
            raise _lost_exec(e) from e
        with contextlib.suppress(AttributeError):
            e.command_started = command_started  # type: ignore[attr-defined]
        raise


def _lost_exec(e: BaseException) -> cluster.ClusterExecLost:
    """A connection loss after the command started, reported as a lost exec session (#1098)."""
    lost = cluster.ClusterExecLost(_describe(e))
    lost.command_started = True  # type: ignore[attr-defined]
    return lost


def _pod_termination(kube: cluster.Cluster, name: str, *, wait_s: float = 0.0) -> str | None:
    """Why the execution pod is gone (termination reason and kubelet message), best effort, else ``None``.

    Queried at failure time when the exec fails with a runtime error: the pod still exists as Failed
    (e.g. ``Evicted`` with the kubelet's EmptyDir-limit message), or a 404 says it was already deleted.
    A lost exec session waits up to ``wait_s`` for that status update to arrive instead of capturing a
    stale ``Running`` status; the pod being gone or the deadline ends the wait. A failed read counts as
    no reason yet and keeps polling until the deadline (#1098)."""
    deadline = time.monotonic() + max(wait_s, 0.0)
    while True:
        try:
            view = kube.pod_status(name)
        except cluster.ClusterNotFound as e:
            return str(e)
        except Exception:  # noqa: BLE001 - best effort: never mask the original exec failure
            view = None
        if view is not None and (cause := view.termination()):
            return cause
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        time.sleep(min(POD_STATUS_POLL_S, remaining))


def _emit_diagnostics(kube: cluster.Cluster, name: str, sinks: dict[int, IO[bytes]]) -> None:
    """Pod status onto the stderr sink before the pod is deleted (ADR 0081, #466).

    The sink is the caller's pipe: the lines land in the drain snapshot/`stderr_tail` and
    thus the run log on failure. Best effort — never masks the original outcome."""
    sink = sinks.get(STDERR_CHANNEL)
    if sink is None:
        return
    text = kube.pod_diagnostics(name)
    if not text:
        return
    try:
        sink.write(f"{DIAGNOSTICS_MARKER}\n{text}\n".encode(errors="replace"))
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


def _proved_not_started(e: BaseException, *, entered: bool) -> bool:
    """Whether ``e`` proves the command never started (#1016).

    A failure before ``execute`` was entered never started the command; inside ``execute`` the
    ``command_started`` attribute carried by every exception decides. A missing attribute on an
    exception out of ``execute`` counts as started: uncertain status must not trigger a restart with a
    GitHub identity."""
    if not entered:
        return True
    return not bool(getattr(e, "command_started", True))


def _record_not_started(e: BaseException, req: PodRequest | None, *, entered: bool) -> None:
    """Record out of band that the command never started when ``e`` proves it (#1016).

    The marker goes into the exchange's private directory (the parent of ``req.out_dir``), never into
    ``req.out_dir`` or stderr: Docker mounts ``out_dir`` writable into the sandbox and stderr is
    untrusted command output. Best effort — a write failure must not mask the client's error."""
    if not _proved_not_started(e, entered=entered) or req is None:
        return
    with contextlib.suppress(OSError):
        (Path(req.out_dir).parent / NOT_STARTED_FILE).touch()


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    sinks: dict[int, IO[bytes]] = {STDOUT_CHANNEL: sys.stdout.buffer, STDERR_CHANNEL: sys.stderr.buffer}
    env = _take_environment()
    # This process serves one execution: bound every blocking websocket operation (connect included).
    websocket.setdefaulttimeout(cluster.SOCKET_TIMEOUT_S)
    req: PodRequest | None = None
    entered = False
    try:
        req = PodRequest.from_json(argv[0])
        settings = K8sSettings.from_env(env.client)
        stdin = _read_stdin()
        entered = True
        return execute(req, settings, stdin, env.execution, sinks)
    except cluster.ClusterExecLost as e:
        _record_not_started(e, req, entered=entered)
        sys.stderr.write(f"fabrikant k8s: {t('k8s.client.exec_lost', error=_describe(e))}\n")
        return EX_UNAVAILABLE
    except _UNAVAILABLE_ERRORS as e:
        _record_not_started(e, req, entered=entered)
        sys.stderr.write(f"fabrikant k8s: {t('k8s.client.unavailable', error=_describe(e))}\n")
        return EX_UNAVAILABLE
    except ProxyTemporarilyUnresolved as e:
        _record_not_started(e, req, entered=entered)
        sys.stderr.write(f"fabrikant k8s: {e}\n")
        return EX_UNAVAILABLE
    except (cluster.ClusterError, SettingsError, OSError, ValueError, IndexError) as e:
        sys.stderr.write(f"fabrikant k8s: {e}\n")
    except Exception as e:  # noqa: BLE001 - kubernetes client errors of every other kind
        sys.stderr.write(f"fabrikant k8s: {_describe(e)}\n")
    return EX_RUNTIME


def _describe(e: BaseException) -> str:
    return f"{type(e).__name__}: {e}"


if __name__ == "__main__":  # pragma: no cover - entry point of the client process
    sys.exit(main())
