"""Retry chain persistence (ADR 0036; package module :mod:`fabrikant.retry.chain_store`).

Chain model (:class:`RetryChain`, :class:`ChainState`, :data:`CHAIN_TRANSITIONS`) and the
JSON store (:class:`ChainStore`: exclusive file lock, atomic write, claim/transition with
compare-and-set). Must not import ``runs``/``engine`` (no module-level cycles); the public
names are re-exported by :mod:`fabrikant.retry_chains`.
"""

from __future__ import annotations

import json
import os
import uuid
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, cast

from .. import config
from ..filelock import locked
from ..i18n import t as _t
from ..runmodel import InvalidTransition, check_transition


class ChainState(StrEnum):
    """State of a retry chain (ADR 0036, decision 4)."""

    PENDING = "pending"
    EXHAUSTED = "exhausted"
    RESOLVED = "resolved"
    DISMISSED = "dismissed"


# Allowed chain transitions. Terminal: resolved, dismissed.
CHAIN_TRANSITIONS: dict[ChainState, frozenset[ChainState]] = {
    ChainState.PENDING: frozenset({ChainState.EXHAUSTED, ChainState.RESOLVED, ChainState.DISMISSED}),
    ChainState.EXHAUSTED: frozenset({ChainState.PENDING, ChainState.RESOLVED, ChainState.DISMISSED}),
    ChainState.RESOLVED: frozenset(),
    ChainState.DISMISSED: frozenset(),
}
_ACTIVE_STATES = frozenset({ChainState.PENDING, ChainState.EXHAUSTED})


class ClaimConflict(InvalidTransition):
    """The chain's claim does not (or no longer) belong to the expected run."""


class RetryBlocked(ValueError):
    """*Retry now* is not allowed (loop disabled) or could not start."""


class ChainStoreCorrupt(ValueError):
    """``retry-chains.json`` is not parseable. Mutations abort instead of
    overwriting the store with the rest (all other chains would be gone)."""


@dataclass(frozen=True, slots=True)
class RetryChain:
    """A retry chain. Timestamps are ISO strings (``""`` = not set)."""

    project: str
    loop: str
    trigger_key: str
    state: ChainState
    next_attempt_at: str = ""
    last_run_id: str = ""
    claimed_run_id: str = ""  # "" = not claimed
    created: str = ""
    updated: str = ""

    @property
    def key(self) -> str:
        """Unique key in the store (``::`` is forbidden in names, specs)."""
        return _store_key(self.project, self.loop, self.trigger_key)

    @property
    def is_claimed(self) -> bool:
        return bool(self.claimed_run_id)

    @property
    def is_active(self) -> bool:
        """``pending`` or ``exhausted`` (not finished)."""
        return self.state in _ACTIVE_STATES


def _store_key(project: str, loop: str, trigger_key: str) -> str:
    return f"{project}::{loop}::{trigger_key}"


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat()


def _parse_iso(value: str) -> datetime | None:
    try:
        dt = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return dt.astimezone(UTC) if dt.tzinfo else dt.replace(tzinfo=UTC)


_UNSET = object()  # Sentinel: "leave field unchanged" (ChainStore.transition)


class ChainStore:
    """Read/write access to the retry chains (JSON + file lock).

    All mutations run under the exclusive lock on the store file
    (cross-process, ``flock``) and write atomically. ``path`` is
    primarily overridable (tests); default ``config.STATE_DIR /
    "retry-chains.json"`` (at call time)."""

    def __init__(self, path: Path | None = None):
        self._path = path

    @property
    def root(self) -> Path:
        return self._path or config.STATE_DIR / "retry-chains.json"

    def _load(self) -> dict[str, dict]:
        p = self.root
        if not p.is_file():
            return {}
        # Read errors (OSError) and broken content propagate: an empty
        # fallback would delete all chains on the next _save.
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except ValueError as e:
            raise ChainStoreCorrupt(f"{p}: {e}") from e
        if not isinstance(data, dict):
            raise ChainStoreCorrupt(_t("retry_chains.not_a_json_object", p=p))
        return {k: v for k, v in data.items() if isinstance(v, dict)}

    def _save(self, chains: dict[str, dict]) -> None:
        p = self.root
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(f"{p.name}.{uuid.uuid4().hex}.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(json.dumps(chains, indent=1, ensure_ascii=False))
            f.flush()
            os.fsync(f.fileno())  # before the rename: no truncated store after a power outage
        tmp.replace(p)

    @staticmethod
    def _parse(d: dict) -> RetryChain | None:
        try:
            state = ChainState(str(d.get("state")))
        except ValueError:
            return None
        return RetryChain(
            project=d.get("project", ""),
            loop=d.get("loop", ""),
            trigger_key=d.get("trigger_key", ""),
            state=state,
            next_attempt_at=str(d.get("next_attempt_at", "")),
            last_run_id=str(d.get("last_run_id", "")),
            claimed_run_id=str(d.get("claimed_run_id", "")),
            created=str(d.get("created", "")),
            updated=str(d.get("updated", "")),
        )

    def all(self) -> list[RetryChain]:
        """All chains (unsorted); broken entries are skipped."""
        return [c for c in map(self._parse, self._load().values()) if c is not None]

    def get(self, project: str, loop: str, trigger_key: str) -> RetryChain | None:
        with locked(self.root):
            return self._parse(self._load().get(_store_key(project, loop, trigger_key), {}))

    def create(
        self,
        project: str,
        loop: str,
        trigger_key: str,
        *,
        next_attempt_at: datetime | None,
        last_run_id: str,
        now: datetime,
        state: ChainState = ChainState.PENDING,
    ) -> RetryChain:
        """Create a new chain (default ``pending``; backfill: ``exhausted``).

        ValueError if a ``pending`` chain already exists for the key
        (uniqueness, ADR 0036 decision 3) or ``state`` does not fit
        ``next_attempt_at`` (``pending`` needs a time,
        ``exhausted`` carries none). Finished chains (resolved/dismissed/
        exhausted) do not block — a later failure opens a new
        chain."""
        if state is ChainState.PENDING and next_attempt_at is None:
            raise ValueError(
                _t("retry_chains.pending_chain_needs_next_attempt", project=project, loop=loop, trigger_key=trigger_key)
            )
        if state is ChainState.EXHAUSTED and next_attempt_at is not None:
            raise ValueError(
                _t("retry_chains.exhausted_chain_carries_no_next", project=project, loop=loop, trigger_key=trigger_key)
            )
        key = _store_key(project, loop, trigger_key)
        with locked(self.root):
            chains = self._load()
            existing = self._parse(chains.get(key, {}))
            if existing is not None and existing.state is ChainState.PENDING:
                raise ValueError(_t("retry_chains.chain_is_already_pending", key=key))
            chain = RetryChain(
                project=project,
                loop=loop,
                trigger_key=trigger_key,
                state=state,
                next_attempt_at=_iso(next_attempt_at) if next_attempt_at is not None else "",
                last_run_id=last_run_id,
                created=_iso(now),
                updated=_iso(now),
            )
            chains[key] = asdict(chain)
            self._save(chains)
        return chain

    def claim(
        self, project: str, loop: str, trigger_key: str, run_id: str, now: datetime, *, force: bool = False
    ) -> bool:
        """Claim a due attempt (ADR 0036, decision 3).

        Normal (``force=False``): succeeds only if the chain is ``pending``,
        ``next_attempt_at <= now`` holds and ``claimed_run_id`` is free — in
        a single transaction. Exactly one starter wins; all others
        get False and start nothing.

        ``force=True`` (UI *retry now*): only from ``exhausted``, without
        due check. The chain becomes ``pending`` again in the same transaction
        (full budget, ``next_attempt_at`` empty) — the claim stays with the new
        run until it ends."""
        key = _store_key(project, loop, trigger_key)
        with locked(self.root):
            chains = self._load()
            chain = self._parse(chains.get(key, {}))
            if chain is None or chain.is_claimed:
                return False
            fields: dict[str, Any] = {"claimed_run_id": run_id, "updated": _iso(now)}
            if force:
                if chain.state is not ChainState.EXHAUSTED:
                    return False
                fields |= {"state": ChainState.PENDING, "next_attempt_at": ""}
            else:
                if chain.state is not ChainState.PENDING:
                    return False
                due = _parse_iso(chain.next_attempt_at)
                if due is None or due > now:
                    return False
            chains[key] = {**asdict(chain), **fields}
            self._save(chains)
        return True

    def transition(
        self,
        project: str,
        loop: str,
        trigger_key: str,
        *,
        to: ChainState | None,
        now: datetime,
        next_attempt_at: datetime | None | object = _UNSET,
        last_run_id: str | None = None,
        expect_claim: str | None = None,
    ) -> RetryChain | None:
        """Atomic state change in a single transaction (one lock).

        Reads the chain, checks the transition (:func:`check_transition`) and
        writes the result — without a gap in which another process could
        write in between. ``to=None`` = state unchanged. ``next_attempt_at``:
        ``_UNSET`` (default) = unchanged, ``None`` = delete, ``datetime`` =
        set. ``last_run_id=None`` = unchanged. The claim is always
        released.

        ``expect_claim`` (compare-and-set): if set, ``claimed_run_id``
        must equal exactly this value (``""`` = free), otherwise
        :class:`ClaimConflict` — so nobody overwrites another attempt's
        claim.

        None if the chain does not exist; :class:`InvalidTransition` on
        forbidden transitions (e.g. target state from a stale state)."""
        key = _store_key(project, loop, trigger_key)
        with locked(self.root):
            chains = self._load()
            chain = self._parse(chains.get(key, {}))
            if chain is None:
                return None
            if expect_claim is not None and chain.claimed_run_id != expect_claim:
                raise ClaimConflict(
                    _t(
                        "retry_chains.chain_claim_instead_of",
                        key=key,
                        v2=chain.claimed_run_id,
                        expect_claim=expect_claim,
                    )
                )
            target = chain.state if to is None else to
            if target is not chain.state:
                check_transition(CHAIN_TRANSITIONS, chain.state, target)
            next_at = chain.next_attempt_at
            if next_attempt_at is not _UNSET:
                next_at = _iso(cast(datetime, next_attempt_at)) if next_attempt_at is not None else ""
            updated = RetryChain(
                project=chain.project,
                loop=chain.loop,
                trigger_key=chain.trigger_key,
                state=target,
                next_attempt_at=next_at,
                last_run_id=last_run_id if last_run_id is not None else chain.last_run_id,
                claimed_run_id="",
                created=chain.created,
                updated=_iso(now),
            )
            chains[key] = asdict(updated)
            self._save(chains)
        return updated

    def release_claim(
        self,
        project: str,
        loop: str,
        trigger_key: str,
        run_id: str,
        now: datetime,
        *,
        to: ChainState | None = None,
        next_attempt_at: datetime | None | object = _UNSET,
    ) -> RetryChain | None:
        """Release the claim of ``run_id`` (compare-and-release, one transaction).

        If another run holds the claim or the state has changed in parallel so
        that ``to`` is no longer allowed, nothing happens (None)."""
        try:
            return self.transition(
                project, loop, trigger_key, to=to, now=now, next_attempt_at=next_attempt_at, expect_claim=run_id
            )
        except InvalidTransition:
            return None

    def set_state(
        self, project: str, loop: str, trigger_key: str, state: ChainState, now: datetime
    ) -> RetryChain | None:
        """Change state without a running attempt (``resolved``/``dismissed``).

        ``dismissed`` deletes ``next_attempt_at`` (UI *discard*)."""
        return self.transition(
            project,
            loop,
            trigger_key,
            to=state,
            now=now,
            next_attempt_at=None if state is ChainState.DISMISSED else _UNSET,
        )

    def defer_claim(
        self,
        project: str,
        loop: str,
        trigger_key: str,
        run_id: str,
        now: datetime,
        *,
        next_attempt_at: datetime,
    ) -> RetryChain | None:
        """Move the due time of a claimed pending attempt without releasing its claim
        (e.g. waiting for blockers). Only the holder ``run_id`` may defer; None otherwise."""
        key = _store_key(project, loop, trigger_key)
        with locked(self.root):
            chains = self._load()
            chain = self._parse(chains.get(key, {}))
            if chain is None or chain.claimed_run_id != run_id or chain.state is not ChainState.PENDING:
                return None
            updated = RetryChain(
                project=chain.project,
                loop=chain.loop,
                trigger_key=chain.trigger_key,
                state=chain.state,
                next_attempt_at=_iso(next_attempt_at),
                last_run_id=chain.last_run_id,
                claimed_run_id=chain.claimed_run_id,
                created=chain.created,
                updated=_iso(now),
            )
            chains[key] = asdict(updated)
            self._save(chains)
        return updated

    def due(self, now: datetime) -> list[RetryChain]:
        """Due, unclaimed ``pending`` chains (``next_attempt_at <= now``)."""
        out = []
        for chain in self.all():
            if chain.state is not ChainState.PENDING or chain.is_claimed:
                continue
            due = _parse_iso(chain.next_attempt_at)
            if due is not None and due <= now:
                out.append(chain)
        return out
