"""Run outcome statistics per loop and builder model (issue #939).

Read-only, derived from the run store without a schema change. A run is attributed to the
``backend``/``model`` recorded in the usage of the loop's builder agent step (the last top-level
``agent`` step with recorded usage). Fix-round or review-step models never change that
attribution.

Per row: runs and passed runs, the pass rate excluding infrastructure failures
(``failure_kind`` ``environment``/``transient``) with those counted separately, failures by
step and ``failure_kind``, review and gate-fix rounds, cost/tokens per run and per passed run,
and median/p95 durations of the builder step and the whole run.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from .costs import CostTotals, run_cost, runs_in_range
from .kpis import RATE_DIGITS, SECONDS_DIGITS, runtime_s
from .runmodel import FAILED_RUN_STATUSES, FAILED_STEP_STATUSES, FailureKind, Run, RunStatus, Step
from .steprecords import RecordKind, step_rounds

EXCLUDED_FAILURE_KINDS = frozenset({FailureKind.ENVIRONMENT, FailureKind.TRANSIENT})
UNKNOWN_BACKEND = "unknown"


def builder_step(run: Run) -> Step | None:
    """The loop's builder agent step: the last top-level ``agent`` step with recorded usage."""
    found = [s for s in run.steps if s.type == "agent" and s.usage is not None]
    return found[-1] if found else None


def builder_identity(run: Run) -> tuple[str, str] | None:
    """``(backend, model)`` of the builder step's recorded usage, or None when unattributable."""
    step = builder_step(run)
    if step is None or step.usage is None:
        return None
    return step.usage.provider or UNKNOWN_BACKEND, step.usage.model


def _percentile(values: list[float], pct: float) -> float | None:
    """Nearest-rank percentile; None for an empty list."""
    if not values:
        return None
    ordered = sorted(values)
    index = max(0, math.ceil(pct / 100 * len(ordered)) - 1)
    return round(ordered[index], SECONDS_DIGITS)


def duration_summary(values: list[float]) -> dict[str, float | int | None]:
    """Median and p95 of duration observations in seconds."""
    if not values:
        return {"median": None, "p95": None}
    ordered = sorted(values)
    mid = len(ordered) // 2
    median = ordered[mid] if len(ordered) % 2 else (ordered[mid - 1] + ordered[mid]) / 2
    return {"median": round(median, SECONDS_DIGITS), "p95": _percentile(ordered, 95)}


def _valid_duration(value: float | None) -> float | None:
    return value if value is not None and math.isfinite(value) and value >= 0 else None


def _decisive_step(run: Run) -> Step | None:
    """The last failed top-level step of a failed run (the run's decisive failure)."""
    failed = [s for s in run.steps if s.status in FAILED_STEP_STATUSES]
    return failed[-1] if failed else None


def _review_rounds(run: Run) -> int:
    """Number of review rounds executed by the run's ``pr_review`` steps (first own round + extras)."""
    rounds = 0
    for step in run.steps:
        if step.type != "pr_review":
            continue
        rounds += 1 + sum(1 for extra in step.extra_records if extra.kind == RecordKind.REVIEW_ROUND)
    return rounds


def _fix_rounds(run: Run) -> int:
    """Gate-fix and pr_review fix rounds of the run (one per ``FIX`` extra record)."""
    return sum(step_rounds(step)[0] for step in run.steps)


@dataclass(slots=True)
class ModelRow:
    """Outcome statistics of runs for one (project, loop, backend, model)."""

    project: str
    loop: str
    backend: str
    model: str
    runs: int = 0
    passed: int = 0
    environment_failures: int = 0
    transient_failures: int = 0
    failures: dict[str, dict[str, int]] = field(default_factory=dict)
    review_rounds: int = 0
    fix_rounds: int = 0
    cost: CostTotals = field(default_factory=CostTotals)
    passed_cost: CostTotals = field(default_factory=CostTotals)
    builder_durations: list[float] = field(default_factory=list)
    run_durations: list[float] = field(default_factory=list)

    @property
    def eligible_runs(self) -> int:
        """Runs in the pass-rate denominator (excludes environment/transient failures)."""
        return self.runs - self.environment_failures - self.transient_failures

    @property
    def pass_rate(self) -> float | None:
        """Passed / eligible runs; None when no run is eligible."""
        eligible = self.eligible_runs
        return round(self.passed / eligible, RATE_DIGITS) if eligible > 0 else None

    def add(self, run: Run) -> None:
        """Accumulate one attributed run."""
        self.runs += 1
        cost = run_cost(run).totals
        self.cost.merge(cost)
        self.review_rounds += _review_rounds(run)
        self.fix_rounds += _fix_rounds(run)
        step = builder_step(run)
        if step is not None and (dur := _valid_duration(step.duration_s)) is not None:
            self.builder_durations.append(dur)
        if (dur := runtime_s(run)) is not None:
            self.run_durations.append(dur)
        if run.status is RunStatus.PASS:
            self.passed += 1
            self.passed_cost.merge(cost)
            return
        if run.status not in FAILED_RUN_STATUSES:
            return
        if run.failure_kind is FailureKind.ENVIRONMENT:
            self.environment_failures += 1
        elif run.failure_kind is FailureKind.TRANSIENT:
            self.transient_failures += 1
        failed = _decisive_step(run)
        step_name = failed.name if failed is not None else "run"
        kind = (run.failure_kind or (failed.failure_kind if failed is not None else None) or FailureKind.UNKNOWN).value
        by_kind = self.failures.setdefault(step_name, {})
        by_kind[kind] = by_kind.get(kind, 0) + 1

    def as_dict(self) -> dict[str, Any]:
        """JSON projection of the row."""
        cost = self.cost.as_dict()
        total_tokens = self.cost.total_tokens
        passed_tokens = self.passed_cost.total_tokens
        tokens_per_run = total_tokens / self.runs if self.runs else None
        tokens_per_passed = passed_tokens / self.passed if self.passed else None
        return {
            "project": self.project,
            "loop": self.loop,
            "backend": self.backend,
            "model": self.model,
            "runs": self.runs,
            "passed": self.passed,
            "pass_rate": self.pass_rate,
            "environment_failures": self.environment_failures,
            "transient_failures": self.transient_failures,
            "failures_by_step": {step: dict(sorted(kinds.items())) for step, kinds in sorted(self.failures.items())},
            "review_rounds": self.review_rounds,
            "review_rounds_avg": round(self.review_rounds / self.runs, RATE_DIGITS) if self.runs else None,
            "fix_rounds": self.fix_rounds,
            "fix_rounds_avg": round(self.fix_rounds / self.runs, RATE_DIGITS) if self.runs else None,
            "cost_usd": round(self.cost.cost_usd, 6),
            "tokens": total_tokens,
            "cost_usd_per_run": round(self.cost.cost_usd / self.runs, 6) if self.runs else None,
            "tokens_per_run": round(tokens_per_run, 2) if tokens_per_run is not None else None,
            "cost_usd_per_passed_run": round(self.passed_cost.cost_usd / self.passed, 6) if self.passed else None,
            "tokens_per_passed_run": round(tokens_per_passed, 2) if tokens_per_passed is not None else None,
            "unpriced_steps": cost["unpriced_steps"],
            "builder_duration_s": duration_summary(self.builder_durations),
            "run_duration_s": duration_summary(self.run_durations),
        }


def model_stats(runs: Iterable[Run], loop: str | None = None) -> list[ModelRow]:
    """Group attributed runs per (project, loop, backend, model), sorted by key."""
    rows: dict[tuple[str, str, str, str], ModelRow] = {}
    for run in runs:
        if loop and run.loop != loop:
            continue
        identity = builder_identity(run)
        if identity is None:
            continue
        backend, model = identity
        key = (run.project, run.loop, backend, model)
        row = rows.get(key)
        if row is None:
            row = rows[key] = ModelRow(run.project, run.loop, backend, model)
        row.add(run)
    return [rows[key] for key in sorted(rows)]


def model_stats_report(project: str | None = None, loop: str | None = None, since: str = "") -> dict[str, Any]:
    """``GET /api/projects/<name>/model-stats``: table rows as JSON. ValueError for an invalid date."""
    rows = model_stats(runs_in_range(project, since, ""), loop=loop or None)
    return {
        "project": project,
        "loop": loop or None,
        "since": since or None,
        "rows": [row.as_dict() for row in rows],
    }


def prometheus_samples(
    rows: Iterable[ModelRow],
) -> list[tuple[str, str, list[str], list[tuple[tuple, float | int]]]]:
    """Prometheus family descriptions and samples of the model outcome statistics."""
    rows = list(rows)
    base = ["project", "loop", "backend", "model"]

    def key(row: ModelRow, extra: list[str] | tuple[str, ...] = ()) -> tuple:
        return (row.project, row.loop, row.backend, row.model, *extra)

    scalars: dict[str, list[tuple[tuple, float | int]]] = {
        "fabrikant_model_runs_total": [],
        "fabrikant_model_runs_passed_total": [],
        "fabrikant_model_pass_rate": [],
        "fabrikant_model_environment_failures_total": [],
        "fabrikant_model_transient_failures_total": [],
        "fabrikant_model_review_rounds_total": [],
        "fabrikant_model_review_rounds_avg": [],
        "fabrikant_model_fix_rounds_total": [],
        "fabrikant_model_fix_rounds_avg": [],
        "fabrikant_model_cost_usd_total": [],
        "fabrikant_model_tokens_total": [],
        "fabrikant_model_cost_usd_per_run": [],
        "fabrikant_model_tokens_per_run": [],
        "fabrikant_model_cost_usd_per_passed_run": [],
        "fabrikant_model_tokens_per_passed_run": [],
        "fabrikant_model_builder_duration_median_seconds": [],
        "fabrikant_model_builder_duration_p95_seconds": [],
        "fabrikant_model_run_duration_median_seconds": [],
        "fabrikant_model_run_duration_p95_seconds": [],
    }
    failures: list[tuple[tuple, float | int]] = []
    for row in rows:
        d = row.as_dict()
        values = {
            "fabrikant_model_runs_total": row.runs,
            "fabrikant_model_runs_passed_total": row.passed,
            "fabrikant_model_pass_rate": row.pass_rate,
            "fabrikant_model_environment_failures_total": row.environment_failures,
            "fabrikant_model_transient_failures_total": row.transient_failures,
            "fabrikant_model_review_rounds_total": row.review_rounds,
            "fabrikant_model_review_rounds_avg": d["review_rounds_avg"],
            "fabrikant_model_fix_rounds_total": row.fix_rounds,
            "fabrikant_model_fix_rounds_avg": d["fix_rounds_avg"],
            "fabrikant_model_cost_usd_total": d["cost_usd"],
            "fabrikant_model_tokens_total": d["tokens"],
            "fabrikant_model_cost_usd_per_run": d["cost_usd_per_run"],
            "fabrikant_model_tokens_per_run": d["tokens_per_run"],
            "fabrikant_model_cost_usd_per_passed_run": d["cost_usd_per_passed_run"],
            "fabrikant_model_tokens_per_passed_run": d["tokens_per_passed_run"],
            "fabrikant_model_builder_duration_median_seconds": d["builder_duration_s"]["median"],
            "fabrikant_model_builder_duration_p95_seconds": d["builder_duration_s"]["p95"],
            "fabrikant_model_run_duration_median_seconds": d["run_duration_s"]["median"],
            "fabrikant_model_run_duration_p95_seconds": d["run_duration_s"]["p95"],
        }
        for name, value in values.items():
            if value is not None:
                scalars[name].append((key(row), value))
        for step, kinds in sorted(row.failures.items()):
            for kind, count in sorted(kinds.items()):
                failures.append((key(row, [step, kind]), count))
    out = [
        (name, f"Model outcome statistics: {name.removeprefix('fabrikant_model_')}", base, samples)
        for name, samples in scalars.items()
    ]
    out.append(
        (
            "fabrikant_model_failures_total",
            "Failed runs by decisive step and failure_kind",
            [*base, "step", "failure_kind"],
            failures,
        )
    )
    return out
