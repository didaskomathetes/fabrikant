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

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .failures import from_result
from .runmodel import FAILED_STEP_STATUSES, StepStatus

EXTRA_RECORDS_KEY = "extra_records"  # step record key: list of extra record dicts (store: table step_records)
_FAILED_STATUS_VALUES = frozenset(s.value for s in FAILED_STEP_STATUSES)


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
    usage: dict | None = None

    @classmethod
    def from_result(cls, name: str, step_type: str, res: dict, duration_s: float) -> ExtraRecord:
        """Record of a step-handler result (``ok``/``summary``/``output``/``usage``; failures classified).

        A failed result may name its terminal status (``fail``/``timeout``/``error``); otherwise it is
        recorded as ``fail``."""
        ok = bool(res.get("ok", True))
        if ok:
            status = StepStatus.PASS.value
        else:
            status = str(res.get("status") or StepStatus.FAIL.value)
            if status not in _FAILED_STATUS_VALUES:
                status = StepStatus.FAIL.value
        usage = res.get("usage")
        return cls(
            name=name,
            type=step_type,
            status=status,
            duration_s=round(duration_s, 2),
            summary=str(res.get("summary") or ""),
            output=str(res.get("output") or ""),
            failure_kind=None if ok else from_result(res).kind.value,
            usage=usage if isinstance(usage, dict) and usage else None,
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
        if self.usage is not None:
            out["usage"] = self.usage
        return out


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
