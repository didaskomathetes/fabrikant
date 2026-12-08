"""The decision-request API as plain functions (ADR proposal 0078, decision 12): HTTP, MCP and CLI call these.

Each function takes already-parsed input and the acting :class:`~fabrikant.decisions.model.Actor` and returns a
JSON-able payload; errors are :class:`~fabrikant.decisions.model.DecisionError` (with their HTTP status) or
:class:`ValueError` for malformed query parameters. The HTTP layer only parses, authenticates and maps.

List filter ``status``: comma-separated statuses; ``open`` = ``pending`` (the default), ``all`` = every status.
Pending requests list oldest first (longest waiting on top), decided ones newest first; ``order`` overrides.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..i18n import t
from ..runmodel import DecisionStatus
from . import service
from .kinds import get_kind
from .model import Actor, DecisionRequest, RequestForbidden, RequestInvalid
from .store import DEFAULT_PAGE, Query

STATUS_OPEN = "open"
STATUS_ALL = "all"
ORDERS = ("oldest", "newest")
#: ``respond`` body ``{"action": "give_up", "note"}``: the explicit rejection; the only way to give up a
#: ``human_input`` question, whose ``response`` is always an answer.
GIVE_UP_ACTION = "give_up"


def parse_statuses(raw: str | None) -> tuple[DecisionStatus, ...]:
    """``status`` query value → statuses (empty tuple = all)."""
    values = [v.strip().lower() for v in (raw or STATUS_OPEN).split(",") if v.strip()] or [STATUS_OPEN]
    if STATUS_ALL in values:
        return ()
    out: list[DecisionStatus] = []
    for v in values:
        try:
            out.append(DecisionStatus.PENDING if v == STATUS_OPEN else DecisionStatus(v))
        except ValueError:
            raise ValueError(
                t("decisions.bad_status", status=v, known=", ".join([STATUS_OPEN, *DecisionStatus, STATUS_ALL]))
            ) from None
    return tuple(dict.fromkeys(out))


def parse_query(params: Mapping[str, str]) -> Query:
    """List query from request parameters (``status``, ``kind``, ``project``, ``run_id``, ``order``, ``limit``,
    ``cursor``)."""
    statuses = parse_statuses(params.get("status"))
    order = (params.get("order") or "").strip().lower()
    if order and order not in ORDERS:
        raise ValueError(t("decisions.bad_order", order=order, known=", ".join(ORDERS)))
    newest = order == "newest" if order else statuses != (DecisionStatus.PENDING,)
    raw_limit = (params.get("limit") or "").strip()
    try:
        limit = int(raw_limit) if raw_limit else DEFAULT_PAGE
    except ValueError:
        raise ValueError(t("decisions.bad_limit", limit=raw_limit)) from None
    return Query(
        statuses=statuses,
        kind=params.get("kind") or None,
        project=params.get("project") or None,
        run_id=params.get("run_id") or None,
        newest_first=newest,
        limit=limit,
        cursor=params.get("cursor") or None,
    )


def list_item(req: DecisionRequest) -> dict[str, Any]:
    """Compact list form: no subject, with the one-line summary, the kind's name of the status (decision 12) and,
    for a ``stale`` request, its stored reason (``stale_reason``; ``None`` otherwise)."""
    return {
        **req.to_dict(subject=False),
        "summary": service.summary(req),
        "status_label": service.status_label(req),
        "stale": req.status is DecisionStatus.STALE,
        "stale_reason": service.stale_reason_of(req),
    }


def list_payload(params: Mapping[str, str]) -> dict[str, Any]:
    page = service.list_requests(parse_query(params))
    return {"items": [list_item(r) for r in page.items], "next_cursor": page.next_cursor}


def create_payload(body: Mapping[str, Any], actor: Actor, *, source: str | None = None) -> dict[str, Any]:
    kind, subject = body.get("kind"), body.get("subject")
    if not isinstance(kind, str) or not isinstance(subject, Mapping):
        raise RequestInvalid(t("decisions.create_needs_kind_subject"))
    project, context, run_id = body.get("project"), body.get("context"), body.get("run_id")
    if any(v is not None and not isinstance(v, str) for v in (project, run_id)):
        raise RequestInvalid(t("decisions.create_needs_kind_subject"))
    if context is not None and not isinstance(context, Mapping):
        raise RequestInvalid(t("decisions.context_invalid"))
    if not get_kind(kind).client_creatable:
        raise RequestForbidden(t("decisions.create_engine_only", kind=kind))
    req = service.create(
        kind, subject, actor=actor, source=source, project=project or None, run_id=run_id or None, context=context
    )
    return {"id": req.id, "status": str(req.status)}


def respond_payload(
    request_id: str,
    body: Mapping[str, Any],
    actor: Actor,
    wake: service.Waker | None = None,
    retry: service.Retry | None = None,
) -> dict[str, Any]:
    action = body.get("action")
    if action is not None and action != GIVE_UP_ACTION:
        raise RequestInvalid(t("decisions.bad_action", action=action, known=GIVE_UP_ACTION))
    req = service.respond(
        request_id,
        body.get("response"),
        body.get("note"),
        actor=actor,
        give_up=action == GIVE_UP_ACTION,
        wake=wake,
        retry=retry,
    )
    return {"ok": True, "request": list_item(req)}


def withdraw_payload(
    request_id: str, body: Mapping[str, Any], actor: Actor, wake: service.Waker | None = None
) -> dict[str, Any]:
    reason = body.get("reason")
    req = service.withdraw(request_id, actor=actor, wake=wake, reason=reason if isinstance(reason, str) else "")
    return {"ok": True, "request": list_item(req)}
