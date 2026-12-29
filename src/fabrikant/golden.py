"""Golden runs + eval harness (Roadmap #130; builds on ADR 0061 replay).

A *golden* pins the stable outcome of a loop (final run status, step statuses
and review verdicts) as a reviewable, committed baseline artifact next to the
spec (``projects/<project>.golden.json``). The *eval* re-executes the loop for
real with the pinned inputs of the baseline run (like
:func:`replay.replay_run`, only with trigger ``eval``) and compares the stable
outcomes with the golden. **Exit 0 = no regression**: "this pipeline change did
not regress my loops" as a checkable statement (CI gate).

Only stable, decision-relevant fields are compared, not volatile LLM text,
duration or token counts. A differing ``spec_hash`` between baseline and eval
is *expected* (a changed pipeline is exactly what gets checked) and therefore
not an error; only the stable-outcome comparison decides about a regression.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import config, replay, sandbox
from .atomicfile import write_atomic
from .filelock import locked
from .i18n import t
from .runmodel import TERMINAL_RUN_STATUSES, StepStatus

log = logging.getLogger("fabrikant.golden")

GOLDEN_SCHEMA = 1

# Stable, comparable step fields (decision-relevant, not volatile).
_STEP_FIELDS = ("status", "verdict")

# A re-executed step below this fraction of its baseline duration is a vacuous pass (did not do the work).
VACUOUS_DURATION_RATIO = 0.1
# Only judge steps with a meaningful baseline: below 1 s, wall-clock time is load-dependent noise
# (a short step can vary more than 10x between parallel runners), not evidence of skipped work.
VACUOUS_DURATION_MIN_S = 1.0

# Step statuses whose outcome is volatile (infrastructure flakes): a baseline
# containing them would pin noise, not behavior.
VOLATILE_STEP_STATUSES = frozenset({StepStatus.TIMEOUT, StepStatus.ERROR})
# Structured timeout reasons recorded on a step since #675; other values are ignored.
_TIMEOUT_REASONS = frozenset({"deadline", "idle"})

# Project names end up in a file name -> a single safe path segment only.
_PROJECT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


class GoldenError(Exception):
    """Golden file missing/broken or the baseline run is not usable."""


def _duration(step: dict) -> float | None:
    """A step's recorded duration in seconds, or ``None`` when absent/non-numeric."""
    value = step.get("duration_s")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return None


@dataclass(frozen=True, slots=True)
class StepOutcome:
    """Stable outcome of one step (status and review verdict)."""

    name: str
    status: str = ""
    verdict: str = ""

    @classmethod
    def from_dict(cls, d: Any) -> StepOutcome:
        """Parse a step entry; :class:`GoldenError` if it is not a dict with a string ``name``."""
        if not isinstance(d, dict) or not isinstance(d.get("name"), str):
            raise GoldenError(f"malformed golden step: {d!r}")
        return cls(d["name"], str(d.get("status") or ""), str(d.get("verdict") or ""))

    def to_dict(self) -> dict[str, Any]:
        """Serialize to the on-disk shape."""
        return {"name": self.name, "status": self.status, "verdict": self.verdict}


@dataclass(frozen=True, slots=True)
class Golden:
    """A pinned baseline: loop, baseline run and its stable expected outcome."""

    loop: str
    baseline_run: str
    status: str
    steps: tuple[StepOutcome, ...]
    spec_hash: str = ""
    sandbox: sandbox.SandboxEnvironment | None = None

    @classmethod
    def from_dict(cls, d: Any) -> Golden:
        """Parse and validate a golden; :class:`GoldenError` if malformed (never a vacuous pass)."""
        if not isinstance(d, dict):
            raise GoldenError(f"malformed golden: expected an object, got {type(d).__name__}")
        for key in ("loop", "baseline_run"):
            if not isinstance(d.get(key), str) or not d[key]:
                raise GoldenError(f"malformed golden: '{key}' must be a non-empty string")
        expect = d.get("expect")
        if not isinstance(expect, dict):
            raise GoldenError("malformed golden: 'expect' must be an object")
        if not isinstance(expect.get("status"), str) or not expect["status"]:
            raise GoldenError("malformed golden: 'expect.status' must be a non-empty string")
        steps = expect.get("steps")
        if not isinstance(steps, list):
            raise GoldenError("malformed golden: 'expect.steps' must be a list")
        spec_hash = d.get("spec_hash", "")
        raw_sandbox = d.get("sandbox")
        sandbox_env = sandbox.SandboxEnvironment.from_dict(raw_sandbox)
        if raw_sandbox is not None and sandbox_env is None:
            raise GoldenError("malformed golden: 'sandbox' must be an object with enabled/runtime/image")
        return cls(
            d["loop"],
            d["baseline_run"],
            expect["status"],
            tuple(StepOutcome.from_dict(s) for s in steps),
            spec_hash if isinstance(spec_hash, str) else "",
            sandbox_env,
        )

    def to_dict(self) -> dict:
        """Serialize to the on-disk shape (sandbox only when recorded)."""
        out: dict[str, Any] = {
            "loop": self.loop,
            "baseline_run": self.baseline_run,
            "spec_hash": self.spec_hash,
            "expect": {"status": self.status, "steps": [s.to_dict() for s in self.steps]},
        }
        if self.sandbox is not None:
            out["sandbox"] = self.sandbox.to_dict()
        return out


def golden_path(project: str) -> Path:
    """Path of a project's golden file (next to its spec, ``*.golden.json``).

    Raises :class:`GoldenError` for project names that are not a single safe path segment."""
    if not isinstance(project, str) or not _PROJECT_RE.match(project):
        raise GoldenError(f"invalid project name {project!r}")
    return config.PROJECTS_DIR / f"{project}.golden.json"


def load_goldens(project: str) -> dict[str, dict]:
    """All goldens of a project ``{name: golden}``; ``{}`` if no file exists.

    Raises :class:`GoldenError` for a broken file (invalid JSON, wrong
    ``schema``, malformed golden) -- a half-filled/broken baseline must not
    silently pass as "no goldens" or as a vacuous pass."""
    p = golden_path(project)
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        raise GoldenError(f"golden file {p} not readable: {e}") from e
    if not isinstance(data, dict) or data.get("schema") != GOLDEN_SCHEMA:
        raise GoldenError(f"golden file {p}: expected schema {GOLDEN_SCHEMA}")
    goldens = data.get("goldens", {})
    if not isinstance(goldens, dict):
        raise GoldenError(f"golden file {p}: 'goldens' must be an object")
    for name, g in goldens.items():
        try:
            Golden.from_dict(g)
        except GoldenError as e:
            raise GoldenError(f"golden file {p}, golden {name!r}: {e}") from e
    return goldens


def get_golden(project: str, name: str) -> dict:
    """One golden by name; :class:`GoldenError` if it does not exist."""
    goldens = load_goldens(project)
    if name not in goldens:
        known = ", ".join(sorted(goldens)) or "none"
        raise GoldenError(f"golden '{name}' for project '{project}' unknown (known: {known})")
    return goldens[name]


def stable_outcomes(record: dict) -> dict:
    """Stable, comparable outcome of a run record: ``status`` + per step ``status``/``verdict``.

    This is the surface an eval uses to decide whether a loop regressed --
    deliberately without ``summary`` (often free LLM text), duration and token
    counts, which vary between runs. Steps stay an ordered list (names may repeat)."""
    steps = [
        {"name": s.get("name", ""), "status": s.get("status", ""), "verdict": s.get("verdict", "")}
        for s in record.get("steps") or []
    ]
    return {"status": record.get("status", ""), "steps": steps}


def capture_golden(
    project: str,
    loop: str,
    run_id: str,
    record: dict | None = None,
) -> dict:
    """Build a golden from a finished run (writes nothing yet).

    Passing ``record`` saves a store lookup (the CLI often has it already);
    otherwise it is loaded by id. The baseline must be terminal and free of
    volatile steps (timeout/error) -- such a run would pin noise, not behavior."""
    if record is None:
        from .runs import get_run  # local: runs -> specs -> ... (avoid import cycle)

        record = get_run(run_id, project)
    if record is None:
        raise GoldenError(f"baseline run {run_id} not found (project {project})")
    if record.get("loop") not in (None, loop):
        raise GoldenError(f"baseline run {run_id} belongs to loop {record.get('loop')!r}, not {loop!r}")
    if record.get("status") not in TERMINAL_RUN_STATUSES:
        raise GoldenError(f"baseline run {run_id} not finished (status {record.get('status')!r})")
    volatile = [s.get("name", "") for s in record.get("steps") or [] if s.get("status") in VOLATILE_STEP_STATUSES]
    if volatile:
        raise GoldenError(f"baseline run {run_id} has volatile steps (timeout/error): {', '.join(map(repr, volatile))}")
    golden_env = sandbox.SandboxEnvironment.from_dict(record.get("sandbox"))
    golden: dict[str, Any] = {
        "loop": loop,
        "baseline_run": run_id,
        "spec_hash": record.get("spec_hash", ""),
        "expect": stable_outcomes(record),
    }
    if golden_env is not None:
        golden["sandbox"] = golden_env.to_dict()
    return golden


def save_golden(project: str, name: str, golden: dict) -> Path:
    """Write a golden into the project file (merge into existing goldens).

    The read-modify-write runs under an exclusive lock (no lost updates between
    concurrent captures); the file is replaced atomically after an fsync."""
    p = golden_path(project)
    Golden.from_dict(golden)  # refuse to persist a malformed golden
    p.parent.mkdir(parents=True, exist_ok=True)
    with locked(p):
        data: dict[str, Any] = {"schema": GOLDEN_SCHEMA, "goldens": load_goldens(project)}
        previous = (data["goldens"].get(name) or {}).get("baseline_run", "")
        data["goldens"][name] = golden
        write_atomic(
            p,
            json.dumps(data, indent=2, ensure_ascii=False) + "\n",
            mode=0o600,
            fsync=True,
        )
        # Mark inside the lock so concurrent captures cannot leave the marks out of order.
        new_run = golden.get("baseline_run", "")
        if previous and previous != new_run:
            unmark_baseline(project, previous, name)  # a re-capture must not leave two runs marked
        mark_baseline(project, new_run, name)
    return p


def current_mark(project: str, run_id: str) -> str:
    """The golden name a run currently carries in the run store (``""`` if unmarked/unknown)."""
    from .runstore import STORE  # local: keep golden importable without the store

    record = STORE.get_record(run_id, project)
    return str((record or {}).get("golden") or "")


def _set_mark(project: str, run_id: str, name: str, *, only_if: str | None = None) -> bool:
    """Write ``golden = name`` on a run (best-effort, see :func:`mark_baseline`).

    ``only_if`` restricts the write to runs whose current mark equals it. A missing run
    (:class:`PreconditionError`) is expected (CI) and skipped quietly; any other store
    failure is logged at warning level. Returns ``True`` if the mark was written."""
    try:
        from .runstore import STORE, PreconditionError  # local: keep golden importable without the store

        try:
            if only_if is not None:
                record = STORE.get_record(run_id, project)
                if record is None or record.get("golden") != only_if:
                    return False
            STORE.update_fields(project, run_id, {"golden": name})
        except PreconditionError:
            log.debug("golden mark on run %s/%s skipped: run not in store", project, run_id)
            return False
        return True
    except Exception:  # noqa: BLE001 - best-effort by design: the sidecar file is the source of truth
        log.warning("golden mark %r on run %s/%s failed", name, project, run_id, exc_info=True)
        return False


def mark_baseline(project: str, run_id: str, name: str) -> bool:
    """Mark the baseline run in the run store as the golden ``name`` (ADR 0068).

    Best-effort: the committed sidecar file is the source of truth, so a missing
    run (e.g. CI, where the runs dir is empty) or a store error only skips the
    mark and never breaks the capture. Returns ``True`` if the mark was written."""
    if not run_id:
        return False
    return _set_mark(project, run_id, name)


def unmark_baseline(project: str, run_id: str, name: str) -> bool:
    """Clear the golden mark ``name`` from a run that stops being the baseline (best-effort).

    Only a mark equal to ``name`` is cleared, so a run that is the baseline of another golden
    keeps that mark. Returns ``True`` if a mark was removed."""
    return _set_mark(project, run_id, "", only_if=name)


def golden_for_run(run_id: str) -> tuple[str, str] | None:
    """Resolve a run's golden mark: ``(project, golden_name)`` or ``None``.

    For ``fabrikant eval --golden <run-id>``: reads the run record (any project) and
    returns the project plus the golden name it is the baseline of. ``None`` if
    the run is unknown or not marked as a golden."""
    from .runstore import STORE  # local: keep golden importable without the store

    record = STORE.get_record(run_id, None)
    if record is None:
        return None
    name, project = record.get("golden", ""), record.get("project", "")
    if not name or not project:  # no mark, or no project to resolve the sidecar file from
        return None
    return project, name


def _is_vacuous_duration(baseline_duration: float | None, actual_duration: float | None) -> bool:
    """Whether ``actual_duration`` is far below the baseline's meaningful duration."""
    if baseline_duration is None or baseline_duration < VACUOUS_DURATION_MIN_S:
        return False
    if actual_duration is None:
        return False
    return actual_duration < baseline_duration * VACUOUS_DURATION_RATIO


def _step_diffs(index: int, exp: StepOutcome, actual: dict, baseline_step: Any) -> list[str]:
    """Differences of one matched step: name, stable fields and vacuous duration."""
    diffs: list[str] = []
    if exp.name != actual.get("name", ""):
        diffs.append(f"step {index}: expected name {exp.name!r}, eval yields {actual.get('name', '')!r}")
    for field in _STEP_FIELDS:
        expected, value = getattr(exp, field), actual.get(field, "")
        if expected != (value or ""):
            diffs.append(f"step {index} {exp.name!r} {field}: expected {expected!r}, eval yields {value!r}")
    baseline_duration = _duration(baseline_step) if baseline_step is not None else None
    actual_duration = _duration(actual)
    if _is_vacuous_duration(baseline_duration, actual_duration):
        diffs.append(
            t(
                "golden.vacuous_step",
                index=index,
                name=exp.name,
                baseline=baseline_duration,
                actual=actual_duration,
                ratio=VACUOUS_DURATION_RATIO,
            )
        )
    return diffs


def compare_golden(golden: dict, record: dict, baseline: dict | None = None) -> list[str]:
    """Differences between golden baseline and eval run; ``[]`` = no regression.

    Steps are compared as ordered lists matched by index (like
    :func:`replay.diff_runs`; names may repeat). Any deviation on the stable
    surface counts as a regression: a different step count, a renamed/reordered
    step or a flipped review verdict forces a deliberate re-baseline (capture
    again). With the ``baseline`` run record, a re-executed step below
    :data:`VACUOUS_DURATION_RATIO` of its recorded baseline duration (at least
    :data:`VACUOUS_DURATION_MIN_S`) is flagged too. A malformed golden raises
    :class:`GoldenError`."""
    g = Golden.from_dict(golden)
    diffs: list[str] = []
    act_status = record.get("status", "")
    if g.status != act_status:
        diffs.append(f"status: expected {g.status!r}, eval yields {act_status!r}")
    act_steps = record.get("steps") or []
    base_steps = (baseline or {}).get("steps") or []
    if len(g.steps) != len(act_steps):
        diffs.append(f"step count: expected {len(g.steps)}, eval yields {len(act_steps)}")
    common = min(len(g.steps), len(act_steps))
    for i in range(common):
        diffs.extend(_step_diffs(i, g.steps[i], act_steps[i], base_steps[i] if i < len(base_steps) else None))
    for i in range(common, len(g.steps)):
        diffs.append(f"step {i} {g.steps[i].name!r}: in golden, missing in eval run")
    for i in range(common, len(act_steps)):
        diffs.append(f"step {i} {act_steps[i].get('name', '')!r}: in eval run, missing in golden")
    return diffs


def _timeout_lines(record: dict) -> list[str]:
    """Informational lines for timed-out eval steps with a recorded structured timeout reason (#1160)."""
    lines: list[str] = []
    for index, step in enumerate(record.get("steps") or []):
        if not isinstance(step, dict) or step.get("status") != StepStatus.TIMEOUT.value:
            continue
        reason = step.get("timeout_reason")
        if reason not in _TIMEOUT_REASONS:
            continue
        name = str(step.get("name", ""))
        lines.append(t("golden.timeout_step", index=index, name=name, reason=reason))
        if reason != "idle":
            continue
        progress = step.get("progress")
        raw = progress.get("running_nodeids") if isinstance(progress, dict) else None
        if not isinstance(raw, list):
            raw = progress.get("running_tests") if isinstance(progress, dict) else None
        nodeids = [nodeid for nodeid in raw if isinstance(nodeid, str)] if isinstance(raw, list) else []
        if nodeids:
            lines.append(t("golden.timeout_running_tests", tests=", ".join(nodeids)))
    return lines


def environment_changes(baseline: dict, record: dict) -> list[str]:
    """Environment changes between a baseline run and its eval run, separate from outcome regressions (#415).

    Compares the resolved ``sandbox_image`` references recorded on both runs. A missing reference (old
    record or sandbox off) is unknown and produces no signal; a differing pair is reported as an
    environment change so a comparison across images is never presented as like-for-like."""
    base_image = _str_field(baseline.get("sandbox_image"))
    eval_image = _str_field(record.get("sandbox_image"))
    if base_image and eval_image and base_image != eval_image:
        return [t("golden.sandbox_image_changed", baseline=base_image, current=eval_image)]
    return []


def _str_field(value: Any) -> str:
    """A string record field, otherwise empty (defensive at the record boundary)."""
    return value.strip() if isinstance(value, str) else ""


def eval_report(golden: dict, baseline: dict, record: dict, diffs: list[str]) -> str:
    """Human-readable eval report: baseline vs. eval spec hash, status, environment changes, diffs.

    Timed-out eval steps with a recorded ``timeout_reason`` (and, for ``idle``, the still-running
    test nodeids from ``progress``) are listed as information only (#1160); they do not change
    the comparison or its pass/fail result. A differing recorded sandbox image is listed as a
    separate ENVIRONMENT CHANGE signal, not mixed into the regression diffs."""
    gspec = str(golden.get("spec_hash", ""))[:12]
    espec = str(record.get("spec_hash", ""))[:12]
    lines = [
        f"golden {golden.get('loop')!r}: baseline {golden.get('baseline_run')} (spec {gspec}) "
        f"→ eval {record.get('id')} (spec {espec})",
        f"  status: baseline {baseline.get('status', '?')} → eval {record.get('status', '?')}",
    ]
    lines.extend(f"  {line}" for line in _timeout_lines(record))
    if (
        sandbox.SandboxEnvironment.from_dict(golden.get("sandbox")) is None
        or sandbox.SandboxEnvironment.from_dict(baseline.get("sandbox")) is None
    ):
        lines.append(f"  {t('golden.environment_unchecked')}")
    changes = environment_changes(baseline, record)
    if changes:
        lines.append("  ENVIRONMENT CHANGE:")
        lines.extend(f"    - {change}" for change in changes)
    if diffs:
        lines.append("  REGRESSION:")
        lines.extend(f"    - {d}" for d in diffs)
    else:
        lines.append("  no regression — stable outcomes identical ✔")
    return "\n".join(lines)


def _current_environment(spec: dict | None = None, loop: dict | None = None) -> sandbox.SandboxEnvironment | None:
    """This process's effective sandbox environment for ``spec``/``loop``, or ``None`` when unknown."""
    if spec is None:
        return sandbox.SandboxEnvironment.current()
    return sandbox.SandboxEnvironment.for_loop_or_none(spec, loop)


def check_environment(
    recorded: Any,
    *,
    baseline: dict | None = None,
    name: str = "",
    spec: dict | None = None,
    loop: dict | None = None,
    allow_unknown_environment: bool = False,
) -> bool:
    """Check a golden's recorded sandbox config against this process's effective config.

    The current config is resolved for the loop's effective images (spec ``sandbox.image`` and per-step
    ``image:``). With the baseline run record, its recorded sandbox must be known too. Raises
    :class:`GoldenError` on a mismatch (never compare a host execution with a sandboxed baseline) or
    when the baseline configuration is unknown, unless ``allow_unknown_environment`` explicitly allows
    running with a warning. Returns whether the environment was checked."""
    golden_env = sandbox.SandboxEnvironment.from_dict(recorded)
    baseline_env = (
        sandbox.SandboxEnvironment.from_dict((baseline or {}).get("sandbox")) if baseline is not None else None
    )
    current = _current_environment(spec, loop)
    if current is not None:
        if golden_env is not None and not golden_env.matches(current):
            raise GoldenError(
                t(
                    "golden.sandbox_mismatch",
                    baseline=golden_env.describe(),
                    current=current.describe(),
                )
            )
        if baseline_env is not None and not baseline_env.matches(current):
            raise GoldenError(
                t(
                    "golden.sandbox_mismatch",
                    baseline=baseline_env.describe(),
                    current=current.describe(),
                )
            )
    if current is None or golden_env is None or (baseline is not None and baseline_env is None):
        if not allow_unknown_environment:
            raise GoldenError(t("golden.sandbox_unknown_refused", name=name or "?"))
        log.warning(t("golden.sandbox_unknown", name=name or "?"))
        return False
    return True


def run_eval(
    project: str,
    loop: str,
    name: str | None = None,
    *,
    actor: str | None = None,
    held_scope: str | None = None,
    claim_held: bool = False,
    allow_unknown_environment: bool = False,
) -> tuple[dict, dict, dict, list[str]]:
    """Load a golden, re-run the loop with baseline inputs (trigger ``eval``), compare.

    Returns ``(golden, baseline_record, eval_record, diffs)``; ``diffs == []`` →
    no regression. The eval run is linked to the baseline run via ``replay_of``
    (ADR 0061) and thus fully traceable. The loop really re-executes -- all
    steps including their side effects (like replay)."""
    name = name or loop
    golden = get_golden(project, name)
    if golden.get("loop") != loop:
        raise GoldenError(f"golden '{name}' belongs to loop {golden.get('loop')!r}, not {loop!r}")
    baseline = replay.get_run(golden["baseline_run"], project)
    if baseline is None:
        raise GoldenError(f"baseline run {golden['baseline_run']!r} not found (any more)")
    from .specs import load_projects  # local: keep golden importable without spec loading

    spec = load_projects().get(project)
    loop_def = (spec.get("loops") or {}).get(loop) if isinstance(spec, dict) else None
    check_environment(
        golden.get("sandbox"),
        baseline=baseline,
        name=name,
        spec=spec if isinstance(spec, dict) else None,
        loop=loop_def if isinstance(loop_def, dict) else None,
        allow_unknown_environment=allow_unknown_environment,
    )
    _, record = replay.replay_run(
        golden["baseline_run"],
        project=project,
        actor=actor,
        held_scope=held_scope,
        claim_held=claim_held,
        original=baseline,
        trigger=replay.TRIGGER_EVAL,
        allow_unknown_environment=allow_unknown_environment,
    )
    diffs = compare_golden(golden, record, baseline)
    for change in environment_changes(baseline, record):
        log.warning("eval %s: %s", record.get("id"), change)
    return golden, baseline, record, diffs
