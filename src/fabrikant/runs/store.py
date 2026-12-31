"""Run store (ADR 0034): operations with precondition, record parsing and the shared ``STORE``.

:class:`BaseRunStore` defines the operations backend-neutrally; the only backend is
:class:`fabrikant.runs.store_sql.SqlRunStore` (the JSON backend was removed in 0.3.0, #62; JSON
history migrates via ``fabrikant migrate-runs``). ``STORE`` resolves the SQL store at call time.

Step 1 (read access): loading is tolerant of legacy data but never silent: a
record that cannot be mapped into the model is reported with a reason (:class:`LoadReport`).

Step 2 (write access): all run-record write operations run as a transaction with
precondition via the store (ADR 0034 no. 2): read stored state → check
precondition (allowed status transition per ``RUN_TRANSITIONS``, optionally expected stored status
``expect`` as compare-and-set) → write redacted.
The same status is an allowed "transition" only for non-terminal statuses (checkpoints,
approve updates); a terminal record is not overwritten again. An illegal or stale transition raises
:class:`PreconditionError` and leaves the record unchanged. Outside the store no
run record is written directly any more.

Defaults for missing or wrongly typed fields:

- ``id`` and ``status`` (valid :class:`RunStatus`) are mandatory; ``project`` is the directory name
  (storage location takes precedence over the field in the record).
- Text fields (``loop``, ``trigger``, ``note``, ``spec_hash``, ``started``, ``finished``, ``error``,
  ``waiting_step``, ``approval_queued``, ``retry_of``, ``worktree_cleanup_error``): ``""``;
  non-strings → ``""``.
- ``started_by``/``approved_by``/``rejected_by``: ``None`` (records before authentication, ADR 0030).
- ``resumed``: ``False``; ``vars``: ``{}``, only scalar values (str/int/float/bool) remain;
  read-only (:class:`types.MappingProxyType`), because :class:`~fabrikant.runs.model.Run` is immutable.
- ``steps``: ``[]``; non-objects in the list are skipped, a step without a valid status is
  a load error. ``name``/``type``/``summary``/``output``: ``""``; ``duration_s``: ``None``.
- ``usage``: missing numbers ``0``, ``cost_usd`` ``None``. ``review``: ``round`` 1, ``pr`` ``None``,
  ``acceptance`` empty.
- ``approval``: ``reason`` missing/unknown → ``tier`` if ``waiting_step == "tier-approval"``, otherwise ``step``.
  The :class:`ApprovalStatus` is not stored in the record and is derived: run ``rejected`` →
  ``rejected``; run ``needs_approval`` → ``queued`` (``approval_queued`` set) or ``pending``;
  otherwise ``approved`` if the run was resumed (``resumed``/``approved_by``), else ``pending``.
- ``failure_kind`` (ADR 0035): for failed runs (``fail``/``error``) or steps (``fail``/``timeout``/
  ``error``) missing or unknown → ``unknown`` (legacy data, no backfill); otherwise ``None``.
  ``retry_after``: ``""``. ``retry_blocked``: ``False`` (only ``True`` is stored).
- ``attempt`` (ADR 0036): ``0``; only non-negative integers remain, otherwise ``0``.
- ``steps_output`` and unknown fields are ignored.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, NamedTuple, TypeVar, cast

from .. import config
from ..failures import Failure, parse_kind
from ..i18n import t
from ..steprecords import (
    EXTRA_RECORDS_KEY,
    clear_failure_fields,
    effective_status,
    effective_summary,
    effective_timeout_reason,
    parse_record_kind,
)
from .model import (
    FAILED_RUN_STATUSES,
    FAILED_STEP_STATUSES,
    PUSH_BRANCH_FIELD,
    RUN_TRANSITIONS,
    TERMINAL_RUN_STATUSES,
    TIER_APPROVAL_STEP,
    AcceptanceCheck,
    Approval,
    ApprovalReason,
    ApprovalStatus,
    FailureKind,
    Finding,
    ReviewResult,
    Run,
    RunStatus,
    Step,
    StepResources,
    StepStatus,
    TimeoutReason,
    Usage,
    VerifyCheck,
)
from .query import RunQuery

if TYPE_CHECKING:
    from .store_sql import SqlRunStore

_E = TypeVar("_E", bound=Enum)


class RecordError(ValueError):
    """A record cannot be mapped into the model (text = reason)."""


class RunStoreError(Exception):
    """Error writing a run record (invalid record, store or I/O failure)."""


@dataclass(frozen=True)
class LoopState:
    """A stored non-active pause/disable state of a project or loop (ADR 0019)."""

    state: str  # ``paused`` | ``disabled``
    until: str | None = None  # ISO auto-resume time; None = until resumed by hand


@dataclass(frozen=True)
class LoopStateChange:
    """One audit row of a loop-state change (who, when, from, to, until). ``loop`` None = project level."""

    ts: str
    actor: str
    project: str
    loop: str | None
    from_state: str
    to_state: str
    until: str | None = None

    def as_dict(self) -> dict[str, Any]:
        """The public JSON shape (``from``/``to`` keys) — the edge for audit consumers."""
        return {
            "ts": self.ts,
            "actor": self.actor,
            "project": self.project,
            "loop": self.loop,
            "from": self.from_state,
            "to": self.to_state,
            "until": self.until,
        }


class ResumedState(NamedTuple):
    """A state removed by the auto-resume: its key (``project`` / ``project/loop``) and the state it had."""

    key: str
    old_state: str


class ActiveLlm(NamedTuple):
    """Persisted active LLM choice: provider name and model (``""`` = the provider's default model)."""

    provider: str
    model: str = ""


class PreconditionError(RunStoreError):
    """Precondition of a write operation violated: the run's stored status (or state)
    does not allow the transition. The record stays unchanged (ADR 0034 no. 2)."""


def _require_status(raw: dict, run_id: str, status: RunStatus) -> None:
    """Stored status must be ``status`` (otherwise :class:`PreconditionError`)."""
    actual = raw.get("status")
    if actual != status.value:
        raise PreconditionError(
            t("runstore.run_on_disk_status_expected", run_id=run_id, actual=actual, v3=status.value)
        )


def valid_run_id(run_id: str) -> bool:
    """Run ids reach paths, the file log name (`runs/<project>/<id>.log`) and run-log keys → reject path traversal."""
    return bool(run_id) and "/" not in run_id and "\\" not in run_id and ".." not in run_id


def valid_project(project: str) -> bool:
    """Project names end up as a path component (run logs, archive) → allow only a single segment."""
    return bool(project) and project not in (".", "..") and "/" not in project and "\\" not in project


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _opt_text(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def _int(value: Any, default: int = 0) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else default


def _num(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _dicts(value: Any) -> list[Mapping[str, Any]]:
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


def _enum(enum_cls: type[_E], value: Any, what: str) -> _E:
    try:
        return enum_cls(value)
    except ValueError:
        raise RecordError(f"{what}: unknown status {value!r}") from None


def _parse_usage(d: Any) -> Usage | None:
    if not isinstance(d, dict):
        return None
    return Usage(
        model=_text(d.get("model")),
        provider=_text(d.get("provider")),
        prompt_tokens=_int(d.get("prompt_tokens")),
        completion_tokens=_int(d.get("completion_tokens")),
        total_tokens=_int(d.get("total_tokens")),
        cost_usd=_num(d.get("cost_usd")),
        cache_read_tokens=_int(d.get("cache_read_tokens")),
        cache_write_tokens=_int(d.get("cache_write_tokens")),
        billing=_text(d.get("billing")),
    )


def _pr_number(value: Any) -> int | None:
    """PR number as int (records store int or numeric string); otherwise None."""
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _parse_review(d: Any) -> ReviewResult | None:
    if not isinstance(d, dict):
        return None
    return ReviewResult(
        verdict=_text(d.get("verdict")),
        model=_text(d.get("model")),
        summary=_text(d.get("summary")),
        pr=_pr_number(d.get("pr")),
        round=_int(d.get("round"), 1),
        findings=tuple(
            Finding(_text(f.get("severity")), _text(f.get("text")), _text(f.get("suggestion")))
            for f in _dicts(d.get("findings"))
        ),
        acceptance=tuple(
            AcceptanceCheck(_text(a.get("criterion")), _text(a.get("status")), _text(a.get("evidence")))
            for a in _dicts(d.get("acceptance"))
        ),
    )


def _failure_kind(d: Mapping[str, Any], failed: bool) -> FailureKind | None:
    """``failure_kind`` only for failed runs/steps; legacy data without the field → ``unknown``."""
    return parse_kind(d.get("failure_kind")) if failed else None


def _timeout_reason_value(value: object) -> TimeoutReason | None:
    try:
        return TimeoutReason(value)
    except ValueError:
        return None


def _timeout_reason(d: Mapping[str, Any]) -> TimeoutReason | None:
    """Valid ``timeout_reason`` or ``None`` (records without the field stay valid)."""
    return _timeout_reason_value(d.get("timeout_reason"))


def _total_usage(base: Usage | None, extras: Sequence[Step]) -> Usage | None:
    """Usage of a step including its extra visible executions, each counted once.

    The stored base record carries the step's own execution usage; extra records carry theirs
    (ADR 0097). The read model and cost rollup expose the summed total as the step's usage."""
    usages = [base, *(e.usage for e in extras)] if base is not None else [e.usage for e in extras]
    present = [u for u in usages if u is not None]
    if not present:
        return None
    if len(present) == 1:
        return present[0]
    costs = [u.cost_usd for u in present if u.cost_usd is not None]
    return Usage(
        model=next((u.model for u in present if u.model), ""),
        provider=next((u.provider for u in present if u.provider), ""),
        prompt_tokens=sum(u.prompt_tokens for u in present),
        completion_tokens=sum(u.completion_tokens for u in present),
        total_tokens=sum(u.total_tokens or u.prompt_tokens + u.completion_tokens for u in present),
        cost_usd=sum(costs) if costs else None,
        cache_read_tokens=sum(u.cache_read_tokens for u in present),
        cache_write_tokens=sum(u.cache_write_tokens for u in present),
        billing=next((u.billing for u in present if u.billing), ""),
    )


def _parse_step(d: Mapping[str, Any], index: int) -> Step:
    base_status = _enum(StepStatus, d.get("status"), f"Step {index}")
    extras = tuple(_parse_step(x, index) for x in _dicts(d.get(EXTRA_RECORDS_KEY)))
    # Read model reflects the final outcome of a gate retried after a fix round (ADR 0097): a passing
    # retry makes the step `pass` although the stored base record keeps its original failure.
    status = _enum(StepStatus, effective_status(d), f"Step {index}")
    own_timeout_reason = _timeout_reason(d)
    if own_timeout_reason is None and base_status is StepStatus.TIMEOUT:
        own_timeout_reason = TimeoutReason.DEADLINE  # records before #675 carry no reason
    own_usage = _parse_usage(d.get("usage"))
    return Step(
        name=_text(d.get("name")),
        type=_text(d.get("type")),
        status=status,
        duration_s=_num(d.get("duration_s")),
        summary=effective_summary(d),
        output=_text(d.get("output")),
        usage=_total_usage(own_usage, extras),
        own_usage=own_usage,
        resources=StepResources.from_dict(d.get("resources")),
        review=_parse_review(d.get("review")),
        verify=tuple(
            VerifyCheck(_text(c.get("name")), bool(c.get("ok")), _text(c.get("output")))
            for c in _dicts(d.get("verify"))
        ),
        failure_kind=_failure_kind(d, status in FAILED_STEP_STATUSES),
        timeout_reason=_timeout_reason_value(effective_timeout_reason(d)),
        own_timeout_reason=own_timeout_reason,
        progress=dict(d["progress"]) if isinstance(d.get("progress"), dict) else {},
        retry_after=_text(d.get("retry_after")),
        retry_blocked=d.get("retry_blocked") is True,
        verdict=_text(d.get("verdict")),
        extra_records=extras,
        kind=parse_record_kind(d.get("kind")),
    )


def _approval_status(run_status: RunStatus, rec: Mapping[str, Any]) -> ApprovalStatus:
    if run_status is RunStatus.REJECTED:
        return ApprovalStatus.REJECTED
    if run_status is RunStatus.NEEDS_APPROVAL:
        return ApprovalStatus.QUEUED if _text(rec.get("approval_queued")) else ApprovalStatus.PENDING
    if rec.get("resumed") is True or _text(rec.get("approved_by")):
        return ApprovalStatus.APPROVED
    return ApprovalStatus.PENDING


def _parse_approval(d: Any, run_status: RunStatus, rec: Mapping[str, Any]) -> Approval | None:
    if not isinstance(d, dict):
        return None
    try:
        reason = ApprovalReason(_text(d.get("reason")))
    except ValueError:
        tier = rec.get("waiting_step") == TIER_APPROVAL_STEP
        reason = ApprovalReason.TIER if tier else ApprovalReason.STEP
    tier_no = d.get("tier")
    return Approval(
        status=_approval_status(run_status, rec),
        reason=reason,
        kind=_text(d.get("kind")),
        what=_text(d.get("what")),
        step=_text(d.get("step")),
        issue=_text(d.get("issue")),
        condition=_text(d.get("condition")),
        why=_text(d.get("why")),
        tier=tier_no if isinstance(tier_no, int) and not isinstance(tier_no, bool) else None,
        decision_request=_text(d.get("decision_request")),
    )


def attempt_of(record: Mapping[str, Any] | None) -> int:
    """0-based retry attempt count from a run record (ADR 0036).

    Single source for the ``attempt`` field: only non-negative integers
    remain; missing, broken (string, bool) or negative → ``0``. Shared by
    :func:`parse_run` and :mod:`fabrikant.retry_chains`."""
    if not isinstance(record, Mapping):
        return 0
    attempt = record.get("attempt")
    if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt < 0:
        return 0
    return attempt


def parse_run(rec: Mapping[str, Any], project: str | None = None) -> Run:
    """Run record (dict from the JSON) → :class:`Run`; :class:`RecordError` with reason if impossible.

    ``project``: directory name, takes precedence over the field in the record. Defaults: see module doc."""
    run_id = rec.get("id")
    if not isinstance(run_id, str) or not run_id:
        raise RecordError(t("runstore.id_missing_or_not_a"))
    proj = project or _text(rec.get("project"))
    if not proj:
        raise RecordError(t("runstore.project_missing"))
    status = _enum(RunStatus, rec.get("status"), "Run")
    steps = tuple(_parse_step(s, i) for i, s in enumerate(_dicts(rec.get("steps")), 1))
    raw_vars = rec.get("vars")
    # MappingProxyType: Run.vars stays read-only (Run is frozen, ADR 0034).
    run_vars = MappingProxyType(
        {k: v for k, v in raw_vars.items() if isinstance(v, (str, int, float, bool))}
        if isinstance(raw_vars, dict)
        else {}
    )
    return Run(
        id=run_id,
        project=proj,
        loop=_text(rec.get("loop")),
        status=status,
        started=_text(rec.get("started")),
        finished=_text(rec.get("finished")),
        trigger=_text(rec.get("trigger")),
        note=_text(rec.get("note")),
        note_origin=_text(rec.get("note_origin")),
        spec_hash=_text(rec.get("spec_hash")),
        sandbox_image=_text(rec.get("sandbox_image")),
        steps=steps,
        approval=_parse_approval(rec.get("approval"), status, rec),
        waiting_step=_text(rec.get("waiting_step")),
        resumed=rec.get("resumed") is True,
        approval_queued=_text(rec.get("approval_queued")),
        started_by=_opt_text(rec.get("started_by")),
        approved_by=_opt_text(rec.get("approved_by")),
        rejected_by=_opt_text(rec.get("rejected_by")),
        error=_text(rec.get("error")),
        failure_kind=_failure_kind(rec, status in FAILED_RUN_STATUSES),
        retry_after=_text(rec.get("retry_after")),
        retry_blocked=rec.get("retry_blocked") is True,
        retry_of=_text(rec.get("retry_of")),
        replay_of=_text(rec.get("replay_of")),
        push_branch=_text(rec.get(PUSH_BRANCH_FIELD)),
        golden=_text(rec.get("golden")),
        attempt=attempt_of(rec),
        worktree_cleanup_error=_text(rec.get("worktree_cleanup_error")),
        cancel_requested_at=_text(rec.get("cancel_requested_at")),
        cancel_requested_by=_opt_text(rec.get("cancel_requested_by")),
        cancel_requested_note=_opt_text(rec.get("cancel_requested_note")),
        vars=run_vars,
    )


@dataclass(frozen=True)
class LoadFailure:
    """A record that cannot be loaded: location (file or ``<project>/<id>``) + reason."""

    path: Path
    reason: str


@dataclass
class LoadReport:
    """Result of a full pass over all records: number loaded + failures with reason."""

    loaded: int = 0
    failures: list[LoadFailure] = field(default_factory=list)

    @property
    def total(self) -> int:
        """Number of records read."""
        return self.loaded + len(self.failures)


def _check_transition(raw: Mapping[str, Any], record: Mapping[str, Any], expect: RunStatus | None = None) -> None:
    """Stored status → record status must be in ``RUN_TRANSITIONS`` or identical for a
    non-terminal status (checkpoint/approve updates write the same
    status). ``expect``: the stored status must be exactly this (compare-and-set on the
    state the caller read — e.g. ``needs_approval → running`` rules out a
    second resume, ``queued → error`` does not overwrite a run that has meanwhile started).

    Unknown stored status → :class:`RunStoreError` (broken record);
    illegal transition → :class:`PreconditionError`."""
    cur, tgt = raw.get("status"), record.get("status")
    if not isinstance(cur, str) or not isinstance(tgt, str):
        raise RunStoreError(f"corrupt run record: unknown status {cur!r}")
    try:
        current = RunStatus(cur)
        target = RunStatus(tgt)
    except ValueError as e:
        raise RunStoreError(f"corrupt run record: unknown status {cur!r}") from e
    run_id = record.get("id") or "?"
    if expect is not None and current is not expect:
        raise PreconditionError(
            t("runstore.run_on_disk_status_expected_2", run_id=run_id, v2=current.value, v3=expect.value)
        )
    same = target is current and current not in TERMINAL_RUN_STATUSES
    if not same and target not in RUN_TRANSITIONS[current]:
        raise PreconditionError(t("runstore.run_illegal_transition", run_id=run_id, v2=current.value, v3=target.value))


def _keep_push_branch(raw: Mapping[str, Any], record: dict) -> None:
    """A run's bound push branch is immutable once set (ADR proposal 0078, decision 8): a write that leaves it out
    keeps it, one that changes it raises :class:`PreconditionError`."""
    bound = raw.get(PUSH_BRANCH_FIELD)
    if not isinstance(bound, str) or not bound:
        return
    new = record.setdefault(PUSH_BRANCH_FIELD, bound)
    if new != bound:
        raise PreconditionError(t("runstore.push_branch_immutable", run_id=raw.get("id") or "?", bound=bound, new=new))


def _running(record: Any) -> bool:
    return isinstance(record, dict) and record.get("status") == StepStatus.RUNNING.value


def _cancel_step(step: dict) -> None:
    """End a step of a canceled run as the engine does (ADR 0098): a running extra record is dropped, and a step
    canceled in one (a gate's fix round) is canceled as a whole, without the failure fields of its first execution."""
    extras = step.get(EXTRA_RECORDS_KEY) or []
    kept = [extra for extra in extras if not _running(extra)]
    if len(kept) != len(extras):
        step[EXTRA_RECORDS_KEY] = kept
    elif not _running(step):
        return
    step["status"] = StepStatus.CANCELED.value
    clear_failure_fields(step)


def _abort_step(step: dict, failure: Failure) -> None:
    """End a step of an aborted run: whatever still runs becomes an error, a step that already ended stays as it is."""
    for extra in step.get(EXTRA_RECORDS_KEY) or []:
        if _running(extra):
            extra["status"] = StepStatus.ERROR.value
    if _running(step):
        step["status"] = StepStatus.ERROR.value
        clear_failure_fields(step)
        step.update(failure.fields())


def _end_running_steps(raw: dict, end: Callable[[dict], None]) -> None:
    """Apply ``end`` to the steps of an ended run; some may still be stored as running (live progress)."""
    for step in raw.get("steps") or []:
        if isinstance(step, dict):
            end(step)


def _existing(raw: dict | None, run_id: str) -> dict:
    if raw is None:
        raise PreconditionError(t("runstore.run_does_not_exist", run_id=run_id))
    return raw


# Mutation of a record within a store transaction: stored state (None = missing) → new state.
Mutation = Callable[[dict | None], dict]


class BaseRunStore(ABC):
    """The run-store contract (ADR 0034 no. 3), implemented by the SQL store.

    Every write operation is a :data:`Mutation` that the backend executes atomically in :meth:`_modify`:
    read stored state exclusively → check precondition → write redacted. An
    illegal or stale transition raises :class:`PreconditionError` and leaves the run
    unchanged. Read operations return raw records (``dict``, for engine/API) or the
    typed model (:class:`~fabrikant.runs.model.Run`)."""

    # ------------------------------------------------------------ Backend primitives
    def backend(self) -> BaseRunStore:
        """The concrete backend behind this store; a single-backend store is its own backend."""
        return self

    @abstractmethod
    def _modify(self, project: str, run_id: str, mutate: Mutation) -> dict:
        """Apply ``mutate`` exclusively to the stored state and store the result
        redacted (in place, see :func:`fabrikant.observability.redact_run_record`); returns it.
        Invalid project/run ids → :class:`RunStoreError`."""

    def _modify_with_snapshot(
        self, project: str, run_id: str, mutate: Mutation, spec_snapshot: dict | None = None
    ) -> dict:
        """Apply ``mutate`` like :meth:`_modify` and store ``spec_snapshot`` with the record.

        Backends that keep snapshots override this to write both in the same transaction (the SQL
        store does), so a failure cannot leave a record without its snapshot (or vice versa). The
        default is best effort for backends that keep none: the record is written via :meth:`_modify`
        and :meth:`put_spec_snapshot`'s ``False`` ("keeps no snapshots") is ignored — the run proceeds
        without a snapshot and a resume falls back to the current spec."""
        record = self._modify(project, run_id, mutate)
        if spec_snapshot is not None:
            self.put_spec_snapshot(run_id, spec_snapshot)
        return record

    @abstractmethod
    def get_record(self, run_id: str, project: str | None = None) -> dict | None:
        """Raw record by id (optionally in the project); None if unknown or id invalid."""

    @abstractmethod
    def load_records(self, project: str | None = None, status: RunStatus | None = None) -> list[dict]:
        """Raw records (without ``steps_output``, ``project`` = storage location) of all or one project,
        optionally only with ``status``; unsorted. Unreadable records are skipped."""

    @abstractmethod
    def load_report(self, project: str | None = None) -> tuple[list[Run], LoadReport]:
        """Load all runs typed; those that cannot be mapped land in the report with reason."""

    # ------------------------------------------------------------ Reading
    def load_all(self, project: str | None = None) -> list[Run]:
        """All loadable runs (unsorted); unloadable records are skipped (see :meth:`load_report`)."""
        return self.load_report(project)[0]

    def get(self, run_id: str, project: str | None = None) -> Run | None:
        """Run by id (optionally in the project); None if unknown, invalid or not loadable."""
        try:
            rec = self.get_record(run_id, project)
            return parse_run(rec, project or None) if rec is not None else None
        except (RecordError, RunStoreError):
            return None

    @abstractmethod
    def loop_triggers(self, project: str, loop: str, statuses: tuple[str, ...] | None = None) -> set[str]:
        """Trigger strings of all runs of ``project``/``loop`` (optionally only with one of the ``statuses``)."""

    @abstractmethod
    def search(self, query: RunQuery) -> list[Run]:
        """Hits of ``query`` (same semantics as :meth:`RunQuery.matches`), newest first
        (:func:`~fabrikant.runs.query.sort_key`), at most ``query.limit + 1`` (the surplus one indicates a
        next page).

        Records with an unknown status cannot be represented in the model and are therefore not
        in the hits (visible only via :meth:`load_report`, ADR 0034)."""

    # ------------------------------------------------------------ Run leases (ADR 0075 stage 2)
    # The defaults mean "no store lease" (degraded to the host-local file lease): only the SQL
    # store keeps heartbeat rows (``run_leases`` table, migration 0014). ``owner`` is an opaque
    # per-process token; ``heartbeat`` is epoch seconds of the last renewal.
    def run_lease_claim(self, project: str, run_id: str, owner: str, heartbeat: float) -> bool | None:
        """Take over the run's store lease if free, stale or already ours.

        True = claimed (renew while running), False = a fresh foreign lease stands,
        None = this store keeps no leases (caller continues without one)."""
        return None

    def run_lease_renew(self, project: str, run_id: str, owner: str, heartbeat: float) -> bool:
        """Renew our store lease; False if it is gone or was taken over (lost)."""
        return False

    def run_lease_release(self, project: str, run_id: str, owner: str | None = None) -> None:
        """Delete the store lease if it is ours (``owner=None``: whoever holds it — reaper cleanup)."""
        return None

    def run_lease(self, project: str, run_id: str) -> tuple[str, float] | None:
        """``(owner, heartbeat)`` of the run's store lease; None if there is none."""
        return None

    # ------------------------------------------------------------ Loop states (pause, ADR 0019)
    # Current pause/disable state per (project, loop) plus the append-only audit trail — in the store
    # since #86 (was state/run-states.json + run-state-changes.jsonl). ``loop=None`` = project level;
    # stored rows carry ``loop = ''`` for that. Only ``paused``/``disabled`` are stored (``active`` = no row).
    # The default backend keeps no loop states and says so loudly instead of losing them silently.
    def _no_loop_states(self) -> None:
        raise RunStoreError("this store backend keeps no loop states")

    def loop_states(self) -> dict[str, LoopState]:
        """Current non-active states: key ``project`` or ``project/loop`` → :class:`LoopState`."""
        self._no_loop_states()
        return {}  # pragma: no cover - _no_loop_states always raises

    def loop_state_change(
        self, project: str, loop: str | None, state: str, *, until: str | None, now: datetime, actor: str
    ) -> str:
        """Set the state of a project/loop atomically with its audit row; returns the previous
        *effective* state (an expired ``until`` counts as ``active``). ``active`` deletes the row."""
        self._no_loop_states()
        return ""  # pragma: no cover - _no_loop_states always raises

    def loop_state_resume_expired(self, *, now: datetime, actor: str = "auto-resume") -> list[ResumedState]:
        """Delete every state whose ``until`` has passed (one transaction, audit row each);
        returns each affected key with the state it had inside that same transaction."""
        self._no_loop_states()
        return []  # pragma: no cover - _no_loop_states always raises

    def loop_state_put(
        self, project: str, loop: str | None, state: str, until: str | None, *, if_absent: bool = False
    ) -> bool:
        """Raw upsert of a loop-state row without an audit entry (legacy import / tests).
        ``if_absent=True``: keep an existing row. Returns True if the row was written."""
        self._no_loop_states()
        return False  # pragma: no cover - _no_loop_states always raises

    def loop_state_changes(self) -> list[LoopStateChange]:
        """Audit trail in insertion order."""
        self._no_loop_states()
        return []  # pragma: no cover - _no_loop_states always raises

    def loop_state_changes_import(self, records: list[LoopStateChange]) -> None:
        """Append legacy audit records verbatim,
        idempotently: a record whose full key (ts/actor/project/loop/from/to/until) is already
        stored is skipped, so a second instance re-importing the same legacy file adds no duplicates."""
        self._no_loop_states()

    # ------------------------------------------------------------ Branch overrides (ADR 0004)
    # Runtime target branch per project, laid over the spec default at load time — in the store
    # since the remaining-state migration (was state/branch-overrides.json). No row = spec default.
    def _no_branch_overrides(self) -> None:
        raise RunStoreError("this store backend keeps no branch overrides")

    def branch_overrides(self) -> dict[str, str]:
        """Current overrides: project → branch."""
        self._no_branch_overrides()
        return {}  # pragma: no cover - _no_branch_overrides always raises

    def branch_override_put(self, project: str, branch: str, *, if_absent: bool = False) -> bool:
        """Upsert a project's override branch. ``if_absent=True``: keep an existing row.
        Returns True if the row was written."""
        self._no_branch_overrides()
        return False  # pragma: no cover - _no_branch_overrides always raises

    def branch_override_delete(self, project: str) -> bool:
        """Remove a project's override (falls back to the spec default). Returns True if one existed."""
        self._no_branch_overrides()
        return False  # pragma: no cover - _no_branch_overrides always raises

    # ------------------------------------------------------------ Active LLM (ADR 0052)
    # The provider + model picked at runtime (UI/API) — in the store since the remaining-state
    # migration (was state/active_llm). No row = the configured default provider applies.
    def _no_active_llm(self) -> None:
        raise RunStoreError("this store backend keeps no active LLM choice")

    def active_llm(self) -> ActiveLlm | None:
        """The persisted choice, or None if none was made."""
        self._no_active_llm()
        return None  # pragma: no cover - _no_active_llm always raises

    def active_llm_put(self, choice: ActiveLlm, *, if_absent: bool = False) -> bool:
        """Persist the choice (empty provider: :class:`InvalidRecordError` via the DB CHECK).
        ``if_absent=True``: keep an existing choice. Returns True if the row was written."""
        self._no_active_llm()
        return False  # pragma: no cover - _no_active_llm always raises

    # ------------------------------------------------------------ Spec snapshot (ADR 0075 stage 2)
    # The run's spec snapshot (expanded spec + referenced files, fabrikant.spec_snapshot) lives apart from
    # the run record, keyed by run id: listings never load it, the orchestrator job and a resume read it.
    # The defaults keep no snapshot (a backend without the table): put returns False, get returns None.
    def put_spec_snapshot(self, run_id: str, snapshot: dict) -> bool:
        """Store ``snapshot`` (a :func:`fabrikant.spec_snapshot.build_snapshot` dict) with the run.

        True when stored (replacing any previous one); False when this store keeps no snapshots."""
        return False

    def get_spec_snapshot(self, run_id: str) -> dict | None:
        """The snapshot stored with the run, or None (unknown run / none stored / unsupported here)."""
        return None

    # ------------------------------------------------------------ Writing (ADR 0034, step 2)
    def _write_with_precondition(
        self,
        project: str,
        run_id: str,
        record: dict,
        *,
        create: bool = False,
        allow_missing: bool = False,
        expect: RunStatus | None = None,
        spec_snapshot: dict | None = None,
    ) -> dict:
        """Write a record if the precondition holds on the stored state.

        ``create=True``: the run must not exist (new creation). ``allow_missing=True``: it
        may be missing (new creation without existence check, e.g. queued placeholder that `run_loop`
        overwrites at start). Otherwise the stored status must be able to transition
        to the record status per ``RUN_TRANSITIONS`` (see :func:`_check_transition`, ``expect``:
        expected status). ``spec_snapshot`` (a fresh run's snapshot, ADR 0075 stage 2) is stored with
        the record — atomically where the backend keeps snapshots, best effort where it keeps none
        (see :meth:`_modify_with_snapshot`). Returns the passed record; :class:`PreconditionError` if
        violated."""

        def mutate(raw: dict | None) -> dict:
            if create:
                if raw is not None:
                    raise PreconditionError(
                        t("runstore.run_already_exists_status", run_id=run_id, v2=raw.get("status"))
                    )
            elif raw is None:
                if not allow_missing:
                    raise PreconditionError(t("runstore.run_does_not_exist", run_id=run_id))
            else:
                _check_transition(raw, record, expect)
                _keep_push_branch(raw, record)
            return record

        return self._modify_with_snapshot(project, run_id, mutate, spec_snapshot)

    def create(self, project: str, run_id: str, record: dict, *, spec_snapshot: dict | None = None) -> dict:
        """Create a new record; the run must not exist (otherwise :class:`PreconditionError`).
        ``spec_snapshot`` is stored atomically with the record where supported (see :meth:`write`)."""
        return self._write_with_precondition(project, run_id, record, create=True, spec_snapshot=spec_snapshot)

    def write(
        self,
        project: str,
        run_id: str,
        record: dict,
        *,
        allow_missing: bool = False,
        expect: RunStatus | None = None,
        spec_snapshot: dict | None = None,
    ) -> dict:
        """Write a record (engine checkpoints); the transition from the stored status must be allowed per
        ``RUN_TRANSITIONS`` (or identical for a non-terminal status).

        ``allow_missing=True``: the run may also be missing (new creation, e.g. queued placeholder
        that `run_loop` overwrites at start). ``expect``: the stored status must be exactly
        this (otherwise :class:`PreconditionError`). ``spec_snapshot`` (a fresh run's snapshot,
        ADR 0075 stage 2) is stored with the record in the same transaction where the backend keeps
        snapshots; a backend that keeps none ignores it and the write still succeeds."""
        return self._write_with_precondition(
            project, run_id, record, allow_missing=allow_missing, expect=expect, spec_snapshot=spec_snapshot
        )

    def approve(self, project: str, run_id: str, record: dict, actor: str | None = None) -> dict:
        """Approval audit: set ``approved_by`` (status stays ``needs_approval``).

        Only from ``needs_approval``. ``approved_by`` is pure audit, no lock: if the
        resume fails afterwards (or is discarded), it may be approved or rejected again.
        Only the resume itself is exclusive (``needs_approval → running`` with ``expect``, see
        :meth:`write`) — a concurrent reject wins or loses there."""
        if actor:
            record["approved_by"] = actor
        record["status"] = RunStatus.NEEDS_APPROVAL.value
        return self._write_with_precondition(project, run_id, record, expect=RunStatus.NEEDS_APPROVAL)

    def reject(self, project: str, run_id: str, record: dict, actor: str | None = None) -> dict:
        """Decide rejection: set status ``rejected`` + ``rejected_by``.

        Only from ``needs_approval`` — also with a waiting approval (``approval_queued``):
        the worker checks the status after acquiring the slot and no longer resumes. The
        queue marker is removed."""
        if actor:
            record["rejected_by"] = actor
        record["status"] = RunStatus.REJECTED.value
        record.pop("approval_queued", None)
        return self._write_with_precondition(project, run_id, record, expect=RunStatus.NEEDS_APPROVAL)

    def mark_approval_queued(self, project: str, run_id: str, record: dict, actor: str | None = None) -> dict:
        """Approval queued (no slot free): set ``approval_queued`` + ``approved_by`` (ADR 0015).

        Only from ``needs_approval`` (otherwise :class:`PreconditionError`)."""
        record["approval_queued"] = config.utcnow().isoformat()
        if actor:
            record["approved_by"] = actor
        record["status"] = RunStatus.NEEDS_APPROVAL.value
        return self._write_with_precondition(project, run_id, record, expect=RunStatus.NEEDS_APPROVAL)

    def revoke_approval(self, project: str, run_id: str) -> dict:
        """Revoke approval without a resume having begun (worker not started or
        discarded): clear ``approved_by``, remove ``approval_queued``.

        Read-modify-write, only from ``needs_approval`` — a run that has meanwhile been resumed or
        rejected stays untouched (:class:`PreconditionError`)."""

        def mutate(raw: dict | None) -> dict:
            raw = _existing(raw, run_id)
            _require_status(raw, run_id, RunStatus.NEEDS_APPROVAL)
            raw["approved_by"] = None
            raw.pop("approval_queued", None)
            return raw

        return self._modify(project, run_id, mutate)

    def attach_decision_request(
        self, project: str, run_id: str, request_id: str, *, reference: dict | None = None
    ) -> dict:
        """Let a paused run wait on a decision request (the one migration of open run approvals, ADR 0078 stage 2):
        set ``approval.decision_request`` (read-modify-write) — or, with ``reference``, replace the approval record
        by it (``step_run``: the request holds what is decided, the run only the reference). Only from
        ``needs_approval``, only for a run that waits on no request and whose approval was not given yet
        (``approved_by``/``approval_queued``: its resume is pending) — otherwise :class:`PreconditionError`."""

        def mutate(raw: dict | None) -> dict:
            raw = _existing(raw, run_id)
            _require_status(raw, run_id, RunStatus.NEEDS_APPROVAL)
            stored = raw.get("approval")
            approval: dict = stored if isinstance(stored, dict) else {}
            if approval.get("decision_request") or raw.get("approved_by") or raw.get("approval_queued"):
                raise PreconditionError(t("runstore.run_approval_taken", run_id=run_id))
            raw["approval"] = {**(reference or approval), "decision_request": request_id}
            return raw

        return self._modify(project, run_id, mutate)

    def update_fields(self, project: str, run_id: str, fields: dict) -> dict:
        """Complement an existing record with ``fields`` (read-modify-write).

        The stored state is re-read and only the passed fields are set —
        intermediate changes (e.g. ``approved_by``/``approval_queued`` by an
        approve) are not lost. The status stays unchanged; a missing run
        raises :class:`PreconditionError`."""

        def mutate(raw: dict | None) -> dict:
            raw = _existing(raw, run_id)
            updated = {**raw, **fields}
            _keep_push_branch(raw, updated)
            return updated

        return self._modify(project, run_id, mutate)

    def reap(self, project: str, run_id: str, *, error: str) -> dict:
        """Abort a running run from outside (reaper, dead-man's switch): :meth:`abort` as ``interrupted``."""
        return self.abort(project, run_id, error=error, failure=Failure(FailureKind.INTERRUPTED))

    def abort(self, project: str, run_id: str, *, error: str, failure: Failure) -> dict:
        """End a running run as ``error`` without writing its record as a whole.

        Read-modify-write: only the error fields are applied to the current stored state (also to a
        step it still holds as running), an intermediate engine checkpoint is not lost. Only from
        ``running`` — a run the engine has already ended is not overwritten
        (otherwise :class:`PreconditionError`)."""

        def mutate(raw: dict | None) -> dict:
            raw = _existing(raw, run_id)
            _require_status(raw, run_id, RunStatus.RUNNING)
            raw["status"] = RunStatus.ERROR.value
            raw["error"] = error
            raw.update(failure.fields())
            raw["finished"] = config.utcnow().isoformat()
            _end_running_steps(raw, lambda step: _abort_step(step, failure))
            return raw

        return self._modify(project, run_id, mutate)

    def request_cancel(self, project: str, run_id: str, *, actor: str | None = None, note: str | None = None) -> dict:
        """Record a cancel request (ADR 0098): ``cancel_requested_at``/``cancel_requested_by``/``note``.

        Read-modify-write, only for a run that has not finished yet (``queued``/``running``/
        ``needs_approval``); a terminal run cannot be cancelled (otherwise
        :class:`PreconditionError`). Idempotent: a repeated request updates the timestamp/actor."""

        def mutate(raw: dict | None) -> dict:
            raw = _existing(raw, run_id)
            try:
                status = RunStatus(raw.get("status"))
            except ValueError as e:
                raise RunStoreError(f"corrupt run record: unknown status {raw.get('status')!r}") from e
            if status in TERMINAL_RUN_STATUSES:
                raise PreconditionError(t("runstore.run_cannot_cancel_terminal", run_id=run_id, v2=status.value))
            raw["cancel_requested_at"] = config.utcnow().isoformat()
            if actor:
                raw["cancel_requested_by"] = actor
            if note:
                raw["cancel_requested_note"] = note
            return raw

        return self._modify(project, run_id, mutate)

    def book_canceled(self, project: str, run_id: str) -> dict:
        """Book a run as ``canceled`` (terminal, ADR 0098): read-modify-write.

        Only from ``queued``/``running``/``needs_approval``. The orchestrator calls this after it has
        stopped the execution (partial output already flushed, ADR 0081). The cancel request fields
        stay in the record as audit; a canceled run carries no ``failure_kind`` (it is no failure)."""

        def mutate(raw: dict | None) -> dict:
            raw = _existing(raw, run_id)
            try:
                status = RunStatus(raw.get("status"))
            except ValueError as e:
                raise RunStoreError(f"corrupt run record: unknown status {raw.get('status')!r}") from e
            if status not in (RunStatus.QUEUED, RunStatus.RUNNING, RunStatus.NEEDS_APPROVAL):
                raise PreconditionError(t("runstore.run_cannot_cancel_terminal", run_id=run_id, v2=status.value))
            raw["status"] = RunStatus.CANCELED.value
            raw["finished"] = config.utcnow().isoformat()
            raw.pop("approval_queued", None)
            _end_running_steps(raw, _cancel_step)
            return raw

        return self._modify(project, run_id, mutate)


def _check_ids(project: str, run_id: str) -> None:
    """Invalid project/run ids (path traversal) → :class:`RunStoreError`."""
    if not valid_project(project):
        raise RunStoreError(t("runstore.invalid_project_name", project=project))
    if not valid_run_id(run_id):
        raise RunStoreError(t("runstore.invalid_run_id", run_id=run_id))


class _LazySqlStore:
    """Resolves the SQL store lazily on every attribute access.

    ``config.db_url()`` is read at call time (tests swap the URL per test), and the SQL store is
    created — and migrated — once per DB URL (:func:`fabrikant.runs.store_sql.store_for_url`), so
    modules can bind :data:`STORE` at import without importing SQLAlchemy eagerly."""

    def backend(self) -> BaseRunStore:
        from .store_sql import store_for_url  # local: load SQLAlchemy only when used

        return store_for_url(config.db_url())

    def __getattr__(self, name: str) -> Any:
        return getattr(self.backend(), name)


# Shared store instance: runs are only read and written via the store (ADR 0034).
STORE: BaseRunStore = cast(BaseRunStore, _LazySqlStore())


def sql_store(store: BaseRunStore | None = None) -> SqlRunStore:
    """Typed SQL backend behind ``store`` (default :data:`STORE`) for SQL-only members.

    The shared store is typed as the backend-neutral :class:`BaseRunStore`; the SQL session log,
    artifact chunks and run-log chunks reach :class:`~fabrikant.runs.store_sql.SqlRunStore` members
    through this accessor. The lazy store resolves ``config.db_url()`` at call time."""
    return cast("SqlRunStore", (STORE if store is None else store).backend())
