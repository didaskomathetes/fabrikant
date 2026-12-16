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

import os
import shutil
import sys
import threading
from collections.abc import Mapping
from pathlib import Path

from .. import sandbox
from ..gitops import token_from_env_file, token_source
from ..i18n import t
from . import exchange
from .port import ExecutionRequest

DOCKER_CLI = "docker"
TOKEN_REFRESH_S = 60.0  # how often the source token file is checked for a rotated token (only a change is copied)
_LOCK = threading.Lock()
_REFRESHERS: dict[str, tuple[TokenRefresher, Path]] = {}


class TokenRefresher:
    """Keeps the identity token file in the host directory mounted into a Docker container fresh (#573).

    :meth:`start` writes the current token into the mounted directory and a daemon thread re-reads the
    server's token file every ``interval`` seconds and replaces the mounted token when it changed. A failed
    refresh is reported on stderr and retried at the next check; it never ends the execution."""

    def __init__(self, gh_dir: Path, source: Path, key: str, interval: float = TOKEN_REFRESH_S) -> None:
        self._dir = gh_dir
        self._file = gh_dir / "token"
        self._source = source
        self._key = key
        self._interval = interval
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="docker-gh-token-refresh", daemon=True)
        self._last = ""

    def start(self) -> None:
        """Write the current token best-effort, then start refreshing."""
        try:
            self.refresh()
        except (OSError, UnicodeError) as e:
            _warn(e)
        self._thread.start()

    def stop(self) -> None:
        """End the refreshing (idempotent)."""
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=self._interval)

    def refresh(self) -> None:
        """Replace the mounted token file if the source token changed since the last copy."""
        token = token_from_env_file(self._source, self._key)
        if token and token != self._last:
            tmp = self._dir / f".token.{os.getpid()}.{threading.get_ident()}"
            tmp.write_text(token)
            tmp.chmod(0o644)
            tmp.replace(self._file)
            self._last = token

    def _loop(self) -> None:
        while not self._stop.wait(self._interval):
            try:
                self.refresh()
            except (OSError, UnicodeError) as e:
                _warn(e)


def _warn(e: BaseException) -> None:
    print(t("docker.token_refresh_failed", error=f"{type(e).__name__}: {e}"), file=sys.stderr)


class DockerRuntime:
    """``docker run`` per execution; the docker CLI is the client process of the port contract."""

    name = "docker"
    isolated = True

    def __init__(self, refresh_interval: float | None = None) -> None:
        self._refresh_interval = TOKEN_REFRESH_S if refresh_interval is None else refresh_interval

    def start(self, request: ExecutionRequest) -> exchange.ExchangeExecution:
        return exchange.start(self, request)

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
                wrapper.write_text(sandbox.DOCKER_GH_WRAPPER_SCRIPT)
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
