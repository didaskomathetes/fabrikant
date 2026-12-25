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

from .api import (
    _STORE_ERRORS as _STORE_ERRORS,
)
from .api import (
    CHAIN_MAX as CHAIN_MAX,
)
from .api import (
    CLAIM_KEY_VAR as CLAIM_KEY_VAR,
)
from .api import (
    LOCK_KEY_SEP as LOCK_KEY_SEP,
)
from .api import (
    STEP_MARKS as STEP_MARKS,
)
from .api import (
    LastRun as LastRun,
)
from .api import (
    QueuedResume as QueuedResume,
)
from .api import (
    RunClaim as RunClaim,
)
from .api import (
    _active_keys as _active_keys,
)
from .api import (
    _await_slot as _await_slot,
)
from .api import (
    _change_priority as _change_priority,
)
from .api import (
    _ClaimRequest as _ClaimRequest,
)
from .api import (
    _group_busy as _group_busy,
)
from .api import (
    _list_key as _list_key,
)
from .api import (
    _log as _log,
)
from .api import (
    _loop_waiters as _loop_waiters,
)
from .api import (
    _mark_loop_waiter as _mark_loop_waiter,
)
from .api import (
    _prepare_lookup as _prepare_lookup,
)
from .api import (
    _priority_waiters as _priority_waiters,
)
from .api import (
    _read_pause as _read_pause,
)
from .api import (
    _read_resumed as _read_resumed,
)
from .api import (
    _release_seq as _release_seq,
)
from .api import (
    _reserve as _reserve,
)
from .api import (
    _slots_cond as _slots_cond,
)
from .api import (
    _slots_used as _slots_used,
)
from .api import (
    _StoreRetry as _StoreRetry,
)
from .api import (
    _str_field as _str_field,
)
from .api import (
    _take as _take,
)
from .api import (
    _Uncounted as _Uncounted,
)
from .api import (
    _valid_project as _valid_project,
)
from .api import (
    _valid_run_id as _valid_run_id,
)
from .api import (
    _wait_on_pause as _wait_on_pause,
)
from .api import (
    awaits_human as awaits_human,
)
from .api import (
    claim_item as claim_item,
)
from .api import (
    claim_run as claim_run,
)
from .api import (
    dedupe_key as dedupe_key,
)
from .api import (
    display_status as display_status,
)
from .api import (
    exclusive_groups as exclusive_groups,
)
from .api import (
    export_run as export_run,
)
from .api import (
    find_run as find_run,
)
from .api import (
    get_run as get_run,
)
from .api import (
    get_run_log as get_run_log,
)
from .api import (
    get_run_log_path as get_run_log_path,
)
from .api import (
    has_priority_waiter as has_priority_waiter,
)
from .api import (
    is_queued_resume as is_queued_resume,
)
from .api import (
    lane_step_defaults as lane_step_defaults,
)
from .api import (
    last_run_per_loop as last_run_per_loop,
)
from .api import (
    linked_runs as linked_runs,
)
from .api import (
    list_runs as list_runs,
)
from .api import (
    load_records as load_records,
)
from .api import (
    load_runs as load_runs,
)
from .api import (
    lock_key as lock_key,
)
from .api import (
    loop_limits as loop_limits,
)
from .api import (
    loop_lock_key as loop_lock_key,
)
from .api import (
    loop_run_triggers as loop_run_triggers,
)
from .api import (
    loop_running as loop_running,
)
from .api import (
    mark_priority_waiter as mark_priority_waiter,
)
from .api import (
    max_parallel_for as max_parallel_for,
)
from .api import (
    parse_runs as parse_runs,
)
from .api import (
    paused_dedupe_keys as paused_dedupe_keys,
)
from .api import (
    pending_approval_runs as pending_approval_runs,
)
from .api import (
    pending_approvals as pending_approvals,
)
from .api import (
    queued_resumes as queued_resumes,
)
from .api import (
    reap_orphaned_runs as reap_orphaned_runs,
)
from .api import (
    run_log_exists as run_log_exists,
)
from .api import (
    runs_dir_for as runs_dir_for,
)
from .api import (
    select_pending_approvals as select_pending_approvals,
)
from .api import (
    show_run as show_run,
)
from .api import (
    slot_snapshot as slot_snapshot,
)
from .api import (
    uses_system_lane as uses_system_lane,
)
from .api import (
    uses_worktree as uses_worktree,
)


def __getattr__(name: str) -> Any:
    """Resolve attributes that were formerly module globals of ``runs.py`` (e.g. ``config``)."""
    api = sys.modules.get(f"{__name__}.api")
    if api is None:
        raise AttributeError(name)
    return getattr(api, name)


class _RunsPackage(types.ModuleType):
    """Package module that forwards attribute rebinding to :mod:`fabrikant.runs.api`.

    Callers and tests historically monkeypatched ``fabrikant.runs.<name>`` and expected the live
    implementation to see the patch. The implementation now lives in ``api.py``; setting an
    attribute on this package therefore updates the same attribute on ``api`` as well.
    """

    def __setattr__(self, name: str, value: object) -> None:
        api = sys.modules.get(f"{__name__}.api")
        # Importing a sibling submodule sets its attribute on the package; do not let that
        # overwrite an identically named attribute (``log``) of the implementation module.
        is_submodule = isinstance(value, types.ModuleType) and value.__name__ == f"{__name__}.{name}"
        if api is not None and not name.startswith("__") and not is_submodule and hasattr(api, name):
            setattr(api, name, value)
        super().__setattr__(name, value)


sys.modules[__name__].__class__ = _RunsPackage
