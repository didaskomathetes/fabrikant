"""Spec loading, validation & saving (sources: spec_sources, vars/templates: spec_expand; ADR 0047).

Saving (:func:`save_spec`) uses ``ruamel.yaml`` in round-trip mode so that
comments and order of the untouched file parts are preserved."""

from __future__ import annotations

import hashlib
import io
import json
import logging
import math
import os
import re
import shutil
import tempfile
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from pathlib import Path

from jsonschema import Draft202012Validator
from ruamel.yaml import YAML

from .i18n import t as _t

try:
    import yaml
except ImportError:
    yaml = None

from . import (
    alerts,
    billing,
    branches,
    branchprotection,
    config,
    filelock,
    pushpolicy,
    pushtarget,
    sandbox,
    slack,
    spec_snapshot,
    spec_sources,
    specschema,
    webhook,
)
from .backends import agent_backend_name, known_backends
from .backends._oneshot import csv_arg
from .backends.registry import BACKEND_ENV_VAR
from .failures import SPEC_FAILURE_KINDS
from .gitauth import origin_url
from .gitops import GH_TOKEN_ENV, SPEC_ENV_FILE_KEY
from .hosting import registered_providers
from .hosting.select import HOSTING_KEY
from .relay.config import expand_loops as expand_relay_loops
from .runs import LOCK_KEY_SEP
from .sandbox import (  # by name: tests/test_spec_key_types.py resolves module constants
    RESULT_BRANCHES_KEY,
    STEP_IMAGE_KEY,
)
from .spec_expand import expand_spec
from .steps import extra_context
from .steps import registry as step_registry
from .steps.pr_merge import UPDATE_CHECKS_TIMEOUT_KEY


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


def _load_doc(path: Path) -> object:
    """Load a spec file: YAML via ruamel round trip (comments stay attached to
    the document), JSON via ``json`` (there are no comments there)."""
    if path.suffix == ".json":
        return json.loads(path.read_text(encoding="utf-8"))
    return _roundtrip_yaml().load(path.read_text(encoding="utf-8"))


def load_spec_raw(path: Path) -> dict:
    """Load a spec file as a raw (non-expanded) mapping.

    Unlike :func:`load_spec`, here NO vars/templates are
    expanded, NO relay loops generated and NO validation run —
    the file is only parsed. This is the correct draft source for the
    UI graph editor: ``vars`` placeholders stay literal, ``use:``/``with:``/
    ``insert:`` loops stay un-inlined, and all loop keys (``worktree``,
    ``retry``, ``tier``, …) are preserved."""
    text = path.read_text(encoding="utf-8")
    data = yaml.safe_load(text) if yaml else json.loads(text)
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
    data = yaml.safe_load(text) if yaml else json.loads(text)
    if not isinstance(data, dict):
        raise ValueError(_t("specs.spec_must_be_a_mapping", path=path))
    data = expand_spec(data, path)
    if not data.get("name"):
        data["name"] = spec_sources.default_name(path)
    if not data.get("root") and path.parent.name in spec_sources.TARGET_SPEC_DIR_NAMES:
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
    expand_relay_loops(data)  # `relay:` → generierte Relay-Loops (ADR 0037), danach normal validiert
    _validate_spec(data, check_root=check_root)
    return data


def _validate_approval_when(st: dict, where: str) -> list[str]:
    """`approval_when` (ADR 0017): mapping variable → value | list of values.

    Not combinable with `approval: true` (which always pauses anyway)."""
    cond = st.get("approval_when")
    if cond is None:
        return []
    if st.get("approval"):
        return [_t("specs.approval_and_approval_when_are", where=where)]
    if not isinstance(cond, dict) or not cond:
        return [_t("specs.approval_when_must_be_a", where=where)]
    errs = []
    for var, allowed in cond.items():
        values = allowed if isinstance(allowed, list) else [allowed]
        if not values or not all(isinstance(v, (str, int, bool)) for v in values):
            errs.append(_t("specs.approval_when_must_be_a_2", where=where, var=var))
    return errs


# Pseudo step type in the `worktree: false` error: a plain shell step is fine without a worktree, a sandboxed
# one is not. It is the spec's own wording (`sandboxed`, `shell`), so it is not translated.
SANDBOXED_SHELL_TYPE = "sandboxed shell"


def _worktree_types(steps: list) -> set[str]:
    """Step types that require a worktree, also in (nested) `verify.checks`."""
    found: set[str] = set()
    for st in steps:
        if not isinstance(st, dict):
            continue
        if st.get("type") in step_registry.worktree_types():
            found.add(st["type"])
        if st.get("type") == "shell" and st.get("sandboxed") is True:
            found.add(SANDBOXED_SHELL_TYPE)
        checks = st.get("checks")
        if isinstance(checks, list):
            found |= _worktree_types(checks)
    return found


def _validate_worktree(lname: str, ldef: dict, steps: list) -> list[str]:
    """``worktree: false`` (ADR 0020) only for loops without worktree steps."""
    wt = ldef.get("worktree", True)
    if not isinstance(wt, bool):
        return [_t("specs.loop_worktree_must_be_true", lname=lname, wt=wt)]
    if wt:
        return []
    needs = sorted(_worktree_types(steps))
    if needs:
        return [f"loop {lname}: worktree: false, but steps need the worktree ({', '.join(needs)})"]
    return []


# Step types a `lane: system` loop may use: short, no agent, no worktree, no sandbox. Descriptive (specs are
# operator-authored): what keeps the lane light is its cap (FABRIKANT_SYSTEM_WORKERS) and the shell timeout default.
SYSTEM_LANE_STEP_TYPES = frozenset({"shell", "http", "pr_merge", "issue", "notify", "state", "alert_route"})
LANES = ("default", "system")


def _validate_lane(lname: str, ldef: dict, steps: list) -> list[str]:
    """``lane: system`` only for light, worktree-less loops (they use the bounded system lane, not the worker pool)."""
    lane = ldef.get("lane", "default")
    if lane not in LANES:
        return [_t("specs.loop_lane_invalid", lname=lname, lane=lane, lanes=", ".join(LANES))]
    if lane != "system":
        return []
    errs = []
    if ldef.get("worktree", True) is not False:
        errs.append(_t("specs.loop_lane_system_needs_no_worktree", lname=lname))
    heavy = sorted(
        {str(st.get("type")) for st in steps if isinstance(st, dict) and st.get("type") not in SYSTEM_LANE_STEP_TYPES}
        | {
            "shell (sandboxed)"
            for st in steps
            if isinstance(st, dict) and st.get("type") == "shell" and st.get("sandboxed")
        }
    )
    if heavy:
        errs.append(_t("specs.loop_lane_system_heavy_steps", lname=lname, steps=", ".join(heavy)))
    return errs


def _validate_failure_kind(st: dict, where: str) -> list[str]:
    """`failure_kind` (ADR 0035): only shell steps read it (class for exit codes ≠ 0); value from SPEC_FAILURE_KINDS."""
    if st.get("type") != "shell":
        return [_t("specs.failure_kind_only_applies_to", where=where, v2=st.get("type"))]
    value = st["failure_kind"]
    if not isinstance(value, str) or value not in SPEC_FAILURE_KINDS:
        return [_t("specs.failure_kind_must_be_one", where=where, v2=sorted(SPEC_FAILURE_KINDS), value=value)]
    return []


def _validate_done_marker(st: dict, where: str) -> list[str]:
    """`done_marker` (opt-in for `::fabrikant-done::`): shell steps only, boolean."""
    if st.get("type") != "shell":
        return [_t("specs.done_marker_only_applies_to", where=where, v2=st.get("type"))]
    if not isinstance(st["done_marker"], bool):
        return [_t("specs.done_marker_must_be_bool", where=where, value=st["done_marker"])]
    return []


def _validate_backend(st: dict, key: str, where: str, label: str) -> list[str]:
    """Check a step's backend field ``key`` against the adapter registry (empty = env default)."""
    value = st.get(key)
    known = known_backends()
    if value in (None, "") or value in known:
        return []
    return [_t("specs.unknown_available", where=where, label=label, value=value, v4=", ".join(known))]


def _validate_int_field(st: dict, key: str, where: str, minimum: int) -> list[str]:
    """Optional int field ``key`` (e.g. ``max_rounds``): int >= ``minimum``, not a bool."""
    value = st.get(key)
    if value is None:
        return []
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        return [_t("specs.must_be_int_is", where=where, key=key, minimum=minimum, value=value)]
    return []


def _validate_pr_review_mentions(st: dict, where: str) -> list[str]:
    """``allowed_mentions`` (untrusted agent text): list of non-empty logins."""
    mentions = st.get("allowed_mentions")
    if mentions is not None and (
        not isinstance(mentions, list) or not all(isinstance(m, str) and m.strip() for m in mentions)
    ):
        errs = [_t("specs.allowed_mentions_must_be_a", where=where, mentions=mentions)]
    else:
        errs = []
    return errs


def _validate_pr_review_fix(st: dict, where: str) -> list[str]:
    """pr_review-Fix-Runden: ``fix_variant`` String, ``fix_timeout``/``fix_check_timeout`` int >= 1,
    ``fix_checks`` list of non-empty strings."""
    errs = _validate_int_field(st, "fix_timeout", where, 1) + _validate_int_field(st, "fix_check_timeout", where, 1)
    if st.get("fix_variant") is not None and not isinstance(st["fix_variant"], str):
        errs.append(_t("specs.fix_variant_must_be_a", where=where, v2=st["fix_variant"]))
    checks = st.get("fix_checks")
    if checks is not None and (
        not isinstance(checks, list) or not all(isinstance(c, str) and c.strip() for c in checks)
    ):
        errs.append(_t("specs.fix_checks_must_be_a", where=where, checks=checks))
    return errs


def _validate_retry_block(raw: object, where: str) -> list[str]:
    """Validate a ``retry:`` block (ADR 0036) via :meth:`RetryPolicy.parse`.

    ``max: 0`` is not an error (disables retry); broken blocks are reported."""
    from .retry import RetryPolicy

    errs: list[str] = []
    RetryPolicy.parse(raw, where, errs)
    return errs


log = logging.getLogger(__name__)
_logged_retry_warnings: set[str] = set()


def _validate_retry_cron(spec: dict, lname: str, ldef: dict) -> list[str]:
    """Cron interval validation (ADR 0036, decision 2) for a loop.

    Check the effective policy (loop ``retry`` replaces the project block) against the
    cron interval: backoff value ≥ interval → error; the whole chain
    longer than the interval → warning (no spec error). Specs are reloaded on
    every scheduler tick and request — each warning is therefore logged only
    once per process. Logged (stderr), not printed: stdout carries the
    protocol of ``fabrikant list --json`` and ``fabrikant mcp``."""
    from .retry_chains import policy_for, validate_retry_cron

    policy = policy_for(spec, lname)
    errs, warns = validate_retry_cron(spec, lname, ldef, policy)
    for w in warns:
        msg = f"{spec.get('name', '?')}: {w}"
        if msg not in _logged_retry_warnings:
            _logged_retry_warnings.add(msg)
            log.warning("[fabrikant] %s", msg)
    return errs


# Step types that honour `github_identity: dev|reviewer` (ADR 0010).
IDENTITY_STEP_TYPES = frozenset({"agent", "shell"})


_logged_identity_warnings: set[str] = set()


def _walk_steps(steps: object, prefix: str) -> Iterator[tuple[str, dict]]:
    """``(location, step)`` for every step, including (nested) ``verify.checks``."""
    if not isinstance(steps, list):
        return
    for i, st in enumerate(steps):
        if isinstance(st, dict):
            where = f"{prefix} {i}"
            yield where, st
            yield from _walk_steps(st.get("checks"), f"{where}: verify-Check")


def _walk_spec_steps(spec: dict) -> Iterator[tuple[str, dict]]:
    """:func:`_walk_steps` over every loop of ``spec``, located as ``loop <name> step <i>``."""
    for lname, ldef in (spec.get("loops") or {}).items():
        yield from _walk_steps(ldef.get("steps") if isinstance(ldef, dict) else None, f"loop {lname} step")


@dataclass(frozen=True)
class _ImageUse:
    """One image name the spec uses: the spec's ``sandbox.image`` (``where`` "") or a step's ``image`` (#163)."""

    name: str
    where: str = ""

    def unconfigured(self, *, error: bool) -> str:
        """The message for a name this environment does not configure: a spec error (sandbox on) or a warning."""
        fields = {"name": self.name, "env_var": sandbox.image_name_env_var(self.name)}
        if self.where and error:
            return _t("specs.step_image_not_configured", where=self.where, **fields)
        if self.where:
            return _t("specs.step_image_unconfigured_warning", where=self.where, **fields)
        if error:
            return _t("specs.sandbox_image_name_not_configured", **fields)
        return _t("specs.sandbox_image_name_unconfigured_warning", **fields)


def _image_uses(spec: dict) -> list[_ImageUse]:
    """Every image name the spec uses: ``sandbox.image``, then each step's ``image`` (#163) with its location."""
    block = spec.get(sandbox.SANDBOX_SPEC_KEY)
    project = block.get("image") if isinstance(block, dict) else None
    uses = [_ImageUse(project.strip())] if isinstance(project, str) and project.strip() else []
    return uses + [
        _ImageUse(name, where) for where, st in _walk_spec_steps(spec) if (name := sandbox.step_image_name(st))
    ]


def _unconfigured_sandbox_images(spec: dict) -> list[_ImageUse]:
    """The image uses of the spec (:func:`_image_uses`) this process's deployment config has no reference for.

    The answer depends on the environment, not on the spec alone: where the spec is validated without the
    deployment's ``FABRIKANT_SANDBOX_IMAGE_<NAME>`` (a developer machine, a target repository's CI) or with
    the sandbox off, the name is unconfigured but harmless; :func:`_validate_spec` makes it an error only
    when the sandbox is on, :func:`identity_warnings` reports it otherwise. A run still fails closed
    (:meth:`fabrikant.sandbox.SandboxOverrides.apply`)."""
    return [use for use in _image_uses(spec) if not sandbox.image_reference_for(use.name)]


def _image_ignored_on_host(st: dict) -> bool:
    """A shell step names an ``image`` but runs on the host (no ``sandboxed: true``), where no image applies."""
    return st.get("type") == "shell" and bool(sandbox.step_image_name(st)) and st.get("sandboxed") is not True


def _image_may_be_ignored_by_legacy_agent(st: dict) -> bool:
    """An agent step names an ``image`` but may run its legacy ``cmd`` on the host: no backend in the step or
    ``FABRIKANT_AGENT_BACKEND`` and no ``connection``. Only a guess at validation time: a default connection
    can still supply the backend, so this is a warning, never an error."""
    return (
        st.get("type") == "agent"
        and bool(sandbox.step_image_name(st))
        and bool(st.get("cmd"))
        and not agent_backend_name(st)
        and not st.get("connection")
    )


def _image_ignored_by_unsandboxed_agent(st: dict) -> bool:
    """An agent step with a backend names an ``image`` while the sandbox is off: it then runs its backend CLI on
    the host, where no image applies (#163). The legacy-``cmd`` case has its own warning
    (:func:`_image_may_be_ignored_by_legacy_agent`)."""
    return (
        st.get("type") == "agent"
        and bool(sandbox.step_image_name(st))
        and not sandbox.sandbox_enabled()
        and not _image_may_be_ignored_by_legacy_agent(st)
    )


def identity_warnings(spec: dict) -> list[str]:
    """Deprecated step-level ``protected`` key (protected branches are a project setting now:
    ``protected_branches``); push branch templates with variables a trigger does not provide
    (:func:`fabrikant.pushtarget.template_warnings`); a ``sandbox.image`` or step ``image`` name this environment
    does not configure while the sandbox is off; a step ``image`` a host execution would ignore
    (:func:`_host_image_warnings`); an agent prompt that checks out a branch without naming
    ``result_branches`` while the sandbox is on (:func:`_result_anchor_warnings`). Warnings only, never
    validation errors.

    The ``github_identity`` token-readable warning is a validation error since 0.3.0
    (see :func:`_validate_step_common`); it is no longer listed here."""
    found: list[str] = []
    for lname, ldef in (spec.get("loops") or {}).items():
        if isinstance(ldef, dict):
            found += pushtarget.template_warnings(lname, ldef, spec)
        steps = ldef.get("steps") if isinstance(ldef, dict) else None
        for where, st in _walk_steps(steps, f"loop {lname} step"):
            if "protected" in st:
                found.append(
                    _t("specs.step_protected_deprecated", where=where, key=branchprotection.PROTECTED_BRANCHES_KEY)
                )
    sandbox_on = sandbox.sandbox_enabled()
    if not sandbox_on:
        found += [use.unconfigured(error=False) for use in _unconfigured_sandbox_images(spec)]
    found += _host_image_warnings(spec)
    if sandbox_on:
        found += _result_anchor_warnings(spec)
    return found


# Prompt text that moves the sandbox's HEAD onto another branch (#595). The command match stays a
# simple regex; arguments are tokenized in one linear pass (no nested quantifiers), because prompts are
# long free text and this runs on every spec load. A text heuristic, so warnings only, never errors.
_GIT_CMD_RE = re.compile(r"\bgit\b", re.IGNORECASE)
_PR_CHECKOUT_RE = re.compile(r"\bgh\s+pr\s+checkout\b", re.IGNORECASE)
_COMMAND_BOUNDARY_CHARS = frozenset("\n;&|`")
_GIT_GLOBAL_SHORT_ARG_OPTS = frozenset({"-C", "-c"})
_GIT_GLOBAL_LONG_ARG_OPTS = frozenset({"--git-dir", "--work-tree", "--namespace", "--super-prefix", "--config-env"})
_NEW_BRANCH_FLAG_CHARS = frozenset({"b", "c"})  # lowercase only: `-B` checks out an existing PR head
_DEFAULT_BASE_TARGETS = frozenset({"{base}", "{branch}", "HEAD", "origin/HEAD"})
_NEGATION_RE = re.compile(
    r"\b(?:do\s+not|don['’]?t|never|avoid|without|not|instead\s+of|rather\s+than)\b",
    re.IGNORECASE,
)
_NEGATION_LOOKBEHIND_CHARS = 40


def _command_tokens(text: str, start: int) -> tuple[list[str], int]:
    """Tokenize one shell command's arguments from ``start`` (shlex-like, linear).

    Stops at the shell separators ``; & |``, a newline or a backtick. Returns the tokens and the end
    index of this command, so the caller can skip ahead instead of rescanning the tail."""
    tokens: list[str] = []
    i = start
    n = len(text)
    while i < n:
        if text[i] in _COMMAND_BOUNDARY_CHARS:
            break
        if text[i].isspace():
            i += 1
            continue
        buf: list[str] = []
        quote = ""
        while i < n:
            c = text[i]
            if c in _COMMAND_BOUNDARY_CHARS:
                break
            if quote:
                if c == quote:
                    quote = ""
                    i += 1
                elif quote == '"' and c == "\\" and i + 1 < n:
                    buf.append(text[i + 1])
                    i += 2
                else:
                    buf.append(c)
                    i += 1
                continue
            if c.isspace():
                break
            if c in "'\"":
                quote = c
                i += 1
                continue
            if c == "\\" and i + 1 < n:
                buf.append(text[i + 1])
                i += 2
                continue
            buf.append(c)
            i += 1
        token = "".join(buf).rstrip(",;:")
        if token.endswith(".") and token not in {".", ".."}:
            token = token[:-1]
        if token:
            tokens.append(token)
    return tokens, i


def _git_subcommand_args(tokens: list[str]) -> tuple[str, list[str]] | None:
    """The ``checkout``/``switch`` subcommand and its args after any git global options."""
    i = 0
    while i < len(tokens):
        token = tokens[i]
        if token in {"checkout", "switch"}:
            return token, tokens[i + 1 :]
        if not token.startswith("-"):
            return None
        if token in _GIT_GLOBAL_SHORT_ARG_OPTS or token in _GIT_GLOBAL_LONG_ARG_OPTS:
            i += 2
        elif token.startswith(("-C", "-c")) or any(token.startswith(f"{opt}=") for opt in _GIT_GLOBAL_LONG_ARG_OPTS):
            i += 1
        else:
            i += 1  # a global flag without a separate argument (`--no-pager`, `-p`, ...)
    return None


def _configured_base_branches(spec: dict) -> set[str]:
    """Checkout targets that count as the configured base (or a detached/remote HEAD), not a result branch."""
    names = set(_DEFAULT_BASE_TARGETS)
    repo = spec.get("repo")
    if isinstance(repo, dict) and isinstance(branch := repo.get("branch"), str) and branch.strip():
        names.add(branch.strip())
    spec_vars = spec.get("vars")
    if isinstance(spec_vars, dict):
        for key in ("base", "branch"):
            value = spec_vars.get(key)
            if isinstance(value, str) and value.strip():
                names.add(value.strip())
    return names


def _is_new_branch_flag(token: str) -> bool:
    """Whether a short flag creates a new branch (`-b` checkout or `-c` switch; combined flags included)."""
    return token.startswith("-") and not token.startswith("--") and bool(_NEW_BRANCH_FLAG_CHARS & set(token[1:]))


def _is_result_branch_target(target: str, base_branches: set[str] | frozenset[str]) -> bool:
    """Whether a checkout target names a result branch, not the base/HEAD or an explicit path restore."""
    if target in {".", ".."} or target.startswith(("./", "../")):
        return False
    candidate = target.removeprefix("origin/")
    return target not in base_branches and candidate not in base_branches


def _is_warnable_checkout(args: list[str], base_branches: set[str] | frozenset[str]) -> bool:
    """Whether git checkout/switch args move HEAD to another branch rather than to the base or a path."""
    tokens = args
    if not tokens or "--" in tokens or any(_is_new_branch_flag(tok) for tok in tokens):
        return False
    target = next((tok for tok in tokens if not tok.startswith("-")), None)
    return target is not None and _is_result_branch_target(target, base_branches)


def _is_negated(text: str, start: int) -> bool:
    """Whether a command match is mentioned in negated prose directly before it (``do NOT git checkout ...``)."""
    prefix = text[max(0, start - _NEGATION_LOOKBEHIND_CHARS) : start].rstrip()
    if prefix.endswith("`"):
        prefix = prefix[:-1]  # opening code delimiter around this command, not a clause boundary
    clause = re.split(r"[`,.;\n]", prefix)[-1]
    return bool(_NEGATION_RE.search(clause))


def _prompt_checks_out_branch(text: str, base_branches: set[str] | frozenset[str] | None = None) -> bool:
    """Whether prompt text contains a non-negated checkout that moves HEAD onto a result branch."""
    if base_branches is None:
        base_branches = _DEFAULT_BASE_TARGETS
    for match in _PR_CHECKOUT_RE.finditer(text):
        if not _is_negated(text, match.start()):
            return True
    skip_until = 0
    for match in _GIT_CMD_RE.finditer(text):
        if match.start() < skip_until:
            continue
        tokens, end = _command_tokens(text, match.end())
        skip_until = end
        if _is_negated(text, match.start()):
            continue
        subcommand = _git_subcommand_args(tokens)
        if (
            subcommand is not None
            and subcommand[0] in {"checkout", "switch"}
            and _is_warnable_checkout(subcommand[1], base_branches)
        ):
            return True
    return False


def _agent_prompt_text(spec: dict, st: dict) -> str:
    """The step's inline prompt, else its prompt file's text (read by the shared agent-step helper); "" when unreadable."""
    if prompt := str(st.get("prompt") or ""):
        return prompt
    raw = st.get("prompt_file")
    if not isinstance(raw, str) or not raw:
        return ""
    _, text = spec_sources.read_prompt_file(raw, spec.get("_path"))
    return text or ""


def _result_anchor_warnings(spec: dict) -> list[str]:
    """Agent steps whose prompt checks out a branch but name no ``result_branches`` (#595).

    The sandbox accepts a result only if it descends from the base (or a named anchor, #581): such a
    step's result is rejected whenever the agent ends on the branch it checked out. A text heuristic,
    so a warning only, never an error."""
    base_branches = _configured_base_branches(spec)
    return [
        _t("specs.result_branches_missing_warning", where=where, key=RESULT_BRANCHES_KEY)
        for where, st in _walk_spec_steps(spec)
        if st.get("type") == "agent"
        and not st.get(RESULT_BRANCHES_KEY)
        and _prompt_checks_out_branch(_agent_prompt_text(spec, st), base_branches)
    ]


def _host_image_warnings(spec: dict) -> list[str]:
    """Steps whose ``image`` would be ignored because they run on the host (#163). With the sandbox on, the shell
    case is a validation error instead (:func:`_validate_step_common`)."""
    found: list[str] = []
    for where, st in _walk_spec_steps(spec):
        if _image_ignored_on_host(st) and not sandbox.sandbox_enabled():
            found.append(_t("specs.step_image_on_host_warning", where=where))
        if _image_may_be_ignored_by_legacy_agent(st):
            found.append(_t("specs.step_image_legacy_agent_warning", where=where, env_var=BACKEND_ENV_VAR))
        if _image_ignored_by_unsandboxed_agent(st):
            found.append(_t("specs.step_image_agent_sandbox_off_warning", where=where))
    return found


def _log_identity_warnings(projects: dict[str, dict]) -> None:
    """Log :func:`identity_warnings` once per process: specs are reloaded on every tick and request.

    Logged (stderr), not printed: stdout carries the protocol of ``fabrikant mcp``."""
    for name, spec in projects.items():
        for warning in identity_warnings(spec):
            msg = f"{name}: {warning}"
            if msg not in _logged_identity_warnings:
                _logged_identity_warnings.add(msg)
                log.warning("[fabrikant] %s", msg)


def _is_flag_of(st: dict, key: str, step_type: str) -> bool:
    """False if the boolean step key ``key`` is set on another step type or is not a boolean."""
    return key not in st or (st.get("type") == step_type and isinstance(st[key], bool))


# Keys of the replaced step-level push gate (ADR proposal 0078: project-level protected_paths/push_identity now).
_STEP_PUSH_GATE_KEYS = ("approval_paths", "push_identity")


# Step types whose executions run in a sandbox image, so they may name one (`image:`, #163).
_IMAGE_STEP_TYPES = frozenset({"shell", "agent"})


def _validate_step_common(st: dict, where: str) -> list[str]:
    """Cross-type step fields: `sandboxed` (shell only, ADR 0054), `result_branches` (agent only, #581) and `github_identity` (ADR 0010).

    Checked for every step, so a key on a step type that ignores it fails validation instead of
    being dropped silently at runtime."""
    errs = []
    if not _is_flag_of(st, "sandboxed", "shell"):
        errs.append(_t("specs.sandboxed_only_for_shell", where=where))
    if not _is_flag_of(st, "fix_checks_sandboxed", "pr_review"):
        errs.append(_t("specs.fix_checks_sandboxed_only_for_pr_review", where=where))
    if not _is_flag_of(st, "comment_only", "pr_review"):
        errs.append(_t("specs.comment_only_only_for_pr_review", where=where))
    # The step-level push gate of an unreleased stage-1 build: refused, so that such a spec does not push unguarded.
    errs += [_t("specs.step_push_gate_replaced", where=where, key=k) for k in _STEP_PUSH_GATE_KEYS if k in st]
    errs += _validate_step_image(st, where)
    if RESULT_BRANCHES_KEY in st and st.get("type") != "agent":
        errs.append(_t("specs.result_branches_only_for_agent", where=where))
    if "allow_agent_token" in st and not isinstance(st["allow_agent_token"], bool):
        errs.append(_t("specs.allow_agent_token_must_be_bool", where=where))
    gid = st.get("github_identity")
    if gid is not None:
        if st.get("type") not in IDENTITY_STEP_TYPES:
            errs.append(_t("specs.github_identity_only_for_step_types", where=where, v2=sorted(IDENTITY_STEP_TYPES)))
        elif gid not in GH_TOKEN_ENV:
            errs.append(_t("specs.github_identity_must_be_one", where=where, v2=sorted(GH_TOKEN_ENV), gid=gid))
        else:
            exposed = st.get("type") == "agent" or (st.get("type") == "shell" and st.get("sandboxed") is True)
            if exposed and not st.get("allow_agent_token"):
                errs.append(_t("specs.github_identity_requires_opt_in", where=where))
    return errs


def _validate_step_image(st: dict, where: str) -> list[str]:
    """A step's ``image`` (#163): a non-empty name, only on shell/agent steps, and (sandbox on) not on a shell step
    that runs on the host, where it would be ignored silently."""
    if STEP_IMAGE_KEY not in st:
        return []
    if st.get("type") not in _IMAGE_STEP_TYPES:
        return [_t("specs.step_image_wrong_step_type", where=where, types=sorted(_IMAGE_STEP_TYPES))]
    if not sandbox.step_image_name(st):
        return [_t("specs.step_image_not_a_name", where=where)]
    if _image_ignored_on_host(st) and sandbox.sandbox_enabled():
        return [_t("specs.step_image_on_host", where=where)]
    return []


def _validate_step_shell(st: dict, where: str, spec: dict) -> list[str]:
    if not st.get("cmd"):
        return [_t("specs.shell_without_cmd", where=where)]
    return []


def _validate_step_http(st: dict, where: str, spec: dict) -> list[str]:
    if not st.get("url"):
        return [_t("specs.http_without_url", where=where)]
    return []


def _validate_step_llm(st: dict, where: str, spec: dict) -> list[str]:
    if not st.get("prompt"):
        return [_t("specs.llm_without_prompt", where=where)]
    return billing.validate(st, where)


def _validate_step_state(st: dict, where: str, spec: dict) -> list[str]:
    errs = []
    if st.get("action") not in ("get", "set", "add"):
        errs.append(_t("specs.state_action_must_be_get", where=where, v2=st.get("action")))
    if not st.get("key"):
        errs.append(_t("specs.state_without_key", where=where))
    return errs


def _validate_step_verify(st: dict, where: str, spec: dict) -> list[str]:
    checks = st.get("checks")
    if not isinstance(checks, list):
        return [_t("specs.verify_needs_checks_as_a", where=where)]
    errs = []
    for j, chk in enumerate(checks):
        cwhere = f"{where}: verify-Check {j}"
        t = chk.get("type") if isinstance(chk, dict) else None
        if t not in step_registry.known_types():
            errs.append(_t("specs.needs_type_in_is", cwhere=cwhere, v2=list(step_registry.known_types()), t=t))
        # extra_context also applies to checks (effective_step, ADR 0008): only for LLM step types.
        if isinstance(chk, dict) and extra_context.KEY in chk:
            errs += extra_context.validate(chk[extra_context.KEY], cwhere, t)
        if isinstance(chk, dict):
            errs += _validate_step_common(chk, cwhere)
            if t == "pr_review":  # nested pr_review needs repo or project github too
                errs += _validate_step_pr_review(chk, cwhere, spec)
            elif t == "verify":  # nested verify: validate its checks recursively
                errs += _validate_step_verify(chk, cwhere, spec)
            elif t == "git":  # nested git: same rules as a top-level git step (detach)
                errs += _validate_step_git(chk, cwhere, spec)
    return errs


def _validate_step_agent(st: dict, where: str, spec: dict) -> list[str]:
    errs = []
    if not (st.get("prompt") or st.get("prompt_file")):
        errs.append(_t("specs.agent_without_prompt_prompt_file", where=where))
    errs += _validate_backend(st, "backend", where, "agent backend")
    errs += billing.validate(st, where)
    if st.get("variant") is not None and not isinstance(st["variant"], str):
        errs.append(_t("specs.agent_variant_must_be_a", where=where, v2=st["variant"]))
    for key in ("tools", "allowed_tools"):  # claude_code: --tools / --allowedTools (copilot: tools)
        val = st.get(key)
        if val is not None and not (
            isinstance(val, str) or (isinstance(val, list) and all(isinstance(v, str) for v in val))
        ):
            errs.append(_t("specs.agent_tool_list_must_be", where=where, key=key, v2=val))
        elif val is not None and not csv_arg(val):
            # Empty would silently mean "no restriction" (no flag passed) — fail closed instead.
            errs.append(_t("specs.agent_tool_list_empty", where=where, key=key))
    if st.get("workdir") is not None and not isinstance(st["workdir"], str):
        errs.append(_t("specs.agent_workdir_must_be_a", where=where))
    if st.get("timeout") is not None:
        try:
            t = int(st["timeout"])
            if t <= 0:
                raise ValueError
        except (TypeError, ValueError):
            errs.append(_t("specs.agent_timeout_must_be_a", where=where))
    return errs


def _validate_step_review(st: dict, where: str, spec: dict) -> list[str]:
    errs = []
    if not st.get("model"):
        errs.append(_t("specs.review_without_model_required_builder", where=where))
    errs += _validate_backend(st, "backend", where, "review backend")
    return errs


# Step types whose `repo` defaults to the project-level `github:`.
REPO_STEP_TYPES = frozenset({"pr", "pr_review", "pr_merge", "issue", "human_gate", "escalation"})


def with_default_repo(spec: dict, step: dict) -> dict:
    """Step with `repo` filled from the project's `github:` when the step has none.

    Recurses into the checks of a `verify` step."""
    if step.get("type") == "verify" and isinstance(step.get("checks"), list):
        checks = [with_default_repo(spec, c) if isinstance(c, dict) else c for c in step["checks"]]
        return {**step, "checks": checks}
    if step.get("type") in REPO_STEP_TYPES and not step.get("repo") and spec.get("github"):
        return {**step, "repo": spec["github"]}
    return step


def _validate_step_alert_route(st: dict, where: str, spec: dict) -> list[str]:
    return alerts.validate_route_step(st, spec, where)


def _validate_step_pr_review(st: dict, where: str, spec: dict) -> list[str]:
    errs = []
    if not (st.get("repo") or spec.get("github")):
        errs.append(_t("specs.pr_review_without_repo_owner", where=where))
    if not st.get("model"):
        errs.append(_t("specs.pr_review_without_model_required", where=where))
    errs += _validate_backend(st, "backend", where, "pr_review backend")
    errs += _validate_backend(st, "fix_backend", where, "pr_review fix_backend")
    # max_rounds 0 = review-only (no fix rounds); max_findings >= 1 (ADR 0039).
    errs += _validate_int_field(st, "max_rounds", where, 0)
    errs += _validate_int_field(st, "max_findings", where, 1)
    errs += _validate_pr_review_fix(st, where)
    # Untrusted agent text: only these logins keep their `@mention` in the posted review.
    errs += _validate_pr_review_mentions(st, where)
    return errs


def _validate_step_pr_merge(st: dict, where: str, spec: dict) -> list[str]:
    # update_branch_checks_timeout: seconds, 0 = merge the updated head without waiting for its checks.
    return _validate_int_field(st, UPDATE_CHECKS_TIMEOUT_KEY, where, 0)


def _validate_step_git(st: dict, where: str, spec: dict) -> list[str]:
    if not st.get("detach"):
        return []
    errs = [] if st.get("branch") else [_t("specs.git_detach_needs_branch", where=where)]
    if st.get("commit") or st.get("push"):
        errs.append(_t("specs.git_detach_no_commit_push", where=where))
    if st.get("track") is False:  # detach reads the branch on origin; track: false means "not from origin"
        errs.append(_t("specs.git_detach_needs_track", where=where))
    return errs


# Step type → validation helper (error list). New step types attach
# an entry + helper here — `_validate_spec` itself does not grow any further.
# `spec` is the whole project def (for step types that need context,
# e.g. `alert_route` checks the route chain across all loops).
_STEP_VALIDATORS: dict[str, Callable[[dict, str, dict], list[str]]] = {
    "shell": _validate_step_shell,
    "git": _validate_step_git,
    "http": _validate_step_http,
    "llm": _validate_step_llm,
    "state": _validate_step_state,
    "verify": _validate_step_verify,
    "agent": _validate_step_agent,
    "review": _validate_step_review,
    "pr_review": _validate_step_pr_review,
    "pr_merge": _validate_step_pr_merge,
    alerts.STEP_TYPE: _validate_step_alert_route,
}


def _validate_step_type(stype: object, where: str) -> list[str]:
    """The step type must be built in or a registered plugin (ADR 0069); the schema only checks `string`."""
    if not isinstance(stype, str) or stype in step_registry.known_types():
        return []
    return [_t("specs.needs_type_in_is", cwhere=where, v2=list(step_registry.known_types()), t=stype)]


def _validate_plugin_step(st: dict, where: str) -> list[str]:
    """Validate a plugin step against the JSON-schema fragment its plugin registered (if any)."""
    stype = st.get("type")
    plugin = step_registry.get_step(stype) if isinstance(stype, str) else None
    if plugin is None or plugin.schema is None:
        return []
    validator = Draft202012Validator(plugin.schema)
    return [
        f"{where}: {'/'.join(str(p) for p in e.absolute_path) or '<step>'}: {e.message}"
        for e in sorted(validator.iter_errors(st), key=lambda e: list(e.absolute_path))
    ]


def _validate_push_policy(spec: dict, *, check_root: bool) -> list[str]:
    """`protected_paths` / `push_identity` (ADR proposal 0078, decision 8); the origin of the project root picks the
    code host whose capability a `decide` rule needs, when `hosting:` does not name it."""
    if spec.get(pushpolicy.PROTECTED_PATHS_KEY) is None and spec.get(pushpolicy.PUSH_IDENTITY_KEY) is None:
        return []
    root = spec.get("root")
    remote = origin_url(Path(root)) if check_root and isinstance(root, str) and Path(root).is_dir() else ""
    return pushpolicy.validate(spec, remote=remote or None)


def _validate_spec(spec: dict, *, check_root: bool = True) -> None:
    errs = []
    # Structural schema (issue #131): types/enums/required fields from
    # src/fabrikant/fabrikant-spec.schema.json; semantic checks follow below.
    errs += specschema.validate_spec(spec)
    # Lock key "project::loop" (ADR 0020) stays unique only if the separator is absent from names.

    for what, value in [("name", spec.get("name"))] + [("loop", ln) for ln in (spec.get("loops") or {})]:
        if isinstance(value, str) and LOCK_KEY_SEP in value:
            errs.append(_t("specs.must_not_contain_lock_key", what=what, value=value, v3=LOCK_KEY_SEP))
    if not spec.get("root") or (check_root and not Path(spec["root"]).is_dir()):
        errs.append(_t("specs.root_missing_or_does_not", v1=spec.get("root")))
    gef = spec.get(SPEC_ENV_FILE_KEY)
    # The schema checks the type (string); only the empty/absolute check here, so errors are not reported twice.
    if isinstance(gef, str) and not gef.strip():
        errs.append(_t("specs.must_be_a_path_string", v1=SPEC_ENV_FILE_KEY, gef=gef))
    elif isinstance(gef, str) and not Path(os.path.expandvars(gef)).expanduser().is_absolute():
        errs.append(_t("specs.must_be_an_absolute_path", v1=SPEC_ENV_FILE_KEY, gef=gef))
    hosting_name = spec.get(HOSTING_KEY)
    # The schema type-checks non-strings; only here: a string must be a registered provider.
    if isinstance(hosting_name, str) and hosting_name.strip().lower() not in registered_providers():
        errs.append(
            _t("specs.must_be_registered_provider", v1=HOSTING_KEY, v2=registered_providers(), name=hosting_name)
        )
    if extra_context.KEY in spec:
        errs += extra_context.validate(spec[extra_context.KEY], "projekt", allow_false=False)
    errs += _validate_push_policy(spec, check_root=check_root)
    errs += branchprotection.validate(spec)
    mp = spec.get("max_parallel")
    if mp is not None and (isinstance(mp, bool) or not isinstance(mp, int) or mp < 1):
        errs.append(_t("specs.max_parallel_must_be_int", mp=mp))
    # `sandbox.image` and a step's `image` name an operator-configured image (#163, ADR 0054 amendment): with
    # the sandbox on, an unconfigured name is a spec error; with it off the image is never used, so only a warning
    # (identity_warnings).
    if sandbox.sandbox_enabled():
        errs += [use.unconfigured(error=True) for use in _unconfigured_sandbox_images(spec)]
    if spec.get("retry") is not None:
        errs += _validate_retry_block(spec["retry"], "retry")
    loops = spec.get("loops")
    if not isinstance(loops, dict) or not loops:
        errs.append(_t("specs.loops_at_least_one_loop"))
    else:
        for lname, ldef in loops.items():
            if not isinstance(ldef, dict):
                errs.append(_t("specs.loop_mapping_expected", lname=lname))
                continue
            steps = ldef.get("steps")
            if not isinstance(steps, list) or not steps:
                errs.append(_t("specs.loop_steps_missing", lname=lname))
                continue
            for ti, trig in enumerate(ldef.get("triggers") or []):
                if isinstance(trig, dict) and trig.get("type") == "on_webhook":
                    errs += webhook.validate_trigger(trig, f"loop {lname} trigger {ti}")
            for i, trig in enumerate(ldef.get("triggers") or []):
                if not isinstance(trig, dict):
                    errs.append(_t("specs.loop_trigger_mapping_expected", lname=lname, i=i))
                    continue
                errs.extend(_validate_trigger(lname, i, trig, spec))
            errs += _validate_worktree(lname, ldef, steps)
            errs += _validate_lane(lname, ldef, steps)
            errs += pushtarget.validate_loop(lname, ldef)  # a run pushes to one branch (ADR proposal 0078)
            if "retry" in ldef:
                errs += _validate_retry_block(ldef["retry"], f"loop {lname}.retry")
            group = ldef.get("exclusive_group")
            # The schema checks the type (string); only the empty check here, so errors are not reported twice.
            if isinstance(group, str) and not group.strip():
                errs.append(_t("specs.loop_exclusive_group_must_be", lname=lname, group=group))
            errs += _validate_retry_cron(spec, lname, ldef)
            for i, st in enumerate(steps):
                if isinstance(st, dict):
                    where = f"loop {lname} step {i}"
                    errs += _validate_approval_when(st, where)
                    if extra_context.KEY in st:
                        errs += extra_context.validate(st[extra_context.KEY], where, st.get("type"))
                    if "approval_reason" in st and not isinstance(st["approval_reason"], str):
                        errs.append(_t("specs.approval_reason_must_be_a", where=where))
                    if "failure_kind" in st:
                        errs += _validate_failure_kind(st, where)
                    if "done_marker" in st:
                        errs += _validate_done_marker(st, where)
                    stype = st.get("type")
                    errs += _validate_step_type(stype, where)
                    errs += _validate_step_common(st, where)
                    validator = _STEP_VALIDATORS.get(stype) if isinstance(stype, str) else None
                    if validator is not None:
                        errs += validator(st, where, spec)
                    errs += _validate_plugin_step(st, where)
    # Spec snapshot (ADR 0075 stage 2): a referenced file that cannot be part of the run's snapshot
    # (missing prompt, outside the spec directory, symlink, oversized…) refuses the spec at load time
    # instead of failing as "No such file" in a pod that never had the server's spec directory.
    errs += spec_snapshot.load_snapshot_errors(spec)
    if errs:
        raise ValueError(_t("specs.spec_invalid") + "\n  ".join(errs))


def _as_number(value: object) -> float:
    """Number or number string (from `vars`) as float; bool/other → NaN."""
    if isinstance(value, bool):
        return math.nan
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return math.nan


def _validate_poll(value: object, where: str) -> list[str]:
    """Optional `poll` interval: finite number >= 0 (also as a number string from `vars`), no bool.

    The scheduler computes with `float(poll)`; invalid values would otherwise only show up in the
    tick as ValueError or let a NaN interval never/always fire."""
    if value is None:
        return []
    seconds = _as_number(value)
    if not math.isfinite(seconds) or seconds < 0:
        return [_t("specs.poll_must_be_a_finite", where=where, value=value)]
    return []


def _validate_positive_int(trig: dict, key: str, where: str) -> list[str]:
    """Optional trigger field `key`: integer >= 1 (also as a number string from `vars`), no bool."""
    value = trig.get(key)
    if value is None:
        return []
    number = _as_number(value)
    if not math.isfinite(number) or number < 1 or not number.is_integer():
        return [_t("specs.must_be_an_integer_1", where=where, key=key, value=value)]
    return []


def _validate_trigger(lname: str, i: int, trig: dict, spec: dict) -> list[str]:
    """Validates a trigger def; returns a list of error messages.

    `on_issue`/`on_pr` need a repo (trigger or spec level) — without a
    repo the trigger would silently never fire (config error instead of silent no-op).
    """
    errs = []
    ttype = trig.get("type")
    if ttype not in config.TRIGGER_TYPES:
        return errs  # unknown type: reported by the schema (enum), no duplicate here

    if ttype == "on_slack":
        errs += slack.validate_trigger(trig, f"loop {lname} trigger {i}")
        for key in ("max_pages", "max_alert_chars"):
            errs += _validate_positive_int(trig, key, f"loop {lname} trigger {i}")
    if ttype in config.POLL_TRIGGER_TYPES:
        errs += _validate_poll(trig.get("poll"), f"loop {lname} trigger {i}")
    if ttype in ("on_issue", "on_pr") and not (trig.get("repo") or spec.get("github")):
        errs.append(_t("specs.loop_trigger_without_repo_trigger", lname=lname, i=i, ttype=ttype))
    if ttype == alerts.TRIGGER_TYPE:
        errs += alerts.validate_trigger(trig, f"loop {lname} trigger {i}")
    if trig.get("skip_blocked") and not (ttype == "on_issue" and trig.get("reconcile")):
        # Event mode fires each issue only once — a blocked issue would be
        # lost instead of starting after the blocker is closed (ADR 0031).
        errs.append(_t("specs.loop_trigger_skip_blocked_only", lname=lname, i=i))
    exclude = trig.get("exclude_labels")
    if exclude is not None and (
        ttype not in ("on_issue", "on_pr")
        or not isinstance(exclude, list)
        or not all(isinstance(x, str) and x for x in exclude)
    ):
        errs.append(_t("specs.loop_trigger_exclude_labels", lname=lname, i=i, exclude=exclude))
    on_start = trig.get("on_start")
    if on_start is not None and (ttype != "cron" or not isinstance(on_start, bool)):
        errs.append(_t("specs.loop_trigger_on_start_only", lname=lname, i=i, on_start=on_start))
    forks = trig.get("forks")
    if forks is not None and (ttype != "on_pr" or not isinstance(forks, bool)):
        errs.append(_t("specs.loop_trigger_forks_only", lname=lname, i=i, forks=forks))
    if ttype == "on_pr":
        states = trig.get("states")
        if states is not None and (
            not isinstance(states, list) or not states or any(s not in config.PR_STATES for s in states)
        ):
            errs.append(
                _t("specs.loop_trigger_on_pr_states", lname=lname, i=i, v3=list(config.PR_STATES), states=states)
            )
        rec = trig.get("reconcile")
        if rec is not None and not isinstance(rec, bool) and rec not in config.RECONCILE_MODES:
            errs.append(
                _t("specs.loop_trigger_on_pr_reconcile", lname=lname, i=i, v3=list(config.RECONCILE_MODES), rec=rec)
            )
    return errs


def collect_projects(files: list[Path] | None = None, *, check_root: bool = True) -> tuple[dict[str, dict], list[str]]:
    """Specs of all sources (spec_sources.spec_files) + name conflicts.

    On equal names the source with the higher priority wins; every shadowed
    spec produces a conflict message (``fabrikant validate`` then fails).
    ``files`` replaces the sources (e.g. CI: only the specs in the repo); ``check_root`` like
    :func:`load_spec`.
    """
    projects: dict[str, dict] = {}
    conflicts: list[str] = []
    for f in spec_sources.spec_files() if files is None else files:
        try:
            spec = load_spec(f, check_root=check_root)
        except Exception as e:
            spec = {"name": spec_sources.default_name(f), "_error": str(e)}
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
    return str(name) if name else spec_sources.default_name(path)


def load_project(name: str) -> dict | None:
    """Load a single project (like ``load_projects().get(name)``) without loading every other spec.

    The first source file declaring ``name`` wins (same priority as :func:`collect_projects`); a broken
    spec is returned marked with ``_error``; unknown → ``None``."""
    for f in spec_sources.spec_files():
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


def load_projects() -> dict[str, dict]:
    """Loads all specs; broken specs are marked with _error.

    Branch overrides (in the store, ADR 0004) are laid over them
    at the end, so server/engine/CLI see the branch chosen at runtime.
    """
    projects = collect_projects()[0]
    _log_identity_warnings(projects)
    return branches.apply_overrides(projects)
