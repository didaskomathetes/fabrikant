"""Approvals inbox: every human decision of the instance in one list (ADR proposal 0078, decision 10).

The list is a query over decision requests. Until stage 2 and 3 migrate them, it also shows the two older kinds
side by side: runs paused at a run gate (``approval: true``, dynamic gates, tier, escalation — but not a run that
waits on a request: the request stands for it) and file-based spec proposals (ADR 0064/0066).

Item ids are namespaced, so one route serves every kind: ``dr_…`` (a request), ``run:<id>`` and
``proposal:<id>``. Every item has a ``kind``, an optional ``project``, ``requested_at`` and a ``link`` to its page.
The list is a compact projection: the detail (the request's review, the run record, the proposal diff) is loaded
when one item is opened.

Open items (the default) list longest-waiting first. Past decisions (``status`` other than ``open``) exist for
decision requests only; they list newest first and page by cursor.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path

from . import spec_proposals
from .decisions import api as decision_api
from .decisions import service as decisions
from .decisions.model import DecisionRequest, DecisionsUnsupported
from .decisions.runlink import REQUEST_ROUTE, waiting_on
from .decisions.store import MAX_PAGE, Query
from .runmodel import DecisionStatus, RunStatus
from .runs import select_pending_approvals
from .runstore import STORE
from .specs import load_projects, spec_hash

#: Separator between the parts of an item's one-line summary.
SUMMARY_SEP = " · "
RUN_PREFIX = "run:"
PROPOSAL_PREFIX = "proposal:"
PENDING = "pending"


class InboxKind(StrEnum):
    """The older kinds that are not decision requests yet (a request's own kind, e.g. ``git_push``, is used as is)."""

    RUN_GATE = "run_gate"
    SPEC_PROPOSAL = "spec_proposal"


@dataclass(frozen=True)
class InboxItem:
    """One decision, as the inbox list shows it.

    id:           namespaced: ``dr_…``, ``run:<run id>`` or ``proposal:<proposal id>``.
    kind:         the request's kind (``git_push``) or ``run_gate`` / ``spec_proposal``.
    project:      owning project; ``None`` for a request that belongs to no project.
    requested_at: when it was asked (request time, run start, proposal time), ISO-8601.
    status:       ``pending`` for open items; a request's status for past ones.
    link:         the item's page in the web UI (hash route).
    actions:      what a human can do on that page (``approve``, ``reject``; ``[]`` once decided).
    loop, step:   loop of the run and the step waiting (run gates and requests of a run).
    run_id:       the run that asked or waits (``None`` if none).
    reason:       why a run paused (``ApprovalRequest.reason``: step, gate, tier, …).
    summary:      one line saying what is to be decided (agent-made text: clients escape it).
    requested_by: who asked (run, agent, trigger).
    stale:        cannot be applied as shown any more; ``None`` = not known.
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
        actions=("approve", "reject") if req.is_open else (),
        run_id=req.run_id,
        summary=decisions.summary(req),
        requested_by=req.requested_by,
        stale=True if req.status is DecisionStatus.STALE else None,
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


def _proposal_stale(proposal: spec_proposals.SpecProposal, path: Path | None) -> bool | None:
    """The spec moved on since the proposal was made; ``None`` if the spec cannot be read."""
    if path is None:
        return None
    try:
        return spec_hash(path) != proposal.base_hash
    except OSError:
        return None


def proposal_item(proposal: spec_proposals.SpecProposal, path: Path | None) -> InboxItem:
    """Inbox item for a pending spec proposal; ``path`` is its project's spec file (for ``stale``)."""
    item_id = PROPOSAL_PREFIX + proposal.id
    return InboxItem(
        id=item_id,
        kind=InboxKind.SPEC_PROPOSAL.value,
        project=proposal.project or None,
        requested_at=proposal.created,
        link=_link(item_id),
        actions=("apply", "reject"),
        summary=", ".join(proposal.changes),
        requested_by=proposal.proposed_by,
        stale=_proposal_stale(proposal, path),
    )


def _spec_paths(specs: Mapping[str, Mapping]) -> dict[str, Path]:
    return {name: Path(s["_path"]) for name, s in specs.items() if s.get("_path") and not s.get("_error")}


def _run_items(project: str | None) -> Iterable[InboxItem]:
    """Run gates; a run that waits on a decision request is listed as that request."""
    records = select_pending_approvals(STORE.load_records(project, RunStatus.NEEDS_APPROVAL))
    return [run_item(r) for r in records if not waiting_on(r)]


def _proposal_items(project: str | None) -> Iterable[InboxItem]:
    pending = [
        p
        for p in spec_proposals.list_proposals(spec_proposals.ProposalStatus.PENDING)
        if project is None or p.project == project
    ]
    if not pending:
        return []
    paths = _spec_paths(load_projects())
    return [proposal_item(p, paths.get(p.project)) for p in pending]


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
    if kind in (None, InboxKind.SPEC_PROPOSAL.value):
        items += _proposal_items(project)
    if kind not in (InboxKind.RUN_GATE.value, InboxKind.SPEC_PROPOSAL.value):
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
