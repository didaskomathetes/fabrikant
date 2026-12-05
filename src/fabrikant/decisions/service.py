"""Decision-request operations: what the HTTP API, the CLI, MCP and the engine call (ADR proposal 0078).

- :func:`create` — any actor (agents too) asks; the kind validates the subject;
- :func:`respond` — only a human operator answers (decision 5); a rejection needs a note. An approval runs the
  kind's effect at once (``approved → applied | failed``, or ``stale``), exactly once (compare-and-set);
- :func:`withdraw` — the source (or a human operator) cancels a pending request;
- ``wake``: after a response or a withdrawal the run that waits on the request (``blocks``) is resumed by the
  caller's waker (the server starts a resume worker, the CLI resumes synchronously) — no polling;
- :func:`recover` — at server start, an ``approved`` request whose effect was interrupted is settled: an
  ``internal`` effect is completed; an ``external`` one is reconciled (its kind finds the effect already applied,
  or applies it again; ``failed`` only if that is impossible or the outcome cannot be determined); then its run is
  woken once.
"""

from __future__ import annotations

import contextlib
import time
from collections.abc import Callable, Mapping
from typing import Any

from ..i18n import t
from ..runmodel import DecisionStatus
from ..secrets import _redact
from . import store as _store
from .kinds import EffectClass, Kind, SubjectStale, get_kind
from .model import (
    Actor,
    ActorKind,
    DecisionRequest,
    RequestConflict,
    RequestForbidden,
    RequestInvalid,
    Response,
    new_request_id,
)

S = DecisionStatus
NOTE_MAX_CHARS = 4_000
RESULT_MAX_CHARS = 2_000
RECOVER_ATTEMPTS = 3  # reconciler tries at startup before the outcome counts as unknown
RECOVER_BACKOFF_S = 2.0

#: Resumes the run a request blocks (called with the decided request).
Waker = Callable[[DecisionRequest], None]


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
) -> DecisionRequest:
    """Validate ``subject`` with its kind and store a pending request; ``source`` defaults to the actor.

    ``blocks``: whether the run ``run_id`` waits on the request (default: the kind's)."""
    ds = _store.decision_store()  # first: without the SQL store nothing is validated in vain
    kind_def = get_kind(kind)
    stored = kind_def.validate(subject, project=project)
    req = DecisionRequest(
        id=new_request_id(),
        kind=kind,
        source=source or actor.name,
        subject=stored,
        requested_by=actor.name,
        requested_at=_store.utc_now(),
        project=project,
        run_id=run_id,
        context=dict(context or {}),
        blocks=kind_def.blocks if blocks is None else blocks,
    )
    return ds.insert(req)


def get(request_id: str) -> DecisionRequest:
    """The request or :class:`~fabrikant.decisions.model.RequestNotFound`."""
    return _store.decision_store().require(request_id)


def list_requests(query: _store.Query) -> _store.Page:
    return _store.decision_store().list(query)


def summary(req: DecisionRequest) -> str:
    return get_kind(req.kind).summary(req)


def detail(request_id: str) -> dict[str, Any]:
    """The request with its rendered review, its summary and — while pending — whether it went stale."""
    req = get(request_id)
    kind = get_kind(req.kind)
    out = req.to_dict()
    out["summary"] = kind.summary(req)
    out["review"] = kind.review(req)
    out["stale_reason"] = ""
    if req.is_open:
        try:
            out["stale_reason"] = kind.stale_reason(req)
        except Exception as e:  # noqa: BLE001 — a failed check is shown, not hidden
            out["stale_reason"] = t("decisions.stale_check_failed", error=_redact(str(e)))
    return out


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
    return note


def _wake(req: DecisionRequest, wake: Waker | None) -> None:
    """Resume the run that waits on ``req`` — only if the request blocks it (a non-blocking request's run went on)."""
    if wake is not None and req.run_id and req.blocks:
        wake(req)


def respond(
    request_id: str, response: object, note: object = None, *, actor: Actor, wake: Waker | None = None
) -> DecisionRequest:
    """Answer a pending request as ``actor`` (a human operator; agents never respond).

    ``reject`` needs a ``note``; ``approve`` may carry one. An approval first checks the subject is still current
    (else ``stale``), then applies it: ``applied`` with the result, or ``failed`` with the reason."""
    if actor.kind is ActorKind.MACHINE:
        raise RequestForbidden(t("decisions.respond_machine", actor=actor.name))
    if not actor.may_respond:
        raise RequestForbidden(t("decisions.respond_forbidden", actor=actor.name))
    try:
        answer = Response(response)
    except ValueError:
        raise RequestInvalid(t("decisions.bad_response", responses=", ".join(Response))) from None
    text = _clean_note(note)
    if answer is Response.REJECT and not text:
        raise RequestInvalid(t("decisions.note_required"))
    ds = _store.decision_store()
    req = ds.require(request_id)
    if not req.is_open:
        raise RequestConflict(t("decisions.conflict", id=req.id, status=req.status))
    kind = get_kind(req.kind)
    decided = {"decided_by": actor.name, "decided_at": _store.utc_now(), "response": str(answer), "note": text or None}
    if answer is Response.REJECT:
        req = ds.transition(req.id, S.REJECTED, expect=[S.PENDING], **decided)
    elif reason := kind.stale_reason(req):
        req = ds.transition(req.id, S.STALE, expect=[S.PENDING], result=reason, **decided)
    else:
        req = ds.transition(req.id, S.APPROVED, expect=[S.PENDING], **decided)
        req = _apply(ds, kind, req)
    _wake(req, wake)
    return req


def _apply(ds: _store.DecisionStore, kind: Kind, req: DecisionRequest) -> DecisionRequest:
    """Run the effect of an ``approved`` request: ``applied`` with the result, ``stale`` or ``failed``.

    ``internal`` kinds apply in the transaction that records ``applied`` (no crash gap); ``external`` ones first
    record durably that the effect starts, so that :func:`recover` knows it may have happened."""
    try:
        if kind.effect is EffectClass.INTERNAL:
            return ds.apply_internal(
                req.id, lambda conn, r: _short(kind.apply_internal(r, conn)), applied_at=_store.utc_now()
            )
        req = ds.mark_effect_started(req.id)
        result = kind.apply(req)
    except RequestConflict:
        raise
    except SubjectStale as e:
        return ds.transition(req.id, S.STALE, expect=[S.APPROVED], result=_short(e))
    except Exception as e:  # noqa: BLE001 — every effect error is recorded as the reason of `failed`
        return ds.transition(req.id, S.FAILED, expect=[S.APPROVED], result=_short(e), applied_at=_store.utc_now())
    return ds.transition(req.id, S.APPLIED, expect=[S.APPROVED], result=_short(result), applied_at=_store.utc_now())


def recover(wake: Waker | None = None) -> list[DecisionRequest]:
    """Reconcile ``approved`` requests left by a crash between approval and outcome (server start).

    ``internal`` kinds: the effect never ran (it commits with ``applied``), so the request is simply completed.
    ``external`` kinds: the kind's reconciler looks for the effect; one that already happened is recorded
    (``applied``), otherwise the effect is applied again (``applied``), and if it no longer can, the request is
    ``failed`` with the reason. If the reconciler itself errors (host unreachable), the outcome is unknown: ``failed``
    with the reason, for a human. Each reconciled request wakes its run once. Returns the reconciled requests."""
    ds = _store.decision_store()
    approved: list[DecisionRequest] = []
    cursor = None
    while True:
        page = ds.list(_store.Query(statuses=[S.APPROVED], limit=_store.MAX_PAGE, cursor=cursor))
        approved += page.items
        if not (cursor := page.next_cursor):
            break
    done = []
    for req in approved:
        try:
            req = _recover_one(ds, req)
        except RequestConflict:
            continue  # decided meanwhile by another process: its waker wakes the run
        _wake(req, wake)
        done.append(req)
    return done


def _find_applied(kind: Kind, req: DecisionRequest) -> str | None:
    """The kind's reconciler, retried :data:`RECOVER_ATTEMPTS` times (the host may still be coming up)."""
    for attempt in range(1, RECOVER_ATTEMPTS + 1):
        try:
            return kind.find_applied(req)
        except Exception:
            if attempt == RECOVER_ATTEMPTS:
                raise
            time.sleep(RECOVER_BACKOFF_S * attempt)
    return None  # unreachable


def _recover_one(ds: _store.DecisionStore, req: DecisionRequest) -> DecisionRequest:
    def fail(reason: str) -> DecisionRequest:
        return ds.transition(req.id, S.FAILED, expect=[S.APPROVED], result=_short(reason), applied_at=_store.utc_now())

    try:
        kind = get_kind(req.kind)
    except RequestInvalid as e:
        return fail(t("decisions.recover_unknown", error=e))
    if kind.effect is EffectClass.INTERNAL:
        return _apply(ds, kind, req)
    try:
        found = _find_applied(kind, req)
    except Exception as e:  # noqa: BLE001 — the outcome cannot be determined: a human looks
        return fail(t("decisions.recover_check_failed", error=_short(e)))
    if found is not None:
        return ds.transition(req.id, S.APPLIED, expect=[S.APPROVED], result=_short(found), applied_at=_store.utc_now())
    req = ds.mark_effect_started(req.id)
    try:
        result = kind.apply(req)
    except Exception as e:  # noqa: BLE001 — stale or failed: after a restart both need a human
        with contextlib.suppress(Exception):  # a concurrent effect may have landed meanwhile
            if (found := kind.find_applied(req)) is not None:
                return ds.transition(
                    req.id, S.APPLIED, expect=[S.APPROVED], result=_short(found), applied_at=_store.utc_now()
                )
        return fail(t("decisions.recover_reapply_failed", error=_short(e)))
    return ds.transition(req.id, S.APPLIED, expect=[S.APPROVED], result=_short(result), applied_at=_store.utc_now())


def _short(value: object) -> str:
    return _redact(str(value))[:RESULT_MAX_CHARS]


def withdraw(request_id: str, *, actor: Actor, wake: Waker | None = None, reason: str = "") -> DecisionRequest:
    """Cancel a pending request: its source may (agents too), and a human operator."""
    ds = _store.decision_store()
    req = ds.require(request_id)
    if actor.name != req.source and not actor.may_respond:
        raise RequestForbidden(t("decisions.withdraw_forbidden", actor=actor.name))
    req = ds.transition(
        req.id,
        S.WITHDRAWN,
        expect=[S.PENDING],
        decided_by=actor.name,
        decided_at=_store.utc_now(),
        result=reason or None,
    )
    _wake(req, wake)
    return req
