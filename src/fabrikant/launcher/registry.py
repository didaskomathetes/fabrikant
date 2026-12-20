"""Launcher registry: substrate name → adapter factory.

Lets ``engine.py`` stay port-only: the core only imports
:func:`create_launcher` (and the port :class:`RunLauncher`), never concrete
adapters. New substrates (``k8s``, ``ecs``) register here — the core
does not change (analogous to :mod:`fabrikant.backends.registry`).

The factory receives the dependencies injected by the core as keyword arguments
(in-process: ``pool_factory``/``pool_or_none``); substrates with different
requirements define their own parameters.
"""

from __future__ import annotations

import importlib
from collections.abc import Callable, Mapping
from typing import Any

from .. import config
from ..i18n import t
from .inprocess import InProcessLauncher
from .port import RunLauncher


def _k8s_job(**kwargs: Any) -> RunLauncher:
    """Lazy factory of the Kubernetes Job adapter (the core never imports ``fabrikant.k8s``)."""
    module = importlib.import_module("fabrikant.k8s.job_launcher")
    return module.K8sJobLauncher(**kwargs)


# name → adapter factory. Order = order in error messages.
ADAPTERS: dict[str, Callable[..., RunLauncher]] = {
    "inprocess": InProcessLauncher,
    "k8s-job": _k8s_job,
}


def known_launchers() -> list[str]:
    return sorted(ADAPTERS)


def create_launcher(name: str, **kwargs: Any) -> RunLauncher:
    """Instantiates the launcher for `name` (port-typed).

    Raises `ValueError` for unknown names — the core shows the available
    substrates. `kwargs` are passed on to the adapter factory."""
    factory = ADAPTERS.get(name)
    if factory is None:
        raise ValueError(t("launcher.registry.unknown_substrate", name=name, available=", ".join(known_launchers())))
    return factory(**kwargs)


def configured_job_env_names(environ: Mapping[str, str]) -> set[str] | None:
    """Environment names the configured launcher gives its run Jobs; ``None`` when runs execute in-process.

    The Kubernetes Job adapter derives them from its settings, imported lazily so the core never
    imports ``fabrikant.k8s``."""
    if config.configured_launcher() != "k8s-job":
        return None
    settings = importlib.import_module("fabrikant.k8s.settings")
    return settings.configured_run_job_env_names(environ)
