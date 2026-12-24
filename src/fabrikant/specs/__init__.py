"""Spec family (ADR 0047): the public surface for spec loading, validation & saving.

The implementation lives in focused modules: :mod:`fabrikant.specs.core` (loading, saving and the public
API re-exported here), :mod:`fabrikant.specs.validation` (metadata, loop, step and trigger checks,
warnings), :mod:`fabrikant.specs.expand` (vars/templates), :mod:`fabrikant.specs.snapshot` (per-run
snapshots), :mod:`fabrikant.specs.sources` (search path, targets, path resolution),
:mod:`fabrikant.specs.proposals` (legacy proposal migration), :mod:`fabrikant.specs.schema`
(JSON-schema validation) and :mod:`fabrikant.specs.yaml` (strict YAML loading). The legacy top-level
``fabrikant.spec_*``/``specschema``/``spec_yaml`` paths are thin compatibility aliases for those
modules; ``fabrikant.specs`` keeps the former ``specs.py`` API.
"""

from __future__ import annotations

import sys
import types
from typing import Any

from .core import (
    _IMAGE_STEP_TYPES as _IMAGE_STEP_TYPES,
)
from .core import (
    _STEP_PUSH_GATE_KEYS as _STEP_PUSH_GATE_KEYS,
)
from .core import (
    _STEP_VALIDATORS as _STEP_VALIDATORS,
)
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
    _as_number as _as_number,
)
from .core import (
    _checked_push_identities as _checked_push_identities,
)
from .core import (
    _closest_escalation_missing as _closest_escalation_missing,
)
from .core import (
    _escalation_trigger_matches as _escalation_trigger_matches,
)
from .core import (
    _escalation_triggers as _escalation_triggers,
)
from .core import (
    _fix_escalation_warning as _fix_escalation_warning,
)
from .core import (
    _fix_escalation_warnings as _fix_escalation_warnings,
)
from .core import (
    _fix_round_int as _fix_round_int,
)
from .core import (
    _host_image_warnings as _host_image_warnings,
)
from .core import (
    _image_ignored_by_unsandboxed_agent as _image_ignored_by_unsandboxed_agent,
)
from .core import (
    _image_ignored_on_host as _image_ignored_on_host,
)
from .core import (
    _image_may_be_ignored_by_legacy_agent as _image_may_be_ignored_by_legacy_agent,
)
from .core import (
    _image_uses as _image_uses,
)
from .core import (
    _ImageUse as _ImageUse,
)
from .core import (
    _is_flag_of as _is_flag_of,
)
from .core import (
    _log_identity_warnings as _log_identity_warnings,
)
from .core import (
    _logged_identity_warnings as _logged_identity_warnings,
)
from .core import (
    _logged_retry_warnings as _logged_retry_warnings,
)
from .core import (
    _loop_escalation_label as _loop_escalation_label,
)
from .core import (
    _loop_pr_labels as _loop_pr_labels,
)
from .core import (
    _missing_escalation_labels as _missing_escalation_labels,
)
from .core import (
    _pr_step_labels as _pr_step_labels,
)
from .core import (
    _review_model_warnings as _review_model_warnings,
)
from .core import (
    _unconfigured_sandbox_images as _unconfigured_sandbox_images,
)
from .core import (
    _validate_agent_tool_lists as _validate_agent_tool_lists,
)
from .core import (
    _validate_alert_trigger as _validate_alert_trigger,
)
from .core import (
    _validate_approval_when as _validate_approval_when,
)
from .core import (
    _validate_backend as _validate_backend,
)
from .core import (
    _validate_done_marker as _validate_done_marker,
)
from .core import (
    _validate_failure_kind as _validate_failure_kind,
)
from .core import (
    _validate_fix_round as _validate_fix_round,
)
from .core import (
    _validate_github_identity as _validate_github_identity,
)
from .core import (
    _validate_helpers as _validate_helpers,
)
from .core import (
    _validate_int_field as _validate_int_field,
)
from .core import (
    _validate_lane as _validate_lane,
)
from .core import (
    _validate_loop as _validate_loop,
)
from .core import (
    _validate_loop_step as _validate_loop_step,
)
from .core import (
    _validate_loop_triggers as _validate_loop_triggers,
)
from .core import (
    _validate_loops as _validate_loops,
)
from .core import (
    _validate_plugin_step as _validate_plugin_step,
)
from .core import (
    _validate_poll as _validate_poll,
)
from .core import (
    _validate_positive_int as _validate_positive_int,
)
from .core import (
    _validate_pr_review_fix as _validate_pr_review_fix,
)
from .core import (
    _validate_pr_review_flags as _validate_pr_review_flags,
)
from .core import (
    _validate_pr_review_mentions as _validate_pr_review_mentions,
)
from .core import (
    _validate_push_policy as _validate_push_policy,
)
from .core import (
    _validate_retry_block as _validate_retry_block,
)
from .core import (
    _validate_retry_cron as _validate_retry_cron,
)
from .core import (
    _validate_shell_env as _validate_shell_env,
)
from .core import (
    _validate_spec as _validate_spec,
)
from .core import (
    _validate_spec_hosting as _validate_spec_hosting,
)
from .core import (
    _validate_spec_lock_keys as _validate_spec_lock_keys,
)
from .core import (
    _validate_spec_metadata as _validate_spec_metadata,
)
from .core import (
    _validate_spec_paths as _validate_spec_paths,
)
from .core import (
    _validate_spec_policies as _validate_spec_policies,
)
from .core import (
    _validate_spec_scalars as _validate_spec_scalars,
)
from .core import (
    _validate_step_agent as _validate_step_agent,
)
from .core import (
    _validate_step_alert_route as _validate_step_alert_route,
)
from .core import (
    _validate_step_ci_run as _validate_step_ci_run,
)
from .core import (
    _validate_step_common as _validate_step_common,
)
from .core import (
    _validate_step_git as _validate_step_git,
)
from .core import (
    _validate_step_http as _validate_step_http,
)
from .core import (
    _validate_step_image as _validate_step_image,
)
from .core import (
    _validate_step_llm as _validate_step_llm,
)
from .core import (
    _validate_step_pr_merge as _validate_step_pr_merge,
)
from .core import (
    _validate_step_pr_review as _validate_step_pr_review,
)
from .core import (
    _validate_step_review as _validate_step_review,
)
from .core import (
    _validate_step_shell as _validate_step_shell,
)
from .core import (
    _validate_step_state as _validate_step_state,
)
from .core import (
    _validate_step_type as _validate_step_type,
)
from .core import (
    _validate_step_verify as _validate_step_verify,
)
from .core import (
    _validate_trigger as _validate_trigger,
)
from .core import (
    _validate_trigger_common as _validate_trigger_common,
)
from .core import (
    _validate_trigger_exclude_labels as _validate_trigger_exclude_labels,
)
from .core import (
    _validate_trigger_on_pr as _validate_trigger_on_pr,
)
from .core import (
    _validate_trigger_skip_blocked as _validate_trigger_skip_blocked,
)
from .core import (
    _validate_trigger_start_forks as _validate_trigger_start_forks,
)
from .core import (
    _validate_verify_check as _validate_verify_check,
)
from .core import (
    _validate_worktree as _validate_worktree,
)
from .core import (
    _walk_spec_steps as _walk_spec_steps,
)
from .core import (
    _walk_step as _walk_step,
)
from .core import (
    _walk_steps as _walk_steps,
)
from .core import (
    _worktree_types as _worktree_types,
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
    log as log,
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
