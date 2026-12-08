"""Approvals inbox: every human decision of the instance in one list (ADR proposal 0078, decision 10).

The list is a query over decision requests. Until ``step_run`` migrates them, it also shows runs paused at a run
gate (``approval: true``, dynamic gates, tier — but not a run that waits on a request: the request stands for it).
Spec changes are ``spec_change`` requests since stage 3 (the old JSON proposals are migrated at server start).

Item ids are namespaced, so one route serves every kind: ``dr_…`` (a request) and ``run:<id>``. Every item has a
``kind``, an optional ``project``, ``requested_at`` and a ``link`` to its page. The list is a compact projection:
the detail (the request's review, the run record) is loaded when one item is opened.

Open items (the default) list longest-waiting first. Past decisions (``status`` other than ``open``) exist for
decision requests only; they list newest first and page by cursor.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass
from datetime import datetime
from enum import StrEnum

from .decisions import api as decision_api
from .decisions import service as decisions
from .decisions.model import DecisionRequest, DecisionsUnsupported
from .decisions.runlink import REQUEST_ROUTE, waiting_on
from .decisions.store import MAX_PAGE, Query
from .runmodel import DecisionStatus, RunStatus
from .runs import select_pending_approvals
from .runstore import STORE

#: Separator between the parts of an item's one-line summary.
SUMMARY_SEP = " · "
RUN_PREFIX = "run:"
PENDING = "pending"


class InboxKind(StrEnum):
    """The older kinds that are not decision requests yet (a request's own kind, e.g. ``git_push``, is used as is)."""

    RUN_GATE = "run_gate"


@dataclass(frozen=True)
class InboxItem:
    """One decision, as the inbox list shows it.

    id:           namespaced: ``dr_…`` or ``run:<run id>``.
    kind:         the request's kind (``git_push``) or ``run_gate``.
    project:      owning project; ``None`` for a request that belongs to no project.
    requested_at: when it was asked (request time, run start), ISO-8601.
    status:       ``pending`` for open items; a request's status for past ones.
    link:         the item's page in the web UI (hash route).
    actions:      what a human can do on that page (``approve``, ``reject``; ``[]`` once decided).
    loop, step:   loop of the run and the step waiting (run gates and requests of a run).
    run_id:       the run that asked or waits (``None`` if none).
    reason:       why a run paused (``ApprovalRequest.reason``: step, gate, tier, …).
    summary:      one line saying what is to be decided (agent-made text: clients escape it).
    requested_by: who asked (run, agent, trigger).
    stale:        cannot be applied as shown any more; ``None`` = not known.
    stale_reason: why a ``stale`` request no longer applies (stored when it went stale); ``None`` otherwise.
    queued:       a run gate was approved but the run waits for a free slot.
    decided_by, decided_at, note, result:
                  the decision of a past request (who, when, the human's note, what the effect did or why not).
    """

    id: str
    kind: str
    project: str | None
    requested_at: str
    status: str = PENDING
    link: str = ""
    actions: tuple[str, ...] = ()
    loop: str = ""
    step: str = ""
    run_id: str | None = None
    reason: str = ""
    summary: str = ""
    requested_by: str = ""
    stale: bool | None = None
    stale_reason: str | None = None
    queued: bool = False
    decided_by: str | None = None
    decided_at: str | None = None
    note: str | None = None
    result: str | None = None

    def to_dict(self) -> dict:
        """JSON form."""
        return {**asdict(self), "actions": list(self.actions)}


def _str(data: Mapping, key: str) -> str:
    value = data.get(key)
    return value if isinstance(value, str) else ""


def _link(item_id: str) -> str:
    return f"{REQUEST_ROUTE}{item_id}"


def request_item(req: DecisionRequest) -> InboxItem:
    """Inbox item for a decision request (open or decided)."""
    return InboxItem(
        id=req.id,
        kind=req.kind,
        project=req.project,
        requested_at=req.requested_at,
        status=str(req.status),
        link=_link(req.id),
        actions=("approve", "reject") if decisions.respondable(req) else (),
        run_id=req.run_id,
        summary=decisions.summary(req),
        requested_by=req.requested_by,
        stale=True if req.status is DecisionStatus.STALE else None,
        stale_reason=decisions.stale_reason_of(req),
        decided_by=req.decided_by,
        decided_at=req.decided_at,
        note=req.note,
        result=req.result,
    )


def run_item(record: Mapping) -> InboxItem:
    """Inbox item for a run record in status ``needs_approval`` (a run gate). The summary uses the same fields as
    the project view."""
    approval = record.get("approval")
    approval = approval if isinstance(approval, Mapping) else {}
    detail = next((_str(approval, k) for k in ("why", "pr_title", "what") if _str(approval, k)), "")
    parts = [p for p in (_str(approval, "condition"), detail) if p]
    item_id = RUN_PREFIX + str(record["id"])
    return InboxItem(
        id=item_id,
        kind=InboxKind.RUN_GATE.value,
        project=_str(record, "project") or None,
        requested_at=_str(record, "started"),
        link=_link(item_id),
        actions=("approve", "reject"),
        loop=_str(record, "loop"),
        step=_str(record, "waiting_step") or _str(approval, "step"),
        run_id=str(record["id"]),
        reason=_str(approval, "reason"),
        summary=SUMMARY_SEP.join(parts),
        requested_by=_str(record, "trigger"),
        queued=bool(record.get("approval_queued")),
    )


def _run_items(project: str | None) -> Iterable[InboxItem]:
    """Run gates; a run that waits on a decision request is listed as that request."""
    records = select_pending_approvals(STORE.load_records(project, RunStatus.NEEDS_APPROVAL))
    return [run_item(r) for r in records if not waiting_on(r)]


def _open_requests(project: str | None, kind: str | None) -> list[InboxItem]:
    """All open decision requests (paged through the store); none with the JSON store."""
    out: list[InboxItem] = []
    cursor: str | None = None
    try:
        while True:
            q = Query(statuses=[DecisionStatus.PENDING], project=project, kind=kind, limit=MAX_PAGE, cursor=cursor)
            page = decisions.list_requests(q)
            out += [request_item(r) for r in page.items]
            if not (cursor := page.next_cursor):
                return out
    except DecisionsUnsupported:
        return out


def _time_key(iso: str) -> float:
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def open_items(project: str | None = None, kind: str | None = None) -> list[InboxItem]:
    """Every open decision (optionally of one project and/or kind), longest-waiting first."""
    items: list[InboxItem] = []
    if kind in (None, InboxKind.RUN_GATE.value):
        items += _run_items(project)
    if kind != InboxKind.RUN_GATE.value:
        items += _open_requests(project, kind)
    items.sort(key=lambda i: (_time_key(i.requested_at), i.kind, i.id))
    return items


def past_items(params: Mapping[str, str]) -> tuple[list[InboxItem], str | None]:
    """Past decisions: decision requests with the given ``status`` filter, newest first, one page."""
    page = decisions.list_requests(decision_api.parse_query(params))
    return [request_item(r) for r in page.items], page.next_cursor


def is_open_filter(status: str | None) -> bool:
    """Whether the ``status`` filter asks for the open items (the default)."""
    return decision_api.parse_statuses(status) == (DecisionStatus.PENDING,)
