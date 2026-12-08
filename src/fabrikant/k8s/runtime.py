"""Kubernetes adapter of the sandbox runtime port: one pod per execution (``FABRIKANT_SANDBOX_RUNTIME=kubernetes``).

The workspace travels through the shared ADR 0054 exchange (:mod:`fabrikant.execution.exchange`); this
adapter is only the transport. Its client process is :mod:`fabrikant.k8s.client`, started with
``python -I`` so that a worktree (the client's working directory, untrusted) cannot shadow a module.
"""

from __future__ import annotations

import logging
import os
import sys
import threading
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from .. import config
from ..execution import exchange
from ..i18n import t
from ..sandbox import EGRESS_AGENT, EGRESS_CHAT, SandboxError
from . import cluster, manifests
from .request import PodRequest
from .settings import (
    CHAT_MCP_URL_VAR,
    CHAT_PROXY_URL_VAR,
    ISOLATION_VAR,
    PROFILE_CHAT,
    ClientProcessEnv,
    K8sSettings,
    SettingsError,
    client_env,
)

if TYPE_CHECKING:  # pragma: no cover
    from ..execution.port import ExecutionRequest
    from ..sandbox import Exchange, SandboxConfig, ShellOptions

log = logging.getLogger(__name__)
CLIENT_MODULE = "fabrikant.k8s.client"
# `stop` looks once more after this delay: a client killed while creating its pod may have sent the request
# that creates it just before the first look (the pod would otherwise wait for its claim timeout). 0: no retry.
STOP_RETRY_S = 5.0
_API_CACHE: dict[K8sSettings, Any] = {}
_API_LOCK = threading.Lock()


def runtime_api(settings: K8sSettings) -> Any:
    """In-process API client for ``settings`` (stop, sweep, diagnose), created once per process.

    Certificate files of the client library go to a private directory under the state directory."""
    with _API_LOCK:
        if settings not in _API_CACHE:
            temp_dir = config.STATE_DIR / "k8s"
            temp_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            _API_CACHE[settings] = cluster.core_api(settings, str(temp_dir))
        return _API_CACHE[settings]


class KubernetesRuntime:
    """Executions as pods in ``FABRIKANT_K8S_NAMESPACE``."""

    name = "kubernetes"
    isolated = True

    def __init__(self, settings: K8sSettings | None = None) -> None:
        try:
            self.settings = settings or K8sSettings.from_env()
        except SettingsError as e:
            raise SandboxError(str(e)) from e

    def start(self, request: ExecutionRequest) -> exchange.ExchangeExecution:
        if request.egress not in ("", EGRESS_AGENT, EGRESS_CHAT):
            raise SandboxError(t("k8s.runtime.no_egress_profile", profile=request.egress))
        if request.egress == EGRESS_CHAT and self.settings.isolated and not self.settings.chat_proxy_url:
            # Chat pods have a NetworkPolicy and proxy of their own (ADR 0078 "Chat copilot"); never the steps' one.
            raise SandboxError(t("k8s.runtime.no_chat_proxy", var=CHAT_PROXY_URL_VAR))
        return exchange.start(self, request)

    def command(
        self,
        cfg: SandboxConfig,
        session_id: str,
        cmd: list[str],
        exchange: Exchange,
        env: Mapping[str, str],
        shell: ShellOptions | None = None,
    ) -> list[str]:
        helpers = cfg.helper_scripts + (shell.helper_files if shell else ())
        req = PodRequest(
            session_id=session_id,
            image=cfg.image,
            ref=exchange.ref,
            cmd=tuple(cmd),
            env_keys=tuple(sorted(env)),
            in_bundle=str(exchange.in_bundle),
            out_dir=str(exchange.out_dir),
            helper_paths=tuple(dict.fromkeys(str(h) for h in helpers)),
            memory=cfg.memory,
            cpus=cfg.cpus,
            work_size=cfg.work_size,
            tmp_size=cfg.tmp_size,
            user=cfg.user,
            profile=PROFILE_CHAT if cfg.egress == EGRESS_CHAT else "",
            mcp_url=os.environ.get(CHAT_MCP_URL_VAR, "").strip() if cfg.egress == EGRESS_CHAT else "",
        )
        return [sys.executable, "-I", "-m", CLIENT_MODULE, req.to_json()]

    def process_env(self, env: Mapping[str, str]) -> dict[str, str]:
        """The server's cluster access and settings, plus ``env`` under its own prefix (never mixed)."""
        return ClientProcessEnv(client=client_env(), execution=env).to_environ()

    def stop(self, session_id: str) -> None:
        selector = manifests.selector(self.settings, session_id)
        self._delete(selector)
        if STOP_RETRY_S:
            retry = threading.Timer(STOP_RETRY_S, self._delete, (selector,))
            retry.daemon = True
            retry.start()

    def sweep(self) -> int:
        return self._delete(manifests.selector(self.settings))

    def diagnose(self) -> str | None:
        """Can this process reach the cluster and see pods in the namespace? Warns when isolation is off."""
        if not self.settings.isolated:
            log.warning(t("k8s.runtime.isolation_off", var=ISOLATION_VAR))
        try:
            cluster.can_list_pods(runtime_api(self.settings), self.settings.namespace)
        except Exception as e:  # noqa: BLE001 - kubeconfig, API and transport errors alike
            return t("k8s.runtime.unreachable", namespace=self.settings.namespace, error=e)
        return None

    def has_program(self, program: str) -> None:
        """Programs come from the execution image; the server's own ``PATH`` and image say nothing about them."""
        return None

    def _delete(self, selector: str) -> int:
        """Best effort: a cluster error is logged, never raised (stop and sweep must not fail a step)."""
        try:
            return cluster.delete_pods(runtime_api(self.settings), self.settings.namespace, selector)
        except Exception as e:  # noqa: BLE001 - config, API and transport errors alike
            log.warning(t("k8s.runtime.cleanup_failed", selector=selector, error=e))
            return 0
