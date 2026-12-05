"""Approvals inbox: every pending human decision in one list (ADR proposal 0078).

Today that is runs paused at an approval gate (split into plain run gates and protected-path push
gates) and pending spec proposals (ADR 0064/0066). Every item carries a ``kind`` and an optional
``project``, so later kinds (memory proposals, requests not bound to a project) slot in without a
new endpoint. The list is a compact projection: the detail (run record with the push diff, or the
proposal diff) is loaded through the existing endpoints when one item is opened.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass
from enum import StrEnum
from pathlib import Path

from . import spec_proposals
from .runmodel import RunStatus
from .runs import select_pending_approvals
from .runstore import STORE
from .specs import load_projects, spec_hash

#: Separator between the parts of an item's one-line summary.
SUMMARY_SEP = " · "
#: Characters of a commit sha shown in a summary.
SHORT_SHA = 12


class InboxKind(StrEnum):
    """What a pending decision is about."""

    RUN_GATE = "run_gate"
    PUSH_GATE = "push_gate"
    SPEC_PROPOSAL = "spec_proposal"


@dataclass(frozen=True)
class InboxItem:
    """One pending decision, as the inbox list shows it.

    id:           run id or proposal id (unique within its kind).
    project:      owning project; ``None`` for a request that belongs to no project.
    created:      when the request was made (run start / proposal time), ISO-8601.
    loop, step:   loop of the run and the step waiting for approval (empty for proposals).
    reason:       why the run paused (``ApprovalRequest.reason``: step, gate, tier, …).
    summary:      one line saying what is to be decided (agent-made text: clients escape it).
    requested_by: run trigger or proposing agent.
    stale:        the request can no longer be applied as shown; ``None`` = not known for this kind.
    queued:       an approval was given but the run waits for a free slot.
    """

    kind: InboxKind
    id: str
    project: str | None
    created: str
    loop: str = ""
    step: str = ""
    reason: str = ""
    summary: str = ""
    requested_by: str = ""
    stale: bool | None = None
    queued: bool = False

    def to_dict(self) -> dict:
        """JSON form."""
        return {**asdict(self), "kind": str(self.kind)}


def _str(data: Mapping, key: str) -> str:
    value = data.get(key)
    return value if isinstance(value, str) else ""


def run_item(record: Mapping) -> InboxItem:
    """Inbox item for a run record in status ``needs_approval``.

    A push gate is an approval carrying ``push_sha`` (ADR proposal 0078); its diff is left out,
    the detail view loads it with the run. The summary uses the same fields as the project view.
    """
    approval = record.get("approval")
    approval = approval if isinstance(approval, Mapping) else {}
    push_sha = _str(approval, "push_sha")
    parts = [f"{_str(approval, 'push_branch')} @ {push_sha[:SHORT_SHA]}".strip()] if push_sha else []
    detail = next((_str(approval, k) for k in ("why", "pr_title", "what") if _str(approval, k)), "")
    parts += [p for p in (_str(approval, "condition"), detail) if p]
    return InboxItem(
        kind=InboxKind.PUSH_GATE if push_sha else InboxKind.RUN_GATE,
        id=str(record["id"]),
        project=_str(record, "project") or None,
        created=_str(record, "started"),
        loop=_str(record, "loop"),
        step=_str(record, "waiting_step") or _str(approval, "step"),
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
    return InboxItem(
        kind=InboxKind.SPEC_PROPOSAL,
        id=proposal.id,
        project=proposal.project or None,
        created=proposal.created,
        summary=", ".join(proposal.changes),
        requested_by=proposal.proposed_by,
        stale=_proposal_stale(proposal, path),
    )


def _spec_paths(specs: Mapping[str, Mapping]) -> dict[str, Path]:
    return {name: Path(s["_path"]) for name, s in specs.items() if s.get("_path") and not s.get("_error")}


def _run_items(project: str | None) -> Iterable[InboxItem]:
    return map(run_item, select_pending_approvals(STORE.load_records(project, RunStatus.NEEDS_APPROVAL)))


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


def pending_items(project: str | None = None, kind: InboxKind | None = None) -> list[InboxItem]:
    """All pending decisions (optionally of one project and/or kind), longest-waiting first."""
    items: list[InboxItem] = []
    if kind in (None, InboxKind.RUN_GATE, InboxKind.PUSH_GATE):
        items += [i for i in _run_items(project) if kind is None or i.kind is kind]
    if kind in (None, InboxKind.SPEC_PROPOSAL):
        items += _proposal_items(project)
    items.sort(key=lambda i: (i.created, str(i.kind), i.id))
    return items
