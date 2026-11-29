"""Settings of the Kubernetes runner, read from the JSON/YAML file in ``FABRIKANT_K8S_CONFIG``.

The Helm chart renders this file; for a server outside the cluster it can be written by hand.
Keys are the camelCase forms of the fields of :class:`RunnerSettings`.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any

import yaml

CONFIG_ENV = "FABRIKANT_K8S_CONFIG"
PROXY_PORT = 8888
_REQUIRED = ("namespace", "worker_image", "sandbox_image")
_DEFAULT_WORKER_RESOURCES = {
    "requests": {"cpu": "100m", "memory": "256Mi", "ephemeral-storage": "256Mi"},
    "limits": {"memory": "2Gi", "ephemeral-storage": "4Gi"},
}
_DEFAULT_SANDBOX_RESOURCES = {
    "requests": {"cpu": "100m", "memory": "256Mi", "ephemeral-storage": "256Mi"},
    "limits": {"cpu": "2", "memory": "4Gi", "ephemeral-storage": "4Gi"},
}


def _snake(name: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower()


@dataclass(frozen=True)
class RunnerSettings:
    """How run and sandbox pods are created and watched."""

    namespace: str
    worker_image: str
    sandbox_image: str
    installation: str = "fabrikant"  # separates the Jobs of several servers in one namespace
    image_pull_policy: str = "IfNotPresent"
    image_pull_secrets: tuple[str, ...] = ()
    service_account: str = ""  # of run and sandbox pods; its token is never mounted
    existing_secret: str = ""  # keys become environment variables of the run pod only
    env: Mapping[str, str] = field(default_factory=dict)
    worker_resources: Mapping[str, Any] = field(default_factory=lambda: dict(_DEFAULT_WORKER_RESOURCES))
    sandbox_resources: Mapping[str, Any] = field(default_factory=lambda: dict(_DEFAULT_SANDBOX_RESOURCES))
    runtime_class_name: str = ""
    node_selector: Mapping[str, str] = field(default_factory=dict)
    tolerations: tuple[Mapping[str, Any], ...] = ()
    run_as_user: int = 10001
    run_as_group: int = 10001
    proxy_service: str = ""  # Service of the egress proxy in `namespace`; its cluster IP is used
    proxy_url: str = ""  # explicit proxy URL, wins over `proxy_service`
    proxy_port: int = PROXY_PORT
    # Hold run and sandbox pods until the NetworkPolicies are in force (fail closed, see `netcheck`).
    require_isolation: bool = True
    startup_timeout_seconds: float = 300.0
    run_timeout_seconds: float = 3600.0
    result_retention_seconds: float = 3600.0  # how long a finished pod waits to be fetched
    poll_interval_seconds: float = 1.0
    max_result_bytes: int = 1024 * 1024 * 1024
    data_size_limit: str = "4Gi"
    kube_context: str = ""

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> RunnerSettings:
        """Parse the file content; ``ValueError`` for unknown or missing keys and non-positive times."""
        known = {f.name: f for f in fields(cls)}
        values: dict[str, Any] = {}
        for key, value in raw.items():
            name = _snake(str(key))
            if name not in known:
                raise ValueError(f"unknown runner setting: {key}")
            values[name] = tuple(value) if isinstance(value, list) else value
        missing = [n for n in _REQUIRED if not values.get(n)]
        if missing:
            raise ValueError(f"missing runner settings: {', '.join(missing)}")
        settings = cls(**values)
        for name in (
            "startup_timeout_seconds",
            "run_timeout_seconds",
            "result_retention_seconds",
            "poll_interval_seconds",
            "max_result_bytes",
        ):
            if not getattr(settings, name) > 0:
                raise ValueError(f"runner setting {name} must be positive")
        return settings

    @classmethod
    def load(cls, path: str | Path) -> RunnerSettings:
        """Read a settings file; ``ValueError`` if it cannot be read or parsed."""
        try:
            raw = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError) as e:
            raise ValueError(f"cannot read the runner settings {path}: {e}") from e
        if not isinstance(raw, dict):
            raise ValueError(f"the runner settings {path} must be a mapping")
        return cls.from_mapping(raw)
