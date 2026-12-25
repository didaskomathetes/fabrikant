"""Run domain: the public run API and its focused implementation modules.

The legacy top-level ``fabrikant.runs`` module remains this package's public surface: every
name formerly defined in ``runs.py`` is resolved from :mod:`fabrikant.runs.api` (identical
objects), and rebinding an attribute here updates the implementation so existing patch points
stay live. The implementation is split by responsibility:

- :mod:`fabrikant.runs.api` — run records, slots, claims, lookup and export (former ``runs.py``);
- :mod:`fabrikant.runs.store` — the run store backend contract and record validation;
- :mod:`fabrikant.runs.store_sql` / :mod:`fabrikant.runs.store_state` — the SQL store and its
  loop-state/branch-override/active-LLM persistence;
- :mod:`fabrikant.runs.schema` / :mod:`fabrikant.runs.migrate` — schema metadata and the one-off
  JSON history import;
- :mod:`fabrikant.runs.model` — the typed run model and transition tables;
- :mod:`fabrikant.runs.lease` — host-local and store-heartbeat run liveness leases;
- :mod:`fabrikant.runs.artifacts` / :mod:`fabrikant.runs.log` — artifact and run-log stores;
- :mod:`fabrikant.runs.query` / :mod:`fabrikant.runs.search` / :mod:`fabrikant.runs.request` —
  run history queries, full-text search/pagination and run requests;
- :mod:`fabrikant.runs.meta` — issue/PR metadata links for the detail modal.

The legacy top-level run-module paths are thin compatibility aliases for these modules.
"""

from __future__ import annotations

import sys
import types
from typing import Any


def __getattr__(name: str) -> Any:
    """Resolve attributes that were formerly module globals of ``runs.py`` (e.g. ``config``).

    Reads always come from :mod:`fabrikant.runs.api` so module-level rebinding inside the
    implementation (for example ``_release_seq``) is observed here too."""
    api = sys.modules.get(f"{__name__}.api")
    if api is None:
        raise AttributeError(name)
    return getattr(api, name)


class _RunsPackage(types.ModuleType):
    """Package module that forwards attribute rebinding to :mod:`fabrikant.runs.api`.

    Callers and tests historically monkeypatched ``fabrikant.runs.<name>`` and expected the live
    implementation to see the patch. The implementation now lives in ``api.py``; setting an
    attribute on this package therefore updates the same attribute on ``api`` as well without
    keeping a stale copy in the package namespace.
    """

    def __setattr__(self, name: str, value: object) -> None:
        api = sys.modules.get(f"{__name__}.api") or globals().get("api")
        # Importing a sibling submodule sets its attribute on the package; do not let that
        # overwrite an identically named attribute (``log``) of the implementation module.
        is_submodule = isinstance(value, types.ModuleType) and value.__name__ == f"{__name__}.{name}"
        if api is not None and not name.startswith("__") and not is_submodule and hasattr(api, name):
            setattr(api, name, value)
            return
        super().__setattr__(name, value)


sys.modules[__name__].__class__ = _RunsPackage

# Import eagerly: callers import this package during early startup (e.g. ``specs``), before
# ``__getattr__`` would otherwise trigger a lazy import of the implementation module.
from . import api as api  # noqa: E402
