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
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from . import i18n
from .failures import from_result
from .runmodel import FAILED_STEP_STATUSES, Step, StepStatus

EXTRA_RECORDS_KEY = "extra_records"  # step record key: list of extra record dicts (store: table step_records)
FIX_RECORD_KIND = "fix"  # extra-record kind of a gate-fix or pr_review fix session
RETRY_RECORD_KIND = "retry"  # extra-record kind of a gate re-run
REVIEW_RECORD_KIND = "review_round"  # extra-record kind of a later pr_review review round
CHECK_RECORD_KIND = "check"  # extra-record kind of a pr_review fix check
_FIX_RECORD_NAME_KEYS = ("gate_fix.fix_name", "steps.pr_review.fix_record_name")  # legacy localized names
RUNNING_STEP_CTX = "_running_step"  # engine-internal ctx: the :class:`RunningStep` of the current handler call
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
    kind: str = ""  # stable machine-readable kind (e.g. ``fix``); empty on legacy records

    @classmethod
    def from_result(cls, name: str, step_type: str, res: dict, duration_s: float, *, kind: str = "") -> ExtraRecord:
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
        return cls(
            name=name,
            type=step_type,
            status=status,
            duration_s=round(duration_s, 2),
            summary=str(res.get("summary") or ""),
            output=str(res.get("output") or ""),
            failure_kind=None if ok else from_result(res).kind.value,
            usage=usage if isinstance(usage, dict) and usage else None,
            kind=kind,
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
        if self.kind:
            out["kind"] = self.kind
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


def _name_pattern(template: str) -> re.Pattern[str]:
    """Regex matching one localized record-name template (``{gate}``/``{step_name}`` and ``{n}``)."""
    pattern = re.escape(template)
    for placeholder, group in (("{n}", r"\d+"), ("{gate}", r".+?"), ("{step_name}", r".+?")):
        pattern = pattern.replace(re.escape(placeholder), group)
    return re.compile(pattern)


@lru_cache(maxsize=16)
def _patterns_for(templates: tuple[str, ...]) -> tuple[re.Pattern[str], ...]:
    """Compiled regexes for one sorted tuple of localized record-name templates."""
    return tuple(_name_pattern(template) for template in templates)


def _fix_name_patterns() -> tuple[re.Pattern[str], ...]:
    """Legacy fix-session record-name patterns across every catalog exposed by :mod:`fabrikant.i18n`."""
    templates = tuple(
        sorted({catalog[key] for catalog in i18n.CATALOGS.values() for key in _FIX_RECORD_NAME_KEYS if key in catalog})
    )
    return _patterns_for(templates)


def is_fix_round(step_type: str, record: Step) -> bool:
    """True if ``record`` is a fix session of a gate-fix or ``pr_review`` round.

    New records carry the stable :data:`FIX_RECORD_KIND`; records stored before that fall back to
    the localized fix-session names across the catalogs (never summary or output text). Fix sessions
    are ``agent`` extra records (ADR 0097, ADR 0039); on a shell gate every legacy agent extra
    record is a fix session."""
    if record.type != "agent":
        return False
    if record.kind:
        return record.kind == FIX_RECORD_KIND
    if any(pattern.fullmatch(record.name) for pattern in _fix_name_patterns()):
        return True
    return step_type == "shell"


def step_rounds(step: Step) -> tuple[int, list[float]]:
    """Fix rounds of a stored step and the round durations its fix-session records carry.

    Counts one round per fix session (a gate fix round also has a gate re-run record, not counted
    again); review iterations and retries are never rounds. Missing, non-finite or negative
    durations are omitted from the duration list."""
    count = 0
    durations: list[float] = []
    for record in step.extra_records:
        if not is_fix_round(step.type, record):
            continue
        count += 1
        if record.duration_s is not None and math.isfinite(record.duration_s) and record.duration_s >= 0:
            durations.append(record.duration_s)
    return count, durations
