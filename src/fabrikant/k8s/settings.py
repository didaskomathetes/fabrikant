"""Settings of the Kubernetes sandbox runtime (``FABRIKANT_K8S_*``), read once per client process."""

from __future__ import annotations

import ipaddress
import os
import re
import socket
from collections.abc import Mapping
from dataclasses import dataclass, replace
from urllib.parse import urlsplit

from ..i18n import t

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
#: Variables of the server the client process needs to reach the cluster (``PATH``: kubeconfig credential
#: plugins). Never taken from the execution environment (:class:`ClientProcessEnv`).
CLIENT_ENV_NAMES = ("HOME", "KUBECONFIG", "KUBERNETES_SERVICE_HOST", "KUBERNETES_SERVICE_PORT", "PATH")
SETTINGS_PREFIX = "FABRIKANT_K8S_"
#: Prefix of the execution environment's keys in the client process's environment (no client name has it).
EXECUTION_ENV_PREFIX = "FABRIKANT_EXECUTION_ENV_"

DEFAULT_STARTUP_TIMEOUT_S = 300  # image pull + scheduling; separate from the step timeout
DEFAULT_MAX_SECONDS = 6 * 3600  # activeDeadlineSeconds: upper bound if nobody deletes the pod
DEFAULT_PULL_POLICY = "IfNotPresent"
PULL_POLICIES = ("Always", "IfNotPresent", "Never")
ISOLATION_REQUIRED = "required"
ISOLATION_OFF = "off"
ISOLATION_MODES = (ISOLATION_REQUIRED, ISOLATION_OFF)
_LABEL_VALUE_RE = re.compile(r"^[A-Za-z0-9]([-A-Za-z0-9_.]{0,61}[A-Za-z0-9])?$")


class SettingsError(ValueError):
    """Missing or invalid ``FABRIKANT_K8S_*`` setting."""


@dataclass(frozen=True)
class K8sSettings:
    """Where and how execution pods are created."""

    namespace: str
    context: str = ""  # kubeconfig context; empty: in-cluster config, else the current context
    proxy_url: str = ""  # egress proxy (ADR 0051) for the pods; empty: no proxy variables
    startup_timeout: int = DEFAULT_STARTUP_TIMEOUT_S
    max_seconds: int = DEFAULT_MAX_SECONDS
    installation: str = "default"  # required in the environment (from_env): unique per server in a namespace
    runtime_class: str = ""
    pull_policy: str = DEFAULT_PULL_POLICY
    isolation: str = ISOLATION_REQUIRED  # "off" only for clusters without a policy-enforcing network plugin
    gate_image: str = ""  # image with python3 for the isolation gate (required with isolation)

    @property
    def isolated(self) -> bool:
        """Network isolation is required: every pod runs the gate and uses the egress proxy."""
        return self.isolation == ISOLATION_REQUIRED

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
            raise SettingsError(t("k8s.settings.invalid_value", var=INSTALLATION_VAR, value=installation))
        pull_policy = env.get(PULL_POLICY_VAR, "").strip() or DEFAULT_PULL_POLICY
        if pull_policy not in PULL_POLICIES:
            raise SettingsError(t("k8s.settings.invalid_value", var=PULL_POLICY_VAR, value=pull_policy))
        isolation = env.get(ISOLATION_VAR, "").strip().lower() or ISOLATION_REQUIRED
        if isolation not in ISOLATION_MODES:
            raise SettingsError(t("k8s.settings.invalid_value", var=ISOLATION_VAR, value=isolation))
        proxy_url, gate_image = env.get(PROXY_URL_VAR, "").strip(), env.get(GATE_IMAGE_VAR, "").strip()
        if isolation == ISOLATION_REQUIRED:
            for var, value in ((PROXY_URL_VAR, proxy_url), (GATE_IMAGE_VAR, gate_image)):
                if not value:
                    raise SettingsError(t("k8s.settings.isolation_needs", var=var, isolation_var=ISOLATION_VAR))
            proxy_address(proxy_url)  # validates the form
        return cls(
            namespace=namespace,
            context=env.get(CONTEXT_VAR, "").strip(),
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
        """These settings with the proxy's host name resolved here, where DNS works.

        Execution pods have no DNS (ADR 0075, #115), so they get the proxy as an address. A server in the
        cluster resolves a Service name; outside the cluster configure the Service's address.

        Raises:
            SettingsError: the host name does not resolve."""
        if not self.proxy_url:
            return self
        host, port = proxy_address(self.proxy_url)
        try:
            ipaddress.ip_address(host)
            return self
        except ValueError:
            pass
        try:
            ip = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)[0][4][0]
        except OSError as e:
            raise SettingsError(t("k8s.settings.proxy_unresolved", host=host, error=e)) from e
        literal = f"[{ip}]" if ":" in str(ip) else str(ip)
        return replace(self, proxy_url=f"http://{literal}:{port}")


def _positive_int(env: Mapping[str, str], var: str, default: int) -> int:
    raw = env.get(var, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise SettingsError(t("k8s.settings.invalid_value", var=var, value=raw)) from None
    if value <= 0:
        raise SettingsError(t("k8s.settings.invalid_value", var=var, value=raw))
    return value


def client_env(host: Mapping[str, str] | None = None) -> dict[str, str]:
    """The host variables the client process needs: cluster access and the ``FABRIKANT_K8S_*`` settings."""
    host = os.environ if host is None else host
    return {k: v for k, v in host.items() if k in CLIENT_ENV_NAMES or k.startswith(SETTINGS_PREFIX)}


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


def proxy_address(url: str) -> tuple[str, int]:
    """Host and port of an ``http://host:port`` proxy URL.

    Raises:
        SettingsError: not of that form."""
    try:
        parts = urlsplit(url)
        host, port, scheme = parts.hostname, parts.port, parts.scheme
    except ValueError:
        host, port, scheme = None, None, ""
    if scheme != "http" or not host or not port:
        raise SettingsError(t("k8s.settings.invalid_value", var=PROXY_URL_VAR, value=url))
    return host, port
