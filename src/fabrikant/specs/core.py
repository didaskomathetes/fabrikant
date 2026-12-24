"""Spec loading & saving, plus the public validation surface (ADR 0047).

Validation lives in :mod:`fabrikant.specs.validation` and is re-exported here; attribute rebinding on this
module (and through :mod:`fabrikant.specs`) is forwarded to the validation module so patch seams stay live.
Saving (:func:`save_spec`) uses ``ruamel.yaml`` in round-trip mode so that comments and order of the
untouched file parts are preserved."""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import sys
import tempfile
import types
from collections.abc import Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from pathlib import Path

from ruamel.yaml import YAML

from ..i18n import t as _t

try:
    import yaml
except ImportError:
    yaml = None

from .. import (
    alerts as alerts,
)
from .. import (
    billing as billing,
)
from .. import (
    branches,
    config,
    filelock,
)
from .. import (
    branchprotection as branchprotection,
)
from .. import (
    datadog as datadog,
)
from .. import (
    pushpolicy as pushpolicy,
)
from .. import (
    pushtarget as pushtarget,
)
from .. import (
    sandbox as sandbox,
)
from .. import (
    slack as slack,
)
from .. import (
    step_artifacts as step_artifacts,
)
from .. import (
    webhook as webhook,
)
from ..backends import agent_backend_name as agent_backend_name
from ..backends import known_backends as known_backends
from ..backends._oneshot import csv_arg as csv_arg
from ..backends.registry import BACKEND_ENV_VAR as BACKEND_ENV_VAR
from ..failures import SPEC_FAILURE_KINDS as SPEC_FAILURE_KINDS
from ..gitauth import origin_url as origin_url
from ..gitauth import project_remote as project_remote
from ..gitops import (
    GH_TOKEN_ENV as GH_TOKEN_ENV,
)
from ..gitops import (
    IDENTITY_ENV_VARS as IDENTITY_ENV_VARS,
)
from ..gitops import (
    SPEC_ENV_FILE_KEY as SPEC_ENV_FILE_KEY,
)
from ..hosting import registered_providers as registered_providers
from ..hosting.select import HOSTING_KEY as HOSTING_KEY
from ..relay.config import expand_loops as expand_relay_loops
from ..runs import LOCK_KEY_SEP as LOCK_KEY_SEP
from ..sandbox import (
    RESTART_ON_LOST_SANDBOX_KEY as RESTART_ON_LOST_SANDBOX_KEY,
)
from ..sandbox import (
    RESULT_BRANCHES_KEY as RESULT_BRANCHES_KEY,
)
from ..sandbox import (
    STEP_IMAGE_KEY as STEP_IMAGE_KEY,
)
from ..secrets import redact_text as redact_text
from ..steps import ci_run as ci_run
from ..steps import extra_context as extra_context
from ..steps.pr_merge import UPDATE_CHECKS_TIMEOUT_KEY as UPDATE_CHECKS_TIMEOUT_KEY
from . import schema as schema
from . import snapshot as snapshot
from . import sources
from .expand import expand_spec
from .validation import (
    _IMAGE_STEP_TYPES as _IMAGE_STEP_TYPES,
)
from .validation import (
    _STEP_PUSH_GATE_KEYS as _STEP_PUSH_GATE_KEYS,
)
from .validation import (
    _STEP_VALIDATORS as _STEP_VALIDATORS,
)
from .validation import (
    IDENTITY_STEP_TYPES as IDENTITY_STEP_TYPES,
)
from .validation import (
    LANES as LANES,
)
from .validation import (
    REPO_STEP_TYPES as REPO_STEP_TYPES,
)
from .validation import (
    SANDBOXED_SHELL_TYPE as SANDBOXED_SHELL_TYPE,
)
from .validation import (
    SYSTEM_LANE_STEP_TYPES as SYSTEM_LANE_STEP_TYPES,
)
from .validation import (
    _as_number as _as_number,
)
from .validation import (
    _checked_push_identities as _checked_push_identities,
)
from .validation import (
    _closest_escalation_missing as _closest_escalation_missing,
)
from .validation import (
    _escalation_trigger_matches as _escalation_trigger_matches,
)
from .validation import (
    _escalation_triggers as _escalation_triggers,
)
from .validation import (
    _fix_escalation_warning as _fix_escalation_warning,
)
from .validation import (
    _fix_escalation_warnings as _fix_escalation_warnings,
)
from .validation import (
    _fix_round_int as _fix_round_int,
)
from .validation import (
    _host_image_warnings as _host_image_warnings,
)
from .validation import (
    _image_ignored_by_unsandboxed_agent as _image_ignored_by_unsandboxed_agent,
)
from .validation import (
    _image_ignored_on_host as _image_ignored_on_host,
)
from .validation import (
    _image_may_be_ignored_by_legacy_agent as _image_may_be_ignored_by_legacy_agent,
)
from .validation import (
    _image_uses as _image_uses,
)
from .validation import (
    _ImageUse as _ImageUse,
)
from .validation import (
    _is_flag_of as _is_flag_of,
)
from .validation import (
    _log_identity_warnings as _log_identity_warnings,
)
from .validation import (
    _logged_identity_warnings as _logged_identity_warnings,
)
from .validation import (
    _logged_retry_warnings as _logged_retry_warnings,
)
from .validation import (
    _loop_escalation_label as _loop_escalation_label,
)
from .validation import (
    _loop_pr_labels as _loop_pr_labels,
)
from .validation import (
    _missing_escalation_labels as _missing_escalation_labels,
)
from .validation import (
    _pr_step_labels as _pr_step_labels,
)
from .validation import (
    _review_model_warnings as _review_model_warnings,
)
from .validation import (
    _unconfigured_sandbox_images as _unconfigured_sandbox_images,
)
from .validation import (
    _validate_agent_tool_lists as _validate_agent_tool_lists,
)
from .validation import (
    _validate_alert_trigger as _validate_alert_trigger,
)
from .validation import (
    _validate_approval_when as _validate_approval_when,
)
from .validation import (
    _validate_backend as _validate_backend,
)
from .validation import (
    _validate_done_marker as _validate_done_marker,
)
from .validation import (
    _validate_failure_kind as _validate_failure_kind,
)
from .validation import (
    _validate_fix_round as _validate_fix_round,
)
from .validation import (
    _validate_github_identity as _validate_github_identity,
)
from .validation import (
    _validate_helpers as _validate_helpers,
)
from .validation import (
    _validate_int_field as _validate_int_field,
)
from .validation import (
    _validate_lane as _validate_lane,
)
from .validation import (
    _validate_loop as _validate_loop,
)
from .validation import (
    _validate_loop_step as _validate_loop_step,
)
from .validation import (
    _validate_loop_triggers as _validate_loop_triggers,
)
from .validation import (
    _validate_loops as _validate_loops,
)
from .validation import (
    _validate_plugin_step as _validate_plugin_step,
)
from .validation import (
    _validate_poll as _validate_poll,
)
from .validation import (
    _validate_positive_int as _validate_positive_int,
)
from .validation import (
    _validate_pr_review_fix as _validate_pr_review_fix,
)
from .validation import (
    _validate_pr_review_flags as _validate_pr_review_flags,
)
from .validation import (
    _validate_pr_review_mentions as _validate_pr_review_mentions,
)
from .validation import (
    _validate_push_policy as _validate_push_policy,
)
from .validation import (
    _validate_retry_block as _validate_retry_block,
)
from .validation import (
    _validate_retry_cron as _validate_retry_cron,
)
from .validation import (
    _validate_shell_env as _validate_shell_env,
)
from .validation import (
    _validate_spec as _validate_spec,
)
from .validation import (
    _validate_spec_hosting as _validate_spec_hosting,
)
from .validation import (
    _validate_spec_lock_keys as _validate_spec_lock_keys,
)
from .validation import (
    _validate_spec_metadata as _validate_spec_metadata,
)
from .validation import (
    _validate_spec_paths as _validate_spec_paths,
)
from .validation import (
    _validate_spec_policies as _validate_spec_policies,
)
from .validation import (
    _validate_spec_scalars as _validate_spec_scalars,
)
from .validation import (
    _validate_step_agent as _validate_step_agent,
)
from .validation import (
    _validate_step_alert_route as _validate_step_alert_route,
)
from .validation import (
    _validate_step_ci_run as _validate_step_ci_run,
)
from .validation import (
    _validate_step_common as _validate_step_common,
)
from .validation import (
    _validate_step_git as _validate_step_git,
)
from .validation import (
    _validate_step_http as _validate_step_http,
)
from .validation import (
    _validate_step_image as _validate_step_image,
)
from .validation import (
    _validate_step_llm as _validate_step_llm,
)
from .validation import (
    _validate_step_pr_merge as _validate_step_pr_merge,
)
from .validation import (
    _validate_step_pr_review as _validate_step_pr_review,
)
from .validation import (
    _validate_step_review as _validate_step_review,
)
from .validation import (
    _validate_step_shell as _validate_step_shell,
)
from .validation import (
    _validate_step_state as _validate_step_state,
)
from .validation import (
    _validate_step_type as _validate_step_type,
)
from .validation import (
    _validate_step_verify as _validate_step_verify,
)
from .validation import (
    _validate_trigger as _validate_trigger,
)
from .validation import (
    _validate_trigger_common as _validate_trigger_common,
)
from .validation import (
    _validate_trigger_exclude_labels as _validate_trigger_exclude_labels,
)
from .validation import (
    _validate_trigger_on_pr as _validate_trigger_on_pr,
)
from .validation import (
    _validate_trigger_skip_blocked as _validate_trigger_skip_blocked,
)
from .validation import (
    _validate_trigger_start_forks as _validate_trigger_start_forks,
)
from .validation import (
    _validate_verify_check as _validate_verify_check,
)
from .validation import (
    _validate_worktree as _validate_worktree,
)
from .validation import (
    _walk_spec_steps as _walk_spec_steps,
)
from .validation import (
    _walk_step as _walk_step,
)
from .validation import (
    _walk_steps as _walk_steps,
)
from .validation import (
    _worktree_types as _worktree_types,
)
from .validation import (
    access_profiles as access_profiles,
)
from .validation import (
    identity_warnings as identity_warnings,
)
from .validation import (
    log as log,
)
from .validation import (
    push_identity_warnings as push_identity_warnings,
)
from .validation import (
    step_registry as step_registry,
)
from .validation import (
    with_default_repo as with_default_repo,
)
from .yaml import load_yaml


class _CoreModule(types.ModuleType):
    """Core module that forwards rebinding of validation names to :mod:`fabrikant.specs.validation`."""

    def __setattr__(self, name: str, value: object) -> None:
        super().__setattr__(name, value)
        if name.startswith("__"):
            return
        validation = sys.modules.get(f"{__package__}.validation")
        if validation is not None and hasattr(validation, name):
            setattr(validation, name, value)


sys.modules[__name__].__class__ = _CoreModule


class SpecConflict(ValueError):
    """Optimistic-lock violation: the spec was changed externally since the draft was loaded
    (``base_hash`` ≠ current file hash). The client should reload the
    draft instead of overwriting the foreign changes (→ HTTP 409)."""


def spec_path(name: str, projects: dict | None = None) -> Path:
    """Return the source path for a loaded project, across all spec sources.

    Callers that already hold `load_projects()` pass it as `projects` (avoids a reload)."""
    spec = (load_projects() if projects is None else projects).get(name)
    if spec and spec.get("_path"):
        return Path(spec["_path"])
    return config.PROJECTS_DIR / f"{name}.fabrikant.yaml"


# Top-level fields editable via PUT /api/projects/<name>/spec.
# Whitelist instead of a blank check: `name`/`root`/`loops`/`vars` & co. stay
# untouched (name is coupled to the file name, `vars` to the expansion).
SPEC_EDITABLE_FIELDS = ("description", "max_parallel")


@dataclass
class SpecUpdate:
    """Save update for a project (``PUT /api/projects/<name>/spec``).

    ``loops`` contains the loops to save (None = unchanged) — they are merged
    per loop (unknown keys of the existing definition are kept),
    not replacing the whole section. ``remove_loops`` names loops that are
    deleted. ``project_fields`` updates single top-level fields from
    :data:`SPEC_EDITABLE_FIELDS`."""

    loops: dict | None = None
    remove_loops: list[str] = field(default_factory=list)
    project_fields: dict[str, object] = field(default_factory=dict)

    @classmethod
    def from_payload(cls, payload: dict) -> SpecUpdate:
        """JSON request body → :class:`SpecUpdate`; structurally invalid → ``ValueError``.

        Unknown fields are rejected (typo protection), so a
        ``max_paralell`` field is not silently ignored."""
        loops = payload.get("loops")
        if loops is not None and not isinstance(loops, dict):
            raise ValueError(_t("specs.loops_must_be_an_object"))
        remove = payload.get("remove_loops") or []
        if not isinstance(remove, list) or not all(isinstance(n, str) for n in remove):
            raise ValueError(_t("specs.remove_loops_must_be_a"))
        fields: dict[str, object] = {}
        for key in SPEC_EDITABLE_FIELDS:
            if key not in payload:
                continue
            value = payload[key]
            if key == "description" and not isinstance(value, str):
                raise ValueError(_t("specs.description_must_be_a_string"))
            if key == "max_parallel" and (isinstance(value, bool) or not isinstance(value, int)):
                raise ValueError(_t("specs.max_parallel_must_be_an"))
            fields[key] = value
        unknown = sorted(set(payload) - {"loops", "remove_loops", *SPEC_EDITABLE_FIELDS})
        if unknown:
            raise ValueError(
                f"unknown fields: {', '.join(unknown)} (allowed: loops, remove_loops, "
                f"{', '.join(SPEC_EDITABLE_FIELDS)})"
            )
        return cls(loops=loops, remove_loops=list(remove), project_fields=fields)


def _roundtrip_yaml() -> YAML:
    """ruamel YAML instance in round-trip mode (comments, order and
    quotes of the untouched file parts are preserved).

    ``width=4096`` prevents line-wrap reformatting of long lines;
    ``indent(mapping=2, sequence=4, offset=2)`` keeps the house indentation
    (sequences indented under the key) so untouched sections
    stay byte-identical."""
    yml = YAML()
    yml.preserve_quotes = True
    yml.width = 4096
    yml.indent(mapping=2, sequence=4, offset=2)
    return yml


def load_spec_raw(path: Path) -> dict:
    """Load a spec file as a raw (non-expanded) mapping.

    Unlike :func:`load_spec`, here NO vars/templates are
    expanded, NO relay loops generated and NO validation run —
    the file is only parsed. This is the correct draft source for the
    UI graph editor: ``vars`` placeholders stay literal, ``use:``/``with:``/
    ``insert:`` loops stay un-inlined, and all loop keys (``worktree``,
    ``retry``, ``tier``, …) are preserved."""
    text = path.read_text(encoding="utf-8")
    data = load_yaml(text) if yaml else json.loads(text)
    if not isinstance(data, dict):
        raise ValueError(_t("specs.spec_must_be_a_mapping", path=path))
    return data


def spec_hash(path: Path) -> str:
    """SHA-256 of the spec file bytes (optimistic lock: base hash for PUT)."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _dump_doc(path: Path, doc: dict) -> str:
    """Keep the file's save format: YAML round trip (comments/
    order of the untouched parts) or JSON stays JSON."""
    if path.suffix == ".json":
        return json.dumps(doc, indent=2, ensure_ascii=False) + "\n"
    buf = io.StringIO()
    _roundtrip_yaml().dump(doc, buf)
    return buf.getvalue()


# Suffix of the one-generation backup written next to a spec by ``save_spec(..., backup=True)``.
# It does not match ``SPEC_GLOBS``, so a backup is never loaded as a project.
SPEC_BACKUP_SUFFIX = ".bak"


@dataclass(frozen=True)
class RenderedUpdate:
    """A :class:`SpecUpdate` rendered against the spec file as it is: the file, its text and hash before, the
    complete text after (exactly the bytes that would be written) and that text loaded and validated."""

    path: Path
    base_text: str
    base_hash: str
    text: str
    spec: dict


def _merge_update(doc: dict, update: SpecUpdate) -> None:
    if update.loops is not None:
        # Merge per loop (unknown keys of the existing definition
        # are kept) instead of replacing the whole section.
        loops = doc.setdefault("loops", {})
        for lname, ldef in update.loops.items():
            if isinstance(ldef, dict) and isinstance(loops.get(lname), dict):
                loops[lname].update(ldef)
            else:
                loops[lname] = ldef
    for lname in update.remove_loops:
        doc.get("loops", {}).pop(lname, None)
    for key, value in update.project_fields.items():
        doc[key] = value


def render_update(name: str, update: SpecUpdate, *, base_hash: str | None = None) -> RenderedUpdate:
    """Apply ``update`` to the project's spec file in memory and validate the result; nothing is written.

    Unknown project → ``KeyError``, broken spec or invalid result → ``ValueError``, ``base_hash`` ≠ the file's
    hash → :class:`SpecConflict`. The file is read once: the base text, its hash and the merge come from the same
    bytes."""
    spec = load_project(name)
    if not spec:
        raise KeyError(_t("specs.unknown_project", name=name))
    if spec.get("_error"):
        raise ValueError(_t("specs.project_has_a_broken_spec", name=name, v2=spec["_error"]))
    path = Path(spec["_path"]).resolve()
    raw = path.read_bytes()
    current = hashlib.sha256(raw).hexdigest()
    if base_hash is not None and current != base_hash:
        raise SpecConflict(_t("specs.spec_was_changed_externally_hash"))
    base_text = raw.decode("utf-8")
    doc = json.loads(base_text) if path.suffix == ".json" else _roundtrip_yaml().load(base_text)
    if not isinstance(doc, dict):
        raise ValueError(_t("specs.spec_must_be_a_mapping", path=path))
    _merge_update(doc, update)
    merged = _dump_doc(path, doc)
    saved = validate_spec_text(path, merged)
    saved["name"] = spec["name"]
    return RenderedUpdate(path, base_text, current, merged, saved)


def validate_spec_text(path: Path, text: str) -> dict:
    """Load and validate ``text`` as the spec file ``path`` (full :func:`load_spec` path: expand, relay,
    validation) without touching ``path``: a temp file in the same folder, so relative paths such as
    ``prompt_file`` resolve identically. Raises like :func:`load_spec`."""
    tmp = _temp_spec(path, text)
    try:
        saved = load_spec(tmp)
    finally:
        tmp.unlink(missing_ok=True)
    saved["_path"] = str(path)
    return saved


def _temp_spec(path: Path, text: str) -> Path:
    # NamedTemporaryFile (unique name) instead of a fixed <file>.tmp: two parallel writers must not share it.
    with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as fd:
        fd.write(text.encode("utf-8"))
        tmp = Path(fd.name)
    try:
        os.chmod(tmp, os.stat(path).st_mode)  # preserve the original file's permissions
    except OSError:
        tmp.unlink(missing_ok=True)
        raise
    return tmp


def write_spec_text(path: Path, text: str, *, backup: bool = False) -> dict:
    """Write ``text`` to the spec file ``path`` atomically after validating exactly these bytes; on a validation
    error the file stays untouched. Returns the validated spec with its new ``_hash``. The caller holds
    :func:`spec_write_lock` if it compared the file's hash first."""
    tmp = _temp_spec(path, text)
    try:
        saved = load_spec(tmp)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    if backup:
        shutil.copy2(path, path.with_name(path.name + SPEC_BACKUP_SUFFIX))
    os.replace(tmp, path)  # atomic: no half-written spec after a crash
    saved["_path"] = str(path)
    saved["_hash"] = spec_hash(path)  # new hash → basis for the next optimistic lock
    return saved


def spec_write_lock(path: Path) -> AbstractContextManager[None]:
    """Exclusive lock for a compare-and-set on the spec file ``path`` across processes (the lock file lives in
    the state directory, never beside the spec)."""
    key = hashlib.sha256(str(path.resolve()).encode()).hexdigest()[:32]
    return filelock.locked(config.STATE_DIR / "spec-locks" / key)


def save_spec(
    name: str, update: SpecUpdate, *, base_hash: str | None = None, dry_run: bool = False, backup: bool = False
) -> dict:
    """Saves a :class:`SpecUpdate` into the project's spec file.

    Flow: :func:`render_update` (load project, optimistic lock on ``base_hash``, round-trip merge — loops per
    loop + ``remove_loops`` — and the full :func:`load_spec` validation on exactly the bytes that are written),
    then an atomic write (:func:`write_spec_text`). On validation errors the file stays untouched. Returns the
    validated, saved spec (with corrected ``_path``).

    ``dry_run``: run every check but leave the file untouched (proposal validation).
    ``backup``: copy the previous file to ``<file>.bak`` before replacing it.
    """
    rendered = render_update(name, update, base_hash=base_hash)
    if dry_run:
        return rendered.spec
    saved = write_spec_text(rendered.path, rendered.text, backup=backup)
    saved["name"] = rendered.spec["name"]  # canonical name, not derived from the temp path
    return saved


def load_spec(path: Path, *, check_root: bool = True) -> dict:
    """Load, expand (vars/templates) and validate a spec.

    ``check_root=False`` skips the host-dependent check whether ``root`` exists
    (CI validates specs whose project folder does not exist there)."""
    text = path.read_text(encoding="utf-8")
    data = load_yaml(text) if yaml else json.loads(text)
    if not isinstance(data, dict):
        raise ValueError(_t("specs.spec_must_be_a_mapping", path=path))
    data = expand_spec(data, path)
    if not data.get("name"):
        data["name"] = sources.default_name(path)
    if not data.get("root") and path.parent.name in sources.TARGET_SPEC_DIR_NAMES:
        data["root"] = str(path.parent.parent)  # Spec in the target repo: the repo is the project
    if data.get("root"):
        # Resolve `~` and env-var paths once here, so all consumers
        # (engine, gitops, scheduler, server) see the absolute path.
        # expandvars FIRST, then expanduser — `~` in the variable VALUE works.
        # (os.path.expandvars does not know ${VAR:-default}; unset stays literal →
        # the is_dir gate fails with an understandable message.)
        root = Path(os.path.expandvars(str(data["root"]))).expanduser()
        # A relative root (e.g. the `root: .` of `fabrikant init`) is relative to the fabrikant home,
        # so a scaffolded spec stays portable.
        data["root"] = str(root if root.is_absolute() else (config.FABRIKANT_HOME / root).resolve())
    data["_path"] = str(path)
    expand_relay_loops(data)  # `relay:` → generated relay loops (ADR 0037), validated normally afterwards
    _validate_spec(data, check_root=check_root)
    return data


def collect_projects(files: list[Path] | None = None, *, check_root: bool = True) -> tuple[dict[str, dict], list[str]]:
    """Specs of all sources (sources.spec_files) + name conflicts.

    On equal names the source with the higher priority wins; every shadowed
    spec produces a conflict message (``fabrikant validate`` then fails).
    ``files`` replaces the sources (e.g. CI: only the specs in the repo); ``check_root`` like
    :func:`load_spec`.
    """
    projects: dict[str, dict] = {}
    conflicts: list[str] = []
    for f in sources.spec_files() if files is None else files:
        try:
            spec = load_spec(f, check_root=check_root)
        except Exception as e:
            spec = {"name": sources.default_name(f), "_error": str(e)}
        name = spec["name"]
        if name in projects:
            conflicts.append(
                _t("specs.project_defined_more_than_once", name=name, v2=projects[name].get("_path") or "?", f=f)
            )
            continue
        spec.setdefault("_path", str(f))
        projects[name] = spec
    return projects, conflicts


def _declared_name(path: Path) -> str:
    """Project name of a spec file without expanding/validating it (``name:`` or the file-derived default)."""
    try:
        name = load_spec_raw(path).get("name")
    except Exception:
        name = None
    return str(name) if name else sources.default_name(path)


def load_project(name: str) -> dict | None:
    """Load a single project (like ``load_projects().get(name)``) without loading every other spec.

    The first source file declaring ``name`` wins (same priority as :func:`collect_projects`); a broken
    spec is returned marked with ``_error``; unknown → ``None``."""
    for f in sources.spec_files():
        if _declared_name(f) != name:
            continue
        try:
            spec = load_spec(f)
        except Exception as e:
            spec = {"name": name, "_error": str(e)}
        spec.setdefault("_path", str(f))
        _log_identity_warnings({name: spec})
        return branches.apply_overrides({name: spec})[name]
    return None


def spec_var_keys(project: str) -> set[str]:
    """Top-level ``vars:`` keys of a project's spec — the names fixed when the spec loads, so a run
    can never override them (:func:`run_var_conflict`).

    Empty set for an unknown or broken project, or a spec without ``vars``."""
    spec = load_project(project)
    if not spec:
        return set()
    spec_vars = spec.get("vars")
    return set(spec_vars) if isinstance(spec_vars, dict) else set()


def run_var_conflict(project: str, run_vars: Mapping[str, str]) -> str | None:
    """Name of the first run variable that is also a spec ``vars:`` key, else ``None``.

    ``expand_spec`` substitutes spec vars into every loop when the spec loads, so a run var with
    the same name would be silently ignored — callers refuse the run instead (no ``--force``)."""
    if not run_vars:
        return None
    spec_vars = spec_var_keys(project)
    return next((k for k in run_vars if k in spec_vars), None)


def load_projects() -> dict[str, dict]:
    """Loads all specs; broken specs are marked with _error.

    Branch overrides (in the store, ADR 0004) are laid over them
    at the end, so server/engine/CLI see the branch chosen at runtime.
    """
    projects = collect_projects()[0]
    _log_identity_warnings(projects)
    return branches.apply_overrides(projects)
