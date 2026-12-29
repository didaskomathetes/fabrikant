"""Docker adapter of the sandbox runtime port (ADR 0054): ``docker run`` on the local daemon.

The exchange is the shared one (:mod:`fabrikant.execution.exchange`); this adapter is only the transport,
a thin wrapper around the rendering and container functions in :mod:`fabrikant.sandbox` that adds no
behaviour. The functions are looked up on the module at call time, so their documented behaviour (and
test doubles of them) stay the single source.

With ``github_identity`` the adapter also keeps the role's token file in a host directory mounted into the
container fresh while the command runs (:class:`TokenRefresher`, #573): the container's 1h installation
token would otherwise expire mid-run.
"""

from __future__ import annotations

import logging
import shutil
import subprocess
import threading
from collections.abc import Mapping
from pathlib import Path

from .. import capacity, sandbox, token_refresh
from ..atomicfile import write_atomic
from ..gitops import token_source
from ..i18n import t
from . import exchange
from .port import ExecutionRequest

DOCKER_CLI = "docker"
TOKEN_REFRESH_S = token_refresh.TOKEN_REFRESH_S
_LOCK = threading.Lock()
_REFRESHERS: dict[str, tuple[TokenRefresher, Path]] = {}
_logger = logging.getLogger(__name__)


class TokenRefresher(token_refresh.TokenRefresher):
    """Keeps the identity token file in the host directory mounted into a Docker container fresh (#573).

    :meth:`start` writes the current token into the mounted directory and a daemon thread re-reads the
    server's token file every ``interval`` seconds and replaces the mounted token when it changed. A failed
    refresh is reported on stderr and retried at the next check; it never ends the execution."""

    def __init__(self, gh_dir: Path, source: Path, key: str, interval: float = TOKEN_REFRESH_S) -> None:
        self._dir = gh_dir
        self._file = gh_dir / "token"
        super().__init__(
            source,
            key,
            publish=self._publish,
            warn=self._warn,
            interval=interval,
            thread_name="docker-gh-token-refresh",
        )

    def _publish(self, token: str) -> None:
        write_atomic(self._file, token, mode=0o644)

    def _warn(self, e: BaseException) -> None:
        _logger.warning("%s", t("docker.token_refresh_failed", error=token_refresh.describe_error(e)))


class DockerRuntime:
    """``docker run`` per execution; the docker CLI is the client process of the port contract."""

    name = "docker"
    isolated = True

    def __init__(self, refresh_interval: float | None = None) -> None:
        self._refresh_interval = TOKEN_REFRESH_S if refresh_interval is None else refresh_interval

    def start(self, request: ExecutionRequest) -> exchange.ExchangeExecution:
        return exchange.start(self, request)

    def machine_capacity(self) -> capacity.MachineCapacity:
        """Docker host totals for resource-override validation (#414)."""
        return capacity.host_capacity()

    def command(
        self,
        cfg: sandbox.SandboxConfig,
        session_id: str,
        cmd: list[str],
        exchange: sandbox.Exchange,
        env: Mapping[str, str],
        shell: sandbox.ShellOptions | None = None,
    ) -> list[str]:
        refresher: TokenRefresher | None = None
        gh_dir: Path | None = None
        token_file, token_key = token_source(env)
        if token_key:
            candidate = Path(exchange.tmpdir) / sandbox.DOCKER_GH_DIR_NAME
            if candidate.parent.is_dir():
                gh_dir = candidate
                bin_dir = gh_dir / "bin"
                bin_dir.mkdir(parents=True, exist_ok=True)
                gh_dir.chmod(0o755)
                bin_dir.chmod(0o755)
                wrapper = bin_dir / "gh"
                wrapper.write_text(
                    token_refresh.gh_wrapper_script(sandbox.DOCKER_GH_TOKEN_FILE, sandbox.DOCKER_GH_BIN_DIR)
                )
                wrapper.chmod(0o755)
                refresher = TokenRefresher(gh_dir, Path(token_file), token_key, self._refresh_interval)
        argv = sandbox.render_docker_cmd(cfg, session_id, cmd, exchange, dict(env), shell)
        if refresher and gh_dir:
            with _LOCK:
                previous = _REFRESHERS.pop(session_id, None)
                _REFRESHERS[session_id] = (refresher, gh_dir)
            if previous:
                previous[0].stop()
            refresher.start()
        return argv

    def process_env(self, env: Mapping[str, str]) -> dict[str, str]:
        return sandbox.docker_cli_env(env)

    def cpu_source(self, session_id: str):
        """CPU source of a running container: its cgroup ``cpu.stat`` (``None`` when unavailable)."""
        from ..step_progress import CommandCgroupCpuSource

        return CommandCgroupCpuSource(
            [DOCKER_CLI, "exec", sandbox.container_name(session_id), "cat", "/sys/fs/cgroup/cpu.stat"]
        )

    def stop_agent(self, session_id: str, timeout: float) -> None:
        """Signal the entrypoint inside the container to stop the agent and still export the result."""
        try:
            p = subprocess.run(
                [
                    DOCKER_CLI,
                    "exec",
                    sandbox.container_name(session_id),
                    "sh",
                    "-c",
                    sandbox.STOP_AGENT_SCRIPT,
                ],
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        except (subprocess.TimeoutExpired, OSError) as e:
            raise sandbox.SandboxError(str(e)) from e
        if p.returncode != 0:
            raise sandbox.SandboxError((p.stderr or p.stdout or f"docker exec exit {p.returncode}").strip())

    def stop(self, session_id: str) -> None:
        with _LOCK:
            entry = _REFRESHERS.pop(session_id, None)
        if entry:
            refresher, gh_dir = entry
            refresher.stop()
        sandbox.stop_container(session_id)
        if entry:
            shutil.rmtree(gh_dir, ignore_errors=True)

    def sweep(self) -> int:
        return sandbox.sweep_stale_containers()

    def diagnose(self) -> str | None:
        return None if shutil.which(DOCKER_CLI) else t("execution.docker.cli_missing", cli=DOCKER_CLI)

    def has_program(self, program: str) -> None:
        """Programs come from the sandbox image, not from the host's ``PATH`` (which the container does not get)."""
        return None

    def egress_allowlist_env(self) -> None:
        """Docker: the proxy is rendered from the server's own env (``fabrikant egress start``)."""
        return None
