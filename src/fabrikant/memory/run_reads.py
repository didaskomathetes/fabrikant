"""What an agent session may read of project memory during its run (ADR 0095), and the record of what it read.

The memory gateway (in the egress network) calls these on behalf of a session, identified by its run token; the
sandbox never reaches the server. Memories are trusted input (human-approved): the gateway hands them over as such.

- **A live run** reads the active memories of its project and the global ones. A memory it read once keeps that version
  for the rest of the run, so two sessions of one run never see two versions of it. Each scope returns at most
  :data:`READABLE_SET_MAX` newest active memories; when a scope has more, the result carries ``"truncated": true``.
- **A replay or golden eval** (``replay_of``, followed to the original run) reads only the frozen set: the versions
  the original run fetched. Everything else answers "not found", as if it did not exist. A frozen version that is gone
  (deleted, or sealed — sealing wins over replay, ADR 0089) is reported unavailable and recorded as a gap: the replay
  is then not faithful.
- **Everything returned is recorded** (``run_memory_refs``): that is the frozen set of the run's own replays.
- **Proposals of the run** (and of the earlier attempts of its retry chain) are readable too, as *unapproved* data
  with their scan verdict — never as memory.

Sealing (ADR 0089) is not built yet; :func:`_unavailable_reason` is the one place it will plug in.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from ..runs import get_run
from .model import KINDS, MemoryVersion, content_hash, significant_words, valid_memory_id
from .run_store import MemoryGap, MemoryRef, RunMemoryStore, StoredProposal, run_memory_store
from .store import MemoryStore, memory_store

#: How far a replay or retry chain is followed at most (guards a broken record that links in a circle).
CHAIN_MAX = 50
#: Most active memories one scope (global or project) contributes to a live run's readable set. Deliberately separate
#: from the memory store's similarity scan cap; a truncated set is reported in the tool result.
READABLE_SET_MAX = 1_000
DEFAULT_LIMIT = 20
MAX_LIMIT = 100
GAP_DELETED = "deleted"
GAP_CHANGED = "changed"
GAP_SEALED = "sealed"


def retry_chain(run_id: str, project: str) -> tuple[str, ...]:
    """The ids of the runs linked before ``run_id`` by ``retry_of``, nearest first."""
    return tuple(str(r["id"]) for r in _chain(run_id, project, "retry_of"))


def _chain(run_id: str, project: str, link: str) -> list[dict[str, Any]]:
    """The records linked from ``run_id`` by ``link`` (``replay_of`` or ``retry_of``), nearest first."""
    out: list[dict[str, Any]] = []
    seen = {run_id}
    current = get_run(run_id, project)
    while current is not None and len(out) < CHAIN_MAX:
        target = str(current.get(link) or "")
        if not target or target in seen:
            break
        seen.add(target)
        current = get_run(target, project)
        if current is not None:
            out.append(current)
    return out


@dataclass(frozen=True)
class RunScope:
    """Whose memory a session reads: its run, the run's project, the frozen run (replays) and the retry chain."""

    run_id: str
    project: str
    frozen_from: str | None = None
    retry_chain: tuple[str, ...] = ()

    @classmethod
    def for_run(cls, run_id: str) -> RunScope | None:
        """The scope of ``run_id`` (``None`` for an unknown run)."""
        record = get_run(run_id)
        if record is None:
            return None
        project = str(record.get("project") or "")
        replays = _chain(run_id, project, "replay_of")
        return cls(
            run_id=run_id,
            project=project,
            frozen_from=str(replays[-1]["id"]) if replays else None,
            retry_chain=retry_chain(run_id, project),
        )

    @property
    def is_replay(self) -> bool:
        return self.frozen_from is not None


@dataclass
class ReadResult:
    """Memories a read returns, the frozen versions it could not return, and whether the readable set was capped."""

    memories: list[MemoryVersion] = field(default_factory=list)
    unavailable: list[MemoryGap] = field(default_factory=list)
    truncated: bool = False


def _unavailable_reason(ref: MemoryRef, found: MemoryVersion | None) -> str:
    """Why a recorded version cannot be served ("" if it can): gone, or no longer the content that was read.
    Sealing (ADR 0089) adds ``sealed`` here: it wins over a frozen replay set."""
    if found is None:
        return GAP_DELETED
    if content_hash(found.project, found.content) != ref.content_hash:
        return GAP_CHANGED
    return ""


def _newest_first(versions: Iterable[MemoryVersion]) -> list[MemoryVersion]:
    return sorted(versions, key=lambda v: (v.created_at, v.id), reverse=True)


def _limit(raw: object) -> int:
    try:
        value = int(raw) if raw is not None else DEFAULT_LIMIT  # type: ignore[arg-type]
    except (TypeError, ValueError):
        value = DEFAULT_LIMIT
    return max(1, min(value, MAX_LIMIT))


class RunMemoryReader:
    """The reads of one run's sessions: list, get and search, each recorded."""

    def __init__(self, scope: RunScope, memories: MemoryStore | None = None, runs: RunMemoryStore | None = None):
        self.scope = scope
        self._memories = memories or memory_store()
        self._runs = runs or run_memory_store()

    # ------------------------------------------------------------ the readable set
    def _recorded(self, run_id: str) -> ReadResult:
        """The versions ``run_id`` recorded, as far as they can still be served."""
        refs = self._runs.refs(run_id)
        found = self._memories.versions([(r.memory_id, r.version) for r in refs])
        out = ReadResult()
        for ref in refs:
            got = found.get((ref.memory_id, ref.version))
            if reason := _unavailable_reason(ref, got):
                out.unavailable.append(MemoryGap(ref.memory_id, ref.version, reason))
            else:
                assert got is not None  # _unavailable_reason says why otherwise  # nosec B101 # internal invariant, not input validation
                out.memories.append(got)
        return out

    def _bounded_active(self, project: str | None) -> tuple[list[MemoryVersion], bool]:
        """Up to :data:`READABLE_SET_MAX` newest active memories of ``project``, and whether more exist."""
        versions = self._memories.active(project, limit=READABLE_SET_MAX + 1)
        return versions[:READABLE_SET_MAX], len(versions) > READABLE_SET_MAX

    def _readable(self) -> ReadResult:
        """Every memory the run may read now, newest first."""
        if self.scope.frozen_from is not None:
            frozen = self._recorded(self.scope.frozen_from)
            return ReadResult(_newest_first(frozen.memories), frozen.unavailable)
        global_versions, global_truncated = self._bounded_active(None)
        project_versions, project_truncated = self._bounded_active(self.scope.project)
        by_id = {v.memory_id: v for v in global_versions + project_versions}
        own = self._recorded(self.scope.run_id)
        for version in own.memories:  # read before: the run keeps that version
            by_id[version.memory_id] = version
        for gap in own.unavailable:  # read before and gone since: not served in another version either
            by_id.pop(gap.memory_id, None)
        return ReadResult(
            _newest_first(by_id.values()), own.unavailable, truncated=global_truncated or project_truncated
        )

    def _answer(
        self, memories: list[MemoryVersion], unavailable: list[MemoryGap], *, truncated: bool = False
    ) -> ReadResult:
        self._runs.record_fetches(self.scope.run_id, memories)
        if unavailable and self.scope.is_replay:
            self._runs.record_gaps(self.scope.run_id, unavailable)
        return ReadResult(memories, unavailable, truncated=truncated)

    # ------------------------------------------------------------ reads
    def list(self, *, kind: str | None = None, limit: object = None) -> ReadResult:
        """The readable memories (of ``kind``), newest first."""
        readable = self._readable()
        found = [v for v in readable.memories if kind is None or v.content.kind == kind]
        return self._answer(found[: _limit(limit)], readable.unavailable, truncated=readable.truncated)

    def get(self, memory_id: str) -> ReadResult:
        """One memory by id; empty (not found) if it is not readable for the run — never a hint that it exists."""
        if not valid_memory_id(memory_id):
            return ReadResult()
        readable = self._readable()
        found = [v for v in readable.memories if v.memory_id == memory_id]
        return self._answer(
            found,
            [g for g in readable.unavailable if g.memory_id == memory_id],
            truncated=readable.truncated,
        )

    def search(self, query: str, *, limit: object = None) -> ReadResult:
        """Readable memories sharing significant words with ``query`` (title, body, tags), most shared first; a
        plain word match until full-text ranking (ADR 0079 stage 2)."""
        words = significant_words(query)
        if not words:
            return ReadResult()
        readable = self._readable()
        scored = []
        for version in readable.memories:
            text = " ".join([version.content.title, version.content.body, *version.content.tags])
            if shared := len(words & significant_words(text)):
                scored.append((shared, version))
        scored.sort(key=lambda item: -item[0])  # stable: equal scores stay newest first
        return self._answer([v for _, v in scored[: _limit(limit)]], [], truncated=readable.truncated)

    def proposed(self) -> list[StoredProposal]:
        """The proposals of the run and of the earlier attempts of its retry chain (unapproved data, scanned)."""
        return self._runs.proposals((self.scope.run_id, *self.scope.retry_chain))


# --------------------------------------------------------------------------- the gateway's tools


def memory_view(version: MemoryVersion) -> dict[str, Any]:
    """A memory as a session sees it: its content plus what an update or expiry proposal must name."""
    return {
        "memory_id": version.memory_id,
        "version": version.version,
        "content_hash": version.content_hash,
        "project": version.project,
        **version.content.to_dict(),
        "approved_by": version.approved_by,
    }


def proposal_view(stored: StoredProposal) -> dict[str, Any]:
    """A proposal as a session sees it: unapproved, with where it came from and its scan verdict."""
    return {
        "run_id": stored.run_id,
        "step": stored.step,
        "status": "unapproved",
        "scan_verdict": stored.scan_verdict,
        **stored.proposal,
    }


def _result(result: ReadResult) -> dict[str, Any]:
    out: dict[str, Any] = {"memories": [memory_view(v) for v in result.memories]}
    if result.unavailable:
        out["unavailable"] = [{"memory_id": g.memory_id, "version": g.version} for g in result.unavailable]
    if result.truncated:
        out["truncated"] = True
    return out


def _str_arg(args: dict[str, Any], key: str) -> str:
    value = args.get(key, "")
    return value if isinstance(value, str) else ""


#: The read tools the gateway offers (name → handler); the gateway's allowlist and the server route both use it.
TOOLS: dict[str, Callable[[RunMemoryReader, dict[str, Any]], dict[str, Any]]] = {
    "memory_list": lambda r, a: _result(
        r.list(kind=_str_arg(a, "kind") if _str_arg(a, "kind") in KINDS else None, limit=a.get("limit"))
    ),
    "memory_get": lambda r, a: _result(r.get(_str_arg(a, "memory_id"))),
    "memory_search": lambda r, a: _result(r.search(_str_arg(a, "query"), limit=a.get("limit"))),
    "memory_proposed_in_run": lambda r, _a: {"proposals": [proposal_view(p) for p in r.proposed()]},
}
