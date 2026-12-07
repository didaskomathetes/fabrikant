"""Kind ``step_run``: a run gate as a decision request (ADR 0078, "Stage 2: ``step_run``").

Every gate of a run that is not already a request — ``approval: true``, ``approval_when`` (ADR 0017), a dynamic gate
(a step result ``needs_approval`` without a request, ADR 0010; ``human_gate`` is one) and the tier gate of a T2+
loop — becomes a blocking ``step_run`` request that the engine makes when the run reaches the gate
(:func:`create_for_gate`). The subject is the gate as the engine saw it (:func:`subject_for`); the run's approval
record holds only a reference to the request (:func:`reference`).

The response is approve (a note is optional) or reject (a note is required). The effect is ``internal``: nothing
beyond the stored decision; the woken run resumes at the gate (``applied``) or ends ``rejected``
(:func:`ends_run`). A rejection's note reaches the next attempt at the same work — a later run of the same loop on
the same trigger key — as trusted input (:func:`earlier_rejection`, :meth:`StepRun.prompt_block`).

Only the engine (and the migration) create ``step_run`` requests: the API and MCP refuse to
(:attr:`StepRun.client_creatable`).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from .. import config
from ..approval import ApprovalRequest
from ..i18n import t
from ..runmodel import TIER_APPROVAL_STEP, ApprovalReason, DecisionStatus
from ..secrets import secret_shapes
from . import store as _store
from .kinds import EffectClass, Kind, register_kind
from .model import Actor, DecisionRequest, RequestInvalid
from .runlink import human_decision_block, waiting_on

KIND = "step_run"
#: Why the run waits (``subject.gate``): the step's ``approval: true``, its ``approval_when``, a dynamic gate the step
#: set at runtime, ``human_gate``'s criticality, or the tier gate at the end of a T2+ loop.
GATE_APPROVAL = "approval"
GATE_APPROVAL_WHEN = "approval_when"
GATE_DYNAMIC = "dynamic"
GATE_HUMAN_GATE = "human_gate"
GATE_TIER = "tier"
GATES = (GATE_APPROVAL, GATE_APPROVAL_WHEN, GATE_DYNAMIC, GATE_HUMAN_GATE, GATE_TIER)
#: Run-approval reasons that become a ``step_run`` request (an escalation is ``human_input``).
GATE_REASONS = frozenset({ApprovalReason.STEP, ApprovalReason.GATE, ApprovalReason.TIER, ApprovalReason.CRITICALITY})
#: Name of the synthetic step of the tier gate (``engine._tier_gate``).
TIER_STEP = TIER_APPROVAL_STEP
NAME_MAX_CHARS = 200
SHORT_MAX_CHARS = 500
TEXT_MAX_CHARS = 2_000
URL_MAX_CHARS = 500
#: ``why`` is the step's ``approval_reason`` (e.g. an LLM's reasoning), which the engine already caps at the size of a
#: step output (with a marker): a subject holds it whole.
WHY_MAX_CHARS = config.MAX_STEP_OUTPUT + 1_000
PERMISSIONS_MAX = 50
VALUES_MAX = 20
#: Scan depth when looking up the earlier decisions of a loop and trigger key (newest first).
LOOKUP_PAGES = 5

_TEXT_FIELDS = {
    "run_id": NAME_MAX_CHARS,
    "loop": NAME_MAX_CHARS,
    "step": NAME_MAX_CHARS,
    "condition": SHORT_MAX_CHARS,
    "why": WHY_MAX_CHARS,
    "what": TEXT_MAX_CHARS,
    "trigger": SHORT_MAX_CHARS,
    "trigger_key": SHORT_MAX_CHARS,
    "issue": URL_MAX_CHARS,
    "pr": URL_MAX_CHARS,
    "pr_title": SHORT_MAX_CHARS,
}
FIELDS = frozenset({*_TEXT_FIELDS, "gate", "step_index", "when", "values", "permissions", "tier"})
REQUIRED = ("run_id", "loop", "step")


def gate_of(reason: str, condition: str = "") -> str:
    """The subject's ``gate`` for a run approval's ``reason`` (and ``condition`` for a step gate)."""
    if reason == ApprovalReason.STEP:
        return GATE_APPROVAL_WHEN if condition else GATE_APPROVAL
    return {
        str(ApprovalReason.CRITICALITY): GATE_HUMAN_GATE,
        str(ApprovalReason.TIER): GATE_TIER,
    }.get(reason, GATE_DYNAMIC)


def subject_for(
    approval: ApprovalRequest,
    *,
    run_id: str,
    loop: str,
    step_index: int | None,
    trigger: str = "",
    trigger_key: str = "",
    when: Mapping[str, Any] | None = None,
    values: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """The subject of the gate the engine paused at: ``approval`` (the run approval it built) plus where the run waits
    (``step_index`` 1-based, ``None`` for the tier gate), the trigger and, for ``approval_when``, the configured
    expression and the values that matched it."""
    subject: dict[str, Any] = {
        "run_id": run_id,
        "loop": loop,
        "step": approval.step or TIER_STEP,
        "gate": gate_of(approval.reason, approval.condition),
        "condition": approval.condition,
        "why": approval.why,
        "what": approval.what,
        "permissions": list(approval.permissions),
        "trigger": trigger,
        "trigger_key": trigger_key,
        "issue": approval.issue,
        "pr": approval.pr,
        "pr_title": approval.pr_title,
    }
    if step_index is not None:
        subject["step_index"] = step_index
    if approval.tier is not None:
        subject["tier"] = approval.tier
    if when:
        # YAML may give numbers or booleans (`approval_when: {count: [1, 2]}`): compared as strings, stored as such.
        subject["when"] = {str(k): [str(x) for x in v] if isinstance(v, list) else str(v) for k, v in when.items()}
    if values:
        subject["values"] = {str(k): str(v) for k, v in values.items()}
    return {k: v for k, v in subject.items() if v not in ("", [], None)}


def reference(req: DecisionRequest) -> ApprovalRequest:
    """The run's approval record while it waits on ``req``: where it waits and on what, nothing that is decided (ADR
    0078, Stages 2: "the approval record of a run is replaced by a reference to its request")."""
    s = req.subject
    reason = {
        GATE_APPROVAL: ApprovalReason.STEP,
        GATE_APPROVAL_WHEN: ApprovalReason.STEP,
        GATE_DYNAMIC: ApprovalReason.GATE,
        GATE_HUMAN_GATE: ApprovalReason.CRITICALITY,
        GATE_TIER: ApprovalReason.TIER,
    }[s["gate"]]
    step = "" if s["gate"] == GATE_TIER else s["step"]
    return ApprovalRequest(reason=str(reason), step=step, decision_request=req.id)


def create_for_gate(project: str, subject: Mapping[str, Any]) -> DecisionRequest:
    """The blocking request of a run gate, made by the run itself (source ``run:<id>``)."""
    from . import service

    run_id = str(subject["run_id"])
    actor = Actor.agent(f"run:{run_id}")
    return service.create(KIND, subject, actor=actor, source=actor.name, project=project, run_id=run_id, blocks=True)


def _invalid(key: str) -> RequestInvalid:
    return RequestInvalid(t("step_run.field_invalid", key=key))


def _text(subject: Mapping[str, Any], key: str) -> str:
    value = subject.get(key, "")
    if not isinstance(value, str):
        raise _invalid(key)
    if len(value) > _TEXT_FIELDS[key]:
        raise RequestInvalid(t("step_run.too_long", key=key, limit=_TEXT_FIELDS[key]))
    return value


def _int(subject: Mapping[str, Any], key: str, minimum: int) -> int | None:
    value = subject.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise _invalid(key)
    return value


def _short_texts(raw: object, key: str, limit: int) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > limit:
        raise _invalid(key)
    if not all(isinstance(v, str) and len(v) <= SHORT_MAX_CHARS for v in raw):
        raise _invalid(key)
    return list(raw)


def _mapping(raw: object, key: str) -> dict[str, Any]:
    """``when`` (``{var: value | [values]}``) or ``values`` (``{var: value}``): short texts only."""
    if raw is None:
        return {}
    if not isinstance(raw, Mapping) or len(raw) > VALUES_MAX:
        raise _invalid(key)
    out: dict[str, Any] = {}
    for name, value in raw.items():
        if not isinstance(name, str) or not name or len(name) > NAME_MAX_CHARS:
            raise _invalid(key)
        if isinstance(value, list):
            out[name] = _short_texts(value, key, VALUES_MAX)
        elif isinstance(value, str) and len(value) <= SHORT_MAX_CHARS:
            out[name] = value
        else:
            raise _invalid(key)
    return out


def gate_label(gate: str) -> str:
    """How people name a ``gate`` (UI review, summaries)."""
    labels = {
        GATE_APPROVAL: t("step_run.gate.approval"),
        GATE_APPROVAL_WHEN: t("step_run.gate.approval_when"),
        GATE_DYNAMIC: t("step_run.gate.dynamic"),
        GATE_HUMAN_GATE: t("step_run.gate.human_gate"),
        GATE_TIER: t("step_run.gate.tier"),
    }
    return labels.get(gate, gate)


class StepRun(Kind):
    """A run gate: approve and the run continues, reject (with a note) and it ends."""

    name = KIND
    blocks = True  # the run waits on it (decision 6)
    effect = EffectClass.INTERNAL  # nothing but the stored decision and the woken run (decision 13)
    client_creatable = False  # only the engine makes one: a request no run waits on would decide nothing
    human_withdraw = False  # it would end the run without a note: a human rejects it instead

    def validate(self, subject: Mapping[str, Any], *, project: str | None, run_id: str | None = None) -> dict[str, Any]:
        if unknown := sorted(set(subject) - FIELDS):
            raise RequestInvalid(t("step_run.unknown_fields", fields=", ".join(unknown)))
        stored: dict[str, Any] = {k: v for k in _TEXT_FIELDS if (v := _text(subject, k))}
        for key in REQUIRED:
            if not stored.get(key):
                raise RequestInvalid(t("step_run.field_required", key=key))
        if stored["run_id"] != run_id:
            raise RequestInvalid(t("step_run.run_mismatch", run_id=run_id or "-"))
        if subject.get("gate") not in GATES:
            raise RequestInvalid(t("step_run.bad_gate", gate=subject.get("gate"), known=", ".join(GATES)))
        stored["gate"] = subject["gate"]
        if (index := _int(subject, "step_index", 1)) is not None:
            stored["step_index"] = index
        if (tier := _int(subject, "tier", 0)) is not None:
            stored["tier"] = tier
        if permissions := _short_texts(subject.get("permissions"), "permissions", PERMISSIONS_MAX):
            stored["permissions"] = permissions
        for key in ("when", "values"):
            if mapping := _mapping(subject.get(key), key):
                stored[key] = mapping
        # Decision 3: a secret-shaped value is refused, not masked (masking would hide part of what is approved).
        text = "\n".join(str(v) for k, v in stored.items() if k in _TEXT_FIELDS) + "\n" + "\n".join(permissions)
        if found := secret_shapes(text):
            raise RequestInvalid(t("step_run.secret", what=", ".join(found)))
        return stored

    def status_label(self, status: DecisionStatus) -> str:
        return t("step_run.status_applied") if status is DecisionStatus.APPLIED else str(status)

    def summary(self, req: DecisionRequest) -> str:
        s = req.subject
        gate = gate_label(str(s.get("gate")))
        detail = s.get("condition") or s.get("what") or ""
        return t("step_run.summary", loop=s.get("loop", ""), step=s.get("step", ""), gate=gate, detail=detail).strip()

    def review(self, req: DecisionRequest) -> dict[str, Any]:
        s = dict(req.subject)
        s["gate_label"] = gate_label(str(s.get("gate")))
        return s

    def stale_reason(self, req: DecisionRequest) -> str:
        """Stale once the run no longer waits on the request (it ended, was deleted or waits on another one). Not
        while the run is ``running`` (it waits on nothing then): it made the request and is writing its pause — a
        response in that window is kept, and the engine wakes the run once the pause is written. A running run never
        passes a gate whose request is pending, and one whose pause was not written withdraws the request."""
        from ..runmodel import RunStatus
        from ..runs import get_run

        run = get_run(req.run_id, req.project) if req.run_id and req.project else None
        if run is not None and run.get("status") == RunStatus.RUNNING.value:
            return ""
        if run is None or waiting_on(run) != req.id:
            status = (run or {}).get("status", "-")
            return t("step_run.stale_not_waiting", run_id=req.run_id or "-", status=status)
        return ""

    def apply(self, req: DecisionRequest) -> str:
        return t("step_run.applied")

    def prompt_block(self, req: DecisionRequest, nonce: str) -> str:
        """The decision as a trusted prompt block: a fixed header (which gate, by whom, when — fabrikant's own
        words) and the block that holds what the human decided and wrote."""
        s = req.subject
        names = {"step": s.get("step", ""), "loop": s.get("loop", ""), "run_id": req.run_id or "-", "nonce": nonce}
        if req.status is DecisionStatus.REJECTED:
            header, decision = t("step_run.prompt_header_rejected", **names), t("step_run.prompt_rejected")
        else:
            header, decision = t("step_run.prompt_header_approved", **names), t("step_run.prompt_approved")
        by = t("step_run.prompt_by", by=req.decided_by or "-", at=req.decided_at or "-")
        lines = [decision]
        if req.note:
            lines.append(t("step_run.prompt_note", note=req.note))
        return f"\n\n{header}\n{by}\n" + human_decision_block(req.id, nonce, "\n".join(lines))


def migrate_waiting_runs() -> list[str]:
    """Server start (ADR 0078, "Stage 2: ``step_run``", 8): a run paused at a run gate before this stage — a run
    approval with reason ``step``, ``gate``, ``tier`` or ``criticality`` and no request — gets a ``step_run`` request
    built from its approval record and its loop, and its approval record is replaced by the reference to it. Nothing
    is resumed. Idempotent: a run that already waits on a request, or whose approval was already given (its resume is
    pending), is left alone. Returns the migrated run ids; without the SQL store, none."""
    from ..runmodel import RunStatus
    from ..runstore import STORE, PreconditionError, RunStoreError
    from ..specs import load_projects
    from . import service
    from .model import DecisionError, DecisionsUnsupported

    if config.run_store_backend() != config.RUN_STORE_SQL:
        return []
    projects = load_projects()
    migrated: list[str] = []
    for record in STORE.load_records(status=RunStatus.NEEDS_APPROVAL):
        approval = ApprovalRequest.from_dict(record.get("approval"))
        if approval.decision_request or approval.reason not in GATE_REASONS:
            continue
        if record.get("approved_by") or record.get("approval_queued"):
            continue
        project, run_id = str(record.get("project") or ""), str(record.get("id") or "")
        subject = _migrated_subject(record, approval, projects.get(project) or {})
        try:
            req = create_for_gate(project, subject)
        except DecisionsUnsupported:
            return migrated
        except DecisionError as e:
            print(t("step_run.migrate_failed", run_id=run_id, error=e))
            continue
        try:
            STORE.attach_decision_request(project, run_id, req.id, reference=reference(req).to_dict())
        except (PreconditionError, RunStoreError) as e:  # approved or rejected meanwhile: no orphan request
            service.withdraw(req.id, actor=Actor.agent(req.source), reason=str(e))
            continue
        migrated.append(run_id)
    return migrated


def _migrated_subject(record: Mapping[str, Any], approval: ApprovalRequest, spec: Mapping[str, Any]) -> dict[str, Any]:
    """The subject of a run gate that paused before this stage, from its approval record and its loop in ``spec``
    (the position of the waiting step, the ``approval_when`` of the step and the values it matched)."""
    loop_name = str(record.get("loop") or "")
    steps = ((spec.get("loops") or {}).get(loop_name) or {}).get("steps") or []
    waiting = str(record.get("waiting_step") or approval.step)
    step_index = next((i for i, s in enumerate(steps, 1) if s.get("name", f"step-{i}") == waiting), None)
    is_tier = approval.reason == ApprovalReason.TIER
    when = steps[step_index - 1].get("approval_when") if step_index and approval.condition else None
    run_vars = record.get("vars") or {}
    gate = approval if is_tier or approval.step else replace(approval, step=waiting)
    return subject_for(
        gate,
        run_id=str(record.get("id") or ""),
        loop=loop_name,
        step_index=None if is_tier else step_index,
        trigger=str(record.get("trigger") or ""),
        trigger_key=str(record.get("trigger_key") or ""),
        when=when if isinstance(when, Mapping) else None,
        values={var: run_vars.get(var, "") for var in when} if isinstance(when, Mapping) else None,
    )


def ends_run(req: DecisionRequest) -> bool:
    """Whether waking ``req``'s run ends it instead of resuming it: a decided ``step_run`` request that was not
    approved (rejected, withdrawn, stale, failed). Other kinds always resume: their step reads the outcome."""
    return req.kind == KIND and not req.is_open and req.status is not DecisionStatus.APPLIED


def _parse(stamp: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def earlier_rejection(
    project: str, loop: str, trigger_key: str, *, started: str, run_id: str
) -> DecisionRequest | None:
    """The rejection that steers this run (ADR 0078, "Stage 2: ``step_run``", 4): the newest ``step_run`` decision of
    ``project``'s ``loop`` on ``trigger_key`` that was decided before the run ``started`` (by another run), if it is a
    rejection. ``None`` without a key: nothing says a run without one is the same work."""
    began = _parse(started)
    if not trigger_key or began is None:
        return None
    ds = _store.decision_store()
    newest: tuple[datetime, DecisionRequest] | None = None
    cursor = None
    statuses = (DecisionStatus.APPLIED, DecisionStatus.REJECTED)
    for _ in range(LOOKUP_PAGES):
        q = _store.Query(
            statuses=statuses, kind=KIND, project=project, newest_first=True, limit=_store.MAX_PAGE, cursor=cursor
        )
        page = ds.list(q)
        for req in page.items:
            decided = _parse(req.decided_at or "")
            same_work = req.subject.get("loop") == loop and req.subject.get("trigger_key") == trigger_key
            if not same_work or req.run_id == run_id or decided is None or decided >= began:
                continue
            if newest is None or decided > newest[0]:
                newest = (decided, req)
        if not (cursor := page.next_cursor):
            break
    found = newest[1] if newest else None
    return found if found is not None and found.status is DecisionStatus.REJECTED else None


register_kind(StepRun())
