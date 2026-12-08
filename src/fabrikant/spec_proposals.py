"""Migration of the old spec-change proposals into ``spec_change`` decision requests (ADR 0078, stage 3).

Until stage 3 an MCP session's spec change was a JSON file under ``<state>/spec-proposals`` (ADR 0064/0066) that a
human applied with ``fabrikant proposals apply``. Requests replace them; this module only moves the pending ones
over, once, at server start (:func:`migrate_pending`), and is idempotent:

- a pending proposal whose ``base_hash`` still matches the spec becomes a pending ``spec_change`` request (source
  and requester the proposer, ``context.migrated_from`` the proposal id); its file is marked ``migrated`` with the
  request id;
- one that no longer applies (the spec moved on, the change is invalid or adds a secret) is marked ``rejected`` by
  ``migration`` with the reason — nobody can decide it on its old base, and nothing is applied;
- decided proposals stay where they are, a read-only archive under ``decided/``: their base is gone, so they cannot
  become complete requests.
"""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from pathlib import Path

from . import config
from .decisions import service as decisions
from .decisions import store as decision_store
from .decisions.model import Actor, DecisionError
from .filelock import locked
from .i18n import t

log = logging.getLogger("fabrikant.spec_proposals")

PROPOSALS_SUBDIR = "spec-proposals"
PROPOSAL_SUFFIX = ".json"
DECIDED_SUBDIR = "decided"
MIGRATION_ACTOR = "migration"
#: ``context`` key of a migrated request: the proposal it was made of.
MIGRATED_FROM = "migrated_from"
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


class ProposalStatus(StrEnum):
    """Lifecycle of an old proposal; ``migrated``: moved into a decision request."""

    PENDING = "pending"
    APPLIED = "applied"
    REJECTED = "rejected"
    MIGRATED = "migrated"


@dataclass
class SpecProposal:
    """One old proposal record; ``patch`` is a :meth:`~fabrikant.specs.SpecUpdate.from_payload` payload."""

    id: str
    project: str
    base_hash: str
    patch: dict
    proposed_by: str
    created: str
    status: ProposalStatus = ProposalStatus.PENDING
    decided_by: str = ""
    decided: str = ""
    changes: list[str] = field(default_factory=list)
    request_id: str = ""
    reason: str = ""

    @classmethod
    def from_dict(cls, data: object) -> SpecProposal:
        if not isinstance(data, dict):
            raise ValueError("not a JSON object")
        known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        known["status"] = ProposalStatus(known.get("status", ProposalStatus.PENDING))
        return cls(**known)


@dataclass(frozen=True)
class Migrated:
    """What happened to one pending proposal."""

    proposal_id: str
    request_id: str = ""
    reason: str = ""


def proposals_dir() -> Path:
    return config.STATE_DIR / PROPOSALS_SUBDIR


def _pending() -> list[tuple[Path, SpecProposal]]:
    found = []
    directory = proposals_dir()
    if not directory.is_dir():
        return found
    for path in sorted(directory.glob(f"*{PROPOSAL_SUFFIX}")):
        try:
            proposal = SpecProposal.from_dict(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError, TypeError) as e:
            log.warning("skipping unreadable spec proposal %s: %s", path.name, e)
            continue
        if proposal.status is ProposalStatus.PENDING and _ID_RE.match(proposal.id):
            found.append((path, proposal))
    return found


def _archive(path: Path, proposal: SpecProposal) -> None:
    """Move the decided record to ``decided/`` (atomic write first, then the pending file goes)."""
    target = proposals_dir() / DECIDED_SUBDIR / f"{proposal.id}{PROPOSAL_SUFFIX}"
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=target.parent, suffix=".tmp", delete=False, encoding="utf-8") as fd:
        json.dump(asdict(proposal), fd, indent=2)
        tmp = Path(fd.name)
    os.replace(tmp, target)
    path.unlink(missing_ok=True)


def migrate_pending() -> list[Migrated]:
    """Move every pending proposal into a ``spec_change`` request (or mark it rejected); idempotent, safe across
    processes (one lock). Without the SQL run store nothing happens."""
    out: list[Migrated] = []
    pending = _pending()
    if not pending:
        return out
    with locked(proposals_dir() / "migrate"):
        for path, proposal in _pending():
            out.append(_migrate_one(path, proposal))
    return out


def _migrated_request(proposal: SpecProposal) -> str:
    """The request an earlier start already made of ``proposal`` (``context.migrated_from``), ``""`` if none: a crash
    between creating it and archiving the file must not make a second one."""
    query = decision_store.Query(kind="spec_change", project=proposal.project, limit=decision_store.MAX_PAGE)
    while True:
        page = decisions.list_requests(query)
        for req in page.items:
            if req.context.get(MIGRATED_FROM) == proposal.id:
                return req.id
        if not page.next_cursor:
            return ""
        query = decision_store.Query(
            kind="spec_change", project=proposal.project, limit=decision_store.MAX_PAGE, cursor=page.next_cursor
        )


def _migrate_one(path: Path, proposal: SpecProposal) -> Migrated:
    now = config.utcnow().isoformat()
    if done := _migrated_request(proposal):
        proposal.status, proposal.decided_by, proposal.decided, proposal.request_id = (
            ProposalStatus.MIGRATED,
            MIGRATION_ACTOR,
            now,
            done,
        )
        _archive(path, proposal)
        return Migrated(proposal.id, request_id=done)
    try:
        req = decisions.create(
            "spec_change",
            {
                "base_hash": proposal.base_hash,
                "patch": proposal.patch,
                "reason": t("spec_proposals.migrated_reason", id=proposal.id),
            },
            actor=Actor.agent(proposal.proposed_by or "mcp"),
            project=proposal.project,
            server_context={MIGRATED_FROM: proposal.id},
        )
    except DecisionError as e:
        if e.status == 501:  # the JSON run store holds no requests: leave the proposal for a later start
            raise
        proposal.status, proposal.decided_by, proposal.decided, proposal.reason = (
            ProposalStatus.REJECTED,
            MIGRATION_ACTOR,
            now,
            str(e),
        )
        _archive(path, proposal)
        return Migrated(proposal.id, reason=str(e))
    proposal.status, proposal.decided_by, proposal.decided, proposal.request_id = (
        ProposalStatus.MIGRATED,
        MIGRATION_ACTOR,
        now,
        req.id,
    )
    _archive(path, proposal)
    return Migrated(proposal.id, request_id=req.id)
