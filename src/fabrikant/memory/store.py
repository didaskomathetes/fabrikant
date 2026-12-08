"""Project memories in the run-store database (ADR 0079, decision 1: SQLite and PostgreSQL, not the JSON store).

Every version is its own row and never changes its content. Writes happen in the transaction of the ``memory_change``
decision request that is applied (:meth:`MemoryStore.insert`, :meth:`MemoryStore.supersede`,
:meth:`MemoryStore.expire` take that transaction's connection), so the response, the memory and ``applied`` commit
together (ADR 0078, decision 13). The one write outside a request is an admin's :meth:`MemoryStore.hard_delete`.

Lists show the current (newest) version of each memory, newest first, keyset-paged like decision requests.
"""

from __future__ import annotations

import base64
import binascii
import json
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import ColumnElement, and_, delete, exists, insert, or_, select, update
from sqlalchemy.engine import Connection, RowMapping

from .. import config
from ..i18n import t
from ..runmodel import MemoryStatus
from ..runschema import memories, memory_scopes, memory_tags, run_memory_refs
from .model import MemoryContent, MemoryNotFound, MemoryUnsupported, MemoryVersion, ScopeBinding, valid_memory_id

DEFAULT_PAGE = 50
MAX_PAGE = 200
#: Active memories of a project the similarity match of a review looks at, at most (stage 2 ranks with FTS).
SIMILAR_SCAN_MAX = 1_000
#: Rounds of a hard delete: a version inserted concurrently is caught by the next round (one is the normal case).
HARD_DELETE_ROUNDS = 5

_newer = memories.alias("newer")
#: The current version of a memory: no newer version of the same memory exists.
_IS_CURRENT = ~exists().where(and_(_newer.c.memory_id == memories.c.memory_id, _newer.c.version > memories.c.version))


def encode_cursor(item: MemoryVersion) -> str:
    """Opaque position after ``item``."""
    return base64.urlsafe_b64encode(json.dumps([item.created_at, item.id]).encode()).decode()


def decode_cursor(cursor: str) -> tuple[str, str]:
    """``(created_at, id)`` of a cursor; :class:`ValueError` if it is not one."""
    try:
        at, vid = json.loads(base64.urlsafe_b64decode(cursor.encode()))
    except (binascii.Error, ValueError, TypeError) as e:
        raise ValueError(t("memory.bad_cursor")) from e
    if not isinstance(at, str) or not isinstance(vid, str):
        raise ValueError(t("memory.bad_cursor"))
    return at, vid


@dataclass(frozen=True)
class MemoryQuery:
    """Filter and page of a list of current versions; ``project`` ``""`` = every project and the global ones."""

    statuses: Collection[MemoryStatus] = (MemoryStatus.ACTIVE,)
    project: str | None = None
    kind: str | None = None
    limit: int = DEFAULT_PAGE
    cursor: str | None = None

    def where(self) -> ColumnElement[bool]:
        conds: list[ColumnElement[bool]] = [_IS_CURRENT]
        if self.statuses:
            conds.append(memories.c.status.in_([str(s) for s in self.statuses]))
        if self.project:
            conds.append(memories.c.project == self.project)
        if self.kind:
            conds.append(memories.c.kind == self.kind)
        if self.cursor:
            at, vid = decode_cursor(self.cursor)
            conds.append(or_(memories.c.created_at < at, and_(memories.c.created_at == at, memories.c.id < vid)))
        return and_(*conds)


@dataclass(frozen=True)
class MemoryPage:
    items: list[MemoryVersion]
    next_cursor: str | None


def _decode(conn: Connection, rows: Iterable[RowMapping]) -> list[MemoryVersion]:
    rows = list(rows)
    ids = [r["id"] for r in rows]
    scopes: dict[str, list[ScopeBinding]] = {i: [] for i in ids}
    tags: dict[str, list[str]] = {i: [] for i in ids}
    if ids:
        for s in conn.execute(
            select(memory_scopes)
            .where(memory_scopes.c.memory_version_id.in_(ids))
            .order_by(memory_scopes.c.memory_version_id, memory_scopes.c.position)
        ).mappings():
            scopes[s["memory_version_id"]].append(ScopeBinding(s["scope"], s["value"]))
        for tg in conn.execute(
            select(memory_tags).where(memory_tags.c.memory_version_id.in_(ids)).order_by(memory_tags.c.tag)
        ).mappings():
            tags[tg["memory_version_id"]].append(tg["tag"])
    return [
        MemoryVersion(
            id=r["id"],
            memory_id=r["memory_id"],
            version=r["version"],
            project=r["project"],
            content=MemoryContent(
                kind=r["kind"],
                title=r["title"],
                body=r["body"],
                scopes=tuple(scopes[r["id"]]),
                tags=tuple(tags[r["id"]]),
                valid_until=r["valid_until"],
            ),
            status=MemoryStatus(r["status"]),
            content_hash=r["content_hash"],
            created_by=r["created_by"],
            approved_by=r["approved_by"],
            created_at=r["created_at"],
            request_id=r["request_id"],
            source_run_id=r["source_run_id"],
            supersedes_id=r["supersedes_id"],
            expired_at=r["expired_at"],
            expired_by=r["expired_by"],
            expire_request_id=r["expire_request_id"],
        )
        for r in rows
    ]


def _current(conn: Connection, memory_id: str, *, lock: bool = False) -> MemoryVersion | None:
    query = select(memories).where(memories.c.memory_id == memory_id).order_by(memories.c.version.desc()).limit(1)
    if lock:
        query = query.with_for_update()
    found = _decode(conn, conn.execute(query).mappings().all())
    return found[0] if found else None


class MemoryStore:
    """Memories on the SQL run store's engine (shares its transactions and migrations)."""

    def __init__(self, sql_store: Any):
        self._sql = sql_store

    # ------------------------------------------------------------ reading
    def current(self, memory_id: str) -> MemoryVersion | None:
        """The newest version of a memory (``active`` or ``expired``); ``None`` if there is none."""
        if not valid_memory_id(memory_id):
            return None
        with self._sql.read_tx() as conn:
            return _current(conn, memory_id)

    def history(self, memory_id: str) -> list[MemoryVersion]:
        """Every version of a memory, oldest first; :class:`MemoryNotFound` if there is none (or it was deleted)."""
        if valid_memory_id(memory_id):
            with self._sql.read_tx() as conn:
                rows = conn.execute(
                    select(memories).where(memories.c.memory_id == memory_id).order_by(memories.c.version)
                ).mappings()
                found = _decode(conn, rows)
            if found:
                return found
        raise MemoryNotFound(t("memory.not_found", id=memory_id))

    def list(self, query: MemoryQuery) -> MemoryPage:
        limit = max(1, min(int(query.limit), MAX_PAGE))
        with self._sql.read_tx() as conn:
            rows = conn.execute(
                select(memories)
                .where(query.where())
                .order_by(memories.c.created_at.desc(), memories.c.id.desc())
                .limit(limit + 1)
            ).mappings()
            items = _decode(conn, rows)
        page = items[:limit]
        return MemoryPage(page, encode_cursor(page[-1]) if len(items) > limit else None)

    def active(self, project: str | None, limit: int = SIMILAR_SCAN_MAX) -> list[MemoryVersion]:
        """The active memories of ``project`` (``None``: the global ones), newest first — the candidates of the
        review's similarity match."""
        where = and_(
            _IS_CURRENT,
            memories.c.status == str(MemoryStatus.ACTIVE),
            memories.c.project.is_(None) if project is None else memories.c.project == project,
        )
        with self._sql.read_tx() as conn:
            rows = conn.execute(
                select(memories).where(where).order_by(memories.c.created_at.desc()).limit(limit)
            ).mappings()
            return _decode(conn, rows)

    def run_refs(self, run_id: str) -> list[dict[str, Any]]:
        """What run ``run_id`` was given (ADR 0079, decision 6): memory id, version and content hash per memory.
        Written from stage 3 on; a reference survives the memory's hard delete."""
        with self._sql.read_tx() as conn:
            rows = conn.execute(
                select(run_memory_refs).where(run_memory_refs.c.run_id == run_id).order_by(run_memory_refs.c.memory_id)
            ).mappings()
            return [dict(r) for r in rows]

    # ------------------------------------------------------------ writing (in a request's transaction)
    @staticmethod
    def lock_current(conn: Connection, memory_id: str) -> MemoryVersion | None:
        """The newest version of a memory, locked for the caller's write transaction."""
        return _current(conn, memory_id, lock=True)

    @staticmethod
    def insert(conn: Connection, version: MemoryVersion) -> None:
        """Insert one version with its scope bindings and tags."""
        row = version.to_dict()
        conn.execute(insert(memories).values(**{c.name: row[c.name] for c in memories.columns}))
        if version.content.scopes:
            conn.execute(
                insert(memory_scopes),
                [
                    {"memory_version_id": version.id, "position": i, "scope": s.type, "value": s.value}
                    for i, s in enumerate(version.content.scopes)
                ],
            )
        if version.content.tags:
            conn.execute(
                insert(memory_tags), [{"memory_version_id": version.id, "tag": tag} for tag in version.content.tags]
            )

    @staticmethod
    def supersede(conn: Connection, version_id: str) -> None:
        """Mark a version ``superseded`` (a newer one is inserted in the same transaction)."""
        conn.execute(
            update(memories)
            .where(memories.c.id == version_id, memories.c.status == str(MemoryStatus.ACTIVE))
            .values(status=str(MemoryStatus.SUPERSEDED))
        )

    @staticmethod
    def expire(conn: Connection, version_id: str, *, at: str, by: str, request_id: str | None) -> None:
        """Mark the current version ``expired``: by a human's ``memory_change`` (stage 1) or an expiry event
        (stage 2: ``issue_closed``, ``milestone_closed``, ``expires_after``)."""
        conn.execute(
            update(memories)
            .where(memories.c.id == version_id, memories.c.status == str(MemoryStatus.ACTIVE))
            .values(status=str(MemoryStatus.EXPIRED), expired_at=at, expired_by=by, expire_request_id=request_id)
        )

    # ------------------------------------------------------------ admin
    def hard_delete(self, memory_id: str) -> int:
        """Delete every version of a memory (with their scopes and tags) — an admin's act for content that must go,
        e.g. personal data (ADR 0079, decision 1). ``run_memory_refs`` keep id, version and hash. Returns the number of
        versions deleted; :class:`MemoryNotFound` if there were none.

        Race with an approved update (PostgreSQL, READ COMMITTED): the versions are locked first, so an update that
        has not locked the current version yet finds it gone and ends ``stale``; one that holds the lock is waited
        for. Its new version was not in the lock's snapshot, so every later statement selects the versions afresh
        (children by subquery, never a list read earlier), and the delete repeats until none is left."""
        if not valid_memory_id(memory_id):
            raise MemoryNotFound(t("memory.not_found", id=memory_id))
        of_memory = memories.c.memory_id == memory_id
        deleted = 0
        with self._sql.write_tx() as conn:
            if not conn.execute(select(memories.c.id).where(of_memory).with_for_update()).all():
                raise MemoryNotFound(t("memory.not_found", id=memory_id))
            for _ in range(HARD_DELETE_ROUNDS):
                versions = select(memories.c.id).where(of_memory)
                for child in (memory_scopes, memory_tags):  # explicit: no reliance on the FK pragma
                    conn.execute(delete(child).where(child.c.memory_version_id.in_(versions)))
                deleted += conn.execute(delete(memories).where(of_memory)).rowcount
                if conn.execute(select(memories.c.id).where(of_memory).limit(1)).first() is None:
                    break
        return deleted


def memory_store() -> MemoryStore:
    """The store of the active run-store backend; the JSON store refuses with a clear error."""
    if config.run_store_backend() != config.RUN_STORE_SQL:
        raise MemoryUnsupported(t("memory.json_store", env=config.RUN_STORE_ENV))
    from ..runstore_sql import store_for_url  # local: load SQLAlchemy only when used

    return MemoryStore(store_for_url(config.db_url()))
