"""The memory API as plain functions (ADR 0079): HTTP, MCP, the chat copilot and the CLI call these.

Reading is open to every signed-in user (decision 7): :func:`list_payload` (the current version of each memory,
filtered by project, status and kind) and :func:`detail_payload` (the current version, every version, and the open
``memory_change`` requests about it). Writing happens only through ``memory_change`` decision requests; the one
exception is :func:`delete_payload`, an admin's hard delete of every version (decision 1).
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from .. import auth
from ..decisions import store as decision_store
from ..decisions.model import Actor, ActorKind, RequestForbidden
from ..i18n import t
from ..runmodel import DecisionStatus, MemoryStatus
from .model import KINDS, MemoryVersion
from .store import DEFAULT_PAGE, MemoryQuery, memory_store

log = logging.getLogger("fabrikant.memory")

STATUS_ALL = "all"
#: Statuses a list can ask for: the current version of a memory is never ``superseded``.
LIST_STATUSES = (str(MemoryStatus.ACTIVE), str(MemoryStatus.EXPIRED), STATUS_ALL)


def parse_query(params: Mapping[str, str]) -> MemoryQuery:
    """List query from request parameters (``status``, ``project``, ``kind``, ``limit``, ``cursor``);
    :class:`ValueError` for a malformed one."""
    status = (params.get("status") or str(MemoryStatus.ACTIVE)).strip().lower()
    if status not in LIST_STATUSES:
        raise ValueError(t("memory.bad_status", status=status, known=", ".join(LIST_STATUSES)))
    kind = (params.get("kind") or "").strip() or None
    if kind and kind not in KINDS:
        raise ValueError(t("memory.kind_unknown", kind=kind, known=", ".join(KINDS)))
    raw_limit = (params.get("limit") or "").strip()
    try:
        limit = int(raw_limit) if raw_limit else DEFAULT_PAGE
    except ValueError:
        raise ValueError(t("memory.bad_limit", limit=raw_limit)) from None
    return MemoryQuery(
        statuses=() if status == STATUS_ALL else (MemoryStatus(status),),
        project=(params.get("project") or "").strip() or None,
        kind=kind,
        limit=limit,
        cursor=params.get("cursor") or None,
    )


def list_item(version: MemoryVersion) -> dict[str, Any]:
    """Compact list form: the current version without its body."""
    out = version.to_dict()
    out.pop("body")
    return out


def list_payload(params: Mapping[str, str]) -> dict[str, Any]:
    page = memory_store().list(parse_query(params))
    return {"items": [list_item(v) for v in page.items], "next_cursor": page.next_cursor}


def _open_requests(memory_id: str, project: str | None) -> list[dict[str, Any]]:
    """Pending ``memory_change`` requests about ``memory_id`` (an update or expiry waiting for a human): every page of
    the project's pending ``memory_change`` requests (the request store has no subject index)."""
    from ..decisions import service

    found: list[dict[str, Any]] = []
    cursor = None
    while True:
        query = decision_store.Query(
            statuses=[DecisionStatus.PENDING],
            kind="memory_change",
            project=project,
            limit=decision_store.MAX_PAGE,
            cursor=cursor,
        )
        page = decision_store.decision_store().list(query)
        found += [
            {"id": r.id, "op": r.subject.get("op"), "summary": service.summary(r), "requested_by": r.requested_by}
            for r in page.items
            if r.subject.get("memory_id") == memory_id
        ]
        if not (cursor := page.next_cursor):
            return found


def detail_payload(memory_id: str) -> dict[str, Any]:
    """The memory's current version, its version history (newest first) and its open requests."""
    history = memory_store().history(memory_id)
    current = history[-1]
    return {
        "memory": current.to_dict(),
        "history": [v.to_dict() for v in reversed(history)],
        "open_requests": _open_requests(memory_id, current.project),
    }


def may_delete(actor: Actor) -> bool:
    """Only a person with the admin role hard-deletes (ADR 0079, decision 1): never an agent or the API token, whose
    holder proves no human presence (ADR 0078, decision 5)."""
    if actor.kind is not ActorKind.HUMAN or actor.role not in auth.ROLES:
        return False
    return auth.Principal(actor.name, actor.role).allows(auth.ADMIN)


def delete_payload(memory_id: str, actor: Actor) -> dict[str, Any]:
    """Hard-delete every version of a memory; ``run_memory_refs`` keep id, version and hash."""
    if not may_delete(actor):
        raise RequestForbidden(t("memory.delete_forbidden", actor=actor.name))
    deleted = memory_store().hard_delete(memory_id)
    log.warning("memory %s hard-deleted by %s (%d version(s))", memory_id, actor.name, deleted)
    return {"ok": True, "memory_id": memory_id, "deleted_versions": deleted}
