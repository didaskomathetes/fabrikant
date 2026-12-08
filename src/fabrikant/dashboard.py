"""Chart data for the dashboard view (``GET /api/kpis/dashboard``).

Read-only. Builds on :mod:`fabrikant.kpis` (per loop figures) and adds what only a chart needs:

* **Time series** in UTC buckets (day for a span of up to :data:`MAX_DAY_BUCKETS` days, else month);
  buckets without runs are filled with zeros, so a gap shows as a gap.
* **Shipped commits**: successful ``git`` steps that committed *and* pushed, plus applied ``git_push``
  decision requests (a gated push is reported by its request, not by a ``commit`` step).
* **Approval rate**: approved / (approved + rejected) over decision requests (without ``human_input``,
  which are questions) and over run gates that have no decision request (older records, JSON store).

All figures are filtered by the time a run started / a decision was requested.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import asdict, dataclass, field
from datetime import date, timedelta

from . import kpis
from .costs import CostTotals, run_cost, runs_in_range
from .decisions.model import DecisionRequest, DecisionsUnsupported
from .decisions.store import MAX_PAGE, Query, decision_store
from .runmodel import ApprovalStatus, DecisionStatus, Run, RunStatus, Step, StepStatus
from .runquery import date_bounds, to_utc, utc_sort_text
from .steps.git import COMMIT_SUMMARY, PUSH_SUMMARY_PREFIX, SUMMARY_SEPARATOR

MAX_DAY_BUCKETS = 62
DAY = "day"
MONTH = "month"
_BUCKET_LENGTH = {DAY: len("2026-01-31"), MONTH: len("2026-01")}

GIT_STEP = "git"
GIT_PUSH_KIND = "git_push"
HUMAN_INPUT_KIND = "human_input"

# Run statuses as the charts group them; every other status is "open".
PASSED = "passed"
FAILED = "failed"
ERRORED = "error"
REJECTED = "rejected"
OPEN = "open"
_STATUS_GROUPS = {
    RunStatus.PASS: PASSED,
    RunStatus.FAIL: FAILED,
    RunStatus.ERROR: ERRORED,
    RunStatus.REJECTED: REJECTED,
}


@dataclass(slots=True)
class Approvals:
    """Counts of decisions; ``withdrawn``/``stale`` requests are no decision and are not counted."""

    approved: int = 0
    rejected: int = 0
    pending: int = 0

    @property
    def rate(self) -> float | None:
        """Approved / decided; None without a decision."""
        decided = self.approved + self.rejected
        return round(self.approved / decided, kpis.RATE_DIGITS) if decided else None

    def as_dict(self) -> dict:
        """JSON form."""
        return {**asdict(self), "rate": self.rate}


@dataclass(slots=True)
class Bucket:
    """One day or month of the time series."""

    start: str
    passed: int = 0
    failed: int = 0
    error: int = 0
    rejected: int = 0
    open: int = 0
    shipped_commits: int = 0
    cost: CostTotals = field(default_factory=CostTotals)

    def add_run(self, run: Run) -> None:
        """Count a run that started in this bucket."""
        group = _STATUS_GROUPS.get(run.status, OPEN)
        setattr(self, group, getattr(self, group) + 1)
        self.shipped_commits += shipped_commits(run)
        self.cost.merge(run_cost(run).totals)

    def as_dict(self) -> dict:
        """JSON form."""
        return {
            "start": self.start,
            PASSED: self.passed,
            FAILED: self.failed,
            ERRORED: self.error,
            REJECTED: self.rejected,
            OPEN: self.open,
            "shipped_commits": self.shipped_commits,
            "cost": self.cost.as_dict(),
        }


def _is_shipping_step(step: Step) -> bool:
    if step.type != GIT_STEP or step.status is not StepStatus.PASS:
        return False
    parts = step.summary.split(SUMMARY_SEPARATOR)
    return COMMIT_SUMMARY in parts and any(p.startswith(PUSH_SUMMARY_PREFIX) for p in parts)


def shipped_commits(run: Run) -> int:
    """Commits the run's ``git`` steps created and pushed."""
    return sum(map(_is_shipping_step, run.steps))


def _bucket_starts(first: date, last: date, granularity: str) -> Iterator[str]:
    day = first if granularity == DAY else first.replace(day=1)
    while day <= last:
        yield day.isoformat()[: _BUCKET_LENGTH[granularity]]
        # day 1 + 32 days is always in the next month
        day = day + timedelta(days=1) if granularity == DAY else (day + timedelta(days=32)).replace(day=1)


def time_series(runs: Iterable[Run], date_from: str = "", date_to: str = "") -> tuple[str, list[Bucket]]:
    """``(granularity, buckets)`` from `date_from` (else the first run) to `date_to` (else the last run)."""
    dated = [(day, run) for run in runs if (day := (utc_sort_text(run.started) or "")[: _BUCKET_LENGTH[DAY]])]
    days = [day for day, _ in dated]
    first = date_from[: _BUCKET_LENGTH[DAY]] or min(days, default="")
    last = date_to[: _BUCKET_LENGTH[DAY]] or max(days, default="")
    if not first or not last:
        return DAY, []
    start, end = date.fromisoformat(first), date.fromisoformat(last)
    granularity = DAY if (end - start).days < MAX_DAY_BUCKETS else MONTH
    buckets = {key: Bucket(key) for key in _bucket_starts(start, end, granularity)}
    for day, run in dated:
        if bucket := buckets.get(day[: _BUCKET_LENGTH[granularity]]):
            bucket.add_run(run)
    return granularity, list(buckets.values())


def decision_requests(project: str | None, date_from: str, date_to: str) -> list[DecisionRequest] | None:
    """Decision requests of the period; None if the run store cannot hold any (JSON store)."""
    try:
        store = decision_store()
    except DecisionsUnsupported:
        return None
    lower, upper, upper_exclusive = date_bounds(date_from, date_to)
    found: list[DecisionRequest] = []
    cursor = None
    while True:
        page = store.list(Query(project=project, limit=MAX_PAGE, cursor=cursor))
        for request in page.items:
            at = to_utc(request.requested_at)
            too_late = upper is not None and (at >= upper if upper_exclusive else at > upper)
            if not (lower and at < lower) and not too_late:
                found.append(request)
        cursor = page.next_cursor
        if cursor is None:
            return found


def approvals(runs: Iterable[Run], requests: list[DecisionRequest] | None) -> Approvals:
    """Decisions of the requests plus those of run gates no request stands for."""
    out = Approvals()
    for request in requests or ():
        if request.kind == HUMAN_INPUT_KIND:
            continue
        if request.status is DecisionStatus.PENDING:
            out.pending += 1
        elif request.status is DecisionStatus.REJECTED:
            out.rejected += 1
        elif request.status in (DecisionStatus.APPROVED, DecisionStatus.APPLIED, DecisionStatus.FAILED):
            out.approved += 1
    for run in runs:
        gate = run.approval
        if gate is None or (gate.decision_request and requests is not None):
            continue
        if gate.status is ApprovalStatus.PENDING:
            out.pending += 1
        elif gate.status is ApprovalStatus.REJECTED:
            out.rejected += 1
        else:
            out.approved += 1
    return out


def dashboard_data(
    runs: list[Run], requests: list[DecisionRequest] | None, date_from: str = "", date_to: str = ""
) -> dict:
    """Everything the dashboard draws, from already filtered runs and requests."""
    granularity, buckets = time_series(runs, date_from, date_to)
    report = kpis.kpi_report(runs)
    failure_kinds: dict[str, int] = {}
    for run in runs:
        if kpis.is_failed(run):
            kind = str(run.failure_kind or "unknown")
            failure_kinds[kind] = failure_kinds.get(kind, 0) + 1
    statuses = {group: sum(getattr(b, group) for b in buckets) for group in (PASSED, FAILED, ERRORED, REJECTED, OPEN)}
    pushed_requests = sum(r.kind == GIT_PUSH_KIND and r.status is DecisionStatus.APPLIED for r in requests or ())
    loop_commits: dict[tuple[str, str], int] = {}
    for run in runs:
        key = (run.project, run.loop)
        loop_commits[key] = loop_commits.get(key, 0) + shipped_commits(run)
    return {
        "total": report["total"],
        "shipped_commits": sum(loop_commits.values()) + pushed_requests,
        "approvals": approvals(runs, requests).as_dict(),
        "statuses": statuses,
        "failure_kinds": failure_kinds,
        "granularity": granularity,
        "series": [b.as_dict() for b in buckets],
        "loops": [
            {"project": project, "loop": loop, "shipped_commits": loop_commits[(project, loop)], **figures}
            for project, entry in report["projects"].items()
            for loop, figures in entry["loops"].items()
        ],
    }


def dashboard_report(project: str | None = None, date_from: str = "", date_to: str = "") -> dict:
    """``GET /api/kpis/dashboard``. ValueError for an invalid date."""
    runs = list(runs_in_range(project, date_from, date_to))
    return dashboard_data(runs, decision_requests(project, date_from, date_to), date_from, date_to)
