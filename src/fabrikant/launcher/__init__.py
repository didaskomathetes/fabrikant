"""Run launcher (ports & adapters): substrate that executes run work.

The port (:class:`RunLauncher`) separates the core's scheduling policy
(``engine.py``) from the execution substrate. Today: :class:`InProcessLauncher`
(worker pool + daemon threads) and Kubernetes Jobs (:mod:`fabrikant.k8s`, ADR 0073). Further
substrates register in :mod:`fabrikant.launcher.registry` without changing the core.
"""

from __future__ import annotations

from .inprocess import InProcessLauncher
from .port import LauncherStatus, RunLauncher
from .registry import ADAPTERS, create_launcher, known_launchers
from .request import RunRequest

__all__ = [
    "ADAPTERS",
    "InProcessLauncher",
    "LauncherStatus",
    "RunLauncher",
    "RunRequest",
    "create_launcher",
    "known_launchers",
]
