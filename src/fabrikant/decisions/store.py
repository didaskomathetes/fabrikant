"""Decision requests in the run-store database (ADR proposal 0078, decision 1: database only).

Requests need the SQL run store (SQLite locally, PostgreSQL on Kubernetes); with the JSON store every operation
raises :class:`~fabrikant.decisions.model.DecisionsUnsupported`. A status change is a compare-and-set in one write
transaction (:meth:`DecisionStore.transition`): of two concurrent responses exactly one wins, and an effect runs at
most once.

Lists are ordered by ``requested_at`` (then ``id``) and paged by keyset: the cursor is the opaque position of the
last item, so new requests never shift a page.
"""

from __future__ import annotations

import base64
import binascii
import json
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from sqlalchemy import ColumnElement, and_, insert, or_, select, true, update

from .. import config
from ..i18n import t
from ..runmodel import DECISION_TRANSITIONS, DecisionStatus, InvalidTransition, check_transition
from ..runschema import decision_requests as table
from .model import DecisionRequest, DecisionsUnsupported, RequestConflict, RequestNotFound, valid_request_id

DEFAULT_PAGE = 50
MAX_PAGE = 200
_COLUMNS = (
    "id",
    "kind",
    "project",
    "source",
    "run_id",
    "status",
    "response",
    "note",
    "result",
    "requested_by",
    "decided_by",
    "requested_at",
    "decided_at",
    "applied_at",
    "blocks",
    "effect_started_at",
    "effect_owner",
)
# Fields a transition may set besides the status (never subject, kind or source).
_DECISION_FIELDS = frozenset(
    {"response", "note", "result", "decided_by", "decided_at", "applied_at", "effect_started_at", "effect_owner"}
)


def utc_now() -> str:
    """Current time in the fixed-width ISO form the store orders by."""
    return config.utcnow().strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _row(req: DecisionRequest) -> dict[str, Any]:
    values = {name: getattr(req, name) for name in _COLUMNS}
    values["status"] = str(req.status)
    values["subject"] = json.dumps(dict(req.subject), sort_keys=True, ensure_ascii=False)
    values["context"] = json.dumps(dict(req.context), sort_keys=True, ensure_ascii=False)
    return values


def _decode(row: Mapping[str, Any]) -> DecisionRequest:
    data = {name: row[name] for name in _COLUMNS}
    return DecisionRequest(subject=json.loads(row["subject"]), context=json.loads(row["context"] or "{}"), **data)


@dataclass(frozen=True)
class Page:
    """One page of a list: the items and the cursor of the next page (``None`` = last page)."""

    items: list[DecisionRequest]
    next_cursor: str | None


def encode_cursor(req: DecisionRequest) -> str:
    """Opaque position after ``req``."""
    return base64.urlsafe_b64encode(json.dumps([req.requested_at, req.id]).encode()).decode()


def decode_cursor(cursor: str) -> tuple[str, str]:
    """``(requested_at, id)`` of a cursor; :class:`ValueError` if it is not one."""
    try:
        at, rid = json.loads(base64.urlsafe_b64decode(cursor.encode()))
    except (binascii.Error, ValueError, TypeError) as e:
        raise ValueError(t("decisions.bad_cursor")) from e
    if not isinstance(at, str) or not valid_request_id(rid):
        raise ValueError(t("decisions.bad_cursor"))
    return at, rid


@dataclass(frozen=True)
class Query:
    """Filter, order and page of a list."""

    statuses: Collection[DecisionStatus] = ()
    kind: str | None = None
    project: str | None = None
    run_id: str | None = None
    newest_first: bool = False
    limit: int = DEFAULT_PAGE
    cursor: str | None = None

    def where(self) -> ColumnElement[bool]:
        conds: list[ColumnElement[bool]] = [true()]
        if self.statuses:
            conds.append(table.c.status.in_([str(s) for s in self.statuses]))
        for column, value in (
            (table.c.kind, self.kind),
            (table.c.project, self.project),
            (table.c.run_id, self.run_id),
        ):
            if value:
                conds.append(column == value)
        if self.cursor:
            at, rid = decode_cursor(self.cursor)
            if self.newest_first:
                conds.append(or_(table.c.requested_at < at, and_(table.c.requested_at == at, table.c.id < rid)))
            else:
                conds.append(or_(table.c.requested_at > at, and_(table.c.requested_at == at, table.c.id > rid)))
        return and_(*conds)


class DecisionStore:
    """Requests on the SQL run store's engine (shares its transactions and migrations)."""

    def __init__(self, sql_store: Any):
        self._sql = sql_store

    def insert(self, req: DecisionRequest) -> DecisionRequest:
        with self._sql.write_tx() as conn:
            conn.execute(insert(table).values(**_row(req)))
        return req

    def get(self, request_id: str) -> DecisionRequest | None:
        if not valid_request_id(request_id):
            return None
        with self._sql.read_tx() as conn:
            row = conn.execute(select(table).where(table.c.id == request_id)).mappings().first()
        return _decode(row) if row else None

    def require(self, request_id: str) -> DecisionRequest:
        """The request or :class:`RequestNotFound`."""
        req = self.get(request_id)
        if req is None:
            raise RequestNotFound(t("decisions.not_found", id=request_id))
        return req

    def list(self, query: Query) -> Page:
        limit = max(1, min(int(query.limit), MAX_PAGE))
        order = (
            (table.c.requested_at.desc(), table.c.id.desc())
            if query.newest_first
            else (
                table.c.requested_at,
                table.c.id,
            )
        )
        with self._sql.read_tx() as conn:
            rows = conn.execute(select(table).where(query.where()).order_by(*order).limit(limit + 1)).mappings().all()
        items = [_decode(r) for r in rows[:limit]]
        return Page(items, encode_cursor(items[-1]) if len(rows) > limit else None)

    def transition(
        self, request_id: str, target: DecisionStatus, *, expect: Iterable[DecisionStatus] | None = None, **fields: Any
    ) -> DecisionRequest:
        """Move a request to ``target`` (compare-and-set) and set decision ``fields``.

        ``expect``: the states the caller saw; another current state (a concurrent response won) raises
        :class:`RequestConflict`, as does a transition :data:`DECISION_TRANSITIONS` forbids."""
        unknown = set(fields) - _DECISION_FIELDS
        if unknown:
            raise ValueError(f"not a decision field: {sorted(unknown)}")
        with self._sql.write_tx() as conn:
            row = conn.execute(select(table).where(table.c.id == request_id).with_for_update()).mappings().first()
            if row is None:
                raise RequestNotFound(t("decisions.not_found", id=request_id))
            current = DecisionStatus(row["status"])
            if expect is not None and current not in set(expect):
                raise RequestConflict(t("decisions.conflict", id=request_id, status=current))
            try:
                check_transition(DECISION_TRANSITIONS, current, target)
            except InvalidTransition as e:
                raise RequestConflict(t("decisions.conflict", id=request_id, status=current)) from e
            conn.execute(update(table).where(table.c.id == request_id).values(status=str(target), **fields))
            row = conn.execute(select(table).where(table.c.id == request_id)).mappings().first()
        return _decode(row)

    def add_context(self, request_id: str, values: Mapping[str, Any]) -> DecisionRequest:
        """Merge server-set ``values`` into a request's ``context`` (display data such as the pull request a
        ``spec_change`` opened); the subject never changes."""
        with self._sql.write_tx() as conn:
            row = conn.execute(select(table).where(table.c.id == request_id).with_for_update()).mappings().first()
            if row is None:
                raise RequestNotFound(t("decisions.not_found", id=request_id))
            context = json.loads(row["context"] or "{}") | dict(values)
            text = json.dumps(context, sort_keys=True, ensure_ascii=False)
            conn.execute(update(table).where(table.c.id == request_id).values(context=text))
            row = conn.execute(select(table).where(table.c.id == request_id)).mappings().first()
        return _decode(row)

    def mark_effect_started(
        self, request_id: str, owner: str = "", *, seen: DecisionRequest | None = None
    ) -> DecisionRequest:
        """Record durably that ``owner`` starts the effect of an ``approved`` request now (before any external side
        effect); :class:`RequestConflict` if the request is no longer ``approved`` or — with ``seen`` — another
        process claimed the effect since ``seen`` was read (compare-and-set on start time and owner)."""
        return self._set_effect(request_id, seen, effect_started_at=utc_now(), effect_owner=owner or None)

    def release_effect(self, request_id: str, *, seen: DecisionRequest, result: str = "") -> DecisionRequest:
        """Give up the claim on the effect of an ``approved`` request after a transient failure, so that recovery
        takes it over at once instead of after the owner's lease (it asks the host whether the effect happened
        first); ``result`` notes why it is retried. Compare-and-set as :meth:`mark_effect_started`."""
        return self._set_effect(request_id, seen, effect_started_at=None, effect_owner=None, result=result or None)

    def _set_effect(self, request_id: str, seen: DecisionRequest | None, **values: Any) -> DecisionRequest:
        with self._sql.write_tx() as conn:
            row = conn.execute(select(table).where(table.c.id == request_id).with_for_update()).mappings().first()
            if row is None:
                raise RequestNotFound(t("decisions.not_found", id=request_id))
            claimed = seen is not None and (row["effect_started_at"], row["effect_owner"]) != (
                seen.effect_started_at,
                seen.effect_owner,
            )
            if row["status"] != str(DecisionStatus.APPROVED) or claimed:
                raise RequestConflict(t("decisions.conflict", id=request_id, status=row["status"]))
            conn.execute(update(table).where(table.c.id == request_id).values(**values))
            row = conn.execute(select(table).where(table.c.id == request_id)).mappings().first()
        return _decode(row)

    def apply_internal(
        self,
        request_id: str,
        effect: Callable[[Any, DecisionRequest], str],
        *,
        applied_at: str,
        expect: Iterable[DecisionStatus] = (DecisionStatus.APPROVED,),
        **fields: Any,
    ) -> DecisionRequest:
        """Record the decision ``fields``, run the ``internal`` ``effect(conn, request)`` and record ``applied`` with
        its result in ONE write transaction: all happen or none (an exception rolls everything back and propagates;
        the request keeps its status). ``expect``: the states it may be in — ``pending`` for a response (an
        internal kind goes from ``pending`` straight to ``applied``), ``approved`` for a row recovery completes.
        :class:`RequestConflict` if it is in another state."""
        unknown = set(fields) - _DECISION_FIELDS
        if unknown:
            raise ValueError(f"not a decision field: {sorted(unknown)}")
        with self._sql.write_tx() as conn:
            row = conn.execute(select(table).where(table.c.id == request_id).with_for_update()).mappings().first()
            if row is None:
                raise RequestNotFound(t("decisions.not_found", id=request_id))
            if row["status"] not in {str(s) for s in expect}:
                raise RequestConflict(t("decisions.conflict", id=request_id, status=row["status"]))
            if fields:
                conn.execute(update(table).where(table.c.id == request_id).values(**fields))
                row = conn.execute(select(table).where(table.c.id == request_id)).mappings().first()
            result = effect(conn, _decode(row))
            conn.execute(
                update(table)
                .where(table.c.id == request_id)
                .values(status=str(DecisionStatus.APPLIED), result=result, applied_at=applied_at)
            )
            row = conn.execute(select(table).where(table.c.id == request_id)).mappings().first()
        return _decode(row)


def decision_store() -> DecisionStore:
    """The store of the active run-store backend; the JSON store refuses with a clear error."""
    if config.run_store_backend() != config.RUN_STORE_SQL:
        raise DecisionsUnsupported(t("decisions.json_store", env=config.RUN_STORE_ENV))
    from ..runstore_sql import store_for_url  # local: load SQLAlchemy only when used

    return DecisionStore(store_for_url(config.db_url()))
