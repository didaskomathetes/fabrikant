"""What the start page shows about runs: what runs now, which failures nobody has dealt with, what finished last.

A failed run is *settled* once a newer run took over (same loop on the same issue or PR; same loop for a run without
one) or a later run merged its PR. A canceled run takes nothing over: a person stopped it, the failure is still there.

Only runs are read, no code host: a PR merged by hand, or by a merge queue after the run that enqueued it, keeps its
failure open until the failure is older than :data:`WINDOW_DAYS`. Of a window with more than :data:`MAX_WINDOW_RUNS`
runs only the newest are looked at.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from typing import TypedDict

from .model import APPROVAL_QUEUED_VIEW, FAILED_RUN_STATUSES, VERDICT_MERGED, Run, RunStatus, StepStatus
from .query import RunQuery
from .search import RunRow, run_items, run_row
from .store import STORE

WINDOW_DAYS = 7
MAX_WINDOW_RUNS = 1000  # newest runs of the window that are looked at
MAX_FAILED = 10
MAX_FINISHED = 5
MAX_ACTIVE = 50
_MERGE_STEP = "pr_merge"
_MERGED_VERDICTS = ("", VERDICT_MERGED)  # a direct merge reports none; a merge queue also reports e.g. `queued`


class RunsOverview(TypedDict):
    """Run rows of the start page, newest first."""

    active: list[RunRow]  # running, queued, and approved but waiting for a slot
    failed: list[RunRow]  # failed and not settled, one per issue or PR
    finished: list[RunRow]  # passed
    window_days: int


def _merged(run: Run) -> bool:
    return any(
        s.type == _MERGE_STEP and s.status is StepStatus.PASS and s.verdict in _MERGED_VERDICTS for s in run.steps
    )


def open_failures(runs: Iterable[Run]) -> list[Run]:
    """The failed runs of ``runs`` (newest first) that no later run settled."""
    taken_over: set[tuple[str, str, tuple[str, str] | None]] = set()  # (project, loop, item) of a newer run
    done: set[tuple[str, tuple[str, str]]] = set()  # (project, item) merged later or already listed
    out = []
    for run in runs:
        items = run_items(run)
        scopes = {(run.project, run.loop, item) for item in items or [None]}
        keys = {(run.project, item) for item in items}
        if run.status in FAILED_RUN_STATUSES and not scopes & taken_over and not keys & done:
            out.append(run)
            done |= keys
        if run.status is not RunStatus.CANCELED:
            taken_over |= scopes
        if _merged(run):
            done |= keys
    return out


def runs_overview(now: datetime | None = None) -> RunsOverview:
    """The run part of ``GET /api/start``, over all projects."""
    since = (now or datetime.now(UTC)) - timedelta(days=WINDOW_DAYS)
    recent = STORE.search(RunQuery(lower=since, limit=MAX_WINDOW_RUNS))
    under_way = frozenset({RunStatus.RUNNING.value, RunStatus.QUEUED.value, APPROVAL_QUEUED_VIEW})
    active = STORE.search(RunQuery(statuses=under_way, limit=MAX_ACTIVE))[:MAX_ACTIVE]  # a search returns one more
    passed = [run for run in recent if run.status is RunStatus.PASS]
    return {
        "active": [run_row(run) for run in active],
        "failed": [run_row(run) for run in open_failures(recent)[:MAX_FAILED]],
        "finished": [run_row(run) for run in passed[:MAX_FINISHED]],
        "window_days": WINDOW_DAYS,
    }
