"""Bundled self-improve loop helpers (#684): deterministic export and publish.

Export is read-only and uses the public run store, KPI, session-log and memory APIs, so it works
on SQLite and PostgreSQL and never contains environment values. Publish validates the agent's
suggestions against the exported run ids, keeps at most three and writes the result below
``<data>/self-improve/``. Nothing here posts to a code host.
"""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

from . import config, kpis, sessionlog
from .costs import run_cost
from .i18n import t
from .memory.store import memory_store
from .runmodel import FAILED_STEP_STATUSES, Run, Step
from .runquery import sort_key, to_utc
from .runs.store import STORE, valid_run_id
from .specs import load_projects, spec_path
from .specs.sources import resolve_relative

#: Allowed suggestion kinds (the analysis prompt uses the same list).
KINDS = ("spec", "resource", "prompt", "memory", "setup_bug")
#: Allowed verdicts on earlier suggestions.
VERDICTS = ("confirmed", "falsified", "not_applied", "not_yet_testable")
#: Default number of suggestions publish keeps.
MAX_SUGGESTIONS = 3
#: Default number of previous suggestion files export includes.
DEFAULT_FOLLOWUPS = 3
#: Default relative directory inside the worktree/session for export and suggestions.
SESSION_DIR = f"{config.HARNESS_DIR}/self-improve"
#: Host-only directory (never carried into the sandbox) with the trusted run-id list for publish.
PRIVATE_SESSION_DIR = f"{config.HARNESS_PRIVATE_DIR}/self-improve"
#: Files export writes into the output directory.
EXPORT_RUNS = "runs.json"
EXPORT_RUNNING = "running.json"
EXPORT_AGGREGATES = "aggregates.json"
EXPORT_KPIS = "kpis.json"
EXPORT_PROMETHEUS = "prometheus.txt"
EXPORT_MEMORIES = "memories.json"
EXPORT_PROJECT = "project.json"
EXPORT_FOLLOWUPS = "followups.json"
EXPORT_FILES = (
    EXPORT_RUNS,
    EXPORT_RUNNING,
    EXPORT_AGGREGATES,
    EXPORT_KPIS,
    EXPORT_PROMETHEUS,
    EXPORT_MEMORIES,
    EXPORT_PROJECT,
    EXPORT_FOLLOWUPS,
)
#: Fields a suggestion must carry (empty values count as missing).
REQUIRED_FIELDS = ("id", "title", "hypothesis", "evidence", "change", "metric", "falsified_if")


class SelfImproveError(ValueError):
    """Invalid input or output of export/publish."""


def _round(value: float, digits: int = 3) -> float:
    return round(value, digits)


def _percentile(values: list[float], p: float) -> float | None:
    """Linear-interpolated percentile; None for an empty list."""
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return _round(ordered[0])
    rank = (len(ordered) - 1) * p
    lo, hi = math.floor(rank), math.ceil(rank)
    value = ordered[lo] + (ordered[hi] - ordered[lo]) * (rank - lo)
    return _round(value)


def _duration_stats(values: list[float]) -> dict[str, float | int | None]:
    return {
        "count": len(values),
        "median": _percentile(values, 0.5),
        "p90": _percentile(values, 0.9),
        "max": _round(max(values)) if values else None,
    }


def _aggregate(entries: list[dict[str, Any]]) -> dict[str, Any]:
    """Common aggregate shape: count, failures, failure kinds, duration stats, cost, fail rate."""
    failed = sum(1 for e in entries if e["failed"])
    durations = [e["duration"] for e in entries if e["duration"] is not None]
    return {
        "count": len(entries),
        "failed": failed,
        "fail_rate": _round(failed / len(entries), 4) if entries else None,
        "failure_kinds": dict(sorted(Counter(e["failure_kind"] for e in entries if e["failure_kind"]).items())),
        "duration_s": _duration_stats(durations),
        "tokens": sum(int(e["tokens"] or 0) for e in entries),
        "cost_usd": _round(sum(float(e["cost_usd"] or 0.0) for e in entries), 6),
    }


def _step_failed(step: Step) -> bool:
    return step.status in FAILED_STEP_STATUSES or step.failure_kind is not None


_EXTRA_NUMBER_RE = re.compile(r" \d+$")


def _extra_group_name(name: str) -> str:
    """Aggregate group of an extra record name: drop its trailing round/check number (``review · check 1``)."""
    return _EXTRA_NUMBER_RE.sub("", name) or name


def _usage_tokens(usage: Any) -> int:
    return usage.total_tokens or usage.prompt_tokens + usage.completion_tokens


def _base_usage(step: Step) -> tuple[int, float | None, bool]:
    """The base record's own ``(tokens, cost_usd, present)``, excluding its extra records.

    The read model stores the summed usage in ``step.usage`` (see ``runs.store._total_usage``)
    and keeps the parsed base record in ``step.own_usage`` so an unknown base cost stays unknown
    even when an extra record has a known cost. Steps built without ``own_usage`` fall back to
    subtracting the extras from the summed usage."""
    extras = [e.usage for e in step.extra_records if e.usage is not None]
    if step.own_usage is not None:
        tokens = _usage_tokens(step.own_usage) if extras else step.own_usage.total_tokens
        return tokens, step.own_usage.cost_usd, True
    if step.usage is None:
        return 0, None, False
    if not extras:
        return step.usage.total_tokens, step.usage.cost_usd, True
    extra_tokens = sum(_usage_tokens(u) for u in extras)
    extra_costs = [u.cost_usd for u in extras if u.cost_usd is not None]
    tokens = _usage_tokens(step.usage) - extra_tokens
    cost = None if step.usage.cost_usd is None else (round(step.usage.cost_usd - sum(extra_costs), 6) or None)
    if tokens <= 0 and not cost:
        return 0, None, False
    return max(tokens, 0), cost, True


def _record_summary(step: Step) -> dict[str, Any]:
    tokens, cost, _ = _base_usage(step)
    return {
        "name": step.name,
        "type": step.type,
        "status": step.status.value,
        "duration_s": step.duration_s,
        "failure_kind": step.failure_kind.value if step.failure_kind else None,
        "tokens": tokens,
        "cost_usd": cost,
    }


def _step_summary(step: Step) -> dict[str, Any]:
    out = _record_summary(step)
    if step.extra_records:
        out["extra_records"] = [_record_summary(extra) for extra in step.extra_records]
    return out


def _event_times(run_id: str) -> list[datetime]:
    events = sessionlog.session_log_dump(run_id).get("events") or []
    times: list[datetime] = []
    for event in events:
        ts = event.get("ts") if isinstance(event, dict) else None
        if not ts:
            continue
        try:
            times.append(to_utc(str(ts)))
        except ValueError:
            continue
    return sorted(times)


def longest_event_gap(run_id: str) -> float | None:
    """Longest gap in seconds between consecutive stored events of a run; None if fewer than two."""
    times = _event_times(run_id)
    if len(times) < 2:
        return None
    return _round(max((b - a).total_seconds() for a, b in zip(times, times[1:], strict=False)))


def _run_summary(run: Run) -> dict[str, Any]:
    return {
        "id": run.id,
        "loop": run.loop,
        "status": run.status.value,
        "trigger": run.trigger,
        "started": run.started,
        "finished": run.finished,
        "duration_s": kpis.runtime_s(run),
        "failure_kind": run.failure_kind.value if run.failure_kind else None,
        "tokens": run_cost(run).totals.total_tokens,
        "cost_usd": _round(run_cost(run).totals.cost_usd, 6),
        "longest_event_gap_s": longest_event_gap(run.id),
        "steps": [_step_summary(s) for s in run.steps],
    }


def _running_entry(run: Run, now: datetime) -> dict[str, Any]:
    events = sessionlog.session_log_dump(run.id).get("events") or []
    last_ts: datetime | None = None
    step = run.waiting_step or (run.steps[-1].name if run.steps else "")
    step_ts: datetime | None = None
    for event in events:
        if not isinstance(event, dict) or not event.get("ts"):
            continue
        try:
            ts = to_utc(str(event["ts"]))
        except ValueError:
            continue
        if last_ts is None or ts > last_ts:
            last_ts = ts
        if event.get("step_name"):
            step = str(event["step_name"])
        if event.get("kind") == "step_start":
            step_ts = ts
    if last_ts is None and run.started:
        try:
            last_ts = to_utc(run.started)
        except ValueError:
            last_ts = None
    since_event = max(0.0, (now - last_ts).total_seconds()) if last_ts else None
    step_anchor = step_ts or last_ts
    in_step = max(0.0, (now - step_anchor).total_seconds()) if step_anchor else None
    return {
        "id": run.id,
        "loop": run.loop,
        "status": run.status.value,
        "step": step,
        "seconds_in_step": _round(in_step, 1) if in_step is not None else None,
        "seconds_since_last_event": _round(since_event, 1) if since_event is not None else None,
    }


def _aggregate_record(step: Step, tokens: int, cost_usd: float | None) -> dict[str, Any]:
    return {
        "failed": _step_failed(step),
        "failure_kind": step.failure_kind.value if step.failure_kind else None,
        "duration": step.duration_s,
        "tokens": tokens,
        "cost_usd": cost_usd or 0.0,
    }


def _aggregate_step(step: Step, steps: dict[str, list[dict[str, Any]]], models: dict[str, list[dict[str, Any]]]):
    """Add the base record and each extra record to the step and model aggregates, counting each once."""
    tokens, cost_usd, present = _base_usage(step)
    steps.setdefault(step.name, []).append(_aggregate_record(step, tokens, cost_usd))
    if present and step.usage is not None:
        models.setdefault(step.usage.model or "unknown", []).append(_aggregate_record(step, tokens, cost_usd))
    for extra in step.extra_records:
        extra_tokens, extra_cost, _ = _base_usage(extra)
        steps.setdefault(_extra_group_name(extra.name), []).append(_aggregate_record(extra, extra_tokens, extra_cost))
        if extra.usage is not None:
            models.setdefault(extra.usage.model or "unknown", []).append(
                _aggregate_record(extra, extra_tokens, extra_cost)
            )


def _aggregates(runs: list[Run]) -> dict[str, Any]:
    loops: dict[str, list[dict[str, Any]]] = {}
    steps: dict[str, list[dict[str, Any]]] = {}
    models: dict[str, list[dict[str, Any]]] = {}
    for run in runs:
        cost = run_cost(run)
        loops.setdefault(run.loop or "unknown", []).append(
            {
                "failed": kpis.is_failed(run),
                "failure_kind": run.failure_kind.value if run.failure_kind else None,
                "duration": kpis.runtime_s(run),
                "tokens": cost.totals.total_tokens,
                "cost_usd": cost.totals.cost_usd,
            }
        )
        for step in run.steps:
            _aggregate_step(step, steps, models)
    return {
        "loops": {key: _aggregate(entries) for key, entries in sorted(loops.items())},
        "steps": {key: _aggregate(entries) for key, entries in sorted(steps.items())},
        "models": {key: _aggregate(entries) for key, entries in sorted(models.items())},
    }


def _active_memories(project: str) -> list[dict[str, Any]]:
    try:
        versions = memory_store().active(project)
    except Exception as e:
        raise SelfImproveError(t("self_improve.memories_unavailable", error=str(e)[:200])) from e
    return [
        {
            "memory_id": v.memory_id,
            "version": v.version,
            "kind": v.content.kind,
            "title": v.content.title,
            "body": v.content.body,
            "scopes": [s.to_dict() for s in v.content.scopes],
            "tags": list(v.content.tags),
            "valid_until": v.content.valid_until,
            "content_hash": v.content_hash,
        }
        for v in versions
    ]


def _project_info(project: str) -> dict[str, Any]:
    path = spec_path(project)
    info: dict[str, Any] = {"project": project, "spec": None, "prompts": []}
    if path.is_file():
        info["spec"] = {"name": path.name, "size": path.stat().st_size}
    try:
        spec = load_projects().get(project) or {}
    except Exception:
        spec = {}
    names: set[str] = set()
    for loop in (spec.get("loops") or {}).values():
        for step in (loop or {}).get("steps") or []:
            if isinstance(step, dict) and isinstance(step.get("prompt_file"), str):
                names.add(step["prompt_file"])
    for raw in sorted(names):
        if "{" in raw:
            continue
        prompt = resolve_relative(raw, path if path.is_file() else None)
        info["prompts"].append({"name": raw, "size": prompt.stat().st_size if prompt.is_file() else None})
    return info


def _followups(out_dir_root: Path, limit: int, project: str) -> list[dict[str, Any]]:
    if not out_dir_root.is_dir():
        return []
    files = sorted(out_dir_root.glob("*.suggestions.json"), key=lambda p: (p.name, p.stat().st_mtime), reverse=True)
    out: list[dict[str, Any]] = []
    for path in files:
        if len(out) >= limit:
            break
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or data.get("project") != project:
            continue
        out.append({"file": path.name, "data": data})
    return out


def _write_json(path: Path, value: Any) -> None:
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _sibling_private_dir(session_dir: Path) -> Path:
    """Map ``<root>/.fabrikant-session/…`` to the host-only ``<root>/.fabrikant-harness/…`` sibling."""
    parts = session_dir.parts
    if config.HARNESS_DIR in parts:
        idx = parts.index(config.HARNESS_DIR)
        return Path(*parts[:idx], config.HARNESS_PRIVATE_DIR, *parts[idx + 1 :])
    return Path(PRIVATE_SESSION_DIR)


def export_project(
    project: str,
    out_dir: Path,
    *,
    runs_limit: int = 20,
    followups: int = DEFAULT_FOLLOWUPS,
    now: datetime | None = None,
    data_dir: Path | None = None,
    private_dir: Path | None = None,
) -> dict[str, Any]:
    """Write the self-improve export files into ``out_dir``; returns a short manifest.

    Also writes the trusted run-id list into the host-only ``private_dir`` (default
    ``.fabrikant-harness/self-improve`` relative to the workdir), which publish validates against."""
    if runs_limit < 1:
        raise SelfImproveError(t("self_improve.runs_limit_positive"))
    now = now or datetime.now().astimezone()
    all_runs = STORE.load_all(project)
    window = sorted(all_runs, key=sort_key, reverse=True)[:runs_limit]
    running = [_running_entry(run, now) for run in all_runs if not run.is_terminal]
    exports = {
        EXPORT_RUNS: {"project": project, "window": runs_limit, "runs": [_run_summary(r) for r in window]},
        EXPORT_RUNNING: {"project": project, "runs": running},
        EXPORT_AGGREGATES: _aggregates(window),
        EXPORT_KPIS: kpis.kpi_report(all_runs),
        EXPORT_MEMORIES: {"project": project, "memories": _active_memories(project)},
        EXPORT_PROJECT: _project_info(project),
        EXPORT_FOLLOWUPS: {"files": _followups((data_dir or config.DATA_DIR) / "self-improve", followups, project)},
    }
    out_dir.mkdir(parents=True, exist_ok=True)
    for name, value in exports.items():
        _write_json(out_dir / name, value)
    (out_dir / EXPORT_PROMETHEUS).write_text(kpis.render_prometheus(all_runs) + "\n", encoding="utf-8")
    trusted = private_dir or _sibling_private_dir(out_dir.parent)
    trusted.mkdir(parents=True, exist_ok=True)
    _write_json(trusted / EXPORT_RUNS, {"project": project, "runs": [{"id": run.id} for run in window]})
    return {"files": [*sorted(exports), EXPORT_PROMETHEUS], "runs": len(window), "running": len(running)}


def _present(value: Any) -> bool:
    if isinstance(value, (list, dict)):
        return bool(value)
    return (
        isinstance(value, str)
        and bool(value.strip())
        or isinstance(value, (int, float))
        and not isinstance(value, bool)
    )


def _known_run_ids(run_ids_dir: Path) -> set[str]:
    path = run_ids_dir / EXPORT_RUNS
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise SelfImproveError(t("self_improve.export_unreadable", path=path, error=str(e)[:200])) from e
    if not isinstance(data, dict):
        raise SelfImproveError(t("self_improve.export_unreadable", path=path, error="not an object"))
    return {str(run["id"]) for run in data.get("runs", []) if isinstance(run, dict) and run.get("id")}


def _valid_evidence(evidence: Any, run_ids: set[str]) -> bool:
    if not isinstance(evidence, list) or not evidence:
        return False
    for item in evidence:
        if not isinstance(item, dict) or not _present(item.get("fact")):
            return False
        if "run_id" in item and str(item.get("run_id")) not in run_ids:
            return False
        if "run_id" not in item and not _present(item.get("source")):
            return False
    return True


def _suggestion_ok(suggestion: Any, run_ids: set[str]) -> bool:
    if not isinstance(suggestion, dict):
        return False
    if any(not _present(suggestion.get(field)) for field in REQUIRED_FIELDS):
        return False
    if suggestion.get("kind") not in KINDS:
        return False
    change = suggestion.get("change")
    if not isinstance(change, dict) or not _present(change.get("target")) or not _present(change.get("proposal")):
        return False
    return _valid_evidence(suggestion.get("evidence"), run_ids)


def _followup_ok(followup: Any) -> bool:
    return (
        isinstance(followup, dict)
        and _present(followup.get("id"))
        and followup.get("verdict") in VERDICTS
        and _present(followup.get("evidence"))
    )


def publish_suggestions(
    project: str,
    run_id: str,
    suggestions_path: Path,
    private_dir: Path | None = None,
    *,
    out_dir: Path | None = None,
    max_suggestions: int = MAX_SUGGESTIONS,
) -> dict[str, Any]:
    """Validate the agent's suggestions against the host-only run-id list and write
    ``<run_id>.suggestions.{json,md}``."""
    if not valid_run_id(run_id):
        raise SelfImproveError(t("self_improve.invalid_run_id", run_id=run_id))
    try:
        raw = json.loads(suggestions_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise SelfImproveError(
            t("self_improve.suggestions_unreadable", path=suggestions_path, error=str(e)[:200])
        ) from e
    if not isinstance(raw, dict):
        raise SelfImproveError(t("self_improve.suggestions_not_object"))
    run_ids = _known_run_ids(private_dir or _sibling_private_dir(suggestions_path.parent))
    followups = (
        [f for f in raw.get("followups", []) if _followup_ok(f)] if isinstance(raw.get("followups"), list) else []
    )
    suggestions_raw = raw.get("suggestions", []) if isinstance(raw.get("suggestions"), list) else []
    suggestions = [s for s in suggestions_raw if _suggestion_ok(s, run_ids)][:max_suggestions]
    dropped = len(suggestions_raw) - len(suggestions)
    target = out_dir or config.DATA_DIR / "self-improve"
    target.mkdir(parents=True, exist_ok=True)
    payload = {"project": project, "run_id": run_id, "followups": followups, "suggestions": suggestions}
    json_path = target / f"{run_id}.suggestions.json"
    md_path = target / f"{run_id}.suggestions.md"
    _write_json(json_path, payload)
    md_path.write_text(_render_markdown(project, run_id, payload), encoding="utf-8")
    summary = t(
        "self_improve.published",
        kept=len(suggestions),
        total=len(suggestions_raw),
        dropped=dropped,
        followups=len(followups),
        path=json_path,
    )
    return {"summary": summary, "json": str(json_path), "md": str(md_path), **payload}


def _render_markdown(project: str, run_id: str, payload: dict[str, Any]) -> str:
    lines = [f"# Self-improve suggestions — {project} ({run_id})", ""]
    if payload["followups"]:
        lines += ["## Follow-up verdicts", ""]
        for f in payload["followups"]:
            lines.append(f"- **{f['id']}** — `{f['verdict']}`: {f['evidence']}")
        lines.append("")
    if not payload["suggestions"]:
        lines += ["No suggestions.", ""]
    for s in payload["suggestions"]:
        lines += [
            f"## [{s['kind']}] {s['title']} (`{s['id']}`)",
            "",
            f"**Hypothesis:** {s['hypothesis']}",
            "",
            f"**Change (`{s['change']['target']}`):** {s['change']['proposal']}",
            "",
            f"**Metric:** {s['metric']}",
            f"**Falsified if:** {s['falsified_if']}",
            "",
            "**Evidence:**",
        ]
        for ev in s["evidence"]:
            where = f"run `{ev['run_id']}`" if "run_id" in ev else str(ev.get("source"))
            lines.append(f"- {where}: {ev['fact']}")
        lines.append("")
    return "\n".join(lines)
