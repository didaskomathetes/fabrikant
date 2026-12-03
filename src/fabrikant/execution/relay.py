"""Relay adapter of the sandbox runtime port (ADR 0073): inside a remote run pod, sandboxed executions
run in their own sandbox pods through the relay; the run pod's worker starts the relay client process.

The exchange is the shared one (:mod:`fabrikant.execution.exchange`); this adapter is only the transport.
The runner sets ``FABRIKANT_SANDBOX_RUNTIME=relay`` for the whole run pod (ADR 0073), so the registry
(:mod:`fabrikant.execution.registry`) selects this adapter inside run pods — never on the server itself.
"""

from __future__ import annotations

from collections.abc import Mapping

from .. import sandbox
from ..remote import relay
from . import exchange
from .port import ExecutionRequest


class RelayRuntime:
    """Sandboxed executions in separate pods via the relay (ADR 0073); the client is the relay client."""

    name = sandbox.RELAY_RUNTIME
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
        return sandbox.render_relay_cmd(cfg, session_id, cmd, exchange, dict(env), shell)

    def process_env(self, env: Mapping[str, str]) -> dict[str, str]:
        # The relay client process reads the agent env (it forwards it to the pod); nothing docker specific.
        return dict(env)

    def stop(self, session_id: str) -> None:
        relay.stop_relay(sandbox.container_name(session_id))

    def sweep(self) -> int:
        return 0  # the runner owns the pods: no orphaned containers on this host

    def diagnose(self) -> str | None:
        return None

    def has_program(self, program: str) -> None:
        """Programs come from the sandbox image, not from the run pod's ``PATH``."""
        return None
