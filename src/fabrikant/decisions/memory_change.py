"""Kind ``memory_change``: a project memory written only after a human approved it (ADR 0079, decision 3; ADR 0078).

The creator (an agent through MCP, the chat copilot on a user's request, the API) asks for one of three operations:

- ``create`` — ``{op: create, memory: {kind, title, body, scopes?, tags?, valid_until?}, reason?}``;
- ``update`` — ``{op: update, memory_id, base_version, base_hash, memory: {…changed fields}, reason?}``: a new version
  (fields left out keep the current version's value);
- ``expire`` — ``{op: expire, memory_id, base_version, base_hash, reason?}``.

``base_version``/``base_hash`` are what the creator read (like a ``spec_change``'s ``base_hash``): a request made on
an older version is refused, and one whose memory moved on before the response becomes ``stale``. The stored subject
is the entry old and new (ADR 0078, decision 2): ``base`` (the current version, for update and expire) and ``new``
(the complete new content with its hash), so the review and the effect come from the same subject.

Validation: kind, title, body and the limits of :mod:`fabrikant.memory.model`, scope bindings against the known scope
types (matching is stage 2), and no secret-shaped value anywhere in the new entry or the reason (refused, not masked:
decision 3). The review adds the diff against the current version and similar active entries of the same project (a
plain word match; full-text ranking is stage 2), so a near-duplicate becomes an update instead of a second entry.

The effect is ``internal`` (ADR 0078, decision 13): the response, the memory write and ``applied`` are one
transaction (:meth:`MemoryChange.apply_internal`). Responding follows the framework's rules: only a human operator,
a rejection needs a note.
"""

from __future__ import annotations

import dataclasses
import difflib
from collections.abc import Mapping
from typing import Any

from .. import config
from ..i18n import t
from ..memory.model import (
    BODY_ALLOWED_CONTROLS,
    SCOPE_WITHOUT_VALUE,
    MemoryContent,
    MemoryVersion,
    ScopeBinding,
    clean_text,
    content_hash,
    new_memory_id,
    new_version_id,
    significant_words,
    valid_memory_id,
)
from ..memory.store import MemoryStore, memory_store
from ..runmodel import MemoryStatus
from ..secrets import redact_text, secret_shapes
from . import store as _store
from .kinds import EffectClass, Kind, SubjectStale, register_kind
from .model import DecisionRequest, RequestInvalid

KIND = "memory_change"
OP_CREATE = "create"
OP_UPDATE = "update"
OP_EXPIRE = "expire"
OPS = (OP_CREATE, OP_UPDATE, OP_EXPIRE)
SUBJECT_FIELDS = frozenset({"op", "memory_id", "base_version", "base_hash", "memory", "reason", "source_run_id"})
REASON_MAX_CHARS = 2_000
RUN_ID_MAX_CHARS = 200
#: Similar entries a review shows at most, and the shared words that make an entry similar.
SIMILAR_MAX = 5
SIMILAR_MIN_SHARED = 2
DIFF_CONTEXT_LINES = 3
#: Server-set context of a request filed from a run's proposal (ADR 0095): the injection scan's verdict and findings,
#: shown in the review. Only fabrikant sets it: a creator's own value is dropped.
SCAN_CONTEXT = "proposal_scan"
#: Characters of a failed similarity match's error shown in a review (masked).
SIMILAR_ERROR_MAX_CHARS = 300


def _reason(subject: Mapping[str, Any]) -> str:
    reason = subject.get("reason") or ""
    if not isinstance(reason, str) or len(reason) > REASON_MAX_CHARS:
        raise RequestInvalid(t("memory_change.reason_invalid", limit=REASON_MAX_CHARS))
    return clean_text(reason, "reason", allowed=BODY_ALLOWED_CONTROLS).strip()


def _source_run(subject: Mapping[str, Any], run_id: str | None, project: str | None) -> str | None:
    """The run the proposal came from: the request's run, else the creator's ``source_run_id``. The review shows it
    as the source, so it must be a run that exists — of this project, unless the memory is global."""
    value = run_id or subject.get("source_run_id") or None
    if value is None:
        return None
    from ..runs import get_run

    run = get_run(value, project) if isinstance(value, str) and len(value) <= RUN_ID_MAX_CHARS else None
    if run is None or (project is not None and run.get("project") != project):
        raise RequestInvalid(t("memory_change.source_run_invalid"))
    return value


def _known_project(project: str | None) -> None:
    if project is None:
        return  # a global memory
    from ..specs import load_project

    if load_project(project) is None:
        raise RequestInvalid(t("memory_change.unknown_project", project=project))


def _version_dict(version: MemoryVersion) -> dict[str, Any]:
    return {"version": version.version, "content_hash": version.content_hash, **version.content.to_dict()}


def _base(subject: Mapping[str, Any], project: str | None) -> MemoryVersion:
    """The current version an update or expiry is made on — the one the creator read, or refused."""
    memory_id = subject.get("memory_id")
    if not valid_memory_id(memory_id):
        raise RequestInvalid(t("memory_change.memory_id_required"))
    current = memory_store().current(str(memory_id))
    if current is None:
        raise RequestInvalid(t("memory_change.not_found", id=memory_id))
    if current.project != project:
        raise RequestInvalid(t("memory_change.project_mismatch", id=memory_id, project=current.project or "-"))
    if current.status is not MemoryStatus.ACTIVE:
        raise RequestInvalid(t("memory_change.not_active", id=memory_id, status=current.status))
    base_version, base_hash = subject.get("base_version"), subject.get("base_hash")
    if isinstance(base_version, bool) or not isinstance(base_version, int) or not isinstance(base_hash, str):
        raise RequestInvalid(t("memory_change.base_required"))
    if (base_version, base_hash) != (current.version, current.content_hash):
        raise RequestInvalid(t("memory_change.stale_base", version=current.version))
    return current


def _scoped(content: MemoryContent, project: str | None) -> MemoryContent:
    """The content with the scope rules that need the memory's project, applied before it is hashed: a project memory
    without bindings is bound explicitly to its project (``{type: project}``); a global memory has no project to bind
    to, so it stays without bindings and a ``project`` binding is refused."""
    if project is None:
        if any(s.type == SCOPE_WITHOUT_VALUE for s in content.scopes):
            raise RequestInvalid(t("memory_change.project_scope_global"))
        return content
    if content.scopes:
        return content
    return dataclasses.replace(content, scopes=(ScopeBinding(SCOPE_WITHOUT_VALUE),))


def build_subject(subject: Mapping[str, Any], *, project: str | None, run_id: str | None) -> dict[str, Any]:
    """The stored subject of a creator's proposal (complete or refused, ADR 0078 decision 3)."""
    if unknown := sorted(set(subject) - SUBJECT_FIELDS):
        raise RequestInvalid(t("memory_change.unknown_fields", fields=", ".join(unknown)))
    op = subject.get("op")
    if op not in OPS:
        raise RequestInvalid(t("memory_change.bad_op", op=op, known=", ".join(OPS)))
    _known_project(project)
    reason, source_run_id = _reason(subject), _source_run(subject, run_id, project)
    today = config.utcnow().date()
    base: MemoryVersion | None = None
    if op == OP_CREATE:
        if any(key in subject for key in ("memory_id", "base_version", "base_hash")):
            raise RequestInvalid(t("memory_change.create_has_base"))
        memory_id = new_memory_id()
        new = _scoped(MemoryContent.parse(subject.get("memory"), today=today), project)
    else:
        base = _base(subject, project)
        memory_id = base.memory_id
        if op == OP_EXPIRE:
            if subject.get("memory") is not None:
                raise RequestInvalid(t("memory_change.expire_has_memory"))
            new = None
        else:
            new = _scoped(MemoryContent.parse(subject.get("memory"), today=today, base=base.content), project)
            if content_hash(project, new) == base.content_hash:
                raise RequestInvalid(t("memory_change.no_change"))
    # Decision 3: a secret-shaped value in what the request adds is refused, not masked.
    scanned = "\n".join([new.text() if new else "", reason])
    if found := secret_shapes(scanned):
        raise RequestInvalid(t("memory_change.secret", what=", ".join(found)))
    return {
        "op": op,
        "memory_id": memory_id,
        "project": project,
        "base": _version_dict(base) if base else None,
        "new": {**new.to_dict(), "content_hash": content_hash(project, new)} if new else None,
        "reason": reason,
        "source_run_id": source_run_id,
    }


# --------------------------------------------------------------------------- the review


def similar_entries(req: DecisionRequest, store: MemoryStore | None = None) -> list[dict[str, Any]]:
    """Active memories of the request's project that share words with the proposed (or expired) entry, most shared
    first — a plain word match; stage 2 ranks with full text (FTS5 / ``tsvector``)."""
    shown = req.subject.get("new") or req.subject.get("base") or {}
    words = significant_words(f"{shown.get('title', '')} {shown.get('body', '')}")
    if not words:
        return []
    scored = []
    for cand in (store or memory_store()).active(req.subject.get("project")):
        if cand.memory_id == req.subject.get("memory_id"):
            continue
        shared = words & significant_words(f"{cand.content.title} {cand.content.body}")
        if len(shared) >= SIMILAR_MIN_SHARED:
            scored.append((len(shared), cand.created_at, cand, sorted(shared)))
    scored.sort(key=lambda entry: (-entry[0], entry[1]))
    return [
        {
            "memory_id": cand.memory_id,
            "version": cand.version,
            "kind": cand.content.kind,
            "title": cand.content.title,
            "shared_words": shared,
        }
        for _, _, cand, shared in scored[:SIMILAR_MAX]
    ]


def changed_fields(base: Mapping[str, Any] | None, new: Mapping[str, Any] | None) -> list[str]:
    """The content fields an update changes (all set fields for a create, none for an expiry)."""
    if new is None:
        return []
    keys = ("kind", "title", "body", "scopes", "tags", "valid_until")
    return [k for k in keys if (base or {}).get(k) != new.get(k) and (base is not None or new.get(k))]


def body_diff(base: Mapping[str, Any] | None, new: Mapping[str, Any] | None) -> list[str]:
    """The unified diff of the body (without headers); a create shows every line added."""
    old_text = str((base or {}).get("body", "")) if base else ""
    new_text = str(new.get("body", "")) if new else old_text
    return [
        ln
        for ln in difflib.unified_diff(old_text.splitlines(), new_text.splitlines(), lineterm="", n=DIFF_CONTEXT_LINES)
        if not ln.startswith(("---", "+++"))
    ]


class MemoryChange(Kind):
    """A memory written, versioned or expired once a human approves (internal effect)."""

    name = KIND
    blocks = False
    effect = EffectClass.INTERNAL
    reconcile_stale = True  # a memory that moved on or was deleted: no pending request stays in the inbox (#378)
    server_context = frozenset({SCAN_CONTEXT})

    def validate(self, subject: Mapping[str, Any], *, project: str | None, run_id: str | None = None) -> dict[str, Any]:
        return build_subject(subject, project=project, run_id=run_id)

    def summary(self, req: DecisionRequest) -> str:
        s = req.subject
        shown = s.get("new") or s.get("base") or {}
        where = s.get("project") or t("memory.global")
        title = shown.get("title", "")
        if s.get("op") == OP_CREATE:
            return t("memory_change.summary_create", title=title, project=where)
        if s.get("op") == OP_UPDATE:
            return t("memory_change.summary_update", title=title, project=where)
        return t("memory_change.summary_expire", title=title, project=where)

    def review(self, req: DecisionRequest) -> dict[str, Any]:
        s = req.subject
        try:
            similar = similar_entries(req)
        except Exception as e:  # noqa: BLE001 — the review still shows what is decided
            similar, similar_error = [], redact_text(str(e))[:SIMILAR_ERROR_MAX_CHARS]
        else:
            similar_error = ""
        return {
            "op": s.get("op"),
            "memory_id": s.get("memory_id"),
            "project": s.get("project"),
            "base": s.get("base"),
            "new": s.get("new"),
            "changes": changed_fields(s.get("base"), s.get("new")),
            "body_diff": body_diff(s.get("base"), s.get("new")),
            "reason": s.get("reason", ""),
            "source_run_id": s.get("source_run_id"),
            "similar": similar,
            "similar_error": similar_error,
            "scan": req.context.get(SCAN_CONTEXT),
        }

    def stale_reason(self, req: DecisionRequest) -> str:
        """An update or expiry is stale once the memory is no longer the version it was made on."""
        s = req.subject
        if s.get("op") == OP_CREATE:
            return ""
        current = memory_store().current(str(s.get("memory_id")))
        return _moved(s, current)

    def apply(self, req: DecisionRequest) -> str:  # pragma: no cover — internal: always apply_internal
        raise NotImplementedError("memory_change applies in the response's transaction (apply_internal)")

    def apply_internal(self, req: DecisionRequest, conn: Any) -> str:
        """Write exactly the subject in the response's transaction: insert version 1, or supersede the current version
        with version + 1, or expire it. A memory that moved since the request was made raises :class:`SubjectStale`
        (everything rolls back; the request ends ``stale``)."""
        s = req.subject
        now = _store.utc_now()
        decider = req.decided_by or "-"
        if s["op"] == OP_CREATE:
            if MemoryStore.lock_current(conn, s["memory_id"]) is not None:
                raise SubjectStale(t("memory_change.exists", id=s["memory_id"]))
            MemoryStore.insert(conn, self._version(req, 1, None, now, decider))
            return t("memory_change.created", id=s["memory_id"])
        current = MemoryStore.lock_current(conn, s["memory_id"])
        if reason := _moved(s, current):
            raise SubjectStale(reason)
        assert current is not None  # _moved says why otherwise  # nosec B101 # internal invariant, not input validation
        if s["op"] == OP_EXPIRE:
            MemoryStore.expire(conn, current.id, at=now, by=decider, request_id=req.id)
            return t("memory_change.expired", id=s["memory_id"], version=current.version)
        MemoryStore.supersede(conn, current.id)
        MemoryStore.insert(conn, self._version(req, current.version + 1, current.id, now, decider))
        return t("memory_change.updated", id=s["memory_id"], version=current.version + 1)

    @staticmethod
    def _version(req: DecisionRequest, number: int, supersedes: str | None, now: str, decider: str) -> MemoryVersion:
        s = req.subject
        content = MemoryContent.from_dict(s["new"])
        return MemoryVersion(
            id=new_version_id(),
            memory_id=s["memory_id"],
            version=number,
            project=s.get("project"),
            content=content,
            status=MemoryStatus.ACTIVE,
            content_hash=content_hash(s.get("project"), content),
            created_by=req.requested_by,
            approved_by=decider,
            created_at=now,
            request_id=req.id,
            source_run_id=s.get("source_run_id"),
            supersedes_id=supersedes,
        )


def _moved(subject: Mapping[str, Any], current: MemoryVersion | None) -> str:
    """Why an update or expiry no longer applies to ``current`` ("" if it still does)."""
    base = subject.get("base") or {}
    if current is None:
        return t("memory_change.stale_deleted", id=subject.get("memory_id"))
    if current.status is not MemoryStatus.ACTIVE:
        return t("memory_change.stale_not_active", id=current.memory_id, status=current.status)
    if (current.version, current.content_hash) != (base.get("version"), base.get("content_hash")):
        return t("memory_change.stale_changed", id=current.memory_id, version=current.version)
    return ""


def propose(
    actor: Any,
    *,
    op: str,
    memory: Mapping[str, Any] | None = None,
    project: str | None = None,
    memory_id: str | None = None,
    base_version: int | None = None,
    base_hash: str | None = None,
    reason: str = "",
    run_id: str | None = None,
    server_context: Mapping[str, Any] | None = None,
    request_id: str | None = None,
) -> DecisionRequest:
    """Create a ``memory_change`` request as ``actor`` (an MCP session or the chat copilot): the one write the agent
    tools offer. An update or expiry without ``project`` takes the memory's own project; the kind still refuses a
    project that is not the memory's. ``server_context`` is fabrikant's own (the scan of a run's proposal), never a
    client's. ``request_id`` is fabrikant's deterministic id for a run's proposal."""
    from . import service

    if project is None and memory_id and op != OP_CREATE and valid_memory_id(memory_id):
        current = memory_store().current(memory_id)
        project = current.project if current is not None else None
    subject: dict[str, Any] = {"op": op, "reason": reason}
    if memory is not None:
        subject["memory"] = dict(memory)
    for key, value in (("memory_id", memory_id), ("base_version", base_version), ("base_hash", base_hash)):
        if value is not None:
            subject[key] = value
    return service.create(
        KIND,
        subject,
        actor=actor,
        project=project or None,
        run_id=run_id or None,
        server_context=server_context,
        request_id=request_id,
    )


register_kind(MemoryChange())
