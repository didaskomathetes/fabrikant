"""Sandbox runtime registry: the composition root that names the runtime adapters.

Executions that are not isolated run on the host (:mod:`fabrikant.execution.host`). Isolated ones run on
the adapter named by ``FABRIKANT_SANDBOX_RUNTIME`` (default ``docker``), the only place that variable is
read. Adapters are imported lazily by name, so an optional adapter (and its optional dependencies, e.g.
the ``k8s`` extra) is loaded only when it is configured, and the core never imports one.
"""

from __future__ import annotations

import importlib
import os
from collections.abc import Mapping
from typing import TYPE_CHECKING

from ..capacity import MachineCapacity
from ..i18n import t

if TYPE_CHECKING:  # pragma: no cover
    from .port import SandboxRuntime

RUNTIME_VAR = "FABRIKANT_SANDBOX_RUNTIME"
DEFAULT_RUNTIME = "docker"
HOST_RUNTIME = "host"
KUBERNETES_RUNTIME = "kubernetes"

# name → "module:class" of the isolated runtimes; order = order in error messages.
ADAPTERS: dict[str, str] = {
    DEFAULT_RUNTIME: "fabrikant.execution.docker:DockerRuntime",
    KUBERNETES_RUNTIME: "fabrikant.k8s.runtime:KubernetesRuntime",  # extra fabrikant[k8s]
}
_HOST_ADAPTER = "fabrikant.execution.host:HostRuntime"


def known_runtimes() -> list[str]:
    """Names of the isolated runtimes (sorted)."""
    return sorted(ADAPTERS)


def configured_runtime(env: Mapping[str, str] | None = None) -> str:
    """Name from ``FABRIKANT_SANDBOX_RUNTIME``; empty counts as unset."""
    env = os.environ if env is None else env
    return env.get(RUNTIME_VAR, "").strip().lower() or DEFAULT_RUNTIME


def create_runtime(name: str | None = None) -> SandboxRuntime:
    """The isolated adapter ``name`` (default: the configured one).

    Raises:
        SandboxError: unknown name, or the adapter cannot be loaded or configured (e.g. its optional
            extra is missing). The message names the available runtimes."""
    from ..sandbox import SandboxError  # local: sandbox imports this module at call time

    name = name or configured_runtime()
    target = ADAPTERS.get(name)
    if target is None:
        raise SandboxError(t("execution.registry.unknown_runtime", name=name, available=", ".join(known_runtimes())))
    return _load(name, target)


def runtime_for(isolated: bool) -> SandboxRuntime:
    """The runtime of one execution: the configured isolated adapter, or the host when not isolated.

    Raises:
        SandboxError: see :func:`create_runtime` and :func:`check_sandbox_switch`."""
    if isolated:
        return create_runtime()
    check_sandbox_switch()
    return _load(HOST_RUNTIME, _HOST_ADAPTER)


def check_sandbox_switch(env: Mapping[str, str] | None = None) -> None:
    """Refuse a runtime other than the default while the sandbox (``FABRIKANT_SANDBOX``) is off.

    Choosing e.g. ``kubernetes`` says "isolate my executions"; with the sandbox off everything would run
    on the host instead, silently. Unset (or the default) keeps the long-standing behaviour.

    Raises:
        SandboxError: such a runtime is configured and the sandbox is off; the message names both variables."""
    from ..sandbox import ENABLE_VAR, SandboxError, sandbox_enabled

    env = os.environ if env is None else env
    name = configured_runtime(env)
    if name != DEFAULT_RUNTIME and not sandbox_enabled(env):
        raise SandboxError(
            t("execution.registry.runtime_needs_sandbox", name=name, runtime_var=RUNTIME_VAR, sandbox_var=ENABLE_VAR)
        )


def runtime_machine_capacity(name: str | None = None) -> MachineCapacity | None:
    """Machine size reported by the configured runtime adapter, or None when unavailable/not allowed.

    Used by spec validation to reject resource overrides above the machine they would run on; a
    runtime without a capacity report (or whose cluster nodes cannot be listed) skips the check."""
    try:
        runtime = create_runtime(name)
    except Exception:  # noqa: BLE001 - missing optional extra/settings must skip, not fail validation
        return None
    report = getattr(runtime, "machine_capacity", None)
    if not callable(report):
        return None
    try:
        result = report()
    except Exception:  # noqa: BLE001 - capacity is a best-effort sanity check
        return None
    return result if isinstance(result, MachineCapacity) else None


def _load(name: str, target: str) -> SandboxRuntime:
    from ..sandbox import SandboxError

    module, _, attr = target.partition(":")
    try:
        cls = getattr(importlib.import_module(module), attr)
    except ImportError as e:
        raise SandboxError(t("execution.registry.runtime_unavailable", name=name, error=e)) from e
    return cls()
