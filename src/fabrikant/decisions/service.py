"""Decision-request operations: what the HTTP API, the CLI, MCP and the engine call (ADR proposal 0078).

- :func:`create` — any actor (agents too) asks; the kind validates the subject;
- :func:`respond` — only a human operator answers (decision 5); a rejection (or give up) needs a note. An approval
  runs the kind's effect at once, exactly once (compare-and-set): an ``internal`` kind goes from ``pending`` straight
  to ``applied`` (or ``failed``/``stale``) in ONE transaction; an ``external`` one records ``approved`` first (the
  durable start of its effect), then ``applied | failed | stale``. A ``transient`` failure of an ``external`` effect
  (the code host did not answer) leaves the request ``approved`` and hands it to the caller's ``retry`` (the server
  runs :func:`recover` in the background, with backoff);
- :func:`withdraw` — the source (or a human operator) cancels a pending request;
- ``wake``: after a response or a withdrawal the run that waits on the request (``blocks``) is woken by the
  caller's waker (the server starts a resume worker; the CLI's decision commands — ``fabrikant approve|reject``
  and ``fabrikant requests ...`` — pass :func:`fabrikant.cli._cli_wake`, which ends a gate that was not approved
  in place and leaves every resume to the server's periodic requeue, ADR 0099);
- :func:`recover` — at server start (in the background), an ``approved`` request whose effect was interrupted is
  settled: an ``internal`` kind never leaves a request ``approved`` (it is applied with the response), so only a row
  from before that is completed; an ``external`` one is reconciled once no live process still runs
  it (its kind finds the effect already applied, or applies it again; ``failed`` only if that is impossible, or if
  the outcome still cannot be determined a day after the approval); then its run is woken once.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from .. import config
from ..failures import classify_exception
from ..i18n import t
from ..runmodel import DecisionStatus, FailureKind
from ..secrets import _redact, secret_shapes
from . import staleness, step_run
from . import store as _store
from .kinds import CreationDeferred, EffectClass, Kind, SubjectStale, get_kind
from .model import (
    CHAT_SESSION_CONTEXT,
    Actor,
    ActorKind,
    DecisionRequest,
    NoteRequired,
    RequestConflict,
    RequestForbidden,
    RequestInvalid,
    StaleCheckFailed,
    new_request_id,
    valid_request_id,
)
from .owner import EffectOwner, effect_live, lease_end, parse_time

log = logging.getLogger("fabrikant.decisions")

S = DecisionStatus
NOTE_MAX_CHARS = 4_000
RESULT_MAX_CHARS = 2_000

#: Resumes the run a request blocks (called with the decided request).
Waker = Callable[[DecisionRequest], None]
#: Schedules a background recovery (:func:`recover`) for a request a transient failure left ``approved``.
Retry = Callable[[], object]


def create(
    kind: str,
    subject: Mapping[str, Any],
    *,
    actor: Actor,
    source: str | None = None,
    project: str | None = None,
    run_id: str | None = None,
    context: Mapping[str, Any] | None = None,
    blocks: bool | None = None,
    server_context: Mapping[str, Any] | None = None,
    request_id: str | None = None,
) -> DecisionRequest:
    """Validate ``subject`` with its kind and store a pending request; ``source`` defaults to the actor.

    ``blocks``: whether the run ``run_id`` waits on the request (default: the kind's). ``context`` is the creator's
    (display only): keys the kind reserves (:attr:`~fabrikant.decisions.kinds.Kind.server_context`) and the chat
    session are dropped from it. ``server_context`` sets them — only fabrikant's own code passes it (e.g. the
    escalation step's marker); the API and MCP never do. ``request_id`` lets fabrikant's own filing use a
    deterministic id (retry-safe)."""
    ds = _store.decision_store()  # first: without the SQL store nothing is validated in vain
    kind_def = get_kind(kind)
    stored = kind_def.validate(subject, project=project, run_id=run_id)
    reserved = kind_def.server_context | {CHAT_SESSION_CONTEXT}
    context = {k: v for k, v in (context or {}).items() if k not in reserved} | dict(server_context or {})
    if request_id is not None and not valid_request_id(request_id):
        raise RequestInvalid(t("decisions.id_invalid", id=request_id))
    req = DecisionRequest(
        id=request_id or new_request_id(),
        kind=kind,
        source=source or actor.name,
        subject=stored,
        requested_by=actor.name,
        requested_at=_store.utc_now(),
        project=project,
        run_id=run_id,
        context=context,
        blocks=kind_def.blocks if blocks is None else blocks,
    )
    req = ds.insert(req)
    try:
        added = kind_def.on_created(req)
    except CreationDeferred as e:  # a passing failure: pending, the kind's reconcile completes it
        log.warning("decision request %s: %s; completed later", req.id, _short(e))
        return req
    except Exception as e:  # noqa: BLE001 — the kind could not do its part: the request ends, with the reason
        return ds.transition(req.id, S.FAILED, expect=[S.PENDING], result=_short(e), decided_at=_store.utc_now())
    return ds.add_context(req.id, added) if added else req


def get(request_id: str) -> DecisionRequest:
    """The request or :class:`~fabrikant.decisions.model.RequestNotFound`."""
    return _store.decision_store().require(request_id)


def list_requests(query: _store.Query) -> _store.Page:
    return _store.decision_store().list(query)


def summary(req: DecisionRequest) -> str:
    return get_kind(req.kind).summary(req)


def status_label(req: DecisionRequest) -> str:
    """The request's status as its kind names it (``human_input``: "answered", "given up")."""
    return get_kind(req.kind).status_label(req.status)


def respondable(req: DecisionRequest) -> bool:
    """Whether a response in fabrikant decides ``req`` now (open, and not decided elsewhere, e.g. on the code host)."""
    return req.is_open and not get_kind(req.kind).response_refused(req)


def detail(request_id: str, *, wake: Waker | None = None, settle: bool = True) -> dict[str, Any]:
    """The request with its rendered review, its summary and its ``stale_reason``.

    While pending, the stale check runs (:mod:`~fabrikant.decisions.staleness`): a request that went stale is stored
    ``stale`` at once (compare-and-set) and its waiting run woken with ``wake`` (it ends). A check that cannot be made
    is shown as the reason (it keeps approval closed) and changes nothing. ``settle=False`` only shows (an agent's
    read: no side effects). A request that is ``stale`` already shows its stored reason."""
    req = get(request_id)
    check = staleness.Check()
    if req.is_open:
        if settle:
            req, check = staleness.settle(req, wake=wake)
        else:
            check = staleness.check(req)
    kind = get_kind(req.kind)
    out = req.to_dict()
    out["summary"] = kind.summary(req)
    out["status_label"] = kind.status_label(req.status)
    out["review"] = kind.review(req)
    if settle and req.is_open and req.kind == step_run.KIND and (change := step_run.live_check_change(req)):
        out["review"]["head_checks_change"] = change
    out["response_refused"] = kind.response_refused(req) if req.is_open else ""
    # Decided, but its run still waits on it: the wake was dropped (loop disabled, worker not started) — "Resume".
    out["run_waits"] = bool(req.status is S.APPLIED and req.blocks and _run_waits_on(req))
    out["stale_reason"] = stale_reason_of(req)
    if req.is_open:
        out["stale_reason"] = check.reason or (
            t("decisions.stale_check_failed", error=check.error) if check.error else ""
        )
    return out


def stale_reason_of(req: DecisionRequest) -> str | None:
    """The stored reason of a ``stale`` request (``None`` for any other status): what the list shows."""
    return (req.result or "") if req.status is S.STALE else None


def detail_for_agent(request_id: str) -> dict[str, Any]:
    """:func:`detail` as an agent may read it: the kind's :meth:`~fabrikant.decisions.kinds.Kind.agent_subject`
    in place of the subject (the caller still masks the whole for agents). An agent's read changes nothing: a stale
    request is stored stale by a human's read, a response or the server's reconcile."""
    req = get(request_id)
    out = detail(request_id, settle=False)
    out["subject"] = get_kind(req.kind).agent_subject(req)
    return out


def _run_waits_on(req: DecisionRequest) -> bool:
    """Whether ``req``'s run still waits on it (``needs_approval`` with it as its request)."""
    from ..runs import get_run
    from .runlink import waiting_on

    run = get_run(req.run_id, req.project) if req.run_id and req.project else None
    return bool(run) and waiting_on(run) == req.id


def file_view(request_id: str, path: str) -> dict[str, Any]:
    """Full file of a ``git_push`` request with the patch applied (decision 3); other kinds have none."""
    req = get(request_id)
    view = getattr(get_kind(req.kind), "file_view", None)
    if view is None:
        raise RequestInvalid(t("decisions.no_file_view", kind=req.kind))
    return view(req, path)


def _clean_note(note: object) -> str:
    if note is None:
        return ""
    if not isinstance(note, str):
        raise RequestInvalid(t("decisions.note_invalid"))
    note = note.strip()
    if len(note) > NOTE_MAX_CHARS:
        raise RequestInvalid(t("decisions.note_too_long", limit=NOTE_MAX_CHARS))
    # A note reaches agents (the waiting run; a run gate's rejection the next attempt) and the inbox: refused, not
    # masked, like a subject (decision 3).
    if found := secret_shapes(note):
        raise RequestInvalid(t("decisions.note_secret", what=", ".join(found)))
    return note


def _wake(req: DecisionRequest, wake: Waker | None) -> None:
    """Resume the run that waits on ``req`` — only if the request blocks it (a non-blocking request's run went on)."""
    if wake is not None and req.run_id and req.blocks:
        wake(req)


def respond(
    request_id: str,
    response: object,
    note: object = None,
    *,
    actor: Actor,
    give_up: bool = False,
    wake: Waker | None = None,
    retry: Retry | None = None,
) -> DecisionRequest:
    """Answer a pending request as ``actor`` (a human operator; agents never respond).

    The kind reads ``response`` (:meth:`~fabrikant.decisions.kinds.Kind.parse_response`): approve/reject, or for
    ``human_input`` an answer (a choice or free text). ``give_up`` is the explicit rejection — the only way to give
    up a ``human_input`` question (the text "reject" is an answer there). A rejection needs a ``note``; an approval
    or an answer may carry one. An approval first checks the subject is still current: a stale one is stored
    ``stale`` (:func:`~fabrikant.decisions.staleness.mark_stale`, its run woken to end), a check that cannot be made
    refuses the approval for now (:class:`~fabrikant.decisions.model.StaleCheckFailed`). Then it applies it:
    ``applied`` with the result, or ``failed`` with the reason — for an ``internal`` kind in the transaction that
    records the response. A transient failure of an ``external`` effect leaves it ``approved``: ``retry`` is called
    (no run is woken until recovery settles it); without one, the next server start recovers it."""
    if actor.kind is ActorKind.MACHINE:
        raise RequestForbidden(t("decisions.respond_machine", actor=actor.name))
    if not actor.may_respond:
        raise RequestForbidden(t("decisions.respond_forbidden", actor=actor.name))
    ds = _store.decision_store()
    req = ds.require(request_id)
    kind = get_kind(req.kind)
    answer = kind.parse_response(req, response, give_up=give_up)  # approve/reject; an answer for human_input
    text = _clean_note(note)
    if answer.reject and not text:
        raise NoteRequired(t("decisions.note_required"))
    if not req.is_open:
        raise RequestConflict(t("decisions.conflict", id=req.id, status=req.status))
    if refused := kind.response_refused(req):
        raise RequestConflict(refused)
    decided = {"decided_by": actor.name, "decided_at": _store.utc_now(), "response": answer.value, "note": text or None}
    if answer.reject:
        req = ds.transition(req.id, S.REJECTED, expect=[S.PENDING], **decided)
    elif (check := staleness.check(req)).unknown:  # never approved on an unknown state, never stale either
        raise StaleCheckFailed(t("decisions.stale_check_failed", error=check.error))
    elif check.stale:
        stale = staleness.mark_stale(req, check.reason, wake=wake)
        if stale is None:  # decided meanwhile: the other decision stands
            raise RequestConflict(t("decisions.conflict", id=req.id, status=ds.require(req.id).status))
        return stale
    elif kind.effect is EffectClass.INTERNAL:  # pending → applied in one transaction: nothing to recover
        req = _apply_internal(ds, kind, req, S.PENDING, decided)
    else:
        # Marked with the approval: no gap a recovery could fall into.
        decided |= {"effect_started_at": _store.utc_now(), "effect_owner": str(EffectOwner.current())}
        req = ds.transition(req.id, S.APPROVED, expect=[S.PENDING], **decided)
        try:
            req = _apply(ds, kind, req)
        except RequestConflict:
            return ds.require(req.id)  # settled by a concurrent recovery, which woke the run
        if req.status is S.APPROVED:  # a transient failure: recovery settles it and wakes the run
            if retry is not None:
                retry()
            return req
    _wake(req, wake)
    return req


def _apply(ds: _store.DecisionStore, kind: Kind, req: DecisionRequest) -> DecisionRequest:
    """Run the effect of an ``approved`` request: ``applied`` with the result, ``stale`` or ``failed``.

    ``internal`` kinds apply in the transaction that records ``applied`` (no crash gap); for ``external`` ones the
    caller has recorded durably that the effect starts (:func:`_approve`, :func:`_recover_one`), so that
    :func:`recover` knows it may have happened. An ``external`` effect that raises may still have happened — the
    host accepted a push whose answer was lost, or a concurrent recovery pushed first: the kind's reconciler is
    asked before ``stale`` or ``failed`` is recorded. A ``transient`` failure of an ``external`` effect (the host
    did not answer, e.g. the protected-branch check) records neither: the request stays ``approved``, its effect
    claim released, for :func:`recover` to retry with backoff."""
    if kind.effect is EffectClass.INTERNAL:
        return _apply_internal(ds, kind, req, S.APPROVED, {})
    try:
        result = kind.apply(req)
    except RequestConflict:
        raise
    except Exception as e:  # noqa: BLE001 — every effect error is recorded as the reason of `stale` or `failed`
        if (found := _found_after_error(kind, req)) is not None:
            return _applied(ds, req, found)
        if isinstance(e, SubjectStale):
            return ds.transition(req.id, S.STALE, expect=[S.APPROVED], result=_short(e))
        if _transient(e):
            return ds.release_effect(req.id, seen=req, result=t("decisions.retrying", error=_short(e)))
        return ds.transition(req.id, S.FAILED, expect=[S.APPROVED], result=_short(e), applied_at=_store.utc_now())
    return _applied(ds, req, result)


def _apply_internal(
    ds: _store.DecisionStore, kind: Kind, req: DecisionRequest, current: DecisionStatus, decided: Mapping[str, Any]
) -> DecisionRequest:
    """Record the response ``decided`` (``current`` is ``pending``) or complete an old ``approved`` row
    (``decided`` empty) and run the ``internal`` effect: ``applied`` with the result in the same transaction. An
    effect that raises rolls back; the request then ends ``stale`` (:class:`SubjectStale`) or ``failed``, with the
    response. :class:`RequestConflict` if the request is no longer ``current`` (another response won)."""
    try:
        return ds.apply_internal(
            req.id,
            lambda conn, r: _short(kind.apply_internal(r, conn)),
            applied_at=_store.utc_now(),
            expect=[current],
            **decided,
        )
    except RequestConflict:
        raise
    except SubjectStale as e:
        return ds.transition(req.id, S.STALE, expect=[current], result=_short(e), **decided)
    except Exception as e:  # noqa: BLE001 — every effect error is recorded as the reason of `failed`
        return ds.transition(
            req.id, S.FAILED, expect=[current], result=_short(e), applied_at=_store.utc_now(), **decided
        )


def _transient(error: BaseException) -> bool:
    """Whether ``error`` is worth retrying later (:class:`~fabrikant.runmodel.FailureKind` ``transient``)."""
    return classify_exception(error).kind is FailureKind.TRANSIENT


def _found_after_error(kind: Kind, req: DecisionRequest) -> str | None:
    """The result of ``req``'s effect if it happened although applying raised; ``None`` if not or unknown."""
    try:
        return kind.find_applied(req)
    except Exception:  # noqa: BLE001 — unknown: the original error is recorded
        return None


def _applied(ds: _store.DecisionStore, req: DecisionRequest, result: object) -> DecisionRequest:
    return ds.transition(req.id, S.APPLIED, expect=[S.APPROVED], result=_short(result), applied_at=_store.utc_now())


# ── startup reconciliation ───────────────────────────────────────────────────

#: Backoff between reconciler attempts on one request: doubles from the first value up to the cap.
RECOVER_RETRY_FIRST_S = 5.0
RECOVER_RETRY_MAX_S = 300.0
#: How long after the approval an effect whose outcome cannot be determined stays ``approved`` (and is retried)
#: before it is recorded ``failed`` ("outcome unknown") for a human.
RECOVER_DEADLINE_S = 24 * 3600.0

Clock = Callable[[], datetime]
Sleep = Callable[[float], None]


@dataclass
class _Retry:
    """A request recovery leaves ``approved`` for now: retried at ``at``."""

    at: datetime
    attempt: int = 0


def recover(
    wake: Waker | None = None,
    *,
    on_settled: Callable[[DecisionRequest], None] | None = None,
    clock: Clock = config.utcnow,
    sleep: Sleep = time.sleep,
) -> list[DecisionRequest]:
    """Reconcile ``approved`` requests left by a crash between approval and outcome (server start, in a
    background thread: it returns only when every request it found is settled).

    ``internal`` kinds: a response applies them in its own transaction, so they are never left ``approved``; a row
    from before that (or written by hand) is simply completed — its effect never ran.
    ``external`` kinds: a request whose effect another live process may still be running
    (:func:`~fabrikant.decisions.owner.effect_live`) is left alone until that ends. Otherwise the kind's reconciler
    looks for the effect; one that already happened is recorded (``applied``), otherwise the effect is applied again
    (``applied``), and if it no longer can, the request is ``failed`` with the reason. If the reconciler itself errors
    (host unreachable), the request stays ``approved`` and is retried with exponential backoff
    (:data:`RECOVER_RETRY_FIRST_S` … :data:`RECOVER_RETRY_MAX_S`); only :data:`RECOVER_DEADLINE_S` after the approval
    is it ``failed`` ("outcome unknown"), for a human. A request settled elsewhere meanwhile is dropped (its settler
    wakes the run). Each request recovery settles wakes its run once and is passed to ``on_settled``."""
    ds = _store.decision_store()
    retries = {req.id: _Retry(clock()) for req in _approved(ds)}
    done: list[DecisionRequest] = []
    while retries:
        now = clock()
        for request_id, retry in sorted(retries.items()):
            if retry.at > now:
                continue
            req = ds.get(request_id)
            if req is None or req.status is not S.APPROVED:
                del retries[request_id]
                continue
            try:
                settled = _recover_one(ds, req, now)
            except RequestConflict:
                del retries[request_id]  # decided meanwhile by another process: its waker wakes the run
                continue
            if isinstance(settled, _Wait):
                retry.at = settled.until or now + timedelta(seconds=_backoff(retry.attempt))
                retry.attempt += 0 if settled.until else 1
                continue
            del retries[request_id]
            _wake(settled, wake)
            if on_settled is not None:
                on_settled(settled)
            done.append(settled)
        if retries:
            sleep(max(0.0, (min(r.at for r in retries.values()) - clock()).total_seconds()))
    return done


def _approved(ds: _store.DecisionStore) -> list[DecisionRequest]:
    approved: list[DecisionRequest] = []
    cursor = None
    while True:
        page = ds.list(_store.Query(statuses=[S.APPROVED], limit=_store.MAX_PAGE, cursor=cursor))
        approved += page.items
        if not (cursor := page.next_cursor):
            return approved


def _backoff(attempt: int) -> float:
    return min(RECOVER_RETRY_FIRST_S * 2**attempt, RECOVER_RETRY_MAX_S)


@dataclass(frozen=True)
class _Wait:
    """Not settled now: ``until`` the effect's lease ends, or (``None``) after the next backoff."""

    until: datetime | None = None


def _recover_one(ds: _store.DecisionStore, req: DecisionRequest, now: datetime) -> DecisionRequest | _Wait:
    def fail(reason: str) -> DecisionRequest:
        return ds.transition(req.id, S.FAILED, expect=[S.APPROVED], result=_short(reason), applied_at=_store.utc_now())

    try:
        kind = get_kind(req.kind)
    except RequestInvalid as e:
        return fail(t("decisions.recover_unknown", error=e))
    if kind.effect is EffectClass.INTERNAL:
        return _apply(ds, kind, req)
    if effect_live(req.effect_started_at, req.effect_owner, now):
        return _Wait(lease_end(str(req.effect_started_at)))
    past_deadline = (now - parse_time(req.decided_at or _store.utc_now())).total_seconds() >= RECOVER_DEADLINE_S
    try:
        found = kind.find_applied(req)
    except Exception as e:  # noqa: BLE001 — the outcome cannot be determined yet: retried, a human after the deadline
        return fail(t("decisions.recover_check_failed", error=_short(e))) if past_deadline else _Wait()
    if found is not None:
        return _applied(ds, req, found)
    req = ds.mark_effect_started(req.id, str(EffectOwner.current()), seen=req)  # CAS: one process takes over
    try:
        result = kind.apply(req)
    except Exception as e:  # noqa: BLE001 — stale or failed: after a restart both need a human
        try:
            found = kind.find_applied(req)  # a concurrent effect, or a push whose answer was lost
        except Exception:  # noqa: BLE001 — unknown again: retried until the deadline
            if not past_deadline:
                return _Wait()
            found = None
        if found is not None:
            return _applied(ds, req, found)
        if _transient(e) and not past_deadline:  # the host did not answer: retried with backoff, claim released
            ds.release_effect(req.id, seen=req, result=t("decisions.retrying", error=_short(e)))
            return _Wait()
        return fail(t("decisions.recover_reapply_failed", error=_short(e)))
    return _applied(ds, req, result)


def _short(value: object) -> str:
    return _redact(str(value))[:RESULT_MAX_CHARS]


def mark_stale(request_id: str, *, actor_name: str | None = None, reason: str = "") -> DecisionRequest:
    """Mark an open (or approved, not yet applied) request stale (ADR 0098: its run was cancelled).

    Best-effort idempotent; a request already decided is returned unchanged."""
    ds = _store.decision_store()
    req = ds.require(request_id)
    if req.status not in (S.PENDING, S.APPROVED):
        return req
    return ds.transition(
        req.id,
        S.STALE,
        expect=[S.PENDING, S.APPROVED],
        decided_by=actor_name,
        decided_at=_store.utc_now(),
        result=reason or None,
    )


def withdraw(request_id: str, *, actor: Actor, wake: Waker | None = None, reason: str = "") -> DecisionRequest:
    """Cancel a pending request: its source may (an agent or the API token whose name is the source, e.g.
    ``run:<id>``, ``api:token``), and a human operator — unless its kind ends a run on withdrawal (``step_run``): a
    human rejects it instead, with a note. A human is never a source by name: a user called ``run:<id>`` is not the
    run (user names are free text; agent and machine names are fabrikant's)."""
    ds = _store.decision_store()
    req = ds.require(request_id)
    is_source = actor.kind is not ActorKind.HUMAN and actor.name == req.source
    if not is_source and not actor.may_respond:
        raise RequestForbidden(t("decisions.withdraw_forbidden", actor=actor.name))
    if not is_source and not get_kind(req.kind).human_withdraw:
        raise RequestForbidden(t("decisions.withdraw_reject_instead", kind=req.kind))
    req = ds.transition(
        req.id,
        S.WITHDRAWN,
        expect=[S.PENDING],
        decided_by=actor.name,
        decided_at=_store.utc_now(),
        result=reason or None,
    )
    _wake(req, wake)
    try:
        if added := get_kind(req.kind).on_withdrawn(req):
            req = ds.add_context(req.id, added)
    except Exception as e:  # noqa: BLE001 — best effort: the withdrawal stands
        log.warning("decision request %s withdrawn, cleaning up failed: %s", req.id, _short(e))
    return req
