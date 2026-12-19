"""The run side of project memory in the run-store database (ADR 0079 decision 6, ADR 0095).

- ``run_memory_refs``: every memory version a run fetched — the frozen set a replay or golden eval of the run gets;
- ``run_memory_gaps``: frozen versions a replay could not get (deleted or sealed: sealing wins over replay);
- ``run_memory_proposals``: what the run's agent sessions proposed, scanned, until it is filed after the run;
- ``run_memory_tokens``: the memory gateway's per-session run tokens (only the SHA-256 of a secret is stored).

Plain storage: who may read what is :mod:`fabrikant.memory.run_reads`'s, the scan and the filing
:mod:`fabrikant.memory.run_proposals`'s.
"""

from __future__ import annotations

import hashlib
import json
import secrets
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from sqlalchemy import delete, func, insert, or_, select, update
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import Connection

from .. import config
from ..runschema import run_memory_gaps, run_memory_proposals, run_memory_refs, run_memory_tokens, runs
from .model import MemoryVersion

#: Prefix of a run token: masked by :mod:`fabrikant.secrets` like the other ``fbk_`` tokens.
TOKEN_PREFIX = "fbk_run_"  # nosec B105 # token prefix, not a secret
TOKEN_BYTES = 32
#: How long a run token lives at most; it is revoked when its session ends, this only bounds a lost revocation.
TOKEN_TTL = timedelta(hours=24)
RUNNING = "running"


def _now() -> str:
    return config.utcnow().strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class MemoryRef:
    """One memory version a run fetched (ADR 0079, decision 6): the memory, its version and its content hash."""

    memory_id: str
    version: int
    content_hash: str


@dataclass(frozen=True)
class MemoryGap:
    """A frozen version a replay could not get, and why (``deleted`` or ``sealed``)."""

    memory_id: str
    version: int
    reason: str


@dataclass(frozen=True)
class StoredProposal:
    """A proposal as kept for the run: the agent's data, its scan and, once filed, the request or the refusal."""

    run_id: str
    seq: int
    step: str
    proposal: dict[str, Any]
    scan_verdict: str
    scan_findings: list[dict[str, Any]] = field(default_factory=list)
    created_at: str = ""
    request_id: str | None = None
    filing_error: str | None = None

    @property
    def filed(self) -> bool:
        return self.request_id is not None or self.filing_error is not None


def _upsert_nothing(conn: Connection, table: Any, rows: list[dict[str, Any]], index: list[Any]) -> None:
    """Insert ``rows``, keeping existing ones (two sessions of a run may fetch the same memory at once)."""
    if not rows:
        return
    dialect_insert = postgresql_insert if conn.dialect.name == "postgresql" else sqlite_insert
    conn.execute(dialect_insert(table).values(rows).on_conflict_do_nothing(index_elements=index))


class RunMemoryStore:
    """The run-side memory tables on the SQL run store's engine."""

    def __init__(self, sql_store: Any):
        self._sql = sql_store

    # ------------------------------------------------------------ fetched versions
    def refs(self, run_id: str) -> list[MemoryRef]:
        """The versions ``run_id`` fetched, by memory id."""
        with self._sql.read_tx() as conn:
            rows = conn.execute(
                select(run_memory_refs).where(run_memory_refs.c.run_id == run_id).order_by(run_memory_refs.c.memory_id)
            ).mappings()
            return [MemoryRef(r["memory_id"], r["version"], r["content_hash"]) for r in rows]

    def record_fetches(self, run_id: str, versions: Collection[MemoryVersion]) -> None:
        """Record that ``run_id`` fetched ``versions``; a memory it fetched before keeps its first version."""
        rows = [
            {"run_id": run_id, "memory_id": v.memory_id, "version": v.version, "content_hash": v.content_hash}
            for v in {v.memory_id: v for v in versions}.values()
        ]
        with self._sql.write_tx() as conn:
            _upsert_nothing(conn, run_memory_refs, rows, [run_memory_refs.c.run_id, run_memory_refs.c.memory_id])

    # ------------------------------------------------------------ gaps of a replay
    def gaps(self, run_id: str) -> list[MemoryGap]:
        with self._sql.read_tx() as conn:
            rows = conn.execute(
                select(run_memory_gaps).where(run_memory_gaps.c.run_id == run_id).order_by(run_memory_gaps.c.memory_id)
            ).mappings()
            return [MemoryGap(r["memory_id"], r["version"], r["reason"]) for r in rows]

    def record_gaps(self, run_id: str, gaps: Collection[MemoryGap]) -> None:
        rows = [
            {"run_id": run_id, "memory_id": g.memory_id, "version": g.version, "reason": g.reason, "noted_at": _now()}
            for g in gaps
        ]
        with self._sql.write_tx() as conn:
            _upsert_nothing(conn, run_memory_gaps, rows, [run_memory_gaps.c.run_id, run_memory_gaps.c.memory_id])

    # ------------------------------------------------------------ proposals
    def add_proposals(
        self, run_id: str, step: str, entries: Sequence[tuple[dict[str, Any], str, list[dict[str, Any]]]]
    ) -> list[StoredProposal]:
        """Keep ``(proposal, scan_verdict, scan_findings)`` entries of one session, numbered after the run's others."""
        if not entries:
            return []
        now = _now()
        with self._sql.write_tx() as conn:
            last = conn.execute(
                select(func.max(run_memory_proposals.c.seq)).where(run_memory_proposals.c.run_id == run_id)
            ).scalar()
            start = 0 if last is None else last + 1
            stored = [
                StoredProposal(run_id, start + i, step, proposal, verdict, findings, now)
                for i, (proposal, verdict, findings) in enumerate(entries)
            ]
            conn.execute(
                insert(run_memory_proposals),
                [
                    {
                        "run_id": p.run_id,
                        "seq": p.seq,
                        "step": p.step,
                        "proposal": json.dumps(p.proposal, ensure_ascii=False, sort_keys=True),
                        "scan_verdict": p.scan_verdict,
                        "scan_findings": json.dumps(p.scan_findings, ensure_ascii=False),
                        "created_at": p.created_at,
                    }
                    for p in stored
                ],
            )
        return stored

    def proposals(self, run_ids: Collection[str]) -> list[StoredProposal]:
        """The proposals of ``run_ids``, oldest first."""
        if not run_ids:
            return []
        with self._sql.read_tx() as conn:
            rows = conn.execute(
                select(run_memory_proposals)
                .where(run_memory_proposals.c.run_id.in_(list(run_ids)))
                .order_by(run_memory_proposals.c.created_at, run_memory_proposals.c.run_id, run_memory_proposals.c.seq)
            ).mappings()
            return [
                StoredProposal(
                    run_id=r["run_id"],
                    seq=r["seq"],
                    step=r["step"],
                    proposal=json.loads(r["proposal"]),
                    scan_verdict=r["scan_verdict"],
                    scan_findings=json.loads(r["scan_findings"]),
                    created_at=r["created_at"],
                    request_id=r["request_id"],
                    filing_error=r["filing_error"],
                )
                for r in rows
            ]

    def mark_filed(self, run_id: str, seq: int, *, request_id: str | None = None, error: str | None = None) -> None:
        """Record how filing a proposal ended (once: a filed proposal is never filed again)."""
        with self._sql.write_tx() as conn:
            conn.execute(
                update(run_memory_proposals)
                .where(
                    run_memory_proposals.c.run_id == run_id,
                    run_memory_proposals.c.seq == seq,
                    run_memory_proposals.c.request_id.is_(None),
                    run_memory_proposals.c.filing_error.is_(None),
                )
                .values(request_id=request_id, filing_error=error)
            )

    # ------------------------------------------------------------ run tokens of the gateway
    def mint_token(self, run_id: str) -> str:
        """A new run token for one agent session of ``run_id``; the secret is returned once and never stored."""
        secret = TOKEN_PREFIX + secrets.token_urlsafe(TOKEN_BYTES)
        now = config.utcnow()
        now_text = now.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        with self._sql.write_tx() as conn:
            _purge_tokens(conn, now_text)
            conn.execute(
                insert(run_memory_tokens).values(
                    token_hash=_hash(secret),
                    run_id=run_id,
                    created_at=now_text,
                    expires_at=(now + TOKEN_TTL).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                )
            )
        return secret

    def token_run(self, secret: str) -> str | None:
        """The run a token belongs to, if it is known, neither revoked nor expired, and its run is running."""
        if not secret.startswith(TOKEN_PREFIX):
            return None
        with self._sql.read_tx() as conn:
            row = conn.execute(
                select(run_memory_tokens.c.run_id)
                .join(runs, runs.c.id == run_memory_tokens.c.run_id)
                .where(
                    run_memory_tokens.c.token_hash == _hash(secret),
                    run_memory_tokens.c.revoked_at.is_(None),
                    run_memory_tokens.c.expires_at > _now(),
                    runs.c.status == RUNNING,
                )
            ).first()
        return row.run_id if row else None

    def revoke_token(self, secret: str) -> None:
        with self._sql.write_tx() as conn:
            conn.execute(
                update(run_memory_tokens)
                .where(run_memory_tokens.c.token_hash == _hash(secret), run_memory_tokens.c.revoked_at.is_(None))
                .values(revoked_at=_now())
            )

    def purge_tokens(self) -> int:
        """Delete revoked or expired run tokens; returns the number of rows removed."""
        with self._sql.write_tx() as conn:
            return _purge_tokens(conn, _now())


def _purge_tokens(conn: Connection, now: str) -> int:
    """Delete run tokens that are revoked or expired at ``now`` (ISO text, comparable as text)."""
    result = conn.execute(
        delete(run_memory_tokens).where(
            or_(run_memory_tokens.c.revoked_at.is_not(None), run_memory_tokens.c.expires_at <= now)
        )
    )
    return int(result.rowcount or 0)


def run_memory_store() -> RunMemoryStore:
    """The run-side memory tables on the SQL run store."""
    from ..runstore_sql import store_for_url  # local: load SQLAlchemy only when used

    return RunMemoryStore(store_for_url(config.db_url()))
