"""Payload builders for the HTTP API: pure shaping of records/specs into JSON-able dicts.

Extracted from :class:`fabrikant.server.handler.FabrikantHandler` (issue: split the god
class). The handler keeps thin delegates with the old names/signatures so
``ROUTES`` and dispatch are unchanged; the actual shaping logic lives here as
module-level functions taking explicit parameters (records/specs/store
results), which makes it unit-testable without HTTP machinery.
"""

from __future__ import annotations

import logging
import time
from datetime import UTC, datetime
from typing import Any

from .. import llm as llm_registry
from .. import (
    pause,
    retry_chains,
    runsearch,
    schedule,
    trigger_health,
)
from ..decisions import service as decision_service
from ..decisions import store as decision_store
from ..decisions.model import DecisionError
from ..engine import pool_status, queued_trigger_snapshot
from ..i18n import t
from ..observability import mask_run_state
from ..runmodel import DecisionStatus
from ..runs import (
    LOCK_KEY_SEP,
    attention,
    awaits_human,
    get_run,
    last_run_per_loop,
    list_runs,
    load_records,
    loop_limits,
    max_parallel_for,
    parse_runs,
    queued_resumes,
    select_pending_approvals,
    slot_snapshot,
)
from ..specs import load_project, load_projects

#: Parameters that switch GET /api/runs into the paginated search mode.
RUN_SEARCH_PARAMS = ("q", "from", "to", "status", "loop", "cursor", "failure_kind")
START_PLANNED = 5  # next planned starts on the start page
LEGACY_RUNS_LIMIT = 50  # default `limit` of the simple /api/runs list
_logger = logging.getLogger(__name__)


def runs_response(params: dict[str, str]) -> tuple[Any, int]:
    """Payload for GET /api/runs from the (already parsed) query parameters.

    Without search/filter/cursor parameters the simple list (``limit``);
    otherwise the paginated search (:mod:`fabrikant.runsearch`) →
    ``{"runs", "next_cursor"}``. Returns ``(payload, status)``; a non-numeric
    ``limit`` is a 400 instead of raising."""
    proj = params.get("project") or None
    if not any(k in params for k in RUN_SEARCH_PARAMS):
        try:
            limit = int(params.get("limit") or LEGACY_RUNS_LIMIT)
        except ValueError as e:
            return {"error": str(e)}, 400
        return [mask_run_state(r) for r in list_runs(proj, limit)], 200
    try:
        limit = int(params.get("limit") or runsearch.DEFAULT_PAGE_SIZE)
        return (
            runsearch.search_runs(
                proj,
                q=params.get("q", ""),
                date_from=params.get("from", ""),
                date_to=params.get("to", ""),
                status=params.get("status", ""),
                loop=params.get("loop", ""),
                cursor=params.get("cursor", ""),
                limit=limit,
                failure_kind=params.get("failure_kind", ""),
            ),
            200,
        )
    except ValueError as e:
        return {"error": str(e)}, 400


def chains_or_empty() -> list[retry_chains.RetryChain]:
    """All retry chains for the overview; an unreadable store (ADR 0036)
    does not cripple the dashboard — empty + log."""
    try:
        return retry_chains.ChainStore().all()
    except (OSError, ValueError) as e:
        _logger.warning("%s", t("server.chains_unreadable", error=e))
        return []


def pending_spec_changes() -> dict[str, list[dict[str, str]]]:
    """Pending ``spec_change`` requests per project (id and summary) for the project list's badge; empty without
    the SQL run store."""
    out: dict[str, list[dict[str, str]]] = {}
    try:
        page = decision_service.list_requests(
            decision_store.Query(statuses=[DecisionStatus.PENDING], kind="spec_change", limit=decision_store.MAX_PAGE)
        )
    except DecisionError:
        return out
    for req in page.items:
        out.setdefault(req.project or "", []).append({"id": req.id, "summary": decision_service.summary(req)})
    return out


def llm_payload() -> dict[str, Any]:
    """Provider list (never emit keys) + active provider/model for the UI. Each provider carries
    its ``models`` list (ADR 0052 amendment; empty for single-model and env providers) so the
    chat can offer a model picker."""
    active = llm_registry.active_name()
    providers = [
        {
            "name": p["name"],
            "url": p["url"],
            "cli": p.get("cli", ""),
            "model": p["model"],
            "models": p.get("models", []),
            "has_key": bool(p.get("key")),
        }
        for p in llm_registry.list_providers()
    ]
    return {"providers": providers, "active": active, "active_model": llm_registry.active_model()}


def chain_payload(chain: retry_chains.RetryChain) -> dict[str, Any]:
    """A retry chain for the UI (ADR 0036, decision 6).

    The chain itself holds only state; class, last error and
    attempt count are on the last run (``last_run_id``) and are reloaded
    here — the "Filed away" list shows them without a second fetch."""
    last = get_run(chain.last_run_id, chain.project) if chain.last_run_id else None
    return {
        "loop": chain.loop,
        "trigger_key": chain.trigger_key,
        "state": chain.state,
        "next_attempt_at": chain.next_attempt_at,
        "last_run_id": chain.last_run_id,
        "created": chain.created,
        "updated": chain.updated,
        "failure_kind": (last or {}).get("failure_kind"),
        "error": (last or {}).get("error", ""),
        "attempt": (last or {}).get("attempt", 0),
    }


def run_retry_info(
    r: dict[str, Any], spec: dict[str, Any] | None = None, *, spec_loaded: bool = False
) -> dict[str, Any] | None:
    """Retry-chain info for a run (ADR 0036, decision 6).

    State + next attempt, so the modal can show "Attempt n/max, next
    at …". None if the run has no chain (no
    canonical trigger), the chain has already ended or the run
    is not the chain's current attempt (``last_run_id``/
    ``claimed_run_id``) — older attempts of the same key show
    no chain info. Callers that already loaded the project's spec pass it
    with ``spec_loaded=True`` so it is not loaded again."""
    project = str(r.get("project") or "")
    loop = str(r.get("loop") or "")
    if not spec_loaded:
        spec = load_project(project) if project else None
    key = retry_chains.key_for_record(spec, loop, r)
    if not key:
        return None
    try:
        chain = retry_chains.ChainStore().get(project, loop, key)
    except (OSError, ValueError) as e:  # corrupt store: run view without chain info
        _logger.warning("%s", t("server.chains_unreadable", error=e))
        return None
    if chain is None or not chain.is_active:
        return None
    if r.get("id") not in (chain.last_run_id, chain.claimed_run_id):
        return None
    policy = retry_chains.policy_for(spec, loop) if spec else None
    return {
        "state": chain.state,
        "next_attempt_at": chain.next_attempt_at,
        "max": policy.max if policy else 0,
    }


def projects_payload() -> list[dict[str, Any]]:
    """Project overview for the UI: loops with state/last run, pending approvals,
    queued resumes, shelved (exhausted) retry chains and pending spec changes,
    grouped per project; a project whose spec failed to load carries only its error."""
    projects = []
    exhausted_by_project: dict[str, list[retry_chains.RetryChain]] = {}
    for c in chains_or_empty():  # read once, not per project
        if c.state is retry_chains.ChainState.EXHAUSTED:
            exhausted_by_project.setdefault(c.project, []).append(c)
    pending_by_project = pending_spec_changes()  # one query for every project
    degraded_by_project = trigger_health.entries_by_project()  # one read, not one per project
    snap = slot_snapshot()  # one snapshot for every project's queued resumes
    for name, spec in load_projects().items():
        if spec.get("_error"):
            projects.append({"name": name, "error": spec["_error"]})
            continue
        # Read records once (the poll runs every few seconds per tab):
        # last run per loop typed, open approvals raw — the approval
        # context contains fields (pr, pr_title) that runmodel.Approval does not carry.
        records = load_records(name)
        last = last_run_per_loop(parse_runs(records, name))
        loops = []
        for lname, ldef in spec.get("loops", {}).items():
            effective = pause.effective_state_detail(name, lname)
            loops.append(
                {
                    "name": lname,
                    "description": ldef.get("description", ""),
                    "triggers": [t.get("type") for t in ldef.get("triggers") or []],
                    "steps": [s.get("name", s.get("type")) for s in ldef.get("steps", [])],
                    "last": last.get(lname),
                    "state": pause.get_state(name, lname),
                    "effective_state": effective["state"],
                    "effective_until": effective["until"],
                }
            )
        repo = spec.get("repo") or {}
        degraded = degraded_by_project.get(name, [])
        # Open approval requests (runs awaiting a human, runs.awaits_human) for the project view:
        # count + expandable list (newest first). Compact projection
        # — the full record comes via /api/run/<id> when the modal opens. Approved runs waiting for a
        # slot are not among them: they are `queued_resumes` (issue #397).
        approvals = [
            {
                "id": r["id"],
                "loop": r.get("loop", ""),
                "started": r.get("started", ""),
                "approval": r.get("approval") or {},
            }
            for r in select_pending_approvals(records)
        ]
        # Exhausted retry chains ("Filed away", ADR 0036, decision 6):
        # analogous to approvals — count + expandable list with actions.
        shelved = [chain_payload(c) for c in exhausted_by_project.get(name, [])]
        projects.append(
            {
                "name": name,
                "description": spec.get("description", ""),
                "root": spec["root"],
                "branch": repo.get("branch", "-"),
                "github": spec.get("github", ""),
                "notify": sorted((spec.get("notify") or {}).keys()),
                "degraded": bool(degraded),
                "trigger_health": [e.to_dict() for e in degraded],
                "state": pause.get_state(name),
                "loops": loops,
                "pending_approvals": approvals,
                "queued_resumes": queued_resumes(records, {name: spec}, snap),
                "shelved": shelved,
                "pending_spec_changes": pending_by_project.get(name, []),
            }
        )
    return projects


def queue_payload(records: list[dict[str, Any]], specs: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Queue snapshot (schedule view): cron times are only the plan — this shows
    what is actually waiting.

    `running` = active runs (elapsed), `queued` = queued runs with
    submission time + rough start estimate: `now` (slot/worker free),
    `worker` (queue in the worker pool), `slot` (claim: max_parallel or
    active run of the same loop/issue). `approval` = paused runs waiting for
    a human decision (:func:`runs.awaits_human`). `queued_resumes` = approved runs waiting for a project or loop
    slot (:func:`runs.queued_resumes`: what they wait for, limit, place in line, who approved and when; issue
    #397). `pool`/`projects` = worker and slot context. `loops` = every loop with its own
    `max_parallel`: `limit`, `running` (claimed runs) and `waiting` (queued manual/chat/API runs and
    approved resumes) in this process.
    `records`/`specs` are passed through by the caller (one load per poll)."""
    pool = pool_status()
    snap = slot_snapshot()
    now_ts = time.time()

    def _local_ts(value: Any) -> str:
        """Record `started` (naive UTC ISO) → local ISO string; broken → ''."""
        try:
            return datetime.fromisoformat(str(value)).replace(tzinfo=UTC).astimezone().isoformat(timespec="seconds")
        except (TypeError, ValueError):
            return ""

    running: list[dict] = []
    queued: list[dict] = []
    approval: list[dict] = []
    for rec in records:
        status = rec.get("status")
        if status == "running":
            try:
                started_ts = datetime.fromisoformat(str(rec["started"])).replace(tzinfo=UTC).timestamp()
                elapsed = max(0, int(now_ts - started_ts))
            except (KeyError, TypeError, ValueError):
                elapsed = 0
            running.append(
                {
                    "id": str(rec.get("id") or ""),
                    "project": str(rec.get("project") or ""),
                    "loop": str(rec.get("loop") or ""),
                    "trigger": str(rec.get("trigger") or ""),
                    "started": _local_ts(rec.get("started")),
                    "elapsed_s": elapsed,
                    "note": str(rec.get("note") or ""),
                }
            )
        elif status == "queued":
            queued.append(
                {
                    "id": str(rec.get("id") or ""),
                    "project": str(rec.get("project") or ""),
                    "loop": str(rec.get("loop") or ""),
                    "trigger": str(rec.get("trigger") or ""),
                    "queued_at": _local_ts(rec.get("started")),
                    "est": "slot",
                    "note": str(rec.get("note") or ""),
                }
            )
        elif awaits_human(rec):
            approval.append(
                {
                    "id": str(rec.get("id") or ""),
                    "project": str(rec.get("project") or ""),
                    "loop": str(rec.get("loop") or ""),
                    "trigger": str(rec.get("trigger") or ""),
                    "note": str(rec.get("note") or ""),
                }
            )

    running.sort(key=lambda e: e["started"], reverse=True)

    # Pool queue: trigger runs waiting for a worker. They are already persisted as
    # `queued` records above (est "slot" from the record alone); the snapshot
    # refines the estimate of the matching entry by its FIFO position instead of
    # being skipped as a duplicate. FIFO: position + busy workers < pool size →
    # starts immediately, otherwise queue.
    by_key = {(e["project"], e["loop"], e["trigger"]): e for e in queued}
    pos = 0
    for entry in queued_trigger_snapshot():
        key = (entry["project"], entry["loop"], entry["trigger"])
        est = "now" if pool["busy"] + pos < pool["workers"] else "worker"
        pos += 1
        if key in by_key:
            by_key[key]["est"] = est
            continue
        by_key[key] = {
            "id": "",
            "project": entry["project"],
            "loop": entry["loop"],
            "trigger": entry["trigger"],
            "queued_at": datetime.fromtimestamp(entry["enqueued_at"]).astimezone().isoformat(timespec="seconds"),
            "est": est,
            "note": "",
        }
        queued.append(by_key[key])
    queued.sort(key=lambda e: (e["queued_at"], e["project"], e["loop"]))

    resumes = queued_resumes(records, specs, snap)
    names = {e["project"] for e in running + queued + approval + resumes}
    for scope in snap["priority_waiters"]:
        names.add(scope.split(LOCK_KEY_SEP, 1)[0])
    projects = []
    for name in sorted(names):
        spec = specs.get(name) or {}
        if spec.get("_error"):
            continue
        projects.append(
            {
                "name": name,
                "slots_used": snap["slots_used"].get(name, 0),
                "slots_limit": max_parallel_for(name, spec),
            }
        )
    return {
        "pool": pool,
        "projects": projects,
        "loops": loop_limit_payload(specs, snap),
        "running": running,
        "queued": queued,
        "approval": approval,
        "queued_resumes": resumes,
        "priority_waiters": snap["priority_waiters"],
    }


def loop_limit_payload(specs: dict[str, dict[str, Any]], snap: dict[str, Any]) -> list[dict[str, Any]]:
    """Loops with their own `max_parallel` (ADR 0028, amendment 2026-12-08): limit, running, waiting."""
    running: dict[tuple[str, str], int] = {}
    for project, loop, _item in snap["active"]:
        running[(project, loop)] = running.get((project, loop), 0) + 1
    out = []
    for name in sorted(specs):
        spec = specs[name] or {}
        if spec.get("_error"):
            continue
        for loop, limit in sorted(loop_limits(name, spec).items()):
            out.append(
                {
                    "project": name,
                    "loop": loop,
                    "limit": limit,
                    "running": running.get((name, loop), 0),
                    "waiting": snap["loop_waiters"].get(f"{name}{LOCK_KEY_SEP}{loop}", 0),
                }
            )
    return out


def start_payload() -> dict[str, Any]:
    """GET /api/start: runs of all projects that matter now (:func:`attention.runs_overview`) and what starts next
    (``planned``): cron fires of active loops and one-time runs, which a paused loop starts too."""
    outlook = schedule.outlook(load_projects(), [])
    planned = [
        {"project": loop["project"], "loop": loop["loop"], "next_due": loop["next_due"]}
        for loop in outlook["loops"]
        if loop["next_due"] and loop["effective_state"] == pause.ACTIVE
    ] + [
        {"project": entry["project"], "loop": entry["loop"], "next_due": entry["at"]}
        for entry in outlook["onetime"]
        if pause.manual_block_reason(entry["project"], entry["loop"]) is None
    ]
    planned.sort(key=lambda p: p["next_due"])
    return {**attention.runs_overview(), "planned": planned[:START_PLANNED]}


def schedule_payload() -> dict[str, Any]:
    """GET /api/schedule: cron outlook + one-time overrides (schedule view, :func:`schedule.outlook`), plus the
    run queue."""
    specs = load_projects()
    records = load_records()
    return {**schedule.outlook(specs, records), "queue": queue_payload(records, specs)}
