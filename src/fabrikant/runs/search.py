"""Run history: filtered, cursor-paginated search over the runs (issue #163, ADR 0034).

No separate search index: the search runs directly on the run store
(:meth:`~fabrikant.runs.store.BaseRunStore.search`) — an indexed ``SELECT`` over the
run tables. Signature and semantics
(`search_runs` → `RunPage`, cursor, date bounds) are the contract for the UI/API. The
log text is not searchable.
"""

from __future__ import annotations

import base64
import binascii
import json
import re
from typing import TypedDict

from ..costs import CostSummary, run_cost
from ..i18n import t
from .model import FAILED_RUN_STATUSES, FAILED_STEP_STATUSES, Run, RunStatus
from .query import RunQuery, SortKey, date_bounds, sort_key
from .store import STORE

#: Trigger of a run on an issue or PR: ``on_issue:#N`` / ``on_pr:#N``.
_TRIGGER_ITEM_RE = re.compile(r"on_(issue|pr):#(\d+)")


class RunItem(TypedDict):
    """The issue or PR a run works on."""

    kind: str  # "issue" | "pr"
    number: str
    title: str  # "" when the run does not know it


class RunRow(TypedDict):
    """One row of the search results."""

    id: str
    project: str
    loop: str
    trigger: str
    status: str
    started: str
    finished: str
    note: str
    started_by: str  # who started the run (ADR 0030: `<user>`, `cli:…`, `mcp:…`), "" for trigger runs
    failure_kind: str  # "" for non-failed runs (ADR 0035)
    verdict: str  # business outcome (runmodel.Run.verdict), "" if none
    cost: CostSummary  # Consumption from the step usages (issue #126)
    decision_request: str  # the request a waiting run is decided on (ADR 0078), "" if none
    approval_queued: str  # approved, waiting for a slot since (ISO time; issue #397), "" otherwise
    item: RunItem | None  # the issue or PR the run works on
    failed_step: str  # the last failed step of a failed run, "" otherwise


class RunPage(TypedDict):
    """A result page; `next_cursor` is None on the last page."""

    runs: list[RunRow]
    next_cursor: str | None


DEFAULT_PAGE_SIZE = 50
MAX_PAGE_SIZE = 200


def encode_cursor(started: str, project: str, run_id: str) -> str:
    """(started, project, run_id) → opaque URL-safe cursor; counterpart to `decode_cursor`."""
    return base64.urlsafe_b64encode(json.dumps([started, project, run_id]).encode()).decode()


def decode_cursor(cursor: str) -> SortKey:
    """Cursor → (started, project, run_id); ValueError if it cannot originate from `encode_cursor`."""
    try:
        parts = json.loads(base64.urlsafe_b64decode(cursor.encode()))
    except (binascii.Error, ValueError, TypeError) as e:
        raise ValueError(t("runsearch.invalid_cursor")) from e
    if not isinstance(parts, list) or len(parts) != 3 or not all(isinstance(p, str) for p in parts):
        raise ValueError(t("runsearch.invalid_cursor"))
    started, project, run_id = parts
    return started, project, run_id


def run_items(run: Run) -> list[tuple[str, str]]:
    """``(kind, number)`` of the issue and the PR a run works on: its variables, else what the trigger names."""
    numbers = ((kind, str(run.vars.get(f"{kind}_number") or "").strip()) for kind in ("issue", "pr"))
    items = [(kind, number) for kind, number in numbers if number]
    match = _TRIGGER_ITEM_RE.match(run.trigger)
    return items or ([(match[1], match[2])] if match else [])


def _item(run: Run) -> RunItem | None:
    """The run's issue, else its PR (a run on an issue may open one). Only these variables leave the record: the
    others may hold anything."""
    for kind, number in run_items(run):
        return {"kind": kind, "number": number, "title": str(run.vars.get(f"{kind}_title") or "").strip()}
    return None


def _failed_step(run: Run) -> str:
    """The last failed step of a failed run: a step that may fail (``gate: false``) lets the run go on, and a later one
    can still abort it. A run that broke off outside its steps can only name a step that failed before."""
    if run.status not in FAILED_RUN_STATUSES:
        return ""
    return next((step.name for step in reversed(run.steps) if step.status in FAILED_STEP_STATUSES), "")


def run_row(run: Run) -> RunRow:
    """The list row of a run."""
    return {
        "id": run.id,
        "project": run.project,
        "loop": run.loop,
        "trigger": run.trigger,
        "status": run.status.value,
        "started": run.started,
        "finished": run.finished,
        "note": run.note,
        "started_by": run.started_by or "",
        "failure_kind": run.failure_kind.value if run.failure_kind else "",
        "verdict": run.verdict,
        "cost": run_cost(run).totals.as_dict(),
        "decision_request": run.approval.decision_request
        if run.approval and run.status is RunStatus.NEEDS_APPROVAL
        else "",
        "approval_queued": run.approval_queued if run.status is RunStatus.NEEDS_APPROVAL else "",
        "item": _item(run),
        "failed_step": _failed_step(run),
    }


def search_runs(
    project: str | None = None,
    q: str = "",
    date_from: str = "",
    date_to: str = "",
    status: str = "",
    loop: str = "",
    cursor: str = "",
    limit: int = DEFAULT_PAGE_SIZE,
    failure_kind: str = "",
) -> RunPage:
    """Filtered, cursor-paginated runs (newest first).

    q: every word must occur (case-insensitive, as substring) in run id, loop, trigger, status,
    note, who started the run (``started_by``) or a step summary. date_from/date_to: ISO date (`to` as a pure
    date = whole day inclusive) or time, compared in UTC. status, failure_kind: comma-separated
    (failure_kind hits only failed runs); status ``needs_approval`` hits the runs awaiting a human, ``approval_queued``
    the approved ones waiting for a slot (both stored as ``needs_approval``, issue #397).
    → {"runs": [...], "next_cursor": str | None}. ValueError on an invalid date/cursor.

    Records with an unknown status cannot be represented in the model and are therefore
    excluded from the results (not just a status-filter miss); they are
    visible only via ``STORE.load_report()`` (ADR 0034, tolerant loading)."""
    limit = max(1, min(int(limit), MAX_PAGE_SIZE))
    lower, upper, upper_exclusive = date_bounds(date_from, date_to)
    query = RunQuery(
        project=project,
        words=tuple(w.lower() for w in re.findall(r"\w+", q)),
        lower=lower,
        upper=upper,
        upper_exclusive=upper_exclusive,
        statuses=frozenset(s for s in status.split(",") if s),
        loop=loop,
        failure_kinds=frozenset(k for k in failure_kind.split(",") if k),
        after=decode_cursor(cursor) if cursor else None,
        limit=limit,
    )
    hits = STORE.search(query)
    page = hits[:limit]
    next_cursor = encode_cursor(*sort_key(page[-1])) if len(hits) > limit else None
    return {"runs": [run_row(r) for r in page], "next_cursor": next_cursor}
