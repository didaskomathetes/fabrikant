"""Run-artifacts registry: adapter name → store factory.

The core resolves the installation's artifact store here, never importing a concrete adapter
directly (mirroring :mod:`fabrikant.launcher.registry`). The adapter is selected by
``FABRIKANT_ARTIFACTS`` (default ``directory``); ``FABRIKANT_ARTIFACTS_DIR`` overrides the
directory adapter's root. Unknown names fail with :class:`ArtifactStoreError` naming the known
adapters.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from .. import config
from ..i18n import t
from .directory import DirectoryStore
from .port import ArtifactStore, ArtifactStoreError

#: Environment variable selecting the artifact store adapter.
STORE_ENV = config.ARTIFACTS_ENV
#: Environment variable overriding the directory adapter's root.
DIR_ENV = config.ARTIFACTS_DIR_ENV
DEFAULT_STORE = config.DEFAULT_ARTIFACTS_STORE

#: name → adapter factory. Order = order in error messages.
ADAPTERS: dict[str, Callable[..., ArtifactStore]] = {
    DEFAULT_STORE: DirectoryStore,
}


def known_adapters() -> list[str]:
    """Sorted names of the registered artifact-store adapters."""
    return sorted(ADAPTERS)


def create_store(name: str, **kwargs: Any) -> ArtifactStore:
    """Instantiate the adapter named ``name`` (port-typed); ``kwargs`` go to its factory."""
    factory = ADAPTERS.get(name)
    if factory is None:
        raise ArtifactStoreError(
            t("artifacts.unknown_store", var=STORE_ENV, value=name, known=", ".join(known_adapters()))
        )
    return factory(**kwargs)


def configured_store(env: Mapping[str, str] | None = None, **kwargs: Any) -> ArtifactStore:
    """The installation's configured artifact store.

    ``FABRIKANT_ARTIFACTS`` chooses the adapter (unset/empty: ``directory``);
    ``FABRIKANT_ARTIFACTS_DIR`` sets the directory adapter's root (unset: ``<runs>/artifacts``)."""
    env = os.environ if env is None else env
    name = config.configured_artifacts_store(env)
    root_value = env.get(DIR_ENV, "").strip()
    if name == DEFAULT_STORE and "root" not in kwargs:
        kwargs["root"] = Path(root_value) if root_value else None
    return create_store(name, **kwargs)
