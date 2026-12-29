"""Kubernetes adapter of the sandbox runtime port: one pod per execution (``FABRIKANT_SANDBOX_RUNTIME=kubernetes``).

The workspace travels through the shared ADR 0054 exchange (:mod:`fabrikant.execution.exchange`); this
adapter is only the transport. Its client process is :mod:`fabrikant.k8s.client`, started with
``python -I`` so that a worktree (the client's working directory, untrusted) cannot shadow a module.
"""

from __future__ import annotations

import logging
import sys
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .. import capacity, config, egress
from ..envvars import RUN_ID_ENV
from ..execution import exchange
from ..gitops import token_source
from ..i18n import t
from ..sandbox import EGRESS_AGENT, EGRESS_CHAT, STOP_AGENT_SCRIPT, SandboxError
from ..step_resources import KubernetesPodMetricsSource, MetricsSource, ResourceSampler, StepUsage, current_usage
from . import cluster, manifests
from .request import PodRequest, pod_name
from .settings import (
    CHAT_PROXY_URL_VAR,
    ISOLATION_VAR,
    MEMORY_GATEWAY_URL_VAR,
    ClientProcessEnv,
    K8sSettings,
    SettingsError,
    client_env,
    resolve_memory_gateway_url,
)

if TYPE_CHECKING:  # pragma: no cover
    from ..execution.port import ExecutionRequest
    from ..sandbox import Exchange, SandboxConfig, ShellOptions

log = logging.getLogger(__name__)
CLIENT_MODULE = "fabrikant.k8s.client"
# `stop` looks once more after this delay: a client killed while creating its pod may have sent the request
# that creates it just before the first look (the pod would otherwise wait for its claim timeout). 0: no retry.
STOP_RETRY_S = 5.0
_API_CACHE: dict[K8sSettings, cluster.Cluster] = {}
_API_LOCK = threading.Lock()
#: How long a read allowlist value is reused (seconds). It changes only with a `helm upgrade` of the steps chart.
ALLOWLIST_TTL_S = 30.0
_ALLOWLIST_CACHE: dict[K8sSettings, tuple[float, dict[str, str]]] = {}
_ALLOWLIST_LOCK = threading.Lock()


def runtime_api(settings: K8sSettings) -> cluster.Cluster:
    """In-process cluster client for ``settings`` (stop, sweep, diagnose), created once per process.

    Certificate files of the client library go to a private directory under the state directory."""
    with _API_LOCK:
        if settings not in _API_CACHE:
            temp_dir = config.STATE_DIR / "k8s"
            temp_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            _API_CACHE[settings] = cluster.cluster_client(settings, str(temp_dir))
        return _API_CACHE[settings]


@dataclass(frozen=True, slots=True)
class _SessionSampler:
    """A running sampler and the step its session belongs to."""

    sampler: ResourceSampler
    usage: StepUsage


class KubernetesRuntime:
    """Executions as pods in ``FABRIKANT_K8S_NAMESPACE``."""

    name = "kubernetes"
    isolated = True

    def __init__(self, settings: K8sSettings | None = None, metrics_source: MetricsSource | None = None) -> None:
        try:
            self.settings = settings or K8sSettings.from_env()
        except SettingsError as e:
            raise SandboxError(str(e)) from e
        self._unreachable_at_start = False
        self._metrics_source = metrics_source
        self._samplers: dict[str, _SessionSampler] = {}
        self._samplers_lock = threading.Lock()

    def _resource_source(self) -> MetricsSource | None:
        if self._metrics_source is not None:
            return self._metrics_source
        if self.settings.pod_metrics:
            return KubernetesPodMetricsSource(runtime_api(self.settings), manifests.CONTAINER)
        return None

    def _start_sampler(self, session_id: str) -> None:
        """Measure the session for the running step, when sampling is on; never fails the execution."""
        usage = current_usage()
        if usage is None:
            return
        try:
            source = self._resource_source()
            if source is None:
                return
            sampler = ResourceSampler(source, pod_name(session_id))
            sampler.start()
        except Exception as e:  # noqa: BLE001 - kubeconfig, API client or no thread left
            log.warning(t("k8s.runtime.pod_metrics_unavailable", error=e))
            return
        with self._samplers_lock:
            self._samplers[session_id] = _SessionSampler(sampler, usage)

    def _take_sampler(self, session_id: str) -> _SessionSampler | None:
        """The session's sampler, told to stop; its usage is collected once the pod is gone."""
        with self._samplers_lock:
            session = self._samplers.pop(session_id, None)
        if session is not None:
            session.sampler.signal_stop()
        return session

    def machine_capacity(self) -> capacity.MachineCapacity | None:
        """Largest node allocatable memory/CPU; None when the API is unreachable or nodes are not listable."""
        try:
            return runtime_api(self.settings).node_capacity()
        except Exception:  # noqa: BLE001 - validation skips a capacity it is not allowed/able to read
            return None

    def start(self, request: ExecutionRequest) -> exchange.ExchangeExecution:
        if request.egress not in ("", EGRESS_AGENT, EGRESS_CHAT):
            raise SandboxError(t("k8s.runtime.no_egress_profile", profile=request.egress))
        if request.egress == EGRESS_CHAT and self.settings.isolated and not self.settings.chat_proxy_url:
            # Chat pods have a NetworkPolicy and proxy of their own (ADR 0078 "Chat copilot"); never the steps' one.
            raise SandboxError(t("k8s.runtime.no_chat_proxy", var=CHAT_PROXY_URL_VAR))
        execution = exchange.start(self, request)
        self._start_sampler(request.session_id)
        return execution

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
        chat = cfg.egress == EGRESS_CHAT  # the k8s profile vocabulary (settings.PROFILES) has no "agent"
        gh_token_file, gh_token_key = token_source(env)
        req = PodRequest(
            session_id=session_id,
            image=cfg.image,
            ref=exchange.ref,
            cmd=tuple(cmd),
            env_keys=tuple(sorted(env)),
            in_bundle=str(exchange.in_bundle),
            out_dir=str(exchange.out_dir),
            run_id=str(env.get(RUN_ID_ENV) or ""),
            step_name=usage.step_name if (usage := current_usage()) else "",
            helper_paths=tuple(dict.fromkeys(str(h) for h in helpers)),
            memory=cfg.memory,
            cpus=cfg.cpus,
            cpu_request=cfg.cpu_request,
            memory_request=cfg.memory_request,
            work_size=cfg.work_size,
            tmp_size=cfg.tmp_size,
            user=cfg.user,
            profile=EGRESS_CHAT if chat else "",
            mcp_url=self.settings.chat_mcp_url if chat else "",
            gh_token_file=gh_token_file,
            gh_token_key=gh_token_key,
        )
        return [sys.executable, "-I", "-m", CLIENT_MODULE, req.to_json()]

    def process_env(self, env: Mapping[str, str]) -> dict[str, str]:
        """The server's cluster access and settings, plus ``env`` under its own prefix (never mixed)."""
        client = client_env()
        if self.settings.memory_gateway_url:
            client[MEMORY_GATEWAY_URL_VAR] = self.settings.memory_gateway_url
        return ClientProcessEnv(client=client, execution=env).to_environ()

    def sandbox_url(self, url: str) -> str:
        """``url`` with its host resolved to an address here (pods have no DNS), preserving the path.

        Raises:
            SandboxError: the URL is invalid or its host does not resolve."""
        try:
            return resolve_memory_gateway_url(url)
        except SettingsError as e:
            raise SandboxError(str(e)) from e

    def cpu_source(self, session_id: str):
        """CPU source of a running pod: its cgroup ``cpu.stat`` (``None`` when unavailable)."""
        from ..step_progress import CgroupCpuSource

        def read() -> str | None:
            import io

            kube = runtime_api(self.settings)
            pod = kube.pod(pod_name(session_id), manifests.CONTAINER)
            out = io.BytesIO()
            if pod.run(["cat", "/sys/fs/cgroup/cpu.stat"], {1: out}, 4096, timeout=2.0) != 0:
                return None
            return out.getvalue().decode(errors="replace")

        return CgroupCpuSource(read)

    def stop_agent(self, session_id: str, timeout: float) -> None:
        """Signal the entrypoint in the pod to stop the agent and still export the result."""
        kube = runtime_api(self.settings)
        pod = kube.pod(pod_name(session_id), manifests.CONTAINER)
        code = pod.run(["sh", "-c", STOP_AGENT_SCRIPT], {}, 4096, timeout=timeout)
        if code != 0:
            raise SandboxError(t("k8s.runtime.stop_agent_failed", session_id=session_id, code=code))

    def diagnostics(self, session_id: str) -> str:
        """Pod status (OOMKilled/restarts) of the session's pod (ADR 0081).

        Captured by callers before `stop`/`finish` deletes the pod; best effort — a cluster
        error degrades to an unavailable line inside :meth:`cluster.Cluster.pod_diagnostics` and a
        client error to an empty string here."""
        try:
            kube = runtime_api(self.settings)
        except Exception as e:  # noqa: BLE001 - diagnostics are best effort
            log.warning(t("k8s.runtime.cleanup_failed", selector=session_id, error=e))
            return ""
        return kube.pod_diagnostics(pod_name(session_id))

    def stop(self, session_id: str) -> None:
        session = self._take_sampler(session_id)
        selector = manifests.selector(self.settings, session_id)
        self._delete(selector)
        if STOP_RETRY_S:
            retry = threading.Timer(STOP_RETRY_S, self._delete, (selector,))
            retry.daemon = True
            retry.start()
        if session is not None:
            session.usage.add(session.sampler.stop())

    def sweep(self) -> int:
        """Remove orphaned pods; skipped when :meth:`diagnose` found the API unreachable (it would only wait for the
        same timeouts again and hold up the server start)."""
        if self._unreachable_at_start:
            return 0
        return self._delete(manifests.selector(self.settings))

    def diagnose(self) -> str | None:
        """Can this process reach the cluster and see pods in the namespace? Warns when isolation is off.

        Logs the endpoint and namespace before the first API request and uses the short startup
        connect/read timeouts. An unreachable API is a reported problem like any other with
        ``FABRIKANT_K8S_API_REQUIRED=false``. Raises:
            SandboxError: the API is required and unreachable or timed out at startup, so the server exits
                non-zero with the cause in the process log."""
        if not self.settings.isolated:
            log.warning(t("k8s.runtime.isolation_off", var=ISOLATION_VAR))
        try:
            kube = runtime_api(self.settings)
        except Exception as e:  # noqa: BLE001 - kubeconfig, API and transport errors alike
            return t(
                "k8s.runtime.unreachable",
                endpoint="?",
                namespace=self.settings.namespace,
                error=e,
            )
        endpoint = kube.endpoint or "?"
        log.info(t("k8s.runtime.checking_api", endpoint=endpoint, namespace=self.settings.namespace))
        try:
            kube.can_list_pods()
        except Exception as e:  # noqa: BLE001 - kubeconfig, API and transport errors alike
            if cluster.is_unreachable(e):
                self._unreachable_at_start = True
                problem = t(
                    "k8s.runtime.startup_unreachable",
                    endpoint=endpoint,
                    namespace=self.settings.namespace,
                    error=e,
                    connect=cluster.DIAGNOSE_CONNECT_TIMEOUT_S,
                    read=cluster.DIAGNOSE_READ_TIMEOUT_S,
                )
                if self.settings.api_required:
                    raise SandboxError(problem) from e
                return problem
            return t(
                "k8s.runtime.unreachable",
                endpoint=endpoint,
                namespace=self.settings.namespace,
                error=e,
            )
        return None

    def egress_allowlist_env(self) -> dict[str, str]:
        """The installation's one allowlist value: the steps chart's ConfigMap (:func:`manifests.allowlist_configmap`,
        key :data:`fabrikant.egress.ALLOWLIST_VAR`), the one the proxy's init container renders its filter from.
        Read through the API, reused for :data:`ALLOWLIST_TTL_S`; a failed read is not cached.

        Raises:
            SandboxError: the ConfigMap or its key is missing, or the API refused or failed the read. The proxy
                does not start without it either, so callers fail closed."""
        now = time.monotonic()
        with _ALLOWLIST_LOCK:
            cached = _ALLOWLIST_CACHE.get(self.settings)
            if cached is not None and now - cached[0] < ALLOWLIST_TTL_S:
                return dict(cached[1])
        name = manifests.allowlist_configmap(self.settings)
        try:
            data = runtime_api(self.settings).read_configmap(name)
        except Exception as e:  # noqa: BLE001 - kubeconfig, API and transport errors alike
            raise self._allowlist_error(name, e) from e
        if egress.ALLOWLIST_VAR not in data:
            raise self._allowlist_error(name, t("k8s.runtime.allowlist_key_missing", key=egress.ALLOWLIST_VAR))
        env = {egress.ALLOWLIST_VAR: data[egress.ALLOWLIST_VAR]}
        with _ALLOWLIST_LOCK:
            _ALLOWLIST_CACHE[self.settings] = (now, env)
        return dict(env)

    def _allowlist_error(self, name: str, error: object) -> SandboxError:
        return SandboxError(
            t("k8s.runtime.allowlist_unreadable", name=name, namespace=self.settings.namespace, error=error)
        )

    def has_program(self, program: str) -> None:
        """Programs come from the execution image; the server's own ``PATH`` and image say nothing about them."""
        return None

    def _delete(self, selector: str) -> int:
        """Best effort: a cluster error is logged, never raised (stop and sweep must not fail a step)."""
        try:
            return runtime_api(self.settings).delete_pods(selector)
        except Exception as e:  # noqa: BLE001 - config, API and transport errors alike
            log.warning(t("k8s.runtime.cleanup_failed", selector=selector, error=e))
            return 0
