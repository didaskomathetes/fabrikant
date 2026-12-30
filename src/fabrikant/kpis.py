"""Factory KPIs from the run store (issue #127, docs/roadmap.md, Factory KPIs).

Read-only and store-neutral: works on typed :class:`~fabrikant.runmodel.Run` objects.

* **Cycle time**: ``finished - started`` of successful runs (spec start → accept/merge).
* **Judge veto rate**: share of runs with a review step in which a review returned ``changes_requested``
  (= triggered rework).
* **Defect escape**: the store has no post-merge finding. Proxy: a functionally failed run
  (``fail``/``outcome``) of the same project+loop *after* an earlier successful run counts as
  *escaped* (the defect resurfaced after acceptance). *Caught* = run with a defect signal
  (red ``verify`` check, ``changes_requested``, outcome failure) that did not escape.
  ``defect_escape_rate = escaped / (caught + escaped)``.

Plus operational figures per group: successful/failed runs (``fail``/``error``), runtime of all
finished runs (sum/mean/max) and token/cost sums from :mod:`fabrikant.costs`.

Replayability (§5) is not part of this module.
"""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import TypedDict

from . import metrics
from .costs import CostSummary, CostTotals, run_cost, runs_in_range
from .runmodel import (
    FAILED_RUN_STATUSES,
    FAILED_STEP_STATUSES,
    FailureKind,
    Run,
    RunStatus,
    Step,
    StepStatus,
    TimeoutReason,
)
from .runquery import to_utc, utc_sort_text
from .steprecords import step_rounds

VERDICT_CHANGES_REQUESTED = "changes_requested"
RATE_DIGITS = 4
SECONDS_DIGITS = 1


class KpiSummary(TypedDict):
    """JSON projection of :class:`KpiTotals`; rates/times are ``None`` when not computable."""

    runs: int
    passed: int
    failed: int
    runtime_s: dict[str, float | int | None]
    cost: CostSummary
    cycle_time_s: dict[str, float | int | None]
    reviewed_runs: int
    vetoed_runs: int
    judge_veto_rate: float | None
    defects_caught: int
    defects_escaped: int
    defect_escape_rate: float | None
    rounds: int
    rounds_by_step: dict[str, int]
    round_duration_s: dict[str, float | int | None]
    round_duration_s_by_step: dict[str, dict[str, float | int | None]]
    step_cpu_seconds: dict[str, float | int | None]
    step_memory_peak_bytes: dict[str, float | int | None]


def _rate(part: int, whole: int) -> float | None:
    return round(part / whole, RATE_DIGITS) if whole else None


def _peak_stats(values: list[int]) -> dict[str, float | int | None]:
    """Count/avg/max summary of peaks (a sum of peaks means nothing)."""
    return {
        "count": len(values),
        "avg": round(sum(values) / len(values)) if values else None,
        "max": max(values) if values else None,
    }


def _duration_stats(values: list[float]) -> dict[str, float | int | None]:
    """Count/total/avg/max summary of duration observations in seconds."""
    return {
        "count": len(values),
        "total": round(sum(values), SECONDS_DIGITS),
        "avg": round(sum(values) / len(values), SECONDS_DIGITS) if values else None,
        "max": round(max(values), SECONDS_DIGITS) if values else None,
    }


def cycle_time_s(run: Run) -> float | None:
    """Duration of a successful run in seconds; None for other status, missing/invalid/negative times."""
    return runtime_s(run) if run.status is RunStatus.PASS else None


def runtime_s(run: Run) -> float | None:
    """Runtime of a finished run in seconds (any status); None for missing/invalid/negative times."""
    if not run.started or not run.finished:
        return None
    try:
        seconds = (to_utc(run.finished) - to_utc(run.started)).total_seconds()
    except ValueError:
        return None
    return seconds if seconds >= 0 else None


def is_failed(run: Run) -> bool:
    """True for run status ``fail`` or ``error`` (failed technically or functionally)."""
    return run.status in FAILED_RUN_STATUSES


def is_vetoed(run: Run) -> bool:
    """True if a review step of the run returned ``changes_requested``."""
    return any(s.review is not None and s.review.verdict == VERDICT_CHANGES_REQUESTED for s in run.steps)


def is_outcome_failure(run: Run) -> bool:
    """True for run status ``fail`` with error class ``outcome`` (a genuine negative result)."""
    return run.status is RunStatus.FAIL and run.failure_kind is FailureKind.OUTCOME


def has_defect_signal(run: Run) -> bool:
    """True for a red ``verify`` check, review veto or outcome failure."""
    return is_vetoed(run) or any(not c.ok for s in run.steps for c in s.verify) or is_outcome_failure(run)


@dataclass(slots=True)
class KpiTotals:
    """Raw counters of the KPIs (summable across loops/projects)."""

    runs: int = 0
    passed: int = 0
    failed: int = 0
    runtimes: list[float] = field(default_factory=list)
    cost: CostTotals = field(default_factory=CostTotals)
    cycle_times: list[float] = field(default_factory=list)
    reviewed_runs: int = 0
    vetoed_runs: int = 0
    defects_caught: int = 0
    defects_escaped: int = 0
    rounds: int = 0
    rounds_by_step: dict[str, int] = field(default_factory=dict)
    round_durations: list[float] = field(default_factory=list)
    round_durations_by_step: dict[str, list[float]] = field(default_factory=dict)
    cpu_seconds: list[float] = field(default_factory=list)
    memory_peak_bytes: list[int] = field(default_factory=list)

    def merge(self, other: KpiTotals) -> None:
        """Add another total."""
        self.runs += other.runs
        self.passed += other.passed
        self.failed += other.failed
        self.runtimes += other.runtimes
        self.cost.merge(other.cost)
        self.cycle_times += other.cycle_times
        self.reviewed_runs += other.reviewed_runs
        self.vetoed_runs += other.vetoed_runs
        self.defects_caught += other.defects_caught
        self.defects_escaped += other.defects_escaped
        self.rounds += other.rounds
        self.round_durations += other.round_durations
        self.cpu_seconds += other.cpu_seconds
        self.memory_peak_bytes += other.memory_peak_bytes
        for step, count in other.rounds_by_step.items():
            self.rounds_by_step[step] = self.rounds_by_step.get(step, 0) + count
        for step, durations in other.round_durations_by_step.items():
            self.round_durations_by_step.setdefault(step, []).extend(durations)

    def add_step_rounds(self, step: Step) -> None:
        """Accumulate the fix rounds and round durations of one stored step."""
        rounds, durations = step_rounds(step)
        if not rounds:
            return
        self.rounds += rounds
        self.rounds_by_step[step.name] = self.rounds_by_step.get(step.name, 0) + rounds
        self.round_durations += durations
        self.round_durations_by_step.setdefault(step.name, []).extend(durations)

    def add_run_resources(self, run: Run) -> None:
        """Add the sampled CPU/memory usage of the run's steps (unknown values do not count)."""
        used = [step.resources for step in run.steps if step.resources is not None]
        self.cpu_seconds += [r.cpu_seconds for r in used if r.cpu_seconds is not None]
        self.memory_peak_bytes += [r.memory_peak_bytes for r in used if r.memory_peak_bytes is not None]

    def add_run_rounds(self, run: Run) -> None:
        """Accumulate the fix rounds and round durations of every stored step of one run."""
        for step in run.steps:
            self.add_step_rounds(step)

    @property
    def judge_veto_rate(self) -> float | None:
        """Vetoed / reviewed runs; None without review."""
        return _rate(self.vetoed_runs, self.reviewed_runs)

    @property
    def defect_escape_rate(self) -> float | None:
        """Escaped / (caught + escaped); None without defects."""
        return _rate(self.defects_escaped, self.defects_caught + self.defects_escaped)

    @property
    def cycle_time_avg_s(self) -> float | None:
        """Mean cycle time in seconds; None without successful runs."""
        return round(sum(self.cycle_times) / len(self.cycle_times), SECONDS_DIGITS) if self.cycle_times else None

    @property
    def cycle_time_median_s(self) -> float | None:
        """Median cycle time in seconds; None without successful runs."""
        times = sorted(self.cycle_times)
        if not times:
            return None
        mid = len(times) // 2
        median = times[mid] if len(times) % 2 else (times[mid - 1] + times[mid]) / 2
        return round(median, SECONDS_DIGITS)

    @property
    def runtime_total_s(self) -> float:
        """Sum of the durations of all finished runs in seconds."""
        return round(sum(self.runtimes), SECONDS_DIGITS)

    def as_dict(self) -> KpiSummary:
        """JSON-Form."""
        return {
            "runs": self.runs,
            "passed": self.passed,
            "failed": self.failed,
            "runtime_s": _duration_stats(self.runtimes),
            "cost": self.cost.as_dict(),
            "cycle_time_s": {
                "count": len(self.cycle_times),
                "avg": self.cycle_time_avg_s,
                "median": self.cycle_time_median_s,
                "max": round(max(self.cycle_times), SECONDS_DIGITS) if self.cycle_times else None,
            },
            "reviewed_runs": self.reviewed_runs,
            "vetoed_runs": self.vetoed_runs,
            "judge_veto_rate": self.judge_veto_rate,
            "defects_caught": self.defects_caught,
            "defects_escaped": self.defects_escaped,
            "defect_escape_rate": self.defect_escape_rate,
            "rounds": self.rounds,
            "rounds_by_step": dict(sorted(self.rounds_by_step.items())),
            "round_duration_s": _duration_stats(self.round_durations),
            "round_duration_s_by_step": {
                step: _duration_stats(values) for step, values in sorted(self.round_durations_by_step.items())
            },
            "step_cpu_seconds": _duration_stats(self.cpu_seconds),
            "step_memory_peak_bytes": _peak_stats(self.memory_peak_bytes),
        }


def _chronological(run: Run) -> tuple[str, str]:
    return utc_sort_text(run.started) or "", run.id


def loop_kpis(runs: Iterable[Run]) -> KpiTotals:
    """KPIs of the runs of *one* loop (input order does not matter; escape needs the chronology)."""
    out = KpiTotals()
    accepted_before = False
    for run in sorted(runs, key=_chronological):
        out.runs += 1
        cycle = cycle_time_s(run)
        if run.status is RunStatus.PASS:
            out.passed += 1
        if cycle is not None:
            out.cycle_times.append(cycle)
        out.failed += is_failed(run)
        if (runtime := runtime_s(run)) is not None:
            out.runtimes.append(runtime)
        out.cost.merge(run_cost(run).totals)
        out.add_run_rounds(run)
        out.add_run_resources(run)
        if any(s.review is not None for s in run.steps):
            out.reviewed_runs += 1
            out.vetoed_runs += is_vetoed(run)
        if accepted_before and is_outcome_failure(run):
            out.defects_escaped += 1
        elif has_defect_signal(run):
            out.defects_caught += 1
        accepted_before = accepted_before or run.status is RunStatus.PASS
    return out


def _by_loop(runs: Iterable[Run]) -> dict[tuple[str, str], KpiTotals]:
    """KPIs per (project, loop), sorted by key."""
    grouped: dict[tuple[str, str], list[Run]] = {}
    for run in runs:
        grouped.setdefault((run.project, run.loop), []).append(run)
    return {key: loop_kpis(rs) for key, rs in sorted(grouped.items())}


def kpi_report(runs: Iterable[Run]) -> dict:
    """KPIs per project (with loop breakdown) and overall."""
    per_project: dict[str, dict[str, KpiTotals]] = {}
    for (project, loop), totals in _by_loop(runs).items():
        per_project.setdefault(project, {})[loop] = totals
    projects: dict[str, dict] = {}
    total = KpiTotals()
    for name, loops in per_project.items():
        merged = KpiTotals()
        for t in loops.values():
            merged.merge(t)
        total.merge(merged)
        projects[name] = {**merged.as_dict(), "loops": {loop: t.as_dict() for loop, t in loops.items()}}
    return {"projects": projects, "total": total.as_dict()}


def kpis_report(project: str | None = None, date_from: str = "", date_to: str = "") -> dict:
    """``GET /api/kpis``: factory KPIs in the period. ValueError for an invalid date."""
    return kpi_report(runs_in_range(project, date_from, date_to))


# Prometheus gauges per (project, loop): (name, HELP, value); None values are not exported.
_PROM_GAUGES: tuple[tuple[str, str, Callable[[KpiTotals], float | None]], ...] = (
    ("fabrikant_kpi_cycle_time_avg_seconds", "Mean cycle time of passed runs", lambda t: t.cycle_time_avg_s),
    ("fabrikant_kpi_judge_veto_rate", "Share of reviewed runs with changes_requested", lambda t: t.judge_veto_rate),
    ("fabrikant_kpi_defects_caught", "Runs with a defect signal that did not resurface", lambda t: t.defects_caught),
    ("fabrikant_kpi_defects_escaped", "Outcome failures after an earlier accepted run", lambda t: t.defects_escaped),
    ("fabrikant_kpi_defect_escape_rate", "escaped / (caught + escaped)", lambda t: t.defect_escape_rate),
    ("fabrikant_kpi_runs_failed", "Runs with status fail or error", lambda t: t.failed),
    ("fabrikant_kpi_runtime_seconds_total", "Summed runtime of finished runs", lambda t: t.runtime_total_s),
    ("fabrikant_kpi_tokens_total", "Tokens used by agent/LLM steps", lambda t: t.cost.total_tokens),
    ("fabrikant_kpi_cost_usd_total", "Known cost of agent/LLM steps in USD", lambda t: round(t.cost.cost_usd, 6)),
    ("fabrikant_kpi_rounds_total", "Fix rounds used by gates and pr_review steps", lambda t: t.rounds),
)


def _step_result(step_status: StepStatus) -> str:
    """Session result label of a stored step: ``passed`` / ``failed`` / raw status (running, skipped, …)."""
    if step_status is StepStatus.PASS:
        return "passed"
    return "failed" if step_status in FAILED_STEP_STATUSES else step_status.value


def _round_families(loop_totals: dict[tuple[str, str], KpiTotals]) -> list[str]:
    """Per-step fix-round gauge and round-duration histogram from the accumulated loop totals."""
    round_hist = metrics.Histogram(
        "fabrikant_step_round_duration_seconds",
        "Duration of fix sessions in seconds (gate re-run excluded)",
        ["project", "loop", "step"],
    )
    samples: list[tuple[tuple[str, str, str], int]] = []
    for (project, loop), totals in sorted(loop_totals.items()):
        for step, count in sorted(totals.rounds_by_step.items()):
            samples.append(((project, loop, step), count))
            for duration in totals.round_durations_by_step.get(step, []):
                round_hist.observe(duration, project=project, loop=loop, step=step)
    return [
        round_hist.render(),
        metrics.render_samples(
            "fabrikant_step_rounds_total",
            "Fix rounds of stored gate and pr_review steps",
            "gauge",
            ["project", "loop", "step"],
            samples,
        ),
    ]


def _shell_step_timeout_reasons(step: Step) -> list[str]:
    """Reasons of all shell executions of a stored step, each counted once (#675).

    The base record's own reason counts separately from the deciding re-run it may be inherited from
    (ADR 0097), and every shell extra record with its own timeout reason counts too."""
    reasons: list[str] = []
    base = step.own_timeout_reason
    if base is None and step.timeout_reason is not None:
        inherited = any(
            extra.type == "shell" and extra.timeout_reason == step.timeout_reason for extra in step.extra_records
        )
        if not inherited:
            base = step.timeout_reason
    if base is None and step.timeout_reason is None and step.status is StepStatus.TIMEOUT:
        inherited = any(extra.type == "shell" and extra.timeout_reason is not None for extra in step.extra_records)
        if not inherited:
            base = TimeoutReason.DEADLINE
    if base is not None:
        reasons.append(base.value)
    for extra in step.extra_records:
        if extra.type != "shell":
            continue
        reason = extra.own_timeout_reason or extra.timeout_reason
        if reason is not None:
            reasons.append(reason.value)
    return reasons


def _resource_families(runs: Iterable[Run]) -> list[str]:
    """Sampled CPU seconds (sum) and peak memory (maximum) of the stored steps."""
    cpu: dict[tuple[str, str, str, str], float] = {}
    memory: dict[tuple[str, str, str, str], int] = {}
    for run in runs:
        for step in run.steps:
            if (used := step.resources) is None:
                continue
            key = (run.project, run.loop, step.name, step.type)
            if used.cpu_seconds is not None:
                cpu[key] = cpu.get(key, 0.0) + used.cpu_seconds
            if used.memory_peak_bytes is not None:
                memory[key] = max(memory.get(key, 0), used.memory_peak_bytes)
    return [
        metrics.render_samples(
            "fabrikant_step_cpu_seconds",
            "CPU seconds used by stored sandbox steps",
            "gauge",
            ["project", "loop", "step", "step_type"],
            sorted(cpu.items()),
        ),
        metrics.render_samples(
            "fabrikant_step_memory_peak_bytes",
            "Highest sampled memory of a stored sandbox step in bytes",
            "gauge",
            ["project", "loop", "step", "step_type"],
            sorted(memory.items()),
        ),
    ]


def _profiling_families(runs: Iterable[Run]) -> list[str]:
    """Per-step duration histogram + agent-backend gauges, derived from the stored runs.

    * ``fabrikant_step_duration_seconds`` (histogram, project/loop/step/step_type): answers
      which step dominates the cycle time. Steps without a recorded duration (skipped,
      waiting) and invalid durations are excluded.
    * ``fabrikant_agent_sessions_total`` (gauge, project/loop/backend/model/result): one
      stored agent step = one session's final attempt; ``backend`` is the usage provider
      (the backend that ran the step), ``model`` the usage model.
    * ``fabrikant_agent_attempts_total``: sessions across all results (stored steps count
      the final attempt of a session; internal backend retries are folded into the
      usage carry, not stored separately).
    * ``fabrikant_agent_tokens_total`` (direction=in/out): prompt/completion token sums.

    Fix-round families (``fabrikant_step_rounds_total`` / ``fabrikant_step_round_duration_seconds``)
    are rendered from the loop KPI totals by :func:`render_prometheus`. Tool calls and
    time-to-first-token are not persisted on the run record; they are exported live from
    the process (:mod:`fabrikant.metrics`).
    """
    hist = metrics.Histogram(
        "fabrikant_step_duration_seconds",
        "Duration of finished steps in seconds",
        ["project", "loop", "step", "step_type"],
    )
    sessions: dict[tuple[str, str, str, str, str], int] = {}
    attempts: dict[tuple[str, str, str, str], int] = {}
    tokens: dict[tuple[str, str, str, str, str], int] = {}
    for run in runs:
        for step in run.steps:
            if step.duration_s is not None and math.isfinite(step.duration_s) and step.duration_s >= 0:
                hist.observe(step.duration_s, project=run.project, loop=run.loop, step=step.name, step_type=step.type)
            if step.usage is None:
                continue
            backend = step.usage.provider or "unknown"
            model = step.usage.model
            skey = (run.project, run.loop, backend, model, _step_result(step.status))
            sessions[skey] = sessions.get(skey, 0) + 1
            akey = (run.project, run.loop, backend, model)
            attempts[akey] = attempts.get(akey, 0) + 1
            tokens[(*akey, "in")] = tokens.get((*akey, "in"), 0) + step.usage.prompt_tokens
            tokens[(*akey, "out")] = tokens.get((*akey, "out"), 0) + step.usage.completion_tokens
    timeouts: dict[tuple[str, str, str, str], int] = {}
    for run in runs:
        for step in run.steps:
            if step.type != "shell":
                continue
            for reason in _shell_step_timeout_reasons(step):
                tkey = (run.project, run.loop, step.name, reason)
                timeouts[tkey] = timeouts.get(tkey, 0) + 1
    return [
        hist.render(),
        metrics.render_samples(
            "fabrikant_shell_step_timeouts_total",
            "Shell-step timeouts by reason (deadline or idle)",
            "counter",
            ["project", "loop", "step", "reason"],
            sorted(timeouts.items()),
        ),
        metrics.render_samples(
            "fabrikant_agent_sessions_total",
            "Stored agent steps (sessions) by result",
            "gauge",
            ["project", "loop", "backend", "model", "result"],
            sorted(sessions.items()),
        ),
        metrics.render_samples(
            "fabrikant_agent_attempts_total",
            "Stored agent steps across all results (final attempt per session)",
            "gauge",
            ["project", "loop", "backend", "model"],
            sorted(attempts.items()),
        ),
        metrics.render_samples(
            "fabrikant_agent_tokens_total",
            "Prompt (in) and completion (out) tokens of agent steps",
            "gauge",
            ["project", "loop", "backend", "model", "direction"],
            sorted(tokens.items()),
        ),
    ]


def render_prometheus(runs: Iterable[Run]) -> str:
    """KPIs per (project, loop) as Prometheus gauges plus per-step/agent profiling families.

    Text format, without trailing blank line. The profiling families
    (:func:`_profiling_families`) are derived from the same runs, so a scrape
    covers history, not only the current process.
    """
    runs = list(runs)
    totals = _by_loop(runs)
    blocks = []
    for name, help_text, value in _PROM_GAUGES:
        samples = [(key, v) for key, t in totals.items() if (v := value(t)) is not None]
        blocks.append(metrics.render_samples(name, help_text, "gauge", ["project", "loop"], samples))
    blocks += _profiling_families(runs)
    blocks += _resource_families(runs)
    blocks += _round_families(totals)
    blocks += _model_stats_families(runs)
    return "\n".join(blocks)


def _model_stats_families(runs: Iterable[Run]) -> list[str]:
    """Run outcome statistics per loop and builder model (issue #939)."""
    from . import model_stats

    rows = model_stats.model_stats(runs)
    return [
        metrics.render_samples(name, help_text, "gauge", labels, samples)
        for name, help_text, labels, samples in model_stats.prometheus_samples(rows)
    ]


# Scrapes would otherwise load the entire run store on every request; a short TTL cache caps the load.
PROMETHEUS_CACHE_TTL_S = 15.0
_prom_cache: tuple[float, str] | None = None
_prom_lock = threading.Lock()


def reset_prometheus_cache() -> None:
    """Discard the cached Prometheus text (tests, admin hooks)."""
    global _prom_cache
    with _prom_lock:
        _prom_cache = None


def prometheus_text() -> str:
    """Prometheus text of the KPIs over all stored runs (for ``GET /api/metrics``).

    Cached for ``PROMETHEUS_CACHE_TTL_S`` seconds — the computation reads the entire run store."""
    global _prom_cache
    with _prom_lock:
        now = time.monotonic()
        if _prom_cache is None or now - _prom_cache[0] >= PROMETHEUS_CACHE_TTL_S:
            _prom_cache = (now, render_prometheus(runs_in_range(None, "", "")))
        return _prom_cache[1]
