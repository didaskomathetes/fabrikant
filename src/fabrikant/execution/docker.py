"""Docker adapter of the sandbox runtime port (ADR 0054): ``docker run`` on the local daemon.

The exchange is the shared one (:mod:`fabrikant.execution.exchange`); this adapter is only the transport,
a thin wrapper around the rendering and container functions in :mod:`fabrikant.sandbox` that adds no
behaviour. The functions are looked up on the module at call time, so their documented behaviour (and
test doubles of them) stay the single source.
"""

from __future__ import annotations

import shutil
from collections.abc import Mapping

from .. import sandbox
from ..i18n import t
from . import exchange
from .port import ExecutionRequest

DOCKER_CLI = "docker"


class DockerRuntime:
    """``docker run`` per execution; the docker CLI is the client process of the port contract."""

    name = "docker"
    isolated = True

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
        return sandbox.render_docker_cmd(cfg, session_id, cmd, exchange, dict(env), shell)

    def process_env(self, env: Mapping[str, str]) -> dict[str, str]:
        return sandbox.docker_cli_env(env)

    def stop(self, session_id: str) -> None:
        sandbox.stop_container(session_id)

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
