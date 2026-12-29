"""Replay: deterministic re-execution of a finished run (ADR 0061, Issue #129).

`replay_run` re-executes a finished run with **pinned inputs** — the original
run variables and loop — against the *current* spec (a changed spec is not
blocked, it is reported as a `spec_hash` mismatch by `diff_runs`), and links
the new run to its original via the `replay_of` record field.
`diff_runs` renders a text diff report (status, steps, verdicts, spec hash).

A replay is *input-deterministic*: the same spec + vars + loop execute the same
steps in the same order with the same inputs. Steps run for real, so side effects
(PRs, comments, merges) happen again. Where outputs diverge (LLM/agent
steps, external state) is exactly what the diff report surfaces.
"""

from __future__ import annotations

import logging

from .context import note_origin_for_record
from .engine import run_loop
from .i18n import t
from .runmodel import TERMINAL_RUN_STATUSES
from .runs import get_run
from .sandbox import SandboxEnvironment
from .secrets import REDACTED
from .specs import load_projects

log = logging.getLogger("fabrikant.replay")

TRIGGER_REPLAY = "replay"  # manual replay
TRIGGER_EVAL = "eval"  # golden eval (Roadmap #130)

# Engine-derived context keys (see `engine._build_ctx`) that must NOT be replayed:
# they are re-derived for the new run (fresh workdir/run_id/branch/…) and would
# otherwise clobber them, because `initial_vars` are applied last in `_build_ctx`.
_DERIVED_KEYS = frozenset(
    {
        "project",
        "root",
        "spec_path",
        "workdir",
        "loop",
        "trigger",
        "note",
        "note_origin",
        "run_id",
        "fabrikant_home",
        "fabrikant_scripts",
        "fabrikant_python",
        "branch",
        "head",
    }
)


class ReplayError(Exception):
    """A replay is impossible (unknown run, non-terminal status, missing spec)."""


class ReplayEnvironmentError(ReplayError):
    """A replay was refused because the sandbox environment differs or is unknown."""


def _pinned_vars(record: dict, spec: dict) -> dict:
    """Pinned input vars for a replay: the original run's `vars` minus the
    engine-derived keys (workdir, run_id, branch, …) and the spec's `env` keys
    (re-derived from the current spec). What remains are the trigger variables
    and any values the original run's steps emitted into the context.

    Run records are stored with secrets masked (`observability.redact_run_record` replaces
    them by `[REDACTED]`), so string values containing that marker are dropped:
    replaying the literal marker would feed garbage instead of the real value."""
    env_keys = set((spec.get("env") or {}).keys())
    return {
        k: v
        for k, v in (record.get("vars") or {}).items()
        if k not in _DERIVED_KEYS and k not in env_keys and not (isinstance(v, str) and REDACTED in v)
    }


def _original_operator_note(record: dict) -> str:
    """The original run's operator note (what reached its prompts), not the display ``note`` label.

    New records persist it in ``vars['note']`` (including an explicit empty string); legacy records
    fall back to the record ``note``."""
    variables = record.get("vars")
    if isinstance(variables, dict) and "note" in variables:
        return str(variables["note"] or "")
    return str(record.get("note") or "")


def replay_run(
    run_id: str,
    project: str | None = None,
    actor: str | None = None,
    held_scope: str | None = None,
    claim_held: bool = False,
    original: dict | None = None,
    trigger: str = TRIGGER_REPLAY,
    allow_unknown_environment: bool = False,
) -> tuple[dict, dict]:
    """Re-execute a finished run with pinned inputs.

    Returns ``(original_record, replay_record)``. Raises :class:`ReplayError`
    if the run is unknown, not in a terminal status, or its project/spec is gone.
    A spec-hash mismatch is *not* an error — it is reported by :func:`diff_runs`.
    Pass an already-loaded ``original`` record to skip the run lookup.

    ``trigger`` labels the re-run (:data:`TRIGGER_REPLAY` = manual replay,
    :data:`TRIGGER_EVAL` = golden eval, Roadmap #130) — it lands in the run record and the note but,
    like replay, is purely informational (no reconcile trigger). Unknown recorded sandbox
    configurations are refused unless ``allow_unknown_environment`` explicitly allows a warning.
    """
    orig = original if original is not None else get_run(run_id, project)
    if orig is None:
        raise ReplayError(f"Run {run_id} not found")
    status = orig.get("status")
    if status not in TERMINAL_RUN_STATUSES:
        raise ReplayError(f"Run {run_id} is '{status}', not terminal — replay only works on finished runs")
    proj = orig["project"]
    loop = orig["loop"]
    spec = load_projects().get(proj)
    if not spec or spec.get("_error"):
        raise ReplayError(f"Project '{proj}' (spec for run {run_id}) is not loadable")
    loop_def = (spec.get("loops") or {}).get(loop)
    if loop_def is None:
        raise ReplayError(f"Loop '{loop}' of run {run_id} no longer exists in the spec")
    _check_environment(
        orig,
        run_id,
        spec=spec,
        loop=loop_def,
        allow_unknown_environment=allow_unknown_environment,
    )

    rec = run_loop(
        proj,
        loop,
        trigger=trigger,
        note=f"{trigger} of {run_id}",
        operator_note=_original_operator_note(orig),
        note_origin=note_origin_for_record(orig),
        initial_vars=_pinned_vars(orig, spec) or None,
        actor=actor,
        held_scope=held_scope,
        claim_held=claim_held,
        claim=True,
        replay_of=run_id,
    )
    return orig, rec


def _check_environment(
    original: dict,
    run_id: str,
    *,
    spec: dict | None = None,
    loop: dict | None = None,
    allow_unknown_environment: bool = False,
) -> None:
    """Refuse a replay whose original run's recorded sandbox config differs from this process.

    The current configuration is resolved for the loop's effective images (spec ``sandbox.image`` and per-step
    ``image:``). Runs recorded before the configuration was stored are refused too; passing
    ``allow_unknown_environment`` runs anyway with a warning."""
    recorded = SandboxEnvironment.from_dict(original.get("sandbox"))
    current = SandboxEnvironment.for_loop_or_none(spec, loop)
    if recorded is None or current is None:
        if not allow_unknown_environment:
            raise ReplayEnvironmentError(t("replay.sandbox_unknown_refused", run_id=run_id))
        log.warning(t("replay.sandbox_unknown", run_id=run_id))
        return
    if not recorded.matches(current):
        raise ReplayEnvironmentError(
            t("replay.sandbox_mismatch", run_id=run_id, baseline=recorded.describe(), current=current.describe())
        )


def _step_label(step: dict) -> str:
    return f"{step['name']} [{step['type']}] {step['status']}"


def diff_runs(original: dict, replay: dict) -> str:
    """Text diff report of original vs. replay: spec hash, status, per-step
    status/verdict comparison (matched by index — step order is pinned by the spec).
    Summary differences are shown but do not mark a step as different, since translated
    summaries depend on FABRIKANT_LANG."""
    lines: list[str] = []
    lines.append(f"replay diff: {original.get('id', '?')} → {replay.get('id', '?')}")

    oh, rh = original.get("spec_hash", ""), replay.get("spec_hash", "")
    lines.append(
        f"spec_hash: {oh or '?'} {'==' if oh == rh else '!='} {rh or '?'}  ({'match' if oh == rh else 'MISMATCH'})"
    )

    os_, rs = original.get("status"), replay.get("status")
    lines.append(f"status: {os_} {'==' if os_ == rs else '!='} {rs}")
    if original.get("failure_kind"):
        lines.append(f"failure_kind (original): {original['failure_kind']}")
    if replay.get("failure_kind"):
        lines.append(f"failure_kind (replay): {replay['failure_kind']}")

    osteps = original.get("steps") or []
    rsteps = replay.get("steps") or []
    for i in range(max(len(osteps), len(rsteps))):
        o = osteps[i] if i < len(osteps) else None
        r = rsteps[i] if i < len(rsteps) else None
        if o is None:
            lines.append(f"step {i}: <missing in original>  {_step_label(r)}" if r else f"step {i}: <missing>")
            continue
        if r is None:
            lines.append(f"step {i}: {_step_label(o)}  <missing in replay>")
            continue
        same = o.get("status") == r.get("status") and o.get("verdict", "") == r.get("verdict", "")
        lines.append(
            f"step {i} {o['name']} [{o['type']}]: {o.get('status')} {'==' if same else '!='} {r.get('status')}"
        )
        if o.get("summary", "") != r.get("summary", ""):
            lines.append(f"    summary: {o.get('summary', '')!r} != {r.get('summary', '')!r}")
        if o.get("verdict", "") != r.get("verdict", ""):
            lines.append(f"    verdict: {o.get('verdict', '')!r} != {r.get('verdict', '')!r}")
    return "\n".join(lines)
