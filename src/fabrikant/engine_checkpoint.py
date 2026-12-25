"""Checkpoint lifecycle glue for the run engine (extracted from ``engine``).

Durable checkpoints (ADR 0082), workdir cleanup at run end/pause and the reject path:
saving/recovering/dropping checkpoints via :mod:`fabrikant.checkpoint`, dropping the run's
step-declared artifacts at run end, merging agent state, cleaning scratch/worktree dirs and
ending a rejected gate. Best-effort as before: a checkpoint that cannot be stored is logged,
never fails the run.

Functions take the engine's ``_Run`` bundle (only under ``TYPE_CHECKING`` here, to
avoid a circular import) and otherwise only explicit parameters.
"""

from __future__ import annotations

import shutil
import subprocess
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from . import agent_state, checkpoint, config, gitops, pauseartifacts, pushtarget, retry_chains, runartifacts
from .approval import ApprovalRequest
from .decisions.model import DecisionRequest, RequestNotFound
from .decisions.runlink import run_vars
from .failures import GitError
from .gitops import run_worktree_path
from .i18n import t as _t
from .observability import Level
from .pushpolicy import PushPolicy
from .runmodel import FAILED_RUN_STATUSES, TERMINAL_RUN_STATUSES, DecisionStatus, RunStatus
from .runstore import STORE, RunStoreError

if TYPE_CHECKING:
    from .engine import _Run

_MSG_CHECKPOINT_FAILED = "engine.checkpoint_failed"
_MSG_PAUSE_ARTIFACTS_FAILED = "engine.pause_artifacts_failed"
_MSG_PAUSE_ARTIFACTS_RESTORE_FAILED = "engine.pause_artifacts_restore_failed"
_MSG_PAUSE_ARTIFACTS_CLEANUP_FAILED = "engine.pause_artifacts_cleanup_failed"


def _eng() -> Any:
    """The engine module, resolved lazily (it imports this module; tests patch ``engine.*``)."""
    from . import engine

    return engine


def _produces_changes(spec: dict, loop_name: str) -> bool:
    """Whether runs of ``loop_name`` take part in durable checkpoints (ADR 0082): the loop has a pushing step, or
    an agent step and a push target (:func:`fabrikant.pushtarget.produces_changes`), or a step with a GitHub
    identity that pushes/replies itself (a long agent run whose finished work must survive a failed or
    expired-token attempt, #534). A read-only loop (review, scan) has no work of its own to lose."""
    loop = (spec.get("loops") or {}).get(loop_name) or {}
    if pushtarget.produces_changes(loop):
        return True
    return any(
        isinstance(step, dict) and str(step.get("github_identity") or "").strip() for step in (loop.get("steps") or [])
    )


def _recover_checkpoint(rn: _Run, loop_name: str, initial_vars: dict | None) -> checkpoint.Recovery | None:
    """The recovered worktree state of the last failed (or killed) run for this issue or PR head branch; ``None`` =
    start fresh.

    Durable checkpoint (ADR 0082, best effort): every step's worktree state goes to the run-artifact store, and the
    run record names the store and the commit — a fresh run for the same project/loop/target resumes from the last
    one. A discarded checkpoint (protected paths, secret scan, sha mismatch, conflict, …) is logged as a warning, and
    the run starts from scratch.

    A replay / golden eval (``replay_of`` set, ADR 0061/0065/0068) never recovers: its pinned inputs re-execute from
    the original base, and a recovered checkpoint would break the replay's input determinism and the golden
    baselines."""
    if not rn.checkpoints or rn.record.get("replay_of"):
        return None  # read-only loop; replay / eval: pinned inputs start from the original base, not a checkpoint
    loop = (rn.spec.get("loops") or {}).get(loop_name) or {}
    key = checkpoint.target_key(initial_vars or {}, prefer_pr=pushtarget.is_pr_head_loop(loop))
    if key is None or rn.base is None:
        return None
    restore = checkpoint.restore_previous(
        rn.project,
        loop_name,
        key,
        rn.base,
        PushPolicy.from_spec(rn.spec),
        target_branch=key.value if key.is_pr else None,
    )
    source = restore.source
    if restore.recovery is not None and source is not None:
        rn.checkpoint_source = source
        rn.emit(_t("engine.checkpoint_recovered", run_id=source.run_id, sha=restore.recovery.sha[:10]))
    elif restore.discarded is not None and source is not None:
        rn.emit(_t("engine.checkpoint_discarded", run_id=source.run_id, reason=restore.discarded))
    return restore.recovery


def _save_checkpoint(rn: _Run) -> checkpoint.SaveResult | None:
    """The run's worktree state as its checkpoint in the run-artifact store (ADR 0082); ``None``: not applicable.

    After every step (and at a failed run's end, before the cleanup): a pod death bypasses the end of the run, so this
    is what a killed run leaves behind — at most the in-flight step is lost. A stored checkpoint is recorded on the
    run record at once (store + sha: what a retry reads and accepts); the first one after a recovery deletes the
    source run's checkpoint — the work is in a store at every moment. A checkpoint that cannot be stored is logged as
    a warning; best effort: it never fails the run."""
    if not rn.checkpoints or rn.base is None:
        return None
    previous = str(rn.record.get(checkpoint.STORE_FIELD) or "")
    try:
        store = runartifacts.configured_store()
        result = checkpoint.save(rn.base, rn.project, rn.run_id, store, str(rn.record.get(checkpoint.SHA_FIELD) or ""))
        if result.saved:
            fields = {checkpoint.STORE_FIELD: store.name.value, checkpoint.SHA_FIELD: result.sha}
            STORE.update_fields(rn.project, rn.run_id, fields)
            rn.record.update(fields)
    except Exception as e:  # noqa: BLE001 - best effort: the checkpoint must never fail the run
        rn.emit(_t(_MSG_CHECKPOINT_FAILED, e=e))
        return None
    if result.saved:
        rn.emit(_t("engine.checkpoint_saved", sha=result.sha[:10], store=store.name.value))
        if previous and previous != store.name.value:  # the operator switched the store mid-run: no orphan behind
            checkpoint.drop(rn.project, rn.run_id, previous)
        _drop_source_checkpoint(rn)
    elif result.outcome.notable:
        rn.emit(_t("engine.checkpoint_not_saved", outcome=result.outcome, detail=result.detail))
    return result


#: The run-record fields of a deleted checkpoint.
_CHECKPOINT_CLEARED = {checkpoint.STORE_FIELD: "", checkpoint.SHA_FIELD: ""}


def _drop_run_checkpoint(project: str, run_id: str, store: str, emit: Callable[[str], None]) -> bool:
    """Delete run ``run_id``'s checkpoint from ``store`` and clear it on its record; whether it did (best effort;
    logged)."""
    if not store or not checkpoint.drop(project, run_id, store):
        return False
    try:
        STORE.update_fields(project, run_id, _CHECKPOINT_CLEARED)
    except RunStoreError as e:
        emit(_t(_MSG_CHECKPOINT_FAILED, e=e))
        return False
    emit(_t("engine.checkpoint_dropped", run_id=run_id, store=store))
    return True


def _drop_checkpoint(rn: _Run, run_id: str, store: str) -> None:
    """:func:`_drop_run_checkpoint` from a running run (its own record copy follows)."""
    if _drop_run_checkpoint(rn.project, run_id, store, rn.emit) and run_id == rn.run_id:
        rn.record.update(_CHECKPOINT_CLEARED)


def _drop_source_checkpoint(rn: _Run) -> None:
    """Delete the checkpoint this run recovered from (once): this run carries the work on."""
    source, rn.checkpoint_source = rn.checkpoint_source, None
    if source is not None:
        _drop_checkpoint(rn, source.run_id, source.store)


def _end_checkpoint(rn: _Run, status: str) -> None:
    """The checkpoint side of a run's end, before the workdir cleanup (ADR 0082).

    Failed: the final checkpoint — a retried run for the same issue resumes from it. Finished otherwise (``pass``,
    ``rejected``): the run's own checkpoint and the one it recovered from are deleted — the work is on its branch, or
    a human turned it down (minimal retention; the full policy is #493)."""
    if not rn.checkpoints or rn.base is None:
        return
    if status in FAILED_RUN_STATUSES:
        _save_checkpoint(rn)
    elif status in TERMINAL_RUN_STATUSES:
        _drop_source_checkpoint(rn)
        _drop_checkpoint(rn, rn.run_id, str(rn.record.get(checkpoint.STORE_FIELD) or ""))


def _owns_workspace(rn: _Run) -> bool:
    """Whether the run's workdir belongs to it (its scratch dir or its own worktree).

    A project without ``repo:`` runs directly in its shared root: pausing must not bundle or restore that
    directory (it is not run-owned and may be large or modified by other work while the run waits)."""
    return not getattr(rn, "worktree", True) or bool((getattr(rn, "spec", None) or {}).get("repo"))


def _record_pause_fields(rn: _Run, store: runartifacts.ArtifactStore, fields: dict[str, str]) -> bool:
    """Record the pause artifact store/digests on the run's record (best effort; logged)."""
    if not fields:
        return True
    fields.setdefault(pauseartifacts.STORE_FIELD, store.name.value)
    try:
        STORE.update_fields(rn.project, rn.run_id, fields)
        rn.record.update(fields)
    except Exception as e:  # noqa: BLE001 - best effort: recording must never fail the run
        rn.emit(_t(_MSG_PAUSE_ARTIFACTS_FAILED, error=e))
        return False
    return True


def _save_pause_artifacts(rn: _Run) -> bool:
    """Store the paused run's workspace and agent state in the run-artifact store (ADR 0075, #141); best effort."""
    if rn.base is None:
        return False
    try:
        store = runartifacts.configured_store()
    except Exception as e:  # noqa: BLE001 - best effort: pause artifacts must never fail the run
        rn.emit(_t(_MSG_PAUSE_ARTIFACTS_FAILED, error=e))
        return False
    fields: dict[str, str] = {}
    try:
        saved = pauseartifacts.save_pause_artifacts(
            rn.project,
            rn.run_id,
            rn.base if _owns_workspace(rn) else None,
            store,
            agent_state=runartifacts.AgentState(
                session_ids=tuple(getattr(rn, "agent_sessions", ())),
                checkpoints=pauseartifacts.checkpoint_strings(getattr(rn, "ctx", None) or {}),
            ),
            emit=rn.emit,
            messages=(_t("engine.pause_artifacts_saved"), _t(_MSG_PAUSE_ARTIFACTS_FAILED)),
            fields=fields,
        )
    except Exception as e:  # noqa: BLE001 - best effort: pause artifacts must never fail the run
        rn.emit(_t(_MSG_PAUSE_ARTIFACTS_FAILED, error=e))
        return False
    recorded = _record_pause_fields(rn, store, fields)
    return saved and recorded


def _pushed_workspace_target(rn: _Run) -> tuple[str, str, str] | None:
    """The approved push whose commit the resumed workspace reconciles to: ``(branch, pushed_sha, run_head)``.

    Only an ``applied`` ``git_push`` request with the pushed SHA in its server-set context qualifies; a rejected,
    failed or still-pending request changes nothing in the workspace (#339)."""
    approval = ApprovalRequest.from_dict((getattr(rn, "record", None) or {}).get("approval"))
    if not approval.decision_request:
        return None
    from .decisions import git_push, service

    try:
        req = service.get(approval.decision_request)
    except RequestNotFound:
        return None
    if req.kind != git_push.KIND or req.status is not DecisionStatus.APPLIED:
        return None
    sha = str(req.context.get(git_push.PUSHED_SHA_CONTEXT) or "")
    branch = str(req.subject.get("branch") or "")
    if not sha:
        return None
    return branch, sha, str(req.context.get("head_sha") or "")


def _restore_pause_artifacts(rn: _Run) -> bool:
    """Restore the paused run's workspace and agent state from the run-artifact store (ADR 0075, #141); best
    effort. An approved ``git_push`` reconciles the restored workspace to the pushed commit first (#339)."""
    if rn.base is None:
        return False
    record = getattr(rn, "record", None) or {}
    try:
        recorded = str(record.get(pauseartifacts.STORE_FIELD) or "")
        store = runartifacts.store_for(recorded) if recorded else runartifacts.configured_store()
    except Exception as e:  # noqa: BLE001 - best effort: restore problems never fail the resume
        rn.emit(_t(_MSG_PAUSE_ARTIFACTS_RESTORE_FAILED, error=e))
        return False
    workspace_digest = str(record.get(pauseartifacts.DIGEST_FIELD) or "")
    agent_digest = str(record.get(pauseartifacts.AGENT_DIGEST_FIELD) or "")
    restored = False
    target = _pushed_workspace_target(rn)
    pushed_branch, pushed_sha, run_head = target if target else ("", "", "")
    if _owns_workspace(rn):
        try:
            restored = pauseartifacts.restore_workspace(
                rn.project,
                rn.run_id,
                rn.base,
                store,
                expected_digest=workspace_digest,
                emit=rn.emit,
                pushed_sha=pushed_sha,
                pushed_branch=pushed_branch,
                run_head=run_head,
            )
        except pauseartifacts.WorkspaceReconcileError:
            raise  # a pushed tree mismatch stops the resume; never continue on a stale base
        except Exception as e:  # noqa: BLE001 - best effort: keep the existing worktree if restore fails
            rn.emit(_t(_MSG_PAUSE_ARTIFACTS_RESTORE_FAILED, error=e))
        if target and not restored:
            pauseartifacts.reconcile_pushed_workspace(
                rn.project, rn.run_id, rn.base, pushed_branch, pushed_sha, run_head=run_head
            )
    state = None
    try:
        state = pauseartifacts.load_agent_state(rn.project, rn.run_id, store, expected_digest=agent_digest)
    except Exception as e:  # noqa: BLE001 - best effort: agent state restore never fails the resume
        rn.emit(_t(_MSG_PAUSE_ARTIFACTS_RESTORE_FAILED, error=e))
    if state is not None:
        rn.agent_sessions = list(state.session_ids)
        rn.restored_checkpoints = pauseartifacts.checkpoint_vars(state.checkpoints)
    if restored or state is not None or target:
        rn.emit(_t("engine.pause_artifacts_restored", run_id=rn.run_id))
    return restored


def _produced_at(started: str) -> datetime | None:
    """The producing run's start time as aware UTC; ``None`` when absent or malformed."""
    raw = started.strip()
    if not raw:
        return None
    try:
        moment = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment.astimezone(UTC)


def _drop_step_artifacts(
    project: str, run_id: str, emit: Callable[[str], None], branch: str = "", started: str = ""
) -> None:
    """Move the run's step-declared artifacts to its branch scope (when bound) and delete the run-scoped copies.

    Promotion is best effort: a failure is logged and the run-scoped copies are still deleted. The run's start
    time is the producer time, so a late promotion cannot replace a newer producer's entry. ``step-*`` artifacts
    of a run without a push branch live only for that run (the full retention policy for other kinds is #493)."""
    try:
        store = runartifacts.configured_store()
    except (OSError, runartifacts.ArtifactError, RunStoreError) as e:
        emit(_t("engine.step_artifacts_cleanup_failed", run_id=run_id, e=e))
        return
    if branch:
        produced_at = _produced_at(started)
        try:
            entries = store.list_prefix(project, run_id, runartifacts.STEP_KIND_PREFIX)
        except (OSError, runartifacts.ArtifactError, RunStoreError) as e:
            emit(_t("engine.step_artifact_promote_failed", run_id=run_id, kind="*", e=e))
            entries = []
        for kind, data in entries:
            try:
                store.put_branch(project, branch, kind, data, created_at=produced_at)
            except (OSError, runartifacts.ArtifactError, RunStoreError) as e:
                emit(_t("engine.step_artifact_promote_failed", run_id=run_id, kind=kind, e=e))
    try:
        removed = store.delete_prefix(project, run_id, runartifacts.STEP_KIND_PREFIX)
    except (OSError, runartifacts.ArtifactError, RunStoreError) as e:
        emit(_t("engine.step_artifacts_cleanup_failed", run_id=run_id, e=e))
        return
    if removed:
        emit(_t("engine.step_artifacts_dropped", run_id=run_id, count=removed))


def _cleanup_scratch(run_id: str, emit: Callable[[str], None]) -> str | None:
    """Remove the scratch workdir and report a cleanup error as run log."""

    path = config.SCRATCH_DIR / run_id
    try:
        shutil.rmtree(path)
    except FileNotFoundError:
        return None
    except OSError as e:
        message = f"⚠ Scratch cleanup failed: {path}: {e}"
        emit(message)
        return message
    return None


def _merge_agent_state(rn: _Run) -> str | None:
    """Merge the run's agent state into the shared state; error as message (ADR 0028)."""
    if not rn.spec.get("repo") or rn.base is None:
        return None
    try:
        agent_state.merge_back(rn.project, rn.base, rn.state_snapshot)
    except (OSError, ValueError) as e:
        message = f"⚠ Agent state merge failed: {e}"
        rn.emit(message)
        return message
    return None


def _cleanup_worktree(project: str, run_id: str, emit: Callable[[str], None]) -> str | None:
    """Remove the run worktree, check success; error/remainder as message (ADR 0028)."""
    try:
        removed = _eng().cleanup_run_worktree(project, run_id)
    except (OSError, subprocess.SubprocessError) as e:
        message = f"⚠ Worktree cleanup failed: {e}"
    else:
        if removed:
            return None
        message = _t("engine.worktree_cleanup_incomplete_still_exists", v1=run_worktree_path(project, run_id))
    emit(message)
    return message


def _drop_pause_artifacts(project: str, run_id: str, record: dict | None, emit: Callable[[str], None]) -> None:
    """Delete a paused run's stored workspace/agent-state artifacts and clear their record fields (best effort).

    Uses the store recorded with the pause (an operator may have switched the configured store meanwhile),
    falling back to the configured store for legacy/minimal records."""
    current = record
    if current is None:
        try:
            current = STORE.get_record(run_id, project)
        except RunStoreError:
            current = None
    recorded = str((current or {}).get(pauseartifacts.STORE_FIELD) or "")
    try:
        store = runartifacts.store_for(recorded) if recorded else runartifacts.configured_store()
        pauseartifacts.delete_pause_artifacts(project, run_id, store)
    except (OSError, runartifacts.ArtifactError, RunStoreError) as e:
        emit(_t(_MSG_PAUSE_ARTIFACTS_CLEANUP_FAILED, run_id=run_id, e=e))
        return
    if current is None or not any(current.get(field) for field in pauseartifacts.ARTIFACT_FIELDS):
        return
    cleared = dict.fromkeys(pauseartifacts.ARTIFACT_FIELDS, "")
    try:
        STORE.update_fields(project, run_id, cleared)
        current.update(cleared)
    except RunStoreError as e:
        emit(_t(_MSG_PAUSE_ARTIFACTS_CLEANUP_FAILED, run_id=run_id, e=e))


def cleanup_rejected_run(
    project: str,
    run_id: str,
    emit: Callable[[str], None],
    record: dict | None = None,
) -> dict[str, str]:
    """Clean up after reject/cancel of a paused run: artifacts, scratch/workdir, and cleanup errors for the record."""
    errors: dict[str, str] = {}
    branch = str((record or {}).get(pushtarget.PUSH_BRANCH_FIELD) or "")
    started = str((record or {}).get("started") or "")
    _drop_step_artifacts(project, run_id, emit, branch=branch, started=started)
    _drop_pause_artifacts(project, run_id, record, emit)
    scratch_error = _eng()._cleanup_scratch(run_id, emit)
    if scratch_error:
        errors["scratch_cleanup_error"] = scratch_error
    worktree_error = _eng()._cleanup_worktree(project, run_id, emit)
    if worktree_error:
        errors["worktree_cleanup_error"] = worktree_error
    return errors


def reject_run(
    project: str,
    run: dict,
    actor: str | None,
    emit: Callable[[str], None],
    *,
    decision: DecisionRequest | None = None,
    note: str = "",
) -> dict:
    """Reject a run at the approval gate: atomically set ``rejected``, clean up the workdir and delete its checkpoint
    (ADR 0082), add cleanup errors and book the retry chain (rejected attempt → dismissed, ADR 0036).

    ``decision``: the rejected ``step_run`` request the run waited on (ADR 0078); ``note``: the human's reason of a
    run gate that has no request (a pre-stage-2 record). Either is stored with the run as the ``decision_*`` variables, so
    ``decision_note`` says why. :class:`PreconditionError` if the run is no longer ``needs_approval`` (e.g. already
    resumed or ended by a concurrent wake). Returns the rejected record."""
    run_id = run["id"]
    if decision is not None:
        run["vars"] = {**(run.get("vars") or {}), **run_vars(decision)}
    elif note:
        rejected = {"decision_status": RunStatus.REJECTED.value, "decision_response": "reject", "decision_note": note}
        run["vars"] = {**(run.get("vars") or {}), **rejected}
    run = STORE.reject(project, run_id, run, actor)
    if decision is not None and decision.status is DecisionStatus.STALE:
        emit(_stale_line(decision))
    elif note or decision is not None:
        reason = decision.note if decision is not None else note
        emit(_t("engine.run_rejected_note", by=actor or "-", note=reason or "-"))
    # A run rejected while paused at a gate ends outside the run loop (no _end_checkpoint): its checkpoint goes too —
    # a human turned the work down, and find_checkpoint never recovers past a rejected run (no orphan in the store).
    if _drop_run_checkpoint(project, run_id, str(run.get(checkpoint.STORE_FIELD) or ""), emit):
        run = {**run, **_CHECKPOINT_CLEARED}
    errors = _eng().cleanup_rejected_run(project, run_id, emit, run)
    if errors:
        run = STORE.update_fields(project, run_id, errors)
    retry_chains.record_run_end(project, run)
    return run


def _stale_line(req: DecisionRequest) -> str:
    """The run-log line of a run that ends because the request it waited on went stale (#378)."""
    return _t("engine.run_ended_stale", id=req.id, kind=req.kind, reason=req.result or "-")


def end_rejected_gate(project: str, run: dict, req: DecisionRequest, emit: Callable[[str], None]) -> dict:
    """Wake a run whose ``step_run`` request ended without an approval (:func:`step_run.ends_run`): the run ends
    ``rejected`` at once — no run slot needed — with the decider as ``rejected_by`` and the decision as its
    ``decision_*`` variables. :class:`PreconditionError` if it no longer waits (woken already)."""
    return reject_run(project, run, req.decided_by, emit, decision=req)


def _release_paused_branch(rn: _Run, pause_saved: bool) -> None:
    """Free the paused run's local branch while its worktree stays (issue #709).

    Runs only after the pause artifacts were saved and recorded, and only for a run-owned worktree: another run
    on the same PR branch can then check it out, while the pause workspace keeps the branch name for the resume.
    A failed release is logged with the branch and error: the branch stays held otherwise."""
    if not (pause_saved and _owns_workspace(rn) and rn.worktree and rn.base is not None):
        return
    branch = ""
    try:
        branch = gitops.worktree_branch(rn.base)
        gitops.release_worktree_branch(rn.base, branch=branch)
    except (OSError, subprocess.SubprocessError, GitError) as e:
        rn.emit(_t("engine.pause_branch_release_failed", branch=branch or "-", error=e), Level.WARNING)


def _finish_worktree(rn: _Run, paused: bool) -> tuple[dict[str, str], bool]:
    """Merge the run worktree's agent state and clean it up or save its pause; returns (errors, pause_saved)."""
    errors: dict[str, str] = {}
    errors["state_merge_error"] = _eng()._merge_agent_state(rn) or ""
    if not paused and not errors["state_merge_error"] and rn.spec.get("repo"):
        errors["worktree_cleanup_error"] = _eng()._cleanup_worktree(rn.project, rn.run_id, rn.emit) or ""
    pause_saved = False
    if paused:
        # The merge updates the persisted snapshot first: the pause bundle saves state/ with it (issue #50).
        pause_saved = _eng()._save_pause_artifacts(rn)
    return errors, pause_saved


def _finish_workdir(rn: _Run, *, paused: bool) -> None:
    """Run end or pause: clean up the workdir (ADR 0020/0028).

    Scratch workdir: always remove. Run worktree: merge agent state (also on
    pause; before saving the pause artifacts so their snapshot is current),
    remove except on `needs_approval` (resume keeps using it).
    Merge and cleanup are handled separately; errors land in the record and
    log, the run status stays untouched. On a merge error the worktree
    is kept — it contains the unmerged state. The worktree lease is always
    released last (ADR 0028)."""
    record = rn.record
    errors: dict[str, str] = {}
    try:
        pause_saved = False
        if not rn.worktree:
            if paused:
                pause_saved = _eng()._save_pause_artifacts(rn)
            errors["scratch_cleanup_error"] = _eng()._cleanup_scratch(rn.run_id, rn.emit) or ""
        else:
            errors, pause_saved = _finish_worktree(rn, paused)
        _release_paused_branch(rn, pause_saved)
    finally:
        # Release the lease only after merge and cleanup: until then the run still works in the worktree.
        # Also on pause (protected via `needs_approval`) and on exceptions — otherwise the
        # heartbeat would keep running and the worktree would be protected until process end.
        if rn.lease is not None:
            rn.lease.release()
            rn.lease = None
    failed = {k: v for k, v in errors.items() if v}
    for key, message in failed.items():
        record[key] = message
        rn.log.event("warning", data={"message": message})
    if failed and paused:
        # Read-modify-write: apply only the cleanup fields to the current on-disk state —
        # a concurrent approve (``approved_by``/``approval_queued``) is not overwritten.
        STORE.update_fields(rn.project, rn.run_id, failed)
