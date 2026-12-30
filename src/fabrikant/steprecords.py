"""Extra visible step records (ADR 0097): executions a step produces besides its own record.

A loop step owns exactly one record in ``record["steps"]`` (its position is the step index the
engine resumes, aborts and checkpoints by). Executions the engine runs *on behalf of* that step —
a gate's fix-round agent session and gate re-run — are appended to the step record's
``extra_records`` list instead, each with its own name, status, output, summary, duration and
usage. The producing step's own record stays as it ran (a failed gate keeps its original output);
:func:`effective_status` / :func:`effective_summary` tell what the step finally amounted to.
Generic on purpose, so other hidden sub-executions (e.g. the pr_review fix rounds, #621) can
surface the same way.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from .failures import from_result
from .runmodel import FAILED_STEP_STATUSES, Step, StepStatus, TimeoutReason

EXTRA_RECORDS_KEY = "extra_records"  # step record key: list of extra record dicts (store: table step_records)


# Failure fields of a step record: only on a failed step (the store refuses them on other statuses).
FAILURE_FIELDS = ("failure_kind", "retry_after", "retry_blocked", "timeout_reason")


def clear_failure_fields(step_record: dict) -> None:
    """Remove the failure fields of an earlier execution from a step record."""
    for key in FAILURE_FIELDS:
        step_record.pop(key, None)


class RecordKind(StrEnum):
    """Stable machine-readable kind of an extra step record."""

    FIX = "fix"  # gate-fix or pr_review fix session
    RETRY = "retry"  # gate re-run
    REVIEW_ROUND = "review_round"  # later pr_review review round
    CHECK = "check"  # pr_review fix check


def parse_record_kind(value: object) -> RecordKind | None:
    """The record kind of a stored value; missing or unknown values are ignored (None, not counted)."""
    if not value:
        return None
    try:
        return RecordKind(str(value))
    except ValueError:
        return None


# Fixed English visible names of extra records (never localized; stored names stay stable across languages).
FIX_RECORD_NAME = "{name} · fix {n}"
RETRY_RECORD_NAME = "{name} · retry {n}"
REVIEW_ROUND_RECORD_NAME = "{name} · round {n}"
CHECK_RECORD_NAME = "{name} · check {n}"
_RECORD_NAME_TEMPLATES: Mapping[RecordKind, str] = {
    RecordKind.FIX: FIX_RECORD_NAME,
    RecordKind.RETRY: RETRY_RECORD_NAME,
    RecordKind.REVIEW_ROUND: REVIEW_ROUND_RECORD_NAME,
    RecordKind.CHECK: CHECK_RECORD_NAME,
}
RUNNING_STEP_CTX = "_running_step"  # engine-internal ctx: the :class:`RunningStep` of the current handler call
LIVE_EXTRAS_CTX = "_live_extras"  # engine-internal ctx: live publisher for a step's extra records while it runs
_FAILED_STATUS_VALUES = frozenset(s.value for s in FAILED_STEP_STATUSES)
_TIMEOUT_REASON_VALUES = frozenset(r.value for r in TimeoutReason)


def extra_record_name(name: str, kind: RecordKind, n: int) -> str:
    """Fixed English visible name of an extra record of ``kind`` for ``name`` and round/check ``n``."""
    return _RECORD_NAME_TEMPLATES[kind].format(name=name, n=n)


def fix_record_name(name: str, n: int) -> str:
    """Fixed English visible name of a fix-session record."""
    return extra_record_name(name, RecordKind.FIX, n)


def retry_record_name(name: str, n: int) -> str:
    """Fixed English visible name of a gate re-run record."""
    return extra_record_name(name, RecordKind.RETRY, n)


def review_round_record_name(name: str, n: int) -> str:
    """Fixed English visible name of a later review-round record."""
    return extra_record_name(name, RecordKind.REVIEW_ROUND, n)


def check_record_name(name: str, n: int) -> str:
    """Fixed English visible name of a fix-check record."""
    return extra_record_name(name, RecordKind.CHECK, n)


@dataclass(frozen=True)
class ExtraRecord:
    """One extra visible execution of a step (record dict shape at the JSON/store boundary)."""

    name: str
    type: str
    status: str
    duration_s: float
    summary: str = ""
    output: str = ""
    failure_kind: str | None = None
    timeout_reason: str | None = None
    progress: dict | None = None
    usage: dict | None = None
    kind: RecordKind | None = None  # stable machine-readable kind; None on legacy/unknown records

    @classmethod
    def from_result(
        cls, name: str, step_type: str, res: dict, duration_s: float, *, kind: RecordKind | None = None
    ) -> ExtraRecord:
        """Record of a step-handler result (``ok``/``summary``/``output``/``usage``; failures classified).

        A failed result may name its terminal status (``fail``/``timeout``/``error``); otherwise it is
        recorded as ``fail``. ``kind`` is the stable machine-readable record kind."""
        ok = bool(res.get("ok", True))
        if ok:
            status = StepStatus.PASS.value
        else:
            status = str(res.get("status") or StepStatus.FAIL.value)
            if status not in _FAILED_STATUS_VALUES:
                status = StepStatus.FAIL.value
        usage = res.get("usage")
        reason = res.get("timeout_reason")
        progress = res.get("progress")
        return cls(
            name=name,
            type=step_type,
            status=status,
            duration_s=round(duration_s, 2),
            summary=str(res.get("summary") or ""),
            output=str(res.get("output") or ""),
            failure_kind=None if ok else from_result(res).kind.value,
            timeout_reason=reason if isinstance(reason, str) and reason in _TIMEOUT_REASON_VALUES else None,
            progress=dict(progress) if isinstance(progress, Mapping) and progress else None,
            usage=usage if isinstance(usage, dict) and usage else None,
            kind=kind,
        )

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ExtraRecord:
        """The record from its stored dict shape (inverse of :meth:`to_dict`, tolerant of legacy data)."""
        duration = data.get("duration_s")
        usage = data.get("usage")
        reason = data.get("timeout_reason")
        progress = data.get("progress")
        return cls(
            name=str(data.get("name") or ""),
            type=str(data.get("type") or ""),
            status=str(data.get("status") or "pass"),
            duration_s=round(float(duration), 2) if isinstance(duration, (int, float)) else 0.0,
            summary=str(data.get("summary") or ""),
            output=str(data.get("output") or ""),
            failure_kind=data.get("failure_kind"),
            timeout_reason=reason if isinstance(reason, str) and reason in _TIMEOUT_REASON_VALUES else None,
            progress=dict(progress) if isinstance(progress, Mapping) and progress else None,
            usage=usage if isinstance(usage, dict) and usage else None,
            kind=parse_record_kind(data.get("kind")),
        )

    def to_dict(self) -> dict[str, Any]:
        """The record dict as stored in ``extra_records`` (unset optional fields omitted)."""
        out: dict[str, Any] = {
            "name": self.name,
            "type": self.type,
            "status": self.status,
            "duration_s": self.duration_s,
            "summary": self.summary,
            "output": self.output,
        }
        if self.failure_kind is not None:
            out["failure_kind"] = self.failure_kind
        if self.timeout_reason is not None:
            out["timeout_reason"] = self.timeout_reason
        if self.progress is not None:
            out["progress"] = self.progress
        if self.usage is not None:
            out["usage"] = self.usage
        if self.kind is not None:
            out["kind"] = self.kind.value
        return out


@dataclass(frozen=True)
class RunningStep:
    """The step a handler runs for: how it stores output that must outlive the process, and finds it again.

    Step names need not be unique, so ``occurrence`` counts the steps of the same name and type before this one."""

    name: str
    type: str
    occurrence: int
    save_output: Callable[[str], None]  # writes the step's output to the run store at once, not at the step's end

    @classmethod
    def last_of(cls, steps: Sequence[Mapping[str, Any]], save_output: Callable[[str], None]) -> RunningStep:
        """The step whose record is the last of ``steps``, the run's step records so far."""
        name, step_type = str(steps[-1].get("name")), str(steps[-1].get("type"))
        return cls(name, step_type, len(_same_steps(steps, name, step_type)) - 1, save_output)

    def output_in(self, record: Mapping[str, Any]) -> str:
        """The stored output of this step in ``record``, a run of the same loop ("" if there is none)."""
        same = _same_steps(record.get("steps") or [], self.name, self.type)
        return str(same[self.occurrence].get("output") or "") if self.occurrence < len(same) else ""


def _same_steps(steps: Sequence[Mapping[str, Any]], name: str, step_type: str) -> list[Mapping[str, Any]]:
    return [s for s in steps if s.get("name") == name and s.get("type") == step_type]


def append_extra(step_record: dict, extra: ExtraRecord) -> None:
    """Append ``extra`` to the step record's ``extra_records`` list."""
    step_record.setdefault(EXTRA_RECORDS_KEY, []).append(extra.to_dict())


def _deciding_extra(step_record: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """The last extra record of the step's own type, or None (a fix session never decides the outcome).

    A ``canceled`` base record is authoritative: a cancel that lands after an earlier retry failed
    (ADR 0098) still leaves the step canceled, not failed."""
    if str(step_record.get("status") or "") == StepStatus.CANCELED.value:
        return None
    step_type = step_record.get("type")
    for extra in reversed(step_record.get(EXTRA_RECORDS_KEY) or []):
        if isinstance(extra, Mapping) and extra.get("status") and extra.get("type") == step_type:
            return extra
    return None


def effective_status(step_record: Mapping[str, Any]) -> str:
    """What the step finally amounted to: the last extra record of the step's own type, else its own status.

    Only a re-run of the step (same type as the parent, e.g. a gate's ``retry`` shell record) can decide
    the outcome; a fix-session record (type ``agent``) never turns a failed gate green. A gate that
    failed and passed on its retry record is effectively ``pass``, although its own record keeps
    ``fail`` with the original output. A base record canceled after the extra records stays ``canceled``."""
    extra = _deciding_extra(step_record)
    return str(extra["status"]) if extra is not None else str(step_record.get("status") or "")


def effective_summary(step_record: Mapping[str, Any]) -> str:
    """Summary of the deciding attempt (the extra re-run when there is one, else the step's own)."""
    extra = _deciding_extra(step_record)
    return str(extra.get("summary") or "") if extra is not None else str(step_record.get("summary") or "")


def effective_timeout_reason(step_record: Mapping[str, Any]) -> str | None:
    """Timeout reason of the step's own record, else of its deciding re-run (ADR 0097, #675)."""
    reason = step_record.get("timeout_reason")
    if isinstance(reason, str) and reason in _TIMEOUT_REASON_VALUES:
        return reason
    extra = _deciding_extra(step_record)
    if extra is None:
        return None
    reason = extra.get("timeout_reason")
    return reason if isinstance(reason, str) and reason in _TIMEOUT_REASON_VALUES else None


def is_fix_round(record: Step) -> bool:
    """True if ``record`` is an ``agent`` extra record carrying :attr:`RecordKind.FIX`.

    Counting depends only on the stored kind: legacy records without a known kind (including ones stored
    earlier under German names) are not counted."""
    return record.type == "agent" and record.kind == RecordKind.FIX


def step_rounds(step: Step) -> tuple[int, list[float]]:
    """Fix rounds of a stored step and the round durations its fix-session records carry.

    Counts one round per fix session (a gate fix round also has a gate re-run record, not counted
    again); review iterations and retries are never rounds. Missing, non-finite or negative
    durations are omitted from the duration list."""
    count = 0
    durations: list[float] = []
    for record in step.extra_records:
        if not is_fix_round(record):
            continue
        count += 1
        if record.duration_s is not None and math.isfinite(record.duration_s) and record.duration_s >= 0:
            durations.append(record.duration_s)
    return count, durations
