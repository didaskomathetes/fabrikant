"""Spec family (ADR 0047): the public surface for spec loading, validation & saving.

The implementation lives in focused modules: :mod:`fabrikant.specs.core` (loading, validation, saving
and the public API re-exported here), :mod:`fabrikant.specs.expand` (vars/templates),
:mod:`fabrikant.specs.snapshot` (per-run snapshots), :mod:`fabrikant.specs.sources` (search path,
targets, path resolution), :mod:`fabrikant.specs.proposals` (legacy proposal migration),
:mod:`fabrikant.specs.schema` (JSON-schema validation) and :mod:`fabrikant.specs.yaml` (strict YAML
loading). The legacy top-level ``fabrikant.spec_*``/``specschema``/``spec_yaml`` paths are thin
compatibility aliases for those modules; ``fabrikant.specs`` keeps the former ``specs.py`` API.
"""

from __future__ import annotations

import sys
import types
from typing import Any

from .core import (
    IDENTITY_STEP_TYPES as IDENTITY_STEP_TYPES,
)
from .core import (
    LANES as LANES,
)
from .core import (
    REPO_STEP_TYPES as REPO_STEP_TYPES,
)
from .core import (
    SANDBOXED_SHELL_TYPE as SANDBOXED_SHELL_TYPE,
)
from .core import (
    SPEC_BACKUP_SUFFIX as SPEC_BACKUP_SUFFIX,
)
from .core import (
    SPEC_EDITABLE_FIELDS as SPEC_EDITABLE_FIELDS,
)
from .core import (
    SYSTEM_LANE_STEP_TYPES as SYSTEM_LANE_STEP_TYPES,
)
from .core import (
    RenderedUpdate as RenderedUpdate,
)
from .core import (
    SpecConflict as SpecConflict,
)
from .core import (
    SpecUpdate as SpecUpdate,
)
from .core import (
    _validate_spec as _validate_spec,
)
from .core import (
    _validate_step_pr_review as _validate_step_pr_review,
)
from .core import (
    _validate_trigger as _validate_trigger,
)
from .core import (
    _walk_spec_steps as _walk_spec_steps,
)
from .core import (
    collect_projects as collect_projects,
)
from .core import (
    identity_warnings as identity_warnings,
)
from .core import (
    load_project as load_project,
)
from .core import (
    load_projects as load_projects,
)
from .core import (
    load_spec as load_spec,
)
from .core import (
    load_spec_raw as load_spec_raw,
)
from .core import (
    push_identity_warnings as push_identity_warnings,
)
from .core import (
    render_update as render_update,
)
from .core import (
    run_var_conflict as run_var_conflict,
)
from .core import (
    save_spec as save_spec,
)
from .core import (
    spec_hash as spec_hash,
)
from .core import (
    spec_path as spec_path,
)
from .core import (
    spec_var_keys as spec_var_keys,
)
from .core import (
    spec_write_lock as spec_write_lock,
)
from .core import (
    validate_spec_text as validate_spec_text,
)
from .core import (
    with_default_repo as with_default_repo,
)
from .core import (
    write_spec_text as write_spec_text,
)


def __getattr__(name: str) -> Any:
    """Resolve attributes that were formerly module globals of ``specs.py`` (e.g. ``config``)."""
    core = sys.modules.get(f"{__name__}.core")
    if core is None:
        raise AttributeError(name)
    return getattr(core, name)


class _SpecsPackage(types.ModuleType):
    """Package module that forwards attribute rebinding to :mod:`fabrikant.specs.core`.

    Callers and tests historically monkeypatched ``fabrikant.specs.<name>`` and expected the live
    implementation to see the patch. The implementation now lives in ``core.py``; setting an
    attribute on this package therefore updates the same attribute on ``core`` as well.
    """

    def __setattr__(self, name: str, value: object) -> None:
        core = sys.modules.get(f"{__name__}.core")
        if core is not None and not name.startswith("__") and hasattr(core, name):
            setattr(core, name, value)
        super().__setattr__(name, value)


sys.modules[__name__].__class__ = _SpecsPackage
