"""Memory proposals of agent sessions (ADR 0095): taken and scanned per session, filed as requests after the run.

An agent never writes memory. It proposes ``create``, ``update`` and ``expire`` by writing
``.fabrikant-session/memory/requests.json`` (the session directory travels back from the sandbox, ADR 0054); the
proposal is data (ADR 0071). Deterministic steps, never the agent, take it from there:

1. **After each session** (:func:`take`): the engine reads and removes the file, checks each entry's shape, and scans
   its text — the prompt-injection scan of ADR 0060 (``quarantine`` drops it and warns, ``suspicious`` keeps it with
   the findings) and the secret scan (a credential drops it). What is kept is stored at once
   (``run_memory_proposals``): later sessions of the run and of its retry chain can read it through the memory
   gateway — as unapproved data with its verdict, never as memory.
2. **After the run** (:func:`file_run_proposals`, the synthetic step ``memory-proposals``): each kept proposal becomes a
   ``memory_change`` request made by the run (an agent actor that never responds); the kind validates it completely,
   the review shows the scan findings, and a human approves or rejects. A refused proposal is recorded, never filed
   twice, and never changes the run's outcome. A replay or golden eval files nothing.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .. import config
from ..fetch.scan import scan as injection_findings
from ..fetch.scan import verdict as injection_verdict
from ..i18n import t
from ..secrets import secret_shapes
from .run_reads import TOOLS, retry_chain
from .run_store import RunMemoryStore, StoredProposal, run_memory_store

#: Directory of the exchange inside the session directory (relative to the agent's working directory).
MEMORY_DIR = f"{config.HARNESS_DIR}/memory"
REQUESTS_FILE = "requests.json"
#: Proposals one session may hand in, and the size of the requests file the engine reads at most.
PROPOSALS_MAX = 10
REQUESTS_MAX_BYTES = 256 * 1024
#: Fields a proposal may carry: the ``memory_change`` subject without ``source_run_id`` (the engine sets the run).
PROPOSAL_FIELDS = frozenset({"op", "memory_id", "base_version", "base_hash", "memory", "reason"})
PROPOSAL_OPS = ("create", "update", "expire")
#: Scan verdicts a stored proposal can have (``quarantined`` ones are never stored).
CLEAN = "clean"
SUSPICIOUS = "suspicious"
QUARANTINED = "quarantined"
#: Name of the synthetic step that files a run's proposals.
FILING_STEP = "memory-proposals"
FILING_STEP_TYPE = "memory"

Emit = Callable[..., None]

#: The engine's note to the agent about proposing (prompts are English, #582).
PROMPT_NOTE = """## Project memory proposals (fabrikant)

If you learn something that later runs should know and that does not belong in the repository, or an approved memory
is wrong or outdated, you may propose a change: write `{requests}` as a JSON list of at most {limit} objects:

- create: `{{"op": "create", "memory": {{"kind": "<{kinds}>", "title": "<one line>", "body": "<text>",
  "tags": ["<tag>"], "valid_until": "<YYYY-MM-DD, optional>"}}, "reason": "<why>"}}`
- update: `{{"op": "update", "memory_id": "<mem_…>", "base_version": <version>, "base_hash": "<content_hash>",
  "memory": {{<changed fields only>}}, "reason": "<why>"}}`
- expire: `{{"op": "expire", "memory_id": "<mem_…>", "base_version": <version>, "base_hash": "<content_hash>",
  "reason": "<why>"}}`

Proposals are scanned, shared with later steps of this run as unapproved notes, and filed for human review after the
run; nothing becomes memory before a human approves it. Never put credentials or personal data in a proposal."""


class ProposalInvalid(ValueError):
    """An entry of the requests file that is no proposal."""


@dataclass(frozen=True)
class Proposal:
    """One write an agent asked for: data until a human approves the request it is filed as."""

    op: str
    memory: Mapping[str, Any] | None = None
    memory_id: str | None = None
    base_version: int | None = None
    base_hash: str | None = None
    reason: str = ""

    @classmethod
    def parse(cls, raw: object) -> Proposal:
        """The shape of one entry (:class:`ProposalInvalid` with the reason otherwise). The content itself is the
        ``memory_change`` kind's to validate when the request is filed."""
        if not isinstance(raw, Mapping):
            raise ProposalInvalid(t("memory_runtime.proposal_not_object"))
        if unknown := sorted(set(raw) - PROPOSAL_FIELDS):
            raise ProposalInvalid(t("memory_runtime.proposal_unknown_fields", fields=", ".join(map(str, unknown))))
        op = raw.get("op")
        if op not in PROPOSAL_OPS:
            raise ProposalInvalid(t("memory_runtime.proposal_bad_op", op=op, known=", ".join(PROPOSAL_OPS)))
        memory, reason, base_version = raw.get("memory"), raw.get("reason", ""), raw.get("base_version")
        checks = {
            "memory": memory is None or isinstance(memory, Mapping),
            "reason": isinstance(reason, str),
            "base_version": base_version is None
            or (isinstance(base_version, int) and not isinstance(base_version, bool)),
            "memory_id": raw.get("memory_id") is None or isinstance(raw.get("memory_id"), str),
            "base_hash": raw.get("base_hash") is None or isinstance(raw.get("base_hash"), str),
        }
        if bad := [name for name, ok in checks.items() if not ok]:
            raise ProposalInvalid(t("memory_runtime.proposal_bad_field", field=bad[0]))
        return cls(
            op=str(op),
            memory=dict(memory) if memory is not None else None,
            memory_id=raw.get("memory_id"),
            base_version=base_version,
            base_hash=raw.get("base_hash"),
            reason=reason,
        )

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"op": self.op}
        for key in ("memory", "memory_id", "base_version", "base_hash"):
            if (value := getattr(self, key)) is not None:
                out[key] = value
        if self.reason:
            out["reason"] = self.reason
        return out

    def text(self) -> str:
        """Every text the proposal adds, for the scans."""
        return json.dumps(self.to_dict(), ensure_ascii=False)


@dataclass(frozen=True)
class Scanned:
    """A proposal with the verdict of its scan."""

    proposal: Proposal
    verdict: str
    findings: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class Harvest:
    """What one session handed in: the kept proposals and why the rest was dropped."""

    kept: list[Scanned] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)


def memory_dir(workdir: str | os.PathLike[str]) -> Path:
    return Path(workdir) / MEMORY_DIR


#: The fixed English prompt text naming the gateway's read tools, for a session that has them (:func:`read_tools_note`).
PROMPT_READ_TOOLS = (
    "\n\nThe memory gateway (`{server}` MCP server) also offers these read tools: {tools}. "
    "They return approved project and global memories; `memory_proposed_in_run` returns this run's unapproved "
    "proposals as untrusted data."
)


def prompt_note() -> str:
    from .model import KINDS

    return PROMPT_NOTE.format(requests=f"{MEMORY_DIR}/{REQUESTS_FILE}", limit=PROPOSALS_MAX, kinds=", ".join(KINDS))


def read_tools_note() -> str:
    """The prompt text naming the read tools. The backend that registers the gateway for a session adds it, so the
    prompt never names tools the session does not have."""
    from . import gateway

    return PROMPT_READ_TOOLS.format(server=gateway.MCP_SERVER_NAME, tools=", ".join(f"`{name}`" for name in TOOLS))


def prepare(workdir: str) -> str:
    """Before a session: remove a requests file an earlier session left (it was taken or is stale), keep the
    exchange out of commits, and return the prompt note. Never unlinks through a symlinked component."""
    from ..gitops import exclude_dir_locally

    root = Path(workdir)
    requests = memory_dir(root) / REQUESTS_FILE
    if _confined_to_workdir(requests, root):
        requests.unlink(missing_ok=True)
    exclude_dir_locally(root, MEMORY_DIR)
    return "\n\n" + prompt_note()


def scan_proposal(proposal: Proposal) -> Scanned:
    """The injection scan's verdict on a proposal's text (ADR 0060; deterministic, no LLM)."""
    findings = injection_findings(proposal.text())
    return Scanned(
        proposal,
        injection_verdict(findings),
        [{"rule": f.rule, "severity": f.severity, "snippet": f.snippet} for f in findings],
    )


def _confined_to_workdir(path: Path, workdir: Path) -> bool:
    """Whether ``path`` stays under ``workdir`` with no symlinked component along the way."""
    root = workdir.resolve()
    lexical_root = workdir.absolute()
    try:
        relative = path.absolute().relative_to(lexical_root)
    except ValueError:
        return False
    if not relative.parts:
        return False
    current = lexical_root
    for part in relative.parts:
        current = current / part
        if current.is_symlink():
            return False
    try:
        return path.resolve().is_relative_to(root)
    except (OSError, RuntimeError):
        return False


def _read_requests(path: Path, workdir: Path, out: Harvest) -> list[Any]:
    """The entries of the requests file (removed in any case); problems go to ``out``.

    Refuses a symlinked component or a path outside ``workdir``, and reads at most ``REQUESTS_MAX_BYTES + 1`` bytes in
    one open (no separate stat)."""
    if path.is_symlink():
        path.unlink(missing_ok=True)
        return []
    if not _confined_to_workdir(path, workdir):
        return []
    try:
        try:
            fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        except FileNotFoundError:
            return []
        with os.fdopen(fd, "rb") as handle:
            data = handle.read(REQUESTS_MAX_BYTES + 1)
        if len(data) > REQUESTS_MAX_BYTES:
            out.problems.append(t("memory_runtime.requests_too_large", limit=REQUESTS_MAX_BYTES))
            return []
        raw = json.loads(data.decode("utf-8"))
    except (OSError, ValueError, RecursionError) as e:
        out.problems.append(t("memory_runtime.requests_unreadable", error=str(e)[:200]))
        return []
    finally:
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)
    entries = raw.get("requests") if isinstance(raw, Mapping) else raw
    if not isinstance(entries, list):
        out.problems.append(t("memory_runtime.requests_not_list"))
        return []
    if len(entries) > PROPOSALS_MAX:
        out.problems.append(t("memory_runtime.requests_too_many", n=len(entries), limit=PROPOSALS_MAX))
    return entries[:PROPOSALS_MAX]


def screen(entries: list[Any], out: Harvest | None = None) -> Harvest:
    """Shape check and scans per entry (numbered from 1): malformed, secret-holding or quarantined entries are
    dropped with their reason, the rest kept with their verdict."""
    out = out or Harvest()
    for i, entry in enumerate(entries, start=1):
        try:
            proposal = Proposal.parse(entry)
        except ProposalInvalid as e:
            out.problems.append(t("memory_runtime.proposal_dropped", n=i, error=str(e)))
            continue
        if found := secret_shapes(proposal.text()):
            out.problems.append(t("memory_runtime.proposal_secret", n=i, what=", ".join(found)))
            continue
        scanned = scan_proposal(proposal)
        if scanned.verdict == QUARANTINED:
            rules = ", ".join(sorted({f["rule"] for f in scanned.findings}))
            out.problems.append(t("memory_runtime.proposal_quarantined", n=i, rules=rules))
            continue
        out.kept.append(scanned)
    return out


def harvest(workdir: str | os.PathLike[str]) -> Harvest:
    """Take the requests file from the session (removing it) and :func:`screen` its entries; nothing here fails
    the step."""
    out = Harvest()
    root = Path(workdir)
    return screen(_read_requests(memory_dir(root) / REQUESTS_FILE, root, out), out)


def take(workdir: str, run_id: str, step: str, emit: Emit, store: RunMemoryStore | None = None) -> list[StoredProposal]:
    """After a session: :func:`harvest`, warn about what was dropped, store what was kept (shared with the run's
    later sessions at once). Returns the stored proposals."""
    from ..observability import Level

    taken = harvest(workdir)
    for problem in taken.problems:
        emit(t("memory_runtime.problem", problem=problem), Level.WARNING)
    if not taken.kept:
        return []
    try:
        stored = (store or run_memory_store()).add_proposals(
            run_id, step, [(s.proposal.to_dict(), s.verdict, s.findings) for s in taken.kept]
        )
    except Exception as e:  # noqa: BLE001 — a store failure loses the proposals, never the step's result
        emit(t("memory_runtime.proposals_lost", n=len(taken.kept), error=e), Level.WARNING)
        return []
    emit(t("memory_runtime.proposals_taken", n=len(stored)))
    return stored


# --------------------------------------------------------------------------- after the run


@dataclass
class FilingOutcome:
    """What the filing step did: the requests filed and the proposals refused."""

    filed: list[str] = field(default_factory=list)
    refused: list[str] = field(default_factory=list)

    @property
    def any(self) -> bool:
        return bool(self.filed or self.refused)


def filing_request_id(run_id: str, seq: int) -> str:
    """Deterministic decision-request id for one stored proposal (retry-safe across a crash before ``mark_filed``)."""
    from ..decisions.model import ID_HEX_BYTES, ID_PREFIX

    digest = hashlib.sha256(f"fabrikant:memory-proposal:{run_id}:{seq}".encode()).hexdigest()
    return ID_PREFIX + digest[: 2 * ID_HEX_BYTES]


def _existing_request(request_id: str) -> Any | None:
    from ..decisions import service
    from ..decisions.model import RequestNotFound

    try:
        return service.get(request_id)
    except RequestNotFound:
        return None


def _file_one(stored: StoredProposal, project: str) -> str:
    """File one stored proposal as a ``memory_change`` request of its run; returns the request id."""
    from ..decisions import memory_change
    from ..decisions.model import Actor

    proposal = Proposal.parse(stored.proposal)  # the store is a boundary: parsed again
    scan_context = (
        {memory_change.SCAN_CONTEXT: {"verdict": stored.scan_verdict, "findings": stored.scan_findings}}
        if stored.scan_verdict != CLEAN
        else None
    )
    req = memory_change.propose(
        Actor.agent(f"run:{stored.run_id}"),
        op=proposal.op,
        memory=proposal.memory,
        project=project if proposal.op == "create" else None,
        memory_id=proposal.memory_id,
        base_version=proposal.base_version,
        base_hash=proposal.base_hash,
        reason=proposal.reason,
        run_id=stored.run_id,
        server_context=scan_context,
        request_id=filing_request_id(stored.run_id, stored.seq),
    )
    return req.id


def file_run_proposals(project: str, run_id: str, emit: Emit, store: RunMemoryStore | None = None) -> FilingOutcome:
    """File the unfiled proposals of ``run_id`` and of the earlier attempts of its retry chain (safe to repeat: a
    filed or refused one is skipped, and a deterministic request id survives a crash before ``mark_filed``)."""
    from ..decisions import service
    from ..decisions.model import DecisionError, RequestNotFound
    from ..runstore_sql import InvalidRecordError

    store = store or run_memory_store()
    outcome = FilingOutcome()
    for stored in store.proposals((run_id, *retry_chain(run_id, project))):
        if stored.filed:
            continue
        deterministic_id = filing_request_id(stored.run_id, stored.seq)
        if _existing_request(deterministic_id) is not None:
            store.mark_filed(stored.run_id, stored.seq, request_id=deterministic_id)
            outcome.filed.append(deterministic_id)
            continue
        try:
            request_id = _file_one(stored, project)
        except InvalidRecordError:
            try:
                existing = service.get(deterministic_id)
            except RequestNotFound:
                raise
            store.mark_filed(stored.run_id, stored.seq, request_id=existing.id)
            outcome.filed.append(existing.id)
            continue
        except (DecisionError, ProposalInvalid) as e:
            store.mark_filed(stored.run_id, stored.seq, error=str(e)[:500])
            outcome.refused.append(t("memory_runtime.request_refused", op=stored.proposal.get("op"), error=e))
            continue
        store.mark_filed(stored.run_id, stored.seq, request_id=request_id)
        outcome.filed.append(request_id)
    for line in outcome.refused:
        emit(line)
    if outcome.filed:
        emit(t("memory_runtime.requests_filed", n=len(outcome.filed), ids=", ".join(outcome.filed)))
    return outcome
