"""Decision-request operations: what the HTTP API, the CLI, MCP and the engine call (ADR proposal 0078).

- :func:`create` — any actor (agents too) asks; the kind validates the subject;
- :func:`respond` — only a human operator answers (decision 5); a rejection needs a note. An approval runs the
  kind's effect at once (``approved → applied | failed``, or ``stale``), exactly once (compare-and-set);
- :func:`withdraw` — the source (or a human operator) cancels a pending request;
- ``wake``: after a response or a withdrawal the run that waits on the request is resumed by the caller's waker
  (the server starts a resume worker, the CLI resumes synchronously) — no polling.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from ..i18n import t
from ..runmodel import DecisionStatus
from ..secrets import _redact
from . import store as _store
from .kinds import SubjectStale, get_kind
from .model import (
    Actor,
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
) -> DecisionRequest:
    """Validate ``subject`` with its kind and store a pending request; ``source`` defaults to the actor."""
    ds = _store.decision_store()  # first: without the SQL store nothing is validated in vain
    stored = get_kind(kind).validate(subject, project=project)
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
    if wake is not None and req.run_id and get_kind(req.kind).blocks:
        wake(req)


def respond(
    request_id: str, response: object, note: object = None, *, actor: Actor, wake: Waker | None = None
) -> DecisionRequest:
    """Answer a pending request as ``actor`` (a human operator; agents never respond).

    ``reject`` needs a ``note``; ``approve`` may carry one. An approval first checks the subject is still current
    (else ``stale``), then applies it: ``applied`` with the result, or ``failed`` with the reason."""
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


def _apply(ds: _store.DecisionStore, kind: Any, req: DecisionRequest) -> DecisionRequest:
    try:
        result = kind.apply(req)
    except SubjectStale as e:
        return ds.transition(req.id, S.STALE, expect=[S.APPROVED], result=_short(e))
    except Exception as e:  # noqa: BLE001 — every effect error is recorded as the reason of `failed`
        return ds.transition(req.id, S.FAILED, expect=[S.APPROVED], result=_short(e), applied_at=_store.utc_now())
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
