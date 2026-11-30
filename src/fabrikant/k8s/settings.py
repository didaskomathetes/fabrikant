"""Settings of the Kubernetes sandbox runtime (``FABRIKANT_K8S_*``), read once per client process."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass

from ..i18n import t

NAMESPACE_VAR = "FABRIKANT_K8S_NAMESPACE"
CONTEXT_VAR = "FABRIKANT_K8S_CONTEXT"
PROXY_URL_VAR = "FABRIKANT_K8S_PROXY_URL"
STARTUP_TIMEOUT_VAR = "FABRIKANT_K8S_STARTUP_TIMEOUT"
MAX_SECONDS_VAR = "FABRIKANT_K8S_MAX_SECONDS"
INSTALLATION_VAR = "FABRIKANT_K8S_INSTALLATION"
RUNTIME_CLASS_VAR = "FABRIKANT_K8S_RUNTIME_CLASS"
PULL_POLICY_VAR = "FABRIKANT_K8S_PULL_POLICY"
#: Variables the client process needs to reach the cluster (never execution env).
CLIENT_ENV_NAMES = ("HOME", "KUBECONFIG", "KUBERNETES_SERVICE_HOST", "KUBERNETES_SERVICE_PORT")
SETTINGS_PREFIX = "FABRIKANT_K8S_"

DEFAULT_STARTUP_TIMEOUT_S = 300  # image pull + scheduling; separate from the step timeout
DEFAULT_MAX_SECONDS = 6 * 3600  # activeDeadlineSeconds: upper bound if nobody deletes the pod
DEFAULT_INSTALLATION = "default"
DEFAULT_PULL_POLICY = "IfNotPresent"
PULL_POLICIES = ("Always", "IfNotPresent", "Never")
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
    installation: str = DEFAULT_INSTALLATION
    runtime_class: str = ""
    pull_policy: str = DEFAULT_PULL_POLICY

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> K8sSettings:
        env = os.environ if env is None else env
        namespace = env.get(NAMESPACE_VAR, "").strip()
        if not namespace:
            raise SettingsError(t("k8s.settings.namespace_missing", var=NAMESPACE_VAR))
        installation = env.get(INSTALLATION_VAR, "").strip() or DEFAULT_INSTALLATION
        if not _LABEL_VALUE_RE.match(installation):
            raise SettingsError(t("k8s.settings.invalid_value", var=INSTALLATION_VAR, value=installation))
        pull_policy = env.get(PULL_POLICY_VAR, "").strip() or DEFAULT_PULL_POLICY
        if pull_policy not in PULL_POLICIES:
            raise SettingsError(t("k8s.settings.invalid_value", var=PULL_POLICY_VAR, value=pull_policy))
        return cls(
            namespace=namespace,
            context=env.get(CONTEXT_VAR, "").strip(),
            proxy_url=env.get(PROXY_URL_VAR, "").strip(),
            startup_timeout=_positive_int(env, STARTUP_TIMEOUT_VAR, DEFAULT_STARTUP_TIMEOUT_S),
            max_seconds=_positive_int(env, MAX_SECONDS_VAR, DEFAULT_MAX_SECONDS),
            installation=installation,
            runtime_class=env.get(RUNTIME_CLASS_VAR, "").strip(),
            pull_policy=pull_policy,
        )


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
