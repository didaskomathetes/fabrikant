"""Typed run domain model + state machines (ADR 0034, step 1).

Run, step, approval, usage and review result are immutable dataclasses with
enums for all status values — independent of persistence. Allowed status transitions
live in exactly one table per state machine (``RUN_TRANSITIONS``, ``STEP_TRANSITIONS``,
``APPROVAL_TRANSITIONS``, ``DECISION_TRANSITIONS``); :func:`check_transition` enforces them and raises
:class:`InvalidTransition`.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, TypeVar

from ..i18n import t
from ..step_resources import StepResources

if TYPE_CHECKING:
    from ..steprecords import RecordKind


class RunStatus(StrEnum):
    """Status of a run (values = strings in the run JSON)."""

    QUEUED = "queued"
    RUNNING = "running"
    NEEDS_APPROVAL = "needs_approval"
    PASS = "pass"  # nosec B105 # status value, not a password
    FAIL = "fail"
    ERROR = "error"
    REJECTED = "rejected"
    CANCELED = "canceled"  # aborted by a human (ADR 0098); never a failure, never retried


#: Display state (not a stored status) of an approved run that waits for a free slot: status ``needs_approval`` with
#: ``approval_queued`` set (ADR 0015). Run lists show it and the run search filters on it, apart from the runs that
#: await a human (issue #397).
APPROVAL_QUEUED_VIEW = "approval_queued"


#: Step verdicts of ``pr_merge`` on the merge-queue path (run record, UI badge, run search); a direct merge reports none.
VERDICT_QUEUED, VERDICT_MERGED, VERDICT_REMOVED = "queued", "merged", "removed"


class StepStatus(StrEnum):
    """Status of a step."""

    RUNNING = "running"
    WAITING = "waiting"
    PASS = "pass"  # nosec B105 # status value, not a password
    FAIL = "fail"
    TIMEOUT = "timeout"
    ERROR = "error"
    SKIPPED = "skipped"  # not executed any more behind a `done` step (run successful early)
    CANCELED = "canceled"  # aborted by a human while running (ADR 0098)


class ApprovalStatus(StrEnum):
    """State of an approval. ``QUEUED`` = accepted, waiting for a run slot (ADR 0015)."""

    PENDING = "pending"
    QUEUED = "queued"
    APPROVED = "approved"
    REJECTED = "rejected"


class ApprovalReason(StrEnum):
    """Why the run pauses: step gate, dynamic gate (ADR 0010), tier approval (T2+),
    criticality (``human_gate``) or escalation to a human (ADR 0059)."""

    STEP = "step"
    GATE = "gate"
    TIER = "tier"
    CRITICALITY = "criticality"
    ESCALATION = "escalation"


class ChatTurnStatus(StrEnum):
    """State of a chat turn: one user message and its answer (#740).

    ``QUEUED`` is for a turn that waits for an executor of its own (chat pods, #1217); the server answers in process
    today, so its turns start ``RUNNING``."""

    QUEUED = "queued"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"


#: A session has at most one turn in one of these states.
ACTIVE_CHAT_TURNS = (ChatTurnStatus.QUEUED, ChatTurnStatus.RUNNING)


class DecisionStatus(StrEnum):
    """State of a decision request (ADR proposal 0078, decision 1).

    ``APPROVED`` and ``APPLIED`` are separate: an approved effect can still fail. ``STALE``: the subject no longer
    applies; ``WITHDRAWN``: its source cancelled it."""

    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    APPLIED = "applied"
    FAILED = "failed"
    STALE = "stale"
    WITHDRAWN = "withdrawn"


class MemoryStatus(StrEnum):
    """State of one version of a project memory (ADR 0079, decision 1): the newest version of a memory is ``active``
    or ``expired``; every older one is ``superseded``. Content never changes in place, only this status."""

    ACTIVE = "active"
    SUPERSEDED = "superseded"
    EXPIRED = "expired"


class TimeoutReason(StrEnum):
    """Why a step timed out (#675): its deadline was reached or the idle rule ended it."""

    DEADLINE = "deadline"
    IDLE = "idle"


class FailureKind(StrEnum):
    """Class of a failed step/run (ADR 0035); determines the reaction, not the source."""

    INTERRUPTED = "interrupted"  # aborted from outside (reaper, dead-man's switch)
    TRANSIENT = "transient"  # external dependency briefly unavailable
    ENVIRONMENT = "environment"  # environment/configuration broken — needs a human
    AUTH = "auth"  # authentication/credentials rejected — needs a human (ADR 0035 amendment needed)
    OUTCOME = "outcome"  # genuine negative outcome (tests red, quality gate, review)
    UNKNOWN = "unknown"  # not classified — never handle automatically


# Failed statuses (ADR 0035: only they carry `failure_kind`). StrEnum: `"fail" in FAILED_RUN_STATUSES` holds.
FAILED_RUN_STATUSES = frozenset({RunStatus.FAIL, RunStatus.ERROR})
FAILED_STEP_STATUSES = frozenset({StepStatus.FAIL, StepStatus.TIMEOUT, StepStatus.ERROR})

TIER_APPROVAL_STEP = "tier-approval"  # name of the synthetic tier-gate step (waiting_step)

_S, _R = RunStatus, StepStatus
_A = ApprovalStatus

# Allowed run transitions (ADR 0034 no. 2). Terminal: pass, fail, error, rejected, canceled.
RUN_TRANSITIONS: Mapping[RunStatus, frozenset[RunStatus]] = {
    _S.QUEUED: frozenset({_S.RUNNING, _S.ERROR, _S.CANCELED}),  # ERROR: start failed (unknown loop, worker start)
    # ERROR also: reaper, stale check. REJECTED: a resumed run finds its gate's request rejected (ADR 0078 step_run).
    # CANCELED: a cancel request removed it from the queue or a human aborted it (ADR 0098).
    _S.RUNNING: frozenset({_S.NEEDS_APPROVAL, _S.PASS, _S.FAIL, _S.ERROR, _S.REJECTED, _S.CANCELED}),
    _S.NEEDS_APPROVAL: frozenset({_S.RUNNING, _S.REJECTED, _S.ERROR, _S.CANCELED}),  # RUNNING = resume after approve
    _S.PASS: frozenset(),
    _S.FAIL: frozenset(),
    _S.ERROR: frozenset(),
    _S.REJECTED: frozenset(),
    _S.CANCELED: frozenset(),
}

# Allowed step transitions. ``WAITING`` is also a start state (gate before execution),
# ``SKIPPED`` only a start state (steps behind a ``done`` step).
STEP_TRANSITIONS: Mapping[StepStatus, frozenset[StepStatus]] = {
    _R.RUNNING: frozenset({_R.WAITING, _R.PASS, _R.FAIL, _R.TIMEOUT, _R.ERROR, _R.CANCELED}),
    _R.WAITING: frozenset({_R.RUNNING}),  # Resume executes the paused step again
    _R.PASS: frozenset(),
    _R.FAIL: frozenset(),
    _R.TIMEOUT: frozenset(),
    _R.ERROR: frozenset(),
    _R.SKIPPED: frozenset(),
    _R.CANCELED: frozenset(),
}

# Allowed approval transitions. ``QUEUED → PENDING``: worker start failed, approval revoked.
APPROVAL_TRANSITIONS: Mapping[ApprovalStatus, frozenset[ApprovalStatus]] = {
    _A.PENDING: frozenset({_A.QUEUED, _A.APPROVED, _A.REJECTED}),
    _A.QUEUED: frozenset({_A.APPROVED, _A.REJECTED, _A.PENDING}),
    _A.APPROVED: frozenset(),
    _A.REJECTED: frozenset(),
}

_D = DecisionStatus
# Allowed decision-request transitions. ``APPROVED → STALE``: the subject moved between approval and effect.
DECISION_TRANSITIONS: Mapping[DecisionStatus, frozenset[DecisionStatus]] = {
    # An internal-effect kind goes from `pending` straight to `applied` (or `failed`) in one transaction (ADR 0078,
    # decisions 1 and 13); `approved` is the recorded start of an external effect.
    _D.PENDING: frozenset({_D.APPROVED, _D.APPLIED, _D.FAILED, _D.REJECTED, _D.STALE, _D.WITHDRAWN}),
    _D.APPROVED: frozenset({_D.APPLIED, _D.FAILED, _D.STALE}),
    _D.REJECTED: frozenset(),
    _D.APPLIED: frozenset(),
    _D.FAILED: frozenset(),
    _D.STALE: frozenset(),
    _D.WITHDRAWN: frozenset(),
}

TERMINAL_RUN_STATUSES = frozenset(s for s, targets in RUN_TRANSITIONS.items() if not targets)
#: String values of :data:`TERMINAL_RUN_STATUSES` for lookups in raw stored run records.
TERMINAL_RUN_STATUS_VALUES: frozenset[str] = frozenset(status.value for status in TERMINAL_RUN_STATUSES)


class InvalidTransition(ValueError):
    """Illegal status transition of a state machine."""


_E = TypeVar("_E", bound=StrEnum)


def check_transition(table: Mapping[_E, frozenset[_E]], current: _E, target: _E) -> _E:
    """Checks ``current → target`` against ``table``; returns ``target`` or raises :class:`InvalidTransition`."""
    if target not in table.get(current, frozenset()):
        raise InvalidTransition(t("runmodel.not_allowed", v1=type(current).__name__, v2=current.value, v3=target.value))
    return target


@dataclass(frozen=True, slots=True)
class Usage:
    """Token/cost consumption of a step (LLM/agent). ``cost_usd`` is None if unknown.

    ``prompt_tokens`` includes the cache share; ``cache_read_tokens``/``cache_write_tokens`` break
    it down (0 = not reported, e.g. older runs) — see :mod:`fabrikant.tokens`."""

    model: str = ""
    provider: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    cost_usd: float | None = None
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    billing: str = ""  # api | subscription | unknown (fabrikant.billing); "" = legacy


@dataclass(frozen=True, slots=True)
class Finding:
    """A review finding; ``suggestion``: optional small fix proposal (``pr_review``, ADR 0039)."""

    severity: str = ""
    text: str = ""
    suggestion: str = ""


class AcceptanceStatus(StrEnum):
    """Result of the check of one acceptance criterion (ADR 0013 stage 2)."""

    MET = "met"
    UNMET = "unmet"
    UNVERIFIABLE = "unverifiable"


@dataclass(frozen=True, slots=True)
class AcceptanceCheck:
    """One checked acceptance criterion of a review (ADR 0013); ``status``: :class:`AcceptanceStatus`."""

    criterion: str
    status: str
    evidence: str = ""


@dataclass(frozen=True, slots=True)
class ReviewResult:
    """Result of a ``review``/``pr_review`` step (``verdict``: ``approved`` | ``changes_requested``)."""

    verdict: str = ""
    model: str = ""
    summary: str = ""
    pr: int | None = None
    round: int = 1
    findings: tuple[Finding, ...] = ()
    acceptance: tuple[AcceptanceCheck, ...] = ()


@dataclass(frozen=True, slots=True)
class VerifyCheck:
    """Result of a ``verify`` check."""

    name: str
    ok: bool
    output: str = ""


@dataclass(frozen=True, slots=True)
class Step:
    """A step of a run."""

    name: str
    type: str
    status: StepStatus
    duration_s: float | None = None
    summary: str = ""
    output: str = ""
    usage: Usage | None = None
    own_usage: Usage | None = None  # base record's own usage before extra records are summed
    resources: StepResources | None = None
    review: ReviewResult | None = None
    verify: tuple[VerifyCheck, ...] = ()
    failure_kind: FailureKind | None = None  # set only on fail/timeout/error
    timeout_reason: TimeoutReason | None = None  # effective timeout reason: own or deciding retry (#675)
    own_timeout_reason: TimeoutReason | None = None  # base record's own timeout reason before retry inheritance
    progress: dict[str, Any] = field(default_factory=dict)  # last progress sample of an idle timeout (#675)
    retry_after: str = ""  # ISO timestamp (UTC), only for transient
    retry_blocked: bool = False  # known class but automatic retries are explicitly blocked
    verdict: str = ""  # domain result of the step (e.g. audit `fail`), independent of the step status
    # Extra visible executions the step produced (ADR 0097), e.g. a gate's fix session and re-run.
    extra_records: tuple[Step, ...] = ()
    kind: RecordKind | None = None  # stable machine-readable kind of an extra record (None otherwise)


# Domain result of a step (verdict), separate from the technical status: a step can
# run successfully and publish a `fail` verdict (e.g. relay-audit). Shell steps
# report it via their own output line `::fabrikant-verdict::<word>`; the UI shows it as a badge.
VERDICT_MARKER = "::fabrikant-verdict::"
_VERDICT_RE = re.compile(r"[a-z][a-z_-]{0,19}")
_VERDICT_LINE_RE = re.compile(r"^" + re.escape(VERDICT_MARKER) + r"(\S*)[ \t]*(?:\r?\n|\Z)", re.M)


# A shell step reports "nothing to do": an output line `::fabrikant-done::` ends the run successfully after
# this step (remaining steps are skipped) — e.g. a gate without new work.
DONE_MARKER = "::fabrikant-done::"
_DONE_LINE_RE = re.compile(r"^" + re.escape(DONE_MARKER) + r"[ \t]*(?:\r?\n|\Z)", re.M)


# A shell step reports a problem that does not fail the step (e.g. discarded invalid agent input): a line
# `::fabrikant-warning::<text>` on stdout or stderr. It appears as a ⚠ line in the run log and as
# `WARNING: <text>` in the step output.
WARNING_MARKER = "::fabrikant-warning::"
_WARNING_LINE_RE = re.compile(r"^" + re.escape(WARNING_MARKER) + r"[ \t]*(.*?)[ \t]*(?:\r?\n|\Z)", re.M)


# A shell step reports an issue it created: an output line `::fabrikant-issue::<url or #N>` (stdout only).
# The reference (normalized to `#N`, or `owner/repo#N` when the marker carries the repository) joins the
# run's `created_issues` variable (one per line); the tier gate lists at most MAX_CREATED_ISSUES of them
# and marks any overflow — a tier-gate sign-off shows what the run produced (step gates keep their
# step-intent text). Like the warning marker, always honoured: only trusted output may carry it
# (see `docs/runs.md`).
ISSUE_MARKER = "::fabrikant-issue::"
CREATED_ISSUES_VAR = "created_issues"
#: How many created issues the tier gate lists at most (any overflow is marked "+N more"; the full list
#: stays in the variable and in the run log).
MAX_CREATED_ISSUES = 20
_ISSUE_LINE_RE = re.compile(r"^" + re.escape(ISSUE_MARKER) + r"[ \t]*(.*?)[ \t]*(?:\r?\n|\Z)", re.M)
_ISSUE_REF_RE = re.compile(r"#(\d+)")
# A repository path: at least two segments (`owner/repo`, or a GitLab nested group
# `group/sub/project`). The final segment cannot be a bare `-`, so a GitLab URL's `/-/issues/`
# marker is never swallowed into the namespace.
_ISSUE_NAMESPACE = r"(?:[\w.-]+/)+[\w.]+(?:-[\w.]+)*"
_ISSUE_REPO_REF_RE = re.compile(r"(" + _ISSUE_NAMESPACE + r")#(\d+)")
# Anchored after `://host/`, so the host is not part of the namespace; no end anchor, so prose
# after the URL (or a query/fragment) does not lose the reference.
_ISSUE_URL_REF_RE = re.compile(r"://[^/\s?#]+/(" + _ISSUE_NAMESPACE + r")(?:/-/issues/|/issues/)(\d+)")
_ISSUE_URL_PATH_REF_RE = re.compile(r"(" + _ISSUE_NAMESPACE + r")(?:/-/issues/|/issues/)(\d+)")


def split_warnings(text: str) -> tuple[str, list[str]]:
    """(Text without warning lines, non-empty warnings in order)."""
    return _WARNING_LINE_RE.sub("", text), [w for w in _WARNING_LINE_RE.findall(text) if w]


def split_done(text: str) -> tuple[str, bool]:
    """(Text without done lines, whether a done line was present)."""
    return _DONE_LINE_RE.sub("", text), bool(_DONE_LINE_RE.search(text))


def verdict_line(verdict: str) -> str:
    """Output line with which a shell step reports its verdict (ValueError on an invalid word)."""
    if not _VERDICT_RE.fullmatch(verdict):
        raise ValueError(t("runmodel.invalid_verdict_a_z_max", verdict=verdict))
    return f"{VERDICT_MARKER}{verdict}"


def split_verdict(text: str) -> tuple[str, str]:
    """(text without verdict lines, last valid verdict or ``""``)."""
    found = [v for v in _VERDICT_LINE_RE.findall(text) if _VERDICT_RE.fullmatch(v)]
    return _VERDICT_LINE_RE.sub("", text), (found[-1] if found else "")


def issue_ref(value: str) -> str:
    """The normalized reference of an issue (`#N`, `owner/repo#N`, or an issue URL — an optional query or
    fragment suffix is allowed); ``""`` if none. A URL/`owner/repo#N` keeps its repository (a GitLab
    nested group keeps every path segment, so same-named projects stay distinct); a bare `#N` has no
    repository to keep.

    One marker line carries one issue: only the first reference in the value counts (prose around it is
    ignored). Only what a marker line carries reaches the run's issue list — foreign text (echoed issue
    bodies, LLM output) never registers by itself."""
    if m := _ISSUE_URL_REF_RE.search(value):
        return f"{m.group(1)}#{m.group(2)}"
    if "://" not in value and (m := _ISSUE_URL_PATH_REF_RE.search(value)):
        return f"{m.group(1)}#{m.group(2)}"
    if m := _ISSUE_REPO_REF_RE.search(value):
        return f"{m.group(1)}#{m.group(2)}"
    if m := _ISSUE_REF_RE.search(value):
        return f"#{m.group(1)}"
    return ""


def split_issues(text: str) -> tuple[str, list[str]]:
    """(Text without issue-marker lines, the references of those lines in order)."""
    return _ISSUE_LINE_RE.sub("", text), [ref for ref in map(issue_ref, _ISSUE_LINE_RE.findall(text)) if ref]


def _same_issue(existing: str, ref: str) -> bool:
    """Whether `existing` and `ref` name the same issue: same number and same repository — where a bare
    `#N` (no repository) matches any repository form of that number, since the shell marker and the
    `issue` step can report the same issue in either form."""
    existing_repo, _, existing_number = existing.partition("#")
    ref_repo, _, ref_number = ref.partition("#")
    if not ref_number or existing_number != ref_number:
        return existing == ref
    return not existing_repo or not ref_repo or existing_repo == ref_repo


def register_created_issues(ctx: dict, refs: Iterable[str]) -> None:
    """Append `refs` (normalized `#N`/`owner/repo#N`) to the run's `created_issues` variable: one per line,
    first-seen order, deduplicated — a bare `#N` and `owner/repo#N` for the same number are one issue (the
    repository-qualified form wins). The variable holds the full list; the tier gate lists at most
    :data:`MAX_CREATED_ISSUES` and marks the overflow. A later step emitting into `created_issues`
    itself overwrites the accumulated list (the same flat-namespace collision class as `issue_number`)."""
    existing = [line for line in str(ctx.get(CREATED_ISSUES_VAR) or "").splitlines() if line]
    for ref in refs:
        if not ref:
            continue
        duplicate = False
        for index, held in enumerate(existing):
            if _same_issue(held, ref):
                if held.startswith("#") and not ref.startswith("#"):
                    existing[index] = ref  # upgrade a bare `#N` to its repository form, in place
                duplicate = True
                break
        if not duplicate:
            existing.append(ref)
    ctx[CREATED_ISSUES_VAR] = "\n".join(existing)


@dataclass(frozen=True, slots=True)
class Approval:
    """Approval request of a paused (or formerly paused) run."""

    status: ApprovalStatus
    reason: ApprovalReason
    kind: str = ""  # escalation kind (ADR 0059), otherwise empty

    what: str = ""
    step: str = ""
    issue: str = ""
    condition: str = ""
    why: str = ""
    tier: int | None = None
    #: The decision request the run waits on (ADR 0078): it holds what is decided; "" for a run approval of its own.
    decision_request: str = ""


#: Record field (and column) of a run's bound push branch (ADR proposal 0078, decision 8; :mod:`fabrikant.pushtarget`).
PUSH_BRANCH_FIELD = "push_branch"


@dataclass(frozen=True, slots=True)
class Run:
    """A run. Timestamps are ISO strings as in the record (``""`` = not set)."""

    id: str
    project: str
    loop: str
    status: RunStatus
    started: str = ""
    finished: str = ""
    trigger: str = ""
    note: str = ""
    note_origin: str = ""
    spec_hash: str = ""
    steps: tuple[Step, ...] = ()
    approval: Approval | None = None
    waiting_step: str = ""
    resumed: bool = False
    approval_queued: str = ""  # Timestamp since when the approval has been waiting for a slot
    started_by: str | None = None
    approved_by: str | None = None
    rejected_by: str | None = None
    error: str = ""
    failure_kind: FailureKind | None = None  # set only on fail/error (ADR 0035)
    retry_after: str = ""  # ISO timestamp (UTC), only for transient
    retry_blocked: bool = False  # known class but automatic retries are explicitly blocked
    retry_of: str = ""  # Run id of the previous attempt (ADR 0036); "" = no retry
    replay_of: str = ""  # Run id of the original if this is a replay (ADR 0061); "" = no replay
    push_branch: str = ""  # the one branch this run may push to, bound at start (ADR proposal 0078); "" = none
    golden: str = ""  # Golden name this run is the baseline of (ADR 0068); "" = not a golden

    attempt: int = 0  # 0-based attempt number (ADR 0036); 0 = first run
    worktree_cleanup_error: str = ""
    # A cancel request is a run-store transition (ADR 0098): recorded when a human asks to cancel,
    # acted on by the orchestrator between steps / while it waits for an execution.
    cancel_requested_at: str = ""
    cancel_requested_by: str | None = None
    cancel_requested_note: str | None = None
    # Resolved base sandbox image reference of the run (#415); "" when sandbox off or unrecorded (legacy).
    # Per-step `image:` overrides are recorded in the run's ``sandbox.step_images``, not here.
    sandbox_image: str = ""
    # Read-only (MappingProxyType): the run is frozen, ``vars`` too —
    # ``run.vars["x"] = 1`` raises TypeError. :func:`fabrikant.runs.store.parse_run` wraps
    # the parsed values; the default is an empty, read-only mapping.
    vars: Mapping[str, str | int | float | bool] = field(default_factory=lambda: MappingProxyType({}))

    @property
    def verdict(self) -> str:
        """Domain result of the run: verdict of the last step that reported one."""
        return next((s.verdict for s in reversed(self.steps) if s.verdict), "")

    @property
    def is_terminal(self) -> bool:
        """True if the run no longer continues."""
        return self.status in TERMINAL_RUN_STATUSES

    @property
    def awaiting_tier_approval(self) -> bool:
        """True if the run is stuck at the synthetic tier gate."""
        return self.status is RunStatus.NEEDS_APPROVAL and self.waiting_step == TIER_APPROVAL_STEP
