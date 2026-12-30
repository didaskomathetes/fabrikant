"""Run setup and context construction for the run engine (extracted from ``engine``).

Loading or creating the run record (including resume and spec snapshots), building the
variable context (worktree, restored variables, spec env, trigger variables) and the
metadata bundle a run executes with. Patching through :mod:`fabrikant.engine` reaches
these helpers' engine-level collaborators via the lazy engine lookup. Names this module imports itself
(``WorktreeLease``, ``run_worktree_path``, ``wait_for_lease_release``, …) are not forwarded: patch them here.
"""

from __future__ import annotations

import contextlib
import hashlib
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import (
    agent_state,
    checkpoint,
    config,
    connections,
    retry_chains,
    sandbox,
)
from .context import (
    NOTE_ORIGIN_FIELD,
    NOTE_ORIGIN_MCP,
    NOTE_RESERVED_VARS,
    NOTE_UNTRUSTED_CTX,
    PROJECT_ROOT_VAR,
    _cap,
    note_origin_for,
    note_origin_for_record,
)
from .decisions import step_run
from .decisions.runlink import DECISION_VAR_PREFIX
from .failures import Failure, SetupError
from .gitops import WorktreeLease, lease_path, run_worktree_path, wait_for_lease_release
from .i18n import t as _t
from .observability import Level
from .runmodel import RunStatus, StepStatus
from .runrequest import QUEUED_OPERATOR_NOTE_KEY
from .runstore import RunStoreError
from .secrets import _runtime_secrets
from .sessionlog import SessionLog
from .spec_env import missing_env_message, missing_env_references, run_env_names
from .steprecords import effective_status
from .steps.pr_review import PENDING_FIX_CTX


def _eng() -> Any:
    """The engine module, resolved lazily (it imports this module; tests patch ``engine.*``)."""
    from . import engine

    return engine


def _persist_vars(record: dict, ctx: dict) -> None:
    """Persist run variables into the record (`record['vars']`).

    Resume is stateless: after an approval pause the in-memory ctx is gone,
    the record is the ONLY source for {variables} ({issue_number}, {label},
    LLM outputs, …). Only JSON-serializable values land in the record; `log`
    (SessionLog) thereby drops out. `last_agent_output` is capped so
    the record stays small (only consumer: review step)."""
    from .runs import CLAIM_KEY_VAR

    claim_key = (record.get("vars") or {}).get(CLAIM_KEY_VAR)
    record["vars"] = {
        k: (_cap(str(v)) if k == "last_agent_output" else v)
        for k, v in ctx.items()
        # `checkpoint*` are engine-only (a recovered checkpoint): a stale value in the record
        # must not override a later git step's start point on resume.
        if isinstance(v, (str, int, float, bool)) and k not in checkpoint.ENGINE_ONLY_VARS and k != NOTE_UNTRUSTED_CTX
    }
    if claim_key is not None:
        record["vars"][CLAIM_KEY_VAR] = claim_key


@dataclass(frozen=True, slots=True)
class RunStart:
    """The values a caller gives to start a run; defaults match :func:`run_loop`."""

    project_name: str
    loop_name: str
    trigger: str = "manual"
    note: str = ""
    resume_id: str | None = None
    initial_vars: dict[str, Any] | None = None
    run_id: str | None = None
    held_scope: str | None = None
    actor: str | None = None
    attempt: int = 0
    retry_of: str = ""
    chain_key: str = ""
    replay_of: str = ""
    lease_token: str = field(default="", repr=False)
    record_claimed: bool = False
    claim_held: bool = False
    nested_under: str = ""
    operator_note: str | None = None
    note_origin: str = ""


@dataclass
class _Run:
    """Runtime bundle of a run_loop call (record, log, emit, paths)."""

    spec: dict
    project: str
    trigger: str
    run_id: str
    run_dir: Path
    record: dict
    log: SessionLog
    emit: Callable[..., None]  # (message, level=Level.INFO): warnings/errors reach the alert tail
    ctx: dict = field(default_factory=dict)
    worktree: bool = True  # False: scratch workdir instead of run worktree (ADR 0020)
    base: Path | None = None  # workdir of the run, once created
    state_snapshot: dict = field(default_factory=dict)  # agent state snapshot at start (ADR 0028)
    aborted_by: int | None = None  # Index of the step that aborted the run (ADR 0035)
    abort_failure: Failure | None = None  # Class of a run abort outside the steps
    lease: WorktreeLease | None = None  # heartbeat of the worktree lease while the run is alive (ADR 0028)
    checkpoints: bool = False  # durable checkpoints (ADR 0082): a repo worktree run of a loop that produces changes
    checkpoint_source: checkpoint.Checkpoint | None = None  # the recovered checkpoint, until this run's replaces it
    agent_sessions: list[str] = field(default_factory=list)  # agent session ids across a pause (ADR 0075, #141)
    restored_checkpoints: dict[str, str] = field(default_factory=dict)  # checkpoint ctx vars restored on resume
    # Record-slot offset on a legacy resume whose paused step was anchored at another loop index (#67):
    # loop step k (0-based) reads/writes record["steps"][k + step_offset].
    step_offset: int = 0


def _persist(project: str, run_id: str, record: dict) -> None:
    """Write the run record of a running run via the store (checkpoint, pause, end).

    Precondition: on-disk status ``running`` (compare-and-set) and allowed transition per
    ``RUN_TRANSITIONS``. If a reaper/stale check has meanwhile ended the run, the
    store raises :class:`PreconditionError` — the engine does not overwrite its result."""
    _eng().STORE.write(project, run_id, record, expect=RunStatus.RUNNING)


def _caller_var_allowed(key: str) -> bool:
    """Whether a caller-supplied start variable may enter the record/context."""
    return (
        not key.startswith(DECISION_VAR_PREFIX)
        and key not in checkpoint.ENGINE_ONLY_VARS
        and key != PENDING_FIX_CTX
        and key != connections.BUILDER_CONNECTION_VAR
        and key != QUEUED_OPERATOR_NOTE_KEY
        and key != PROJECT_ROOT_VAR
        and key not in NOTE_RESERVED_VARS
    )


def _caller_vars(initial_vars: dict | None) -> dict:
    """Stringified start variables that callers are allowed to set."""
    if not initial_vars:
        return {}
    return {k: str(v) for k, v in initial_vars.items() if _caller_var_allowed(k)}


def _spec_hash(spec: dict) -> str:
    """Short hash of the spec file content (empty if unreadable)."""
    spec_hash = ""
    with contextlib.suppress(Exception):
        spec_hash = hashlib.sha256(Path(spec["_path"]).read_bytes()).hexdigest()[:12]
    return spec_hash


def _previous_cancel_fields(project_name: str, run_id: str) -> dict:
    """Cancel request audit fields of an earlier queued record for the same run id."""
    with contextlib.suppress(RunStoreError):
        previous = _eng().STORE.get_record(run_id, project_name)
        if previous and previous.get("cancel_requested_at"):
            fields = {"cancel_requested_at": previous["cancel_requested_at"]}
            for key in ("cancel_requested_by", "cancel_requested_note"):
                if previous.get(key):
                    fields[key] = previous[key]
            return fields
    return {}


def _new_record(spec: dict, loop: dict, start: RunStart, run_id: str) -> dict:
    """Build the record of a fresh run, including start variables and carried-over cancel fields."""
    run_sandbox = sandbox.SandboxEnvironment.for_loop_or_none(spec, loop)
    record: dict[str, Any] = {
        "id": run_id,
        "project": start.project_name,
        "loop": start.loop_name,
        "trigger": start.trigger,
        "note": start.note,
        NOTE_ORIGIN_FIELD: note_origin_for(start.trigger, start.actor, start.note_origin),
        "spec_hash": _spec_hash(spec),
        "started": config.utcnow().isoformat(),
        "status": "running",
        "steps": [],
        "started_by": start.actor,
        "approved_by": None,
        "rejected_by": None,
        "attempt": start.attempt,
        "retry_of": start.retry_of,
        "replay_of": start.replay_of,
        "trigger_key": start.chain_key or retry_chains.trigger_key(spec, start.loop_name, start.trigger) or "",
    }
    if run_sandbox is not None:
        record["sandbox"] = run_sandbox.to_dict()
    # Provenance of the run's measurements/history/golden baseline: the resolved base sandbox image reference as it
    # was at run start (digest-pinned when the deployment mapping is); "" when the sandbox is off (or unknown).
    # Per-step `image:` overrides are recorded in record["sandbox"]["step_images"].
    record["sandbox_image"] = run_sandbox.image if run_sandbox is not None and run_sandbox.enabled else ""
    record.update(_previous_cancel_fields(start.project_name, run_id))
    if start.initial_vars:
        # The start variables are part of the record from the start (not only at the first
        # persist): a run that dies before it ends — a pod death — still carries its issue
        # number, which is what the durable checkpoint (:mod:`fabrikant.checkpoint`) matches
        # a retried run against.
        record["vars"] = _caller_vars(start.initial_vars)
    return record


def _resume_record(
    spec: dict, loop: dict, start: RunStart, *, restored_snapshot: bool = False
) -> tuple[dict, int, RunStatus]:
    """Load a ``needs_approval`` record for continuation; returns ``(record, start_i, expected_status)``.

    ``restored_snapshot``: the loop comes from the run's stored spec snapshot, so its step indices
    still match the record and duplicate step names need no name anchor."""
    project_name = start.project_name
    resume_id = start.resume_id
    assert resume_id is not None  # nosec B101 # internal invariant, not input validation
    record = _eng().get_run(resume_id, project_name)
    if not record:
        raise RuntimeError(_t("engine.resume_run_not_found", resume_id=resume_id))
    expected_status = RunStatus.NEEDS_APPROVAL
    if start.record_claimed and record["status"] == RunStatus.RUNNING.value:
        # Dispatcher handoff: it already moved the approved resume to `running` and holds the lease.
        expected_status = RunStatus.RUNNING
    elif record["status"] != "needs_approval":
        raise RuntimeError(_t("engine.resume_run_is_not_needs", v1=record["id"], v2=record["status"]))
    record.setdefault("started_by", None)
    record.setdefault("approved_by", None)
    record.setdefault("rejected_by", None)
    record[NOTE_ORIGIN_FIELD] = note_origin_for_record(record)
    record["status"] = "running"
    record["resumed"] = True
    # The queued-approval marker belonged to this resume only; `approved_by` stays as audit.
    record.pop("approval_queued", None)
    start_i = _eng()._resume_point(record["steps"])
    if record.get("waiting_step") == step_run.TIER_STEP:
        start_i = len(loop["steps"])  # synthetic tier gate: skip all real steps
    elif not restored_snapshot:
        start_i = _anchor_resume_index(loop, record, start_i, start.loop_name, spec)
    return record, start_i, expected_status


def _write_initial_record(
    project_name: str,
    run_id: str,
    record: dict,
    *,
    resume: bool,
    expected_status: RunStatus,
    record_claimed: bool,
    spec_snapshot: dict | None,
) -> None:
    """Write a fresh/resumed record with the compare-and-set matching its origin."""
    store = _eng().STORE
    if resume:
        store.write(project_name, run_id, record, expect=expected_status)
    elif record_claimed:
        # Dispatcher handoff: it acquired the run lease and claimed the queued record
        # (`queued → running`); this process runs under that lease and completes the record.
        store.write(project_name, run_id, record, expect=RunStatus.RUNNING, spec_snapshot=spec_snapshot)
    else:
        store.write(
            project_name, run_id, record, allow_missing=True, expect=RunStatus.QUEUED, spec_snapshot=spec_snapshot
        )


def _init_record(
    spec: dict,
    loop: dict,
    start: RunStart,
    run_dir,
    *,
    spec_snapshot: dict | None = None,
    restored_snapshot: bool = False,
) -> tuple[dict, str, int]:
    """Load the record (resume) or create a new one; returns (record, run_id, start_i).

    ``start.record_claimed``: the dispatcher already moved the queued record to ``running`` (and
    either handed its run lease to this process via the request's lease token or marked the
    request as claimed for a remote orchestrator), so the fresh record write is expected to
    replace exactly that claimed ``running`` record.

    ``start.attempt``/``start.retry_of``/``trigger_key`` (ADR 0036) are set only on new
    records; a resume already carries the values of the original run.
    ``trigger_key`` is the canonical chain key: for retry attempts the key of
    the claiming chain (``start.chain_key``), otherwise computed from the trigger string
    — the run end books the chain via the record field, not via the (meanwhile
    changed) spec.
    ``start.replay_of`` (ADR 0061) links a replay run to the original.
    ``spec_snapshot`` (a fresh run's per-run snapshot, ADR 0075 stage 2) is written with the new
    record in the same store transaction, so the run never exists as ``running`` without it."""
    if start.resume_id:
        record, start_i, expected_status = _resume_record(spec, loop, start, restored_snapshot=restored_snapshot)
        run_id = record["id"]
    else:
        run_id = start.run_id or config.new_run_id(start.loop_name)
        record = _new_record(spec, loop, start, run_id)
        start_i = 0
        expected_status = RunStatus.NEEDS_APPROVAL
    _write_initial_record(
        start.project_name,
        run_id,
        record,
        resume=bool(start.resume_id),
        expected_status=expected_status,
        record_claimed=start.record_claimed,
        spec_snapshot=spec_snapshot,
    )
    return record, run_id, start_i


def _resume_point(steps: list[dict]) -> int:
    """Index of the step a ``needs_approval`` run paused at: the one recorded ``waiting``.

    The steps before it ran (passed, or failed with ``gate: false``) and are not executed again. A record
    without a ``waiting`` step (written before the pause recorded one) resumes at its first step that did not
    pass, as before."""
    for i, s in enumerate(steps):
        if s.get("status") == StepStatus.WAITING:
            return i
    return next((i for i, s in enumerate(steps) if effective_status(s) != StepStatus.PASS), 0)


def _paused_step_name(record: dict, fallback_i: int) -> str:
    """Name of the step a paused record waited at, or ``""`` for a record written before it recorded one."""
    name = record.get("waiting_step")
    if name:
        return str(name)
    steps = record.get("steps") or []
    if 0 <= fallback_i < len(steps) and steps[fallback_i].get("status") == StepStatus.WAITING:
        return str(steps[fallback_i].get("name") or "")
    return ""


def _anchor_resume_index(loop: dict, record: dict, fallback_i: int, loop_name: str, spec: dict | None = None) -> int:
    """Zero-based index of the paused step in the loop's current steps, matched by name.

    A legacy record (no spec snapshot) resumes against the current spec: an index could skip later
    steps after an earlier step was removed (issue #67). If the spec is unchanged the recorded index
    stays valid. Otherwise only explicit step names are anchors: a positional ``step-N`` name would
    match a different unnamed step after a removal. A missing or ambiguous name fails clearly instead
    of guessing. Records without a paused-step name keep the old index fallback."""
    if spec is not None and record.get("spec_hash") and record["spec_hash"] == _spec_hash(spec):
        return fallback_i
    name = _paused_step_name(record, fallback_i)
    if not name:
        return fallback_i
    steps = loop.get("steps") or []
    matches = [i for i, step in enumerate(steps) if step.get("name") == name]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise SetupError(_t("engine.resume_step_removed", step=name, loop=loop_name))
    raise SetupError(_t("engine.resume_step_ambiguous", step=name, loop=loop_name))


class _PauseTransitionPending(Exception):
    """A resume met an in-process pause transition still holding the worktree lease (#709)."""


def _wait_for_pause_transition(rn: _Run, worktree_path: Path, *, resume: bool) -> None:
    """Wait for an in-process pause transition to release ``worktree_path`` before a resume restores it (#709).

    The pause writes ``needs_approval`` before releasing the branch and its worktree lease; a resume in the same
    process must wait until that transition ended. The wait is bounded by ``config.WORKTREE_LEASE_TIMEOUT_S``.
    On timeout the resume is deferred: emit a warning naming the run and raise :class:`_PauseTransitionPending`,
    so the run returns to its gate with its worktree and pause artifacts kept for another try."""
    if not resume:
        return
    timeout = config.WORKTREE_LEASE_TIMEOUT_S
    if wait_for_lease_release(worktree_path, timeout=timeout):
        return
    message = _t(
        "engine.worktree_lease_wait_timeout",
        run_id=rn.run_id,
        lease=lease_path(worktree_path),
        timeout=f"{timeout:g}",
    )
    rn.emit(message, Level.WARNING)
    raise _PauseTransitionPending(message)


def _prepare_worktree_dir(rn: _Run, loop_name: str, resume: bool, initial_vars: dict | None) -> tuple[Path, Any]:
    """Create/pick up the run worktree, lease it when the spec has a repo, and recover a checkpoint."""
    spec = rn.spec
    if spec.get("repo"):
        # Lease before the worktree: a foreign cleanup never sees it without a lease (ADR 0028)
        worktree_path = run_worktree_path(rn.project, rn.run_id)
        _eng()._wait_for_pause_transition(rn, worktree_path, resume=resume)
        rn.lease = WorktreeLease(worktree_path)
        rn.lease.start()
    base = _eng().ensure_worktree(spec, rn.run_id)
    rn.base = base
    recovered = None
    if spec.get("repo"):
        eng = _eng()
        rn.checkpoints = eng._produces_changes(spec, loop_name)
        # Durable checkpoint: a fresh run for an issue a failed run already worked on
        # starts from that run's archived worktree state, not from scratch. Never on
        # resume: the existing worktree (pre-approval work) stays untouched.
        if not resume:
            recovered = eng._recover_checkpoint(rn, loop_name, initial_vars)
            if recovered is not None:
                eng._save_checkpoint(rn)  # this run holds the recovered work now; the source's is deleted
    return base, recovered


def _prepare_scratch_dir(rn: _Run) -> Path:
    """Create the scratch workdir (no worktree, ADR 0020), cleaning up an earlier one for this run id."""
    base = config.SCRATCH_DIR / rn.run_id
    if base.exists():
        cleanup_error = _eng()._cleanup_scratch(rn.run_id, rn.emit)
        if cleanup_error:
            rn.record["scratch_cleanup_error"] = cleanup_error
            rn.log.event("warning", data={"message": cleanup_error})
    base.mkdir(parents=True, exist_ok=True)
    return base


def _prepare_base_dir(rn: _Run, loop_name: str, resume: bool, initial_vars: dict | None) -> Any:
    """Prepare the run's workdir, restore pause artifacts and seed the agent state; returns any recovery."""
    spec = rn.spec
    recovered: checkpoint.Recovery | None = None
    if rn.worktree:
        base, recovered = _prepare_worktree_dir(rn, loop_name, resume, initial_vars)
    else:
        base = _prepare_scratch_dir(rn)
    rn.base = base
    if resume:
        # A paused run's worktree (or scratch workdir) is restored before continuing after the gate (ADR 0075).
        _eng()._restore_pause_artifacts(rn)
    if rn.worktree and spec.get("repo"):
        rn.state_snapshot = agent_state.seed(rn.project, base)
    return recovered


def _resume_vars(rn: _Run) -> dict:
    """Run variables from the record as resume base (stateless — the pre-pause memory is gone).

    ``checkpoint*`` are engine-only (a recovered checkpoint): never from the record — a stale
    value must not override a later git step's start point."""
    return {
        k: str(v)
        for k, v in (rn.record.get("vars") or {}).items()
        if k not in checkpoint.ENGINE_ONLY_VARS and k != PROJECT_ROOT_VAR and k not in NOTE_RESERVED_VARS
    }


def _base_ctx(rn: _Run, loop_name: str, note: str, base: Path) -> dict:
    """The engine-provided context keys (paths, loop, trigger, log)."""
    spec = rn.spec
    return {
        "project": rn.project,
        PROJECT_ROOT_VAR: str(spec["root"]),
        "spec_path": spec.get("_path", ""),  # Base for spec-relative paths (prompt_file, ADR 0047)
        "workdir": str(base),
        "loop": loop_name,
        "trigger": rn.trigger,
        "note": note,
        "run_id": rn.run_id,
        # Installation home. An installed wheel has no helper scripts here (see `fabrikant_scripts`).
        "fabrikant_home": str(config.FABRIKANT_HOME),
        # Helper scripts shipped with this version (e.g. pr-status.py, lint.sh): specs and prompts of
        # other projects call them from their own worktree, in a checkout as well as with an installed wheel.
        "fabrikant_scripts": str(config.shipped_scripts_dir()),
        # Interpreter of this server process: packaged Python helpers import `fabrikant`, which `python3`
        # on PATH often cannot (uv tool install, systemd `.venv/bin/fabrikant serve`).
        "fabrikant_python": sys.executable,
        "log": rn.log,
    }


def _spec_env_vars(spec: dict) -> dict:
    """The spec's static env vars (stringified) and register their values for masking."""
    env = spec.get("env") or {}
    for v in env.values():  # Register spec env values for masking
        sv = str(v).strip()
        if sv and len(sv) >= 8 and sv not in _runtime_secrets:
            _runtime_secrets.append(sv)
    return {k: str(v) for k, v in env.items()}


def _set_branch_ctx(rn: _Run, base: Path, ctx: dict) -> None:
    """Record the worktree's branch/head (or the scratch workdir) in the context and emit the line."""
    if rn.spec.get("repo") and rn.worktree:
        info = _eng()._worktree_sync_check(base, rn.spec["repo"]["branch"])
        ctx["branch"] = info["branch"]
        ctx["head"] = info["head"]
        rn.emit(f"worktree: {base} @ {info['branch']} ({info['head'][:10]})")
    else:
        ctx["branch"] = "-"
        rn.emit(f"workdir: {base}")


def _selected_note(rn: _Run, note: str, resume: bool, operator_note: str | None) -> str:
    """Choose the run note: resume record, operator note, or the given default."""
    if resume:
        stored_vars = rn.record.get("vars") or {}
        if isinstance(stored_vars, dict) and "note" in stored_vars:
            return str(stored_vars["note"] or "")
        return str(rn.record.get("note") or "")
    if operator_note is not None:
        return operator_note
    return note


def _warn_ignored_root(rn: _Run, initial_vars: dict | None) -> None:
    """Warn when a start variable tries to override the spec's project root."""
    root = str(rn.spec["root"])
    if initial_vars and str(initial_vars.get(PROJECT_ROOT_VAR, root)) != root:
        rn.emit(_t("engine.start_var_root_ignored"), Level.WARNING)


def _build_ctx(
    rn: _Run,
    loop_name: str,
    note: str,
    resume: bool,
    initial_vars: dict | None,
    *,
    operator_note: str | None = None,
) -> dict:
    """Build the variable context (worktree, resume vars, env, trigger vars)."""
    spec = rn.spec
    recovered = _prepare_base_dir(rn, loop_name, resume, initial_vars)
    base = rn.base
    assert base is not None  # nosec B101 # internal invariant, not input validation
    # Freshly derived values (base keys, env, workdir, branch, head) deliberately win over resume vars.
    ctx: dict = _resume_vars(rn) if resume else {}
    note = _selected_note(rn, note, resume, operator_note)
    rn.ctx = ctx  # bind early: the final record write persists ctx even on errors
    ctx.update(_base_ctx(rn, loop_name, note, base))
    ctx.update(_spec_env_vars(spec))
    ctx[PROJECT_ROOT_VAR] = str(spec["root"])  # a spec `env.root` never moves the project root (path checks use it)
    _warn_ignored_root(rn, initial_vars)
    ctx.update(_caller_vars(initial_vars))
    if restored_checkpoints := getattr(rn, "restored_checkpoints", None):
        # Checkpoint context variables restored from the agent-state artifact survive a pause; never persisted in the
        # record (engine-only), consumed by the next git step like a freshly recovered checkpoint.
        ctx.update(restored_checkpoints)
    if not resume:
        _eng().fill_manual_issue_vars(ctx, spec, (spec.get("loops") or {}).get(loop_name) or {}, rn.trigger, rn.emit)
    if recovered is not None:
        # Set by the engine only (the recovered checkpoint): never from start variables. The first git step that
        # starts a work branch consumes them (checkpoint.consume).
        ctx.update(recovered.ctx_vars())
    _set_branch_ctx(rn, base, ctx)
    # Engine-internal: the loop's steps, for a shell step's `fix_round.agent` name lookup (ADR 0097).
    # A list is never persisted into the record (_persist_vars keeps scalars only) and wins over any
    # same-named start variable set above.
    ctx["_loop_steps"] = (spec.get("loops") or {}).get(loop_name, {}).get("steps") or []
    # Trust of the run note comes only from the recorded origin (never from a start variable): an MCP
    # note is untrusted data, an operator/API/CLI/scheduler/chat note stays trusted.
    ctx[NOTE_UNTRUSTED_CTX] = note_origin_for_record(rn.record) == NOTE_ORIGIN_MCP
    return ctx


def _scope_note(project: str, loop_name: str, loop: dict, held_scope: str | None) -> list[str]:
    """Log note if the spec changed between claim and run (ADR 0020).

    The run follows the spec snapshot. If the loop switches from
    worktree-free to worktree meanwhile, it occupies no ``max_parallel`` slot —
    deliberately tolerated (short config window, at most one run over the limit)."""
    from .runs import loop_lock_key

    current = loop_lock_key(project, loop_name, loop)
    if held_scope is None or held_scope == current:
        return []
    return [_t("engine.config_changed_scope_run_follows", held_scope=held_scope, current=current)]


def _load_resume_snapshot(project_name: str, resume_id: str) -> dict | None:
    """Restore the stored spec snapshot of ``resume_id``, or ``None`` when none was stored."""
    stored = _eng().STORE.get_spec_snapshot(resume_id)
    if stored is None:
        return None
    dest = _eng().runs_dir_for(project_name) / f"{resume_id}.spec-snapshot"
    try:
        return _eng().restore_snapshot(stored, dest)
    except ValueError as e:
        raise SetupError(str(e)) from e


def _resolve_run_spec(project_name: str, loop_name: str, resume_id: str | None) -> tuple[dict, dict | None, bool]:
    """Load the spec for a run: the stored snapshot for a resume, else the current spec (and snapshot it)."""
    snapshot: dict | None = None
    restored_snapshot = False
    spec: dict | None = None
    if resume_id:
        spec = _eng()._load_resume_snapshot(project_name, resume_id)
        restored_snapshot = spec is not None
    if spec is None:
        spec = _eng().load_projects().get(project_name)
        if not spec:
            raise SetupError(_t("engine.unknown_project", project_name=project_name))
        if spec.get("_error"):
            raise SetupError(_t("engine.broken_spec", error=spec["_error"]))
        if not resume_id:
            try:
                # Only this loop's references must be snapshotable here: load already refused a missing
                # prompt in any loop (the _error check above), so the loop scoping covers a file that
                # disappeared between load and snapshot (the rest is snapshotted best effort).
                snapshot = _eng().build_snapshot(spec, loop_name=loop_name)
            except ValueError as e:
                raise SetupError(str(e)) from e
    return spec, snapshot, restored_snapshot


def _check_run_env(spec: dict, loop_name: str) -> None:
    """Refuse a run whose loop references env vars the in-process run env does not provide."""
    missing_env = missing_env_references(spec, run_env_names(spec=spec), loop_name=loop_name)
    if missing_env:
        raise SetupError(missing_env_message(missing_env))
