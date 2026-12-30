"""Settings of the Kubernetes sandbox runtime (``FABRIKANT_K8S_*``), read once per client process."""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
import socket
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any, TypeVar, cast
from urllib.parse import urlsplit

from .. import egress
from ..agentenv import EXTRA_ALLOWLIST_VAR, extra_allowlist_names
from ..config import GIT_PUSH_MAX_CHARS_ENV, STEP_PROGRESS_INTERVAL_ENV
from ..decisions.runlink import PUBLIC_URL_ENV
from ..execution.registry import RUNTIME_VAR
from ..i18n import t
from ..memory.gateway import SERVICE_URL_VAR as MEMORY_GATEWAY_URL_VAR
from ..runrequest import RUN_REQUEST_ENV
from ..sandbox import (
    CPUS_VAR,
    EGRESS_CHAT,
    ENABLE_VAR,
    IMAGE_NAME_ENV_PREFIX,
    IMAGE_VAR,
    MEMORY_VAR,
    PIDS_LIMIT_VAR,
    TMP_SIZE_VAR,
    USER_VAR,
    WORK_SIZE_VAR,
)

log = logging.getLogger(__name__)

NAMESPACE_VAR = "FABRIKANT_K8S_NAMESPACE"
CONTEXT_VAR = "FABRIKANT_K8S_CONTEXT"
PROXY_URL_VAR = "FABRIKANT_K8S_PROXY_URL"
STARTUP_TIMEOUT_VAR = "FABRIKANT_K8S_STARTUP_TIMEOUT"
MAX_SECONDS_VAR = "FABRIKANT_K8S_MAX_SECONDS"
INSTALLATION_VAR = "FABRIKANT_K8S_INSTALLATION"
RUNTIME_CLASS_VAR = "FABRIKANT_K8S_RUNTIME_CLASS"
PULL_POLICY_VAR = "FABRIKANT_K8S_PULL_POLICY"
ISOLATION_VAR = "FABRIKANT_K8S_NETWORK_ISOLATION"
GATE_IMAGE_VAR = "FABRIKANT_K8S_GATE_IMAGE"
API_REQUIRED_VAR = "FABRIKANT_K8S_API_REQUIRED"
#: Read step-pod CPU/memory from ``pods.metrics.k8s.io`` (needs the steps chart's metrics grant; off by default).
POD_METRICS_VAR = "FABRIKANT_K8S_POD_METRICS"
POD_METRICS_VALUES = {"": False, "true": True, "false": False}
#: The chat egress proxy (ADR 0078 "Chat copilot"): chat execution pods use it instead of the step proxy.
CHAT_PROXY_URL_VAR = "FABRIKANT_K8S_CHAT_PROXY_URL"
#: The chat MCP endpoint's URL (as the chat proxy reaches it): the isolation gate of a chat pod checks it.
CHAT_MCP_URL_VAR = "FABRIKANT_CHAT_MCP_URL"
RUN_JOB_IMAGE_VAR = "FABRIKANT_K8S_RUN_JOB_IMAGE"
RUN_JOB_SERVICE_ACCOUNT_VAR = "FABRIKANT_K8S_RUN_JOB_SERVICE_ACCOUNT"
RUN_JOB_TTL_VAR = "FABRIKANT_K8S_RUN_JOB_TTL_SECONDS"
RUN_JOB_CPU_REQUEST_VAR = "FABRIKANT_K8S_RUN_JOB_CPU_REQUEST"
RUN_JOB_MEMORY_REQUEST_VAR = "FABRIKANT_K8S_RUN_JOB_MEMORY_REQUEST"
RUN_JOB_CPU_LIMIT_VAR = "FABRIKANT_K8S_RUN_JOB_CPU_LIMIT"
RUN_JOB_MEMORY_LIMIT_VAR = "FABRIKANT_K8S_RUN_JOB_MEMORY_LIMIT"
RUN_JOB_IMAGE_PULL_SECRETS_VAR = "FABRIKANT_K8S_RUN_JOB_IMAGE_PULL_SECRETS"
RUN_JOB_SECRET_ENV_VAR = "FABRIKANT_K8S_RUN_JOB_SECRET_ENV"  # nosec B105 # env var name, not a secret
#: Secret whose keys back the agent env extras of run Job pods (the chart's `existingSecret`).
RUN_JOB_SECRET_NAME_VAR = "FABRIKANT_K8S_RUN_JOB_SECRET_NAME"  # nosec B105 # env var name, not a secret
#: Namespace the run Jobs are created in (the run namespace, where the chart's Role lives); empty: `namespace`.
RUN_JOB_NAMESPACE_VAR = "FABRIKANT_K8S_RUN_JOB_NAMESPACE"
#: JSON list of `{name, value}` plain environment variables of the run Job pod (never Secret values).
RUN_JOB_ENV_VAR = "FABRIKANT_K8S_RUN_JOB_ENV"
#: JSON `{secret, key}`: the Secret key mounted into the run Job pod as the database CA certificate.
RUN_JOB_CA_VAR = "FABRIKANT_K8S_RUN_JOB_CA"
#: JSON `{claim, mountPath}`: the PersistentVolumeClaim mounted into the run Job pod (the data volume).
RUN_JOB_VOLUME_VAR = "FABRIKANT_K8S_RUN_JOB_VOLUME"
#: JSON label map of the server pod the run Job pod must share a node with; empty: no affinity.
RUN_JOB_AFFINITY_VAR = "FABRIKANT_K8S_RUN_JOB_AFFINITY"
#: JSON list of Kubernetes volume specs mounted into the run Job pod (references only, never secret values).
RUN_JOB_EXTRA_VOLUMES_VAR = "FABRIKANT_K8S_RUN_JOB_EXTRA_VOLUMES"
#: JSON list of Kubernetes volumeMount specs of the run Job container (names must match `extraVolumes`).
RUN_JOB_EXTRA_VOLUME_MOUNTS_VAR = "FABRIKANT_K8S_RUN_JOB_EXTRA_VOLUME_MOUNTS"
#: Name of the data PersistentVolumeClaim volume of a run Job pod (mounted when configured).
RUN_JOB_DATA_VOLUME = "data"
#: Name of the database CA Secret volume of a run Job pod.
RUN_JOB_CA_VOLUME = "db-ca"
#: Volume names the chart already sets for the run Job pod (an extra volume must not shadow them).
RESERVED_RUN_JOB_VOLUMES = (RUN_JOB_DATA_VOLUME, RUN_JOB_CA_VOLUME)
#: Variables of the server the client process needs to reach the cluster (``PATH``: kubeconfig credential
#: plugins). Never taken from the execution environment (:class:`ClientProcessEnv`).
CLIENT_ENV_NAMES = ("HOME", "KUBECONFIG", "KUBERNETES_SERVICE_HOST", "KUBERNETES_SERVICE_PORT", "PATH")
SETTINGS_PREFIX = "FABRIKANT_K8S_"
#: Prefix of the execution environment's keys in the client process's environment (no client name has it).
EXECUTION_ENV_PREFIX = "FABRIKANT_EXECUTION_ENV_"

DEFAULT_STARTUP_TIMEOUT_S = 300  # image pull + scheduling; separate from the step timeout
DEFAULT_MAX_SECONDS = 6 * 3600  # activeDeadlineSeconds: upper bound if nobody deletes the pod
DEFAULT_PULL_POLICY = "IfNotPresent"
DEFAULT_RUN_JOB_SERVICE_ACCOUNT = "default"
DEFAULT_RUN_JOB_TTL_SECONDS = 24 * 3600
DEFAULT_RUN_JOB_CPU_REQUEST = "100m"
DEFAULT_RUN_JOB_MEMORY_REQUEST = "256Mi"
DEFAULT_RUN_JOB_CPU_LIMIT = "1"
DEFAULT_RUN_JOB_MEMORY_LIMIT = "1Gi"
PULL_POLICIES = ("Always", "IfNotPresent", "Never")
ISOLATION_REQUIRED = "required"
ISOLATION_OFF = "off"
API_REQUIRED_VALUES = {"": True, "true": True, "false": False}
ISOLATION_MODES = (ISOLATION_REQUIRED, ISOLATION_OFF)
PULL_POLICY_VALUES = {"": DEFAULT_PULL_POLICY, **{policy: policy for policy in PULL_POLICIES}}
ISOLATION_VALUES = {"": ISOLATION_REQUIRED, **{mode: mode for mode in ISOLATION_MODES}}
_LABEL_VALUE_RE = re.compile(r"^[A-Za-z0-9]([-A-Za-z0-9_.]{0,61}[A-Za-z0-9])?$")
#: A namespace name: a DNS-1123 label (lowercase), as the Kubernetes API server requires it.
_NAMESPACE_RE = re.compile(r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$")
#: Egress profiles of an execution pod (``PodRequest.profile``): ``""`` (steps and agents) or
#: :data:`~fabrikant.sandbox.EGRESS_CHAT` (the chat copilot's CLI, ADR 0078).
PROFILES = ("", EGRESS_CHAT)


class SettingsError(ValueError):
    """Missing or invalid ``FABRIKANT_K8S_*`` setting."""


class ProxyTemporarilyUnresolved(SettingsError):
    """The egress proxy's host could not be resolved right now (``EAI_AGAIN``); a later attempt may succeed."""


def check_profile(profile: str) -> str:
    """``profile`` if it is one of :data:`PROFILES`; fails closed instead of falling back to the steps profile.

    Raises:
        SettingsError: an unknown profile (a ``ValueError``)."""
    if profile not in PROFILES:
        raise SettingsError(t("k8s.settings.unknown_profile", profile=profile))
    return profile


def _invalid_value(var: str, value: object) -> str:
    return t("k8s.settings.invalid_value", var=var, value=value)


@dataclass(frozen=True, slots=True)
class SecretEnvRef:
    """Reference to one Secret key, mounted as environment variable ``name`` (never a value)."""

    name: str
    secret: str
    key: str


@dataclass(frozen=True, slots=True)
class PlainEnv:
    """One plain environment variable of the run Job pod (a configured value, never a Secret reference)."""

    name: str
    value: str


@dataclass(frozen=True, slots=True)
class CaCertRef:
    """One Secret key, mounted into the run Job pod as its database CA certificate file."""

    secret: str
    key: str


@dataclass(frozen=True, slots=True)
class RunJobVolume:
    """A PersistentVolumeClaim mounted into the run Job pod (the shared data volume)."""

    claim: str
    mount_path: str


@dataclass(frozen=True)
class K8sSettings:
    """Where and how execution pods and run Jobs are created."""

    namespace: str
    context: str = ""  # kubeconfig context; empty: in-cluster config, else the current context
    proxy_url: str = ""  # egress proxy (ADR 0051) for the pods; empty: no proxy variables
    startup_timeout: int = DEFAULT_STARTUP_TIMEOUT_S
    max_seconds: int = DEFAULT_MAX_SECONDS
    installation: str = "default"  # required in the environment (from_env): unique per server in a namespace
    runtime_class: str = ""
    pull_policy: str = DEFAULT_PULL_POLICY
    isolation: str = ISOLATION_REQUIRED  # "off" only for clusters without a policy-enforcing network plugin
    api_required: bool = True  # an unreachable API ends the server start; False: only a warning
    pod_metrics: bool = False  # sample step-pod CPU/memory (off by default: existing setups behave as before)
    gate_image: str = ""  # image with python3 for the isolation gate (required with isolation)
    chat_proxy_url: str = ""  # the chat egress proxy; empty: no chat executions on Kubernetes
    chat_mcp_url: str = ""  # the chat MCP endpoint (checked by a chat pod's gate)
    chat_mcp_ca: str = ""  # PEM of the CA the gate verifies an https endpoint with (public)
    memory_gateway_url: str = ""  # the memory gateway base URL as the engine reaches it
    # Run orchestrator Jobs (ADR 0075 stage 3): rendered from configuration, never secret values.
    run_job_image: str = ""
    run_job_service_account: str = DEFAULT_RUN_JOB_SERVICE_ACCOUNT
    run_job_ttl_seconds: int = DEFAULT_RUN_JOB_TTL_SECONDS
    run_job_cpu_request: str = DEFAULT_RUN_JOB_CPU_REQUEST
    run_job_memory_request: str = DEFAULT_RUN_JOB_MEMORY_REQUEST
    run_job_cpu_limit: str = DEFAULT_RUN_JOB_CPU_LIMIT
    run_job_memory_limit: str = DEFAULT_RUN_JOB_MEMORY_LIMIT
    run_job_image_pull_secrets: tuple[str, ...] = ()
    run_job_secret_env: tuple[SecretEnvRef, ...] = ()
    #: Secret whose keys become ``secretKeyRef`` env vars for `FABRIKANT_AGENT_ENV_EXTRA` names
    #: (`None`/empty: the extras are not forwarded).
    run_job_secret_name: str = ""
    #: Namespace the run Jobs are created in (the run namespace, where the chart's Role lives); empty:
    #: :attr:`namespace` (ADR 0075 §4: the orchestrator Job gets its Secrets in its own namespace).
    run_job_namespace: str = ""
    #: Plain environment variables of the run Job pod (the database TLS settings, for example).
    run_job_env: tuple[PlainEnv, ...] = ()
    #: Secret key mounted into the run Job pod as the database CA certificate; ``None``: system CAs.
    run_job_ca: CaCertRef | None = None
    #: PersistentVolumeClaim mounted into the run Job pod; ``None``: no data volume.
    run_job_volume: RunJobVolume | None = None
    #: Labels of the server pod the run Job pod must share a node with; empty: no pod affinity.
    run_job_affinity: tuple[tuple[str, str], ...] = ()
    #: Extra Kubernetes volumes of the run Job pod (from the chart's ``extraVolumes``; references only).
    run_job_extra_volumes: tuple[dict[str, Any], ...] = ()
    #: Extra volumeMounts of the run Job container (from the chart's ``extraVolumeMounts``).
    run_job_extra_volume_mounts: tuple[dict[str, Any], ...] = ()

    @property
    def isolated(self) -> bool:
        """Network isolation is required: every pod runs the gate and uses the egress proxy."""
        return self.isolation == ISOLATION_REQUIRED

    @property
    def run_jobs_namespace(self) -> str:
        """The namespace the run Jobs are created in: :attr:`run_job_namespace`, else :attr:`namespace`."""
        return self.run_job_namespace or self.namespace

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> K8sSettings:
        env = os.environ if env is None else env
        namespace = env.get(NAMESPACE_VAR, "").strip()
        if not namespace:
            raise SettingsError(t("k8s.settings.namespace_missing", var=NAMESPACE_VAR))
        installation = env.get(INSTALLATION_VAR, "").strip()
        if not installation:
            # No default: two servers sharing a namespace under one name would remove each other's pods.
            raise SettingsError(t("k8s.settings.installation_missing", var=INSTALLATION_VAR))
        if not _LABEL_VALUE_RE.match(installation):
            raise SettingsError(_invalid_value(INSTALLATION_VAR, installation))
        pull_policy = _choice_setting(env, PULL_POLICY_VAR, PULL_POLICY_VALUES)
        isolation = _choice_setting(env, ISOLATION_VAR, ISOLATION_VALUES, lower=True)
        api_required = _choice_setting(env, API_REQUIRED_VAR, API_REQUIRED_VALUES, lower=True)
        pod_metrics = _choice_setting(env, POD_METRICS_VAR, POD_METRICS_VALUES, lower=True)
        proxy_url, gate_image = env.get(PROXY_URL_VAR, "").strip(), env.get(GATE_IMAGE_VAR, "").strip()
        _check_isolation_settings(isolation, proxy_url, gate_image)
        chat_proxy_url = _url_setting(env, CHAT_PROXY_URL_VAR)
        memory_gateway_url = _memory_gateway_url(env)
        try:
            chat_mcp_ca = egress.chat_mcp_ca(env)
        except ValueError as e:
            raise SettingsError(str(e)) from e
        pull_secrets = tuple(
            item.strip() for item in env.get(RUN_JOB_IMAGE_PULL_SECRETS_VAR, "").split(",") if item.strip()
        )
        secret_env = _secret_env_refs(env.get(RUN_JOB_SECRET_ENV_VAR, "").strip())
        run_job_namespace = env.get(RUN_JOB_NAMESPACE_VAR, "").strip()
        if run_job_namespace and not _NAMESPACE_RE.match(run_job_namespace):
            raise SettingsError(_invalid_value(RUN_JOB_NAMESPACE_VAR, run_job_namespace))
        run_job_env = _plain_env(env.get(RUN_JOB_ENV_VAR, "").strip())
        run_job_ca = _ca_cert_ref(env.get(RUN_JOB_CA_VAR, "").strip())
        run_job_volume = _run_job_volume(env.get(RUN_JOB_VOLUME_VAR, "").strip())
        run_job_affinity = _run_job_affinity(env.get(RUN_JOB_AFFINITY_VAR, "").strip())
        run_job_extra_volumes = _extra_volumes(env.get(RUN_JOB_EXTRA_VOLUMES_VAR, "").strip())
        available_volumes = _run_job_volume_names(run_job_extra_volumes, run_job_volume, run_job_ca)
        run_job_extra_volume_mounts = _extra_volume_mounts(
            env.get(RUN_JOB_EXTRA_VOLUME_MOUNTS_VAR, "").strip(), available_volumes
        )
        return cls(
            chat_proxy_url=chat_proxy_url,
            chat_mcp_url=env.get(CHAT_MCP_URL_VAR, "").strip(),
            chat_mcp_ca=chat_mcp_ca,
            memory_gateway_url=memory_gateway_url,
            run_job_image=env.get(RUN_JOB_IMAGE_VAR, "").strip(),
            run_job_service_account=env.get(RUN_JOB_SERVICE_ACCOUNT_VAR, "").strip() or DEFAULT_RUN_JOB_SERVICE_ACCOUNT,
            run_job_ttl_seconds=_non_negative_int(env, RUN_JOB_TTL_VAR, DEFAULT_RUN_JOB_TTL_SECONDS),
            run_job_cpu_request=env.get(RUN_JOB_CPU_REQUEST_VAR, "").strip() or DEFAULT_RUN_JOB_CPU_REQUEST,
            run_job_memory_request=env.get(RUN_JOB_MEMORY_REQUEST_VAR, "").strip() or DEFAULT_RUN_JOB_MEMORY_REQUEST,
            run_job_cpu_limit=env.get(RUN_JOB_CPU_LIMIT_VAR, "").strip() or DEFAULT_RUN_JOB_CPU_LIMIT,
            run_job_memory_limit=env.get(RUN_JOB_MEMORY_LIMIT_VAR, "").strip() or DEFAULT_RUN_JOB_MEMORY_LIMIT,
            run_job_image_pull_secrets=pull_secrets,
            run_job_secret_env=secret_env,
            run_job_secret_name=env.get(RUN_JOB_SECRET_NAME_VAR, "").strip(),
            run_job_namespace=run_job_namespace,
            run_job_env=run_job_env,
            run_job_ca=run_job_ca,
            run_job_volume=run_job_volume,
            run_job_affinity=run_job_affinity,
            run_job_extra_volumes=run_job_extra_volumes,
            run_job_extra_volume_mounts=run_job_extra_volume_mounts,
            namespace=namespace,
            context=env.get(CONTEXT_VAR, "").strip(),
            api_required=api_required,
            pod_metrics=pod_metrics,
            proxy_url=proxy_url,
            startup_timeout=_positive_int(env, STARTUP_TIMEOUT_VAR, DEFAULT_STARTUP_TIMEOUT_S),
            max_seconds=_positive_int(env, MAX_SECONDS_VAR, DEFAULT_MAX_SECONDS),
            installation=installation,
            runtime_class=env.get(RUNTIME_CLASS_VAR, "").strip(),
            pull_policy=pull_policy,
            isolation=isolation,
            gate_image=gate_image,
        )

    def with_proxy_ip(self) -> K8sSettings:
        """These settings with the proxy's and memory gateway's host names resolved here, where DNS works.

        Execution pods have no DNS (ADR 0075, #115), so they get the proxy and the memory gateway as an
        address. A server in the cluster resolves a Service name; outside the cluster configure its address.
        An invalid or unresolvable memory gateway only loses memory reads (a warning, then empty); the proxies
        fail closed.

        Raises:
            ProxyTemporarilyUnresolved: the proxy's name service failed temporarily.
            SettingsError: a proxy host name is invalid or does not resolve."""
        proxy_url, chat_proxy_url = resolve_url(self.proxy_url), resolve_url(self.chat_proxy_url)
        memory_gateway_url = self.memory_gateway_url
        if memory_gateway_url:
            try:
                memory_gateway_url = resolve_memory_gateway_url(memory_gateway_url)
            except SettingsError as e:
                log.warning(t("k8s.settings.memory_gateway_unavailable", error=e))
                memory_gateway_url = ""
        if (proxy_url, chat_proxy_url, memory_gateway_url) == (
            self.proxy_url,
            self.chat_proxy_url,
            self.memory_gateway_url,
        ):
            return self
        return replace(
            self,
            proxy_url=proxy_url,
            chat_proxy_url=chat_proxy_url,
            memory_gateway_url=memory_gateway_url,
        )

    def profile_proxy(self, profile: str) -> str:
        """The proxy URL of an execution of egress ``profile`` (the chat proxy for chat pods).

        Raises:
            SettingsError: ``profile`` is not one of :data:`PROFILES`."""
        return self.chat_proxy_url if check_profile(profile) == EGRESS_CHAT else self.proxy_url


def resolve_url(url: str, *, var: str = PROXY_URL_VAR) -> str:
    """``url`` with its host resolved here (pods have no DNS), preserving its path; empty stays empty.

    Raises:
        ProxyTemporarilyUnresolved: the name service failed temporarily.
        SettingsError: the URL is invalid or its host does not resolve."""
    if not url:
        return url
    host, port = proxy_address(url, var)
    try:
        ip = _resolve_host(host, port)
    except OSError as e:
        raise _resolution_error(e, t("k8s.settings.proxy_unresolved", host=host, error=e)) from e
    return url if ip == host else _with_host(url, ip, port)


def resolve_memory_gateway_url(url: str) -> str:
    """``url`` with its host resolved here (pods have no DNS), preserving its path; empty stays empty.

    Credentials in the URL are dropped: the result goes into the sandbox.

    Raises:
        ProxyTemporarilyUnresolved: the name service failed temporarily.
        SettingsError: the URL is invalid or its host does not resolve."""
    if not url:
        return url
    host, port = proxy_address(url, MEMORY_GATEWAY_URL_VAR)
    try:
        ip = _resolve_host(host, port)
    except OSError as e:
        raise _resolution_error(e, t("k8s.settings.memory_gateway_unresolved", host=host, error=e)) from e
    return _with_host(url, ip, port)


def _resolve_host(host: str, port: int) -> str:
    """``host`` if it is already an IP address, else the IP address it resolves to here; raises OSError."""
    try:
        ipaddress.ip_address(host)
        return host
    except ValueError:
        pass
    try:
        return str(socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)[0][4][0])
    except UnicodeError as e:  # IDNA cannot encode the name (an empty or over-long label)
        raise OSError(str(e)) from e


def _resolution_error(error: OSError, message: str) -> SettingsError:
    """The error a failed resolution raises: temporary ``EAI_AGAIN`` may heal, everything else is permanent."""
    temporary = isinstance(error, socket.gaierror) and error.errno == socket.EAI_AGAIN
    return (ProxyTemporarilyUnresolved if temporary else SettingsError)(message)


def _with_host(url: str, ip: str, port: int) -> str:
    """``url`` with its host and port replaced by the resolved address ``ip`` and ``port``."""
    literal = f"[{ip}]" if ":" in str(ip) else str(ip)
    parts = urlsplit(url)
    return parts._replace(netloc=f"{literal}:{port}").geturl()


_T = TypeVar("_T")


def _choice_setting(env: Mapping[str, str], var: str, values: Mapping[str, _T], *, lower: bool = False) -> _T:
    """Read ``env[var]`` (stripped, lowercased when ``lower``) and map it through ``values``.

    Raises:
        SettingsError: the value is not a key of ``values``."""
    raw = env.get(var, "").strip()
    if lower:
        raw = raw.lower()
    if raw not in values:
        raise SettingsError(_invalid_value(var, raw))
    return values[raw]


def _check_isolation_settings(isolation: str, proxy_url: str, gate_image: str) -> None:
    """With network isolation required, the proxy and gate image must be set and the proxy URL valid.

    Raises:
        SettingsError: a required isolation setting is missing or the proxy URL is invalid."""
    if isolation != ISOLATION_REQUIRED:
        return
    for var, value in ((PROXY_URL_VAR, proxy_url), (GATE_IMAGE_VAR, gate_image)):
        if not value:
            raise SettingsError(t("k8s.settings.isolation_needs", var=var, isolation_var=ISOLATION_VAR))
    proxy_address(proxy_url)  # validates the form


def _memory_gateway_url(env: Mapping[str, str]) -> str:
    """The memory gateway URL; an invalid value is logged and ignored (memory reads are optional)."""
    try:
        return _url_setting(env, MEMORY_GATEWAY_URL_VAR)
    except SettingsError:
        log.warning(t("k8s.settings.memory_gateway_invalid", var=MEMORY_GATEWAY_URL_VAR))
        return ""


def _url_setting(env: Mapping[str, str], var: str) -> str:
    """Read and strip ``env[var]``; when set, validate that it is an ``http://host:port`` URL.

    Raises:
        SettingsError: the value is not of that form."""
    value = env.get(var, "").strip()
    if value:
        proxy_address(value, var)
    return value


def _positive_int(env: Mapping[str, str], var: str, default: int) -> int:
    return _int_setting(env, var, default, minimum=1)


def _non_negative_int(env: Mapping[str, str], var: str, default: int) -> int:
    return _int_setting(env, var, default, minimum=0)


def _int_setting(env: Mapping[str, str], var: str, default: int, *, minimum: int) -> int:
    raw = env.get(var, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise SettingsError(_invalid_value(var, raw)) from None
    if value < minimum:
        raise SettingsError(_invalid_value(var, raw))
    return value


def _secret_env_refs(raw: str) -> tuple[SecretEnvRef, ...]:
    """Parse ``RUN_JOB_SECRET_ENV_VAR``: JSON list of ``{name, secret, key}`` references."""
    if not raw:
        return ()
    invalid = SettingsError(_invalid_value(RUN_JOB_SECRET_ENV_VAR, raw))
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        raise invalid from None
    if not isinstance(data, list):
        raise invalid
    refs: list[SecretEnvRef] = []
    seen: set[str] = set()
    for item in data:
        if not isinstance(item, dict) or set(item) != {"name", "secret", "key"}:
            raise invalid
        values = (item["name"], item["secret"], item["key"])
        if not all(isinstance(value, str) and value for value in values):
            raise invalid
        name = item["name"]
        if name == RUN_REQUEST_ENV or name in seen:
            raise invalid
        seen.add(name)
        refs.append(SecretEnvRef(*values))
    return tuple(refs)


def _plain_env(raw: str) -> tuple[PlainEnv, ...]:
    """Parse ``RUN_JOB_ENV_VAR``: JSON list of ``{name, value}`` plain environment variables."""
    if not raw:
        return ()
    invalid = SettingsError(_invalid_value(RUN_JOB_ENV_VAR, raw))
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        raise invalid from None
    if not isinstance(data, list):
        raise invalid
    envs: list[PlainEnv] = []
    seen: set[str] = set()
    for item in data:
        if not isinstance(item, dict) or set(item) != {"name", "value"}:
            raise invalid
        name, value = item["name"], item["value"]
        if not isinstance(name, str) or not name or not isinstance(value, str):
            raise invalid
        if name == RUN_REQUEST_ENV or name in seen:
            raise invalid
        seen.add(name)
        envs.append(PlainEnv(name, value))
    return tuple(envs)


def _ca_cert_ref(raw: str) -> CaCertRef | None:
    """Parse ``RUN_JOB_CA_VAR``: JSON ``{secret, key}`` of the CA certificate Secret; empty: ``None``."""
    if not raw:
        return None
    invalid = SettingsError(_invalid_value(RUN_JOB_CA_VAR, raw))
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        raise invalid from None
    if not isinstance(data, dict) or set(data) != {"secret", "key"}:
        raise invalid
    if not all(isinstance(value, str) and value for value in data.values()):
        raise invalid
    return CaCertRef(data["secret"], data["key"])


def _run_job_volume(raw: str) -> RunJobVolume | None:
    """Parse ``RUN_JOB_VOLUME_VAR``: JSON ``{claim, mountPath}`` of the mounted data PVC; empty: ``None``."""
    if not raw:
        return None
    invalid = SettingsError(_invalid_value(RUN_JOB_VOLUME_VAR, raw))
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        raise invalid from None
    if not isinstance(data, dict) or set(data) != {"claim", "mountPath"}:
        raise invalid
    claim, mount_path = data["claim"], data["mountPath"]
    if not isinstance(claim, str) or not claim.strip():
        raise invalid
    if not isinstance(mount_path, str):
        raise invalid
    mount_path = mount_path.strip()
    if not mount_path.startswith("/") or mount_path == "/":
        raise invalid
    if ".." in mount_path.split("/"):
        raise invalid
    return RunJobVolume(claim.strip(), mount_path)


def _run_job_affinity(raw: str) -> tuple[tuple[str, str], ...]:
    """Parse ``RUN_JOB_AFFINITY_VAR``: JSON label map of the server pod; empty: no affinity."""
    if not raw:
        return ()
    invalid = SettingsError(_invalid_value(RUN_JOB_AFFINITY_VAR, raw))
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        raise invalid from None
    if not isinstance(data, dict):
        raise invalid
    labels: list[tuple[str, str]] = []
    for key, value in data.items():
        if not isinstance(key, str) or not key or not isinstance(value, str) or not value:
            raise invalid
        labels.append((key, value))
    return tuple(labels)


def _json_list(raw: str, var: str) -> list[Any]:
    """Parse a JSON list for an extra-volume setting; raises :class:`SettingsError` otherwise."""
    invalid = SettingsError(_invalid_value(var, raw))
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        raise invalid from None
    if not isinstance(data, list):
        raise invalid
    return data


def _volume_spec(item: object, invalid: SettingsError) -> dict[str, Any]:
    """Validate one Kubernetes volume or volumeMount object and return it as a typed dict."""
    if not isinstance(item, dict):
        raise invalid
    name = item.get("name")
    if not isinstance(name, str) or not name or name != name.strip():
        raise invalid
    return cast("dict[str, Any]", item)


def _extra_volumes(raw: str) -> tuple[dict[str, Any], ...]:
    """Parse ``RUN_JOB_EXTRA_VOLUMES_VAR``: JSON list of Kubernetes volume specs; empty: ``()``."""
    if not raw:
        return ()
    invalid = SettingsError(_invalid_value(RUN_JOB_EXTRA_VOLUMES_VAR, raw))
    volumes: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in _json_list(raw, RUN_JOB_EXTRA_VOLUMES_VAR):
        volume = _volume_spec(item, invalid)
        name = volume["name"]
        if name in seen or name in RESERVED_RUN_JOB_VOLUMES:
            raise invalid
        seen.add(name)
        volumes.append(volume)
    return tuple(volumes)


def _run_job_volume_names(
    extra_volumes: tuple[dict[str, Any], ...], volume: RunJobVolume | None, ca: CaCertRef | None
) -> set[str]:
    """Names of the volumes in the run Job pod: the extra volumes plus ``data``/``db-ca`` when mounted."""
    names = {item["name"] for item in extra_volumes}
    if volume is not None:
        names.add(RUN_JOB_DATA_VOLUME)
    if ca is not None:
        names.add(RUN_JOB_CA_VOLUME)
    return names


def _extra_volume_mounts(raw: str, available_volumes: set[str]) -> tuple[dict[str, Any], ...]:
    """Parse ``RUN_JOB_EXTRA_VOLUME_MOUNTS_VAR``: JSON list of volumeMount specs; empty: ``()``.

    Each mount must reference a volume that exists in the run Job pod: one of the extra volumes, or
    the reserved ``data`` (with ``RUN_JOB_VOLUME_VAR``) or ``db-ca`` (with ``RUN_JOB_CA_VAR``)."""
    if not raw:
        return ()
    invalid = SettingsError(_invalid_value(RUN_JOB_EXTRA_VOLUME_MOUNTS_VAR, raw))
    mounts: list[dict[str, Any]] = []
    for item in _json_list(raw, RUN_JOB_EXTRA_VOLUME_MOUNTS_VAR):
        mount = _volume_spec(item, invalid)
        if mount["name"] not in available_volumes:
            raise invalid
        mount_path = mount.get("mountPath")
        if not isinstance(mount_path, str) or not mount_path.startswith("/") or mount_path == "/":
            raise invalid
        if ".." in mount_path.split("/"):
            raise invalid
        if "readOnly" in mount and not isinstance(mount["readOnly"], bool):
            raise invalid
        mounts.append(mount)
    return tuple(mounts)


def client_env(host: Mapping[str, str] | None = None) -> dict[str, str]:
    """The host variables the client process needs: cluster access and the ``FABRIKANT_K8S_*`` settings."""
    host = os.environ if host is None else host
    return {k: v for k, v in host.items() if k in CLIENT_ENV_NAMES or k.startswith(SETTINGS_PREFIX)}


# The sandbox variables the run Job pod takes over from the server, by exact name: the selection of the
# runtime and image, and the limits of the execution pods. Without the limits the orchestrator would start
# its executions with the sandbox defaults, whatever the deployment configured (a 1g /tmp gets the test
# step's pod evicted, #828).
RUN_JOB_SANDBOX_VARS = (
    ENABLE_VAR,
    RUNTIME_VAR,
    IMAGE_VAR,
    MEMORY_VAR,
    CPUS_VAR,
    PIDS_LIMIT_VAR,
    USER_VAR,
    WORK_SIZE_VAR,
    TMP_SIZE_VAR,
)
#: Host settings the run Job pod takes over for non-sandbox step behaviour: the public web UI URL for the
#: notification links an escalation step posts (ADR 0078 decision 5), the shell-step progress sampling
#: interval so a run Job samples like the server does (#673), and the git_push request size cap so the git
#: step and the pr_review fixer validate against the server's setting (#345).
RUN_JOB_SERVER_VARS = (PUBLIC_URL_ENV, STEP_PROGRESS_INTERVAL_ENV, GIT_PUSH_MAX_CHARS_ENV)


def run_job_env(host: Mapping[str, str] | None = None) -> dict[str, str]:
    """The environment of the run Job pod: the client's variables plus the sandbox settings of the runs
    (:data:`RUN_JOB_SANDBOX_VARS` and the image name references) and the server steps' settings
    (:data:`RUN_JOB_SERVER_VARS`): the orchestrator starts the run's executions like the server does, with
    the same selection, limits and progress sampling."""
    host = os.environ if host is None else host
    env = client_env(host)
    for name in (*RUN_JOB_SANDBOX_VARS, *RUN_JOB_SERVER_VARS):
        value = host.get(name, "").strip()
        if value:
            env[name] = value
    env.update({k: v for k, v in host.items() if k.startswith(IMAGE_NAME_ENV_PREFIX)})
    return env


def run_job_env_names(settings: K8sSettings, host: Mapping[str, str] | None = None) -> set[str]:
    """Environment variable names a run Job pod receives from ``settings`` and ``host``.

    Mirrors :func:`fabrikant.k8s.manifests.run_job`: the request, client/sandbox variables, the
    configured plain env list, the configured secret references and the forwarded agent env extras.
    The pod does not inherit the server's other environment variables (including ``envFrom``)."""
    host = os.environ if host is None else host
    names = {RUN_REQUEST_ENV, *run_job_env(host)}
    names.update(item.name for item in settings.run_job_env)
    names.update(ref.name for ref in settings.run_job_secret_env)
    if settings.run_job_secret_name:
        names.add(EXTRA_ALLOWLIST_VAR)
        names.update(extra_allowlist_names(host))
    return names


def configured_run_job_env_names(environ: Mapping[str, str] | None = None) -> set[str] | None:
    """Environment names a run Job pod receives for the ``K8sSettings`` in ``environ``.

    ``None`` when the settings are invalid, so callers fall back to the local environment."""
    env = os.environ if environ is None else environ
    try:
        settings = K8sSettings.from_env(env)
    except SettingsError:
        return None
    return run_job_env_names(settings, env)


@dataclass(frozen=True)
class ClientProcessEnv:
    """The client process's environment, in two parts that never mix.

    ``client`` is what the client itself reads: cluster access and the ``FABRIKANT_K8S_*`` settings, taken
    from the server's own environment (:func:`client_env`). ``execution`` is the command's environment; it
    travels under :data:`EXECUTION_ENV_PREFIX`, so none of its keys (a step's ``env:``, for example) can set
    or override a client variable such as ``KUBECONFIG`` or the network isolation setting. The client
    takes it out of its own environment before it talks to the cluster."""

    client: Mapping[str, str]
    execution: Mapping[str, str]

    def to_environ(self) -> dict[str, str]:
        """The environment to start the client process with (values only here, never in its argv)."""
        return {**self.client, **{EXECUTION_ENV_PREFIX + k: v for k, v in self.execution.items()}}

    @classmethod
    def from_environ(cls, environ: Mapping[str, str]) -> ClientProcessEnv:
        """Split the client process's environment back into its two parts."""
        n = len(EXECUTION_ENV_PREFIX)
        execution = {k[n:]: v for k, v in environ.items() if k.startswith(EXECUTION_ENV_PREFIX)}
        client = {k: v for k, v in environ.items() if not k.startswith(EXECUTION_ENV_PREFIX)}
        return cls(client=client, execution=execution)


def proxy_address(url: str, var: str = PROXY_URL_VAR) -> tuple[str, int]:
    """Host and port of an ``http://host:port`` proxy URL.

    The error names the setting ``var`` but not the value: a URL may carry credentials.

    Raises:
        SettingsError: not of that form."""
    try:
        parts = urlsplit(url)
        host, port, scheme = parts.hostname, parts.port, parts.scheme
    except ValueError:
        host, port, scheme = None, None, ""
    if scheme != "http" or not host or not port:
        raise SettingsError(t("k8s.settings.invalid_url", var=var))
    return host, port
