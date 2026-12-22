"""SQL persistence for non-run-record state: loop pause states, branch overrides and the active LLM.

Extracted from :class:`~fabrikant.runstore_sql.SqlRunStore` (issue #761) and following the same
collaborator pattern as :class:`~fabrikant.runstore_sql.SqlSessionLog`: every method runs in the
store's transaction helpers so the store keeps its exact transaction boundaries and locking
(ADR 0019 loop states, ADR 0004 branch overrides, ADR 0052 active LLM).
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from contextlib import AbstractContextManager
from datetime import UTC, datetime
from typing import Any, Protocol

from sqlalchemy import Connection, delete, insert, select, text, update
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from .runschema import ACTIVE_LLM_ROW_ID, active_llm, branch_overrides, loop_state_changes, loop_states
from .runstore import ActiveLlm, LoopState, LoopStateChange, ResumedState


class RunStateHost(Protocol):
    """The transaction helpers the state persistence needs from its owning store."""

    def write_tx(self) -> AbstractContextManager[Connection]:
        """Write transaction yielding a DB connection."""
        ...

    def read_tx(self) -> AbstractContextManager[Connection]:
        """Read transaction yielding a DB connection."""
        ...


class SqlRunState:
    """Loop states (with audit trail), branch overrides and the active LLM on the SQL store.

    All methods delegate to the host store's ``read_tx``/``write_tx`` so transaction boundaries,
    row/advisory locks, atomic upserts and DB-error translation stay exactly the store's."""

    def __init__(self, store: RunStateHost):
        self._store = store

    # ------------------------------------------------------------ Loop states (pause, ADR 0019)
    @staticmethod
    def _until_expired(until: str | None, now: datetime) -> bool:
        """Expired ``until`` (ISO text) at ``now`` — mirrors ``pause._expired``: no ``until`` or a
        broken one (wrong type/format) never expires (safer than auto-resume); naive counts as UTC."""
        if not until:
            return False
        try:
            dt = datetime.fromisoformat(until)
        except (TypeError, ValueError):
            return False
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt <= now

    @staticmethod
    def _loop_key(project: str, loop: str) -> str:
        """Key of a loop state in the public mapping: ``project/loop`` or the project alone."""
        return f"{project}/{loop}" if loop else project

    @staticmethod
    def _audit_row(
        conn: Connection, *, ts: str, actor: str, project: str, loop: str | None, old: str, new: str, until: str | None
    ) -> None:
        """Append one audit row in the caller's transaction."""
        conn.execute(
            insert(loop_state_changes).values(
                ts=ts, actor=actor, project=project, loop=loop, from_state=old, to_state=new, until=until
            )
        )

    @staticmethod
    def _dialect_insert(conn: Connection):
        """Conflict-capable INSERT for the connection's dialect."""
        return postgresql_insert if conn.dialect.name == "postgresql" else sqlite_insert

    def loop_states(self) -> dict[str, LoopState]:
        """All loop pause states keyed by ``project/loop`` (or ``project`` for the project-wide loop)."""
        with self._store.read_tx() as conn:
            rows = conn.execute(select(loop_states)).mappings().all()
        return {self._loop_key(r["project"], r["loop"]): LoopState(r["state"], r["until"]) for r in rows}

    def loop_state_change(
        self, project: str, loop: str | None, state: str, *, until: str | None, now: datetime, actor: str
    ) -> str:
        """Change a loop's pause state under row lock, audit the transition and return the old state."""
        loop_col = loop or ""
        with self._store.write_tx() as conn:
            row = (
                conn.execute(
                    select(loop_states)
                    .where(loop_states.c.project == project, loop_states.c.loop == loop_col)
                    .with_for_update()
                )
                .mappings()
                .first()
            )
            old = row["state"] if row is not None and not self._until_expired(row["until"], now) else "active"
            if state == "active":
                conn.execute(
                    delete(loop_states).where(loop_states.c.project == project, loop_states.c.loop == loop_col)
                )
            elif row is None:
                conn.execute(insert(loop_states).values(project=project, loop=loop_col, state=state, until=until))
            else:
                conn.execute(
                    update(loop_states)
                    .where(loop_states.c.project == project, loop_states.c.loop == loop_col)
                    .values(state=state, until=until)
                )
            self._audit_row(
                conn, ts=now.isoformat(), actor=actor, project=project, loop=loop, old=old, new=state, until=until
            )
        return old

    def loop_state_resume_expired(self, *, now: datetime, actor: str = "auto-resume") -> list[ResumedState]:
        """Resume expired paused loops under row lock, audit them and return the resumed states."""
        with self._store.write_tx() as conn:
            # Locked like :meth:`loop_state_change`: two instances must not both resume (and audit) a row.
            rows = conn.execute(select(loop_states).with_for_update()).mappings().all()
            due = [r for r in rows if self._until_expired(r["until"], now)]
            for r in due:
                conn.execute(
                    delete(loop_states).where(loop_states.c.project == r["project"], loop_states.c.loop == r["loop"])
                )
                self._audit_row(
                    conn,
                    ts=now.isoformat(),
                    actor=actor,
                    project=r["project"],
                    loop=r["loop"] or None,
                    old=r["state"],
                    new="active",
                    until=None,
                )
        return [ResumedState(self._loop_key(r["project"], r["loop"]), r["state"]) for r in due]

    def loop_state_put(
        self, project: str, loop: str | None, state: str, until: str | None, *, if_absent: bool = False
    ) -> bool:
        """Atomically upsert a loop state (``if_absent`` keeps an existing row)."""
        loop_col = loop or ""
        with self._store.write_tx() as conn:
            # Atomic upsert: two concurrent importers cannot both insert (check-then-insert could
            # raise on the PK); ``if_absent`` keeps the existing row (the legacy import's rule).
            stmt = self._dialect_insert(conn)(loop_states).values(
                project=project, loop=loop_col, state=state, until=until
            )
            index = [loop_states.c.project, loop_states.c.loop]
            if if_absent:
                stmt = stmt.on_conflict_do_nothing(index_elements=index)
            else:
                stmt = stmt.on_conflict_do_update(index_elements=index, set_={"state": state, "until": until})
            # RETURNING instead of ``rowcount``: psycopg reports -1 for an INSERT ... ON CONFLICT.
            return conn.execute(stmt.returning(loop_states.c.project)).first() is not None

    def loop_state_changes(self) -> list[LoopStateChange]:
        """All loop-state audit records in insertion order."""
        with self._store.read_tx() as conn:
            rows = conn.execute(select(loop_state_changes).order_by(loop_state_changes.c.id)).mappings().all()
        return [
            LoopStateChange(
                ts=r["ts"],
                actor=r["actor"],
                project=r["project"],
                loop=r["loop"],
                from_state=r["from_state"],
                to_state=r["to_state"],
                until=r["until"],
            )
            for r in rows
        ]

    def loop_state_changes_import(self, records: list[LoopStateChange]) -> None:
        """Append legacy audit records idempotently: a record whose full key
        (ts, actor, project, loop, from, to, until) is already stored is not
        inserted again — a second instance (or a restart after a failed rename
        of the legacy file) re-importing the same file adds no duplicates,
        while legitimately identical records inside one import keep their
        multiplicity (counted against the stored rows). Concurrent imports are
        serialised (PostgreSQL advisory xact lock; SQLite BEGIN IMMEDIATE), so
        two instances starting together cannot both pass the check. The records
        are stored verbatim: validating them (no invented states) is the caller's job."""
        rows = [
            {
                "ts": rec.ts,
                "actor": rec.actor,
                "project": rec.project,
                "loop": rec.loop or None,
                "from_state": rec.from_state,
                "to_state": rec.to_state,
                "until": rec.until,
            }
            for rec in records
        ]
        if not rows:
            return

        def _key(row: Mapping[Any, Any]) -> tuple[Any, ...]:
            return (
                row["ts"],
                row["actor"],
                row["project"],
                row["loop"],
                row["from_state"],
                row["to_state"],
                row["until"],
            )

        with self._store.write_tx() as conn:
            if conn.dialect.name == "postgresql":
                # Serialise concurrent importers across instances: on READ COMMITTED two instances
                # could both read "nothing stored" and both insert. The xact advisory lock is held
                # until commit, so the second importer reads the first one's rows. (SQLite writers
                # are already serialised by BEGIN IMMEDIATE; ``hashtext`` is stable per database.)
                conn.execute(text("SELECT pg_advisory_xact_lock(hashtext('fabrikant.loop_state_changes_import'))"))
            stored: Counter[tuple[Any, ...]] = Counter(
                _key(r)
                for r in conn.execute(
                    select(
                        loop_state_changes.c.ts,
                        loop_state_changes.c.actor,
                        loop_state_changes.c.project,
                        loop_state_changes.c.loop,
                        loop_state_changes.c.from_state,
                        loop_state_changes.c.to_state,
                        loop_state_changes.c.until,
                    )
                ).mappings()
            )
            fresh = []
            for row in rows:
                key = _key(row)
                if stored[key] > 0:  # already imported (e.g. by a second instance)
                    stored[key] -= 1
                    continue
                fresh.append(row)
            if fresh:
                conn.execute(insert(loop_state_changes), fresh)

    # ------------------------------------------------------------ Branch overrides (ADR 0004)
    def branch_overrides(self) -> dict[str, str]:
        """All runtime branch overrides keyed by project."""
        with self._store.read_tx() as conn:
            rows = conn.execute(select(branch_overrides)).mappings().all()
        return {r["project"]: r["branch"] for r in rows}

    def branch_override_put(self, project: str, branch: str, *, if_absent: bool = False) -> bool:
        """Atomically upsert a project's branch override (``if_absent`` keeps an existing row)."""
        with self._store.write_tx() as conn:
            # Atomic upsert (as in :meth:`loop_state_put`): concurrent importers cannot race the PK.
            stmt = self._dialect_insert(conn)(branch_overrides).values(project=project, branch=branch)
            if if_absent:
                stmt = stmt.on_conflict_do_nothing(index_elements=[branch_overrides.c.project])
            else:
                stmt = stmt.on_conflict_do_update(index_elements=[branch_overrides.c.project], set_={"branch": branch})
            # RETURNING instead of ``rowcount``: psycopg reports -1 for an INSERT ... ON CONFLICT.
            return conn.execute(stmt.returning(branch_overrides.c.project)).first() is not None

    def branch_override_delete(self, project: str) -> bool:
        """Delete a project's branch override; True when a row was removed."""
        with self._store.write_tx() as conn:
            result = conn.execute(delete(branch_overrides).where(branch_overrides.c.project == project))
            return result.rowcount > 0

    # ------------------------------------------------------------ Active LLM (ADR 0052)
    def active_llm(self) -> ActiveLlm | None:
        """The active LLM choice, or None when the configured default applies."""
        with self._store.read_tx() as conn:
            row = conn.execute(select(active_llm.c.provider, active_llm.c.model)).first()
        return ActiveLlm(row.provider, row.model) if row else None

    def active_llm_put(self, choice: ActiveLlm, *, if_absent: bool = False) -> bool:
        """Atomically set the active LLM choice (``if_absent`` keeps an existing choice)."""
        with self._store.write_tx() as conn:
            # Atomic upsert (as in :meth:`branch_override_put`): concurrent instances cannot race the PK.
            stmt = self._dialect_insert(conn)(active_llm).values(
                id=ACTIVE_LLM_ROW_ID, provider=choice.provider, model=choice.model
            )
            if if_absent:
                stmt = stmt.on_conflict_do_nothing(index_elements=[active_llm.c.id])
            else:
                stmt = stmt.on_conflict_do_update(
                    index_elements=[active_llm.c.id], set_={"provider": choice.provider, "model": choice.model}
                )
            return conn.execute(stmt.returning(active_llm.c.id)).first() is not None
