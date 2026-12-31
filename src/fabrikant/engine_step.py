"""Step execution and step-record handling for the run engine (extracted from ``engine``).

Dispatching steps (built-in and plugin handlers), recording pass/fail/timeout/cancel/error
outcomes, extra execution records, gate-fix rounds and cancellation checks. Engine-level
collaborators are resolved lazily through :mod:`fabrikant.engine`, so patching them there
reaches the moved code. Names this module imports itself (``classify_exception``,
``_substitute``, ``_redact``, …) are not forwarded: patch them here.
"""

from __future__ import annotations

import contextlib
import subprocess
import time
import traceback
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from . import cancellation, connections, sandbox
from .context import _substitute
from .engine_setup import _Run
from .excerpt import cap_output, failure_excerpt
from .failures import Failure, FailureKind, classify_exception, failed, from_result, parse_kind
from .i18n import t as _t
from .observability import Level
from .runmodel import StepStatus
from .runstore import RunStoreError
from .secrets import _redact
from .step_progress import CURRENT_STEP_CTX
from .step_resources import StepResources, StepUsage, collect_usage, current_usage
from .steprecords import (
    EXTRA_RECORDS_KEY,
    LIVE_EXTRAS_CTX,
    RUNNING_STEP_CTX,
    ExtraRecord,
    RunningStep,
    clear_failure_fields,
)
from .steps import gate_fix
from .steps import registry as step_registry

# Fields of a step result that are copied into the step's run-record entry (tracing building
# blocks, e.g. LLM usage for cost exporters). The run store must accept every one of them.
STEP_RESULT_FIELDS = ("usage", "verify", "review", "verdict")
_BASE_RECORD_KEY = "_base_record"  # step result: fields of the step's own (first) sub-execution record
_CONNECTION_KEY = "_connection"  # agent step result: name of the connection the session ran on ("" = none)
_BASE_RECORD_FIELDS = ("summary", "output", "duration_s", "usage")
_EXISTING_EXTRAS_CTX = "_step_existing_extras"  # engine-internal ctx: stored extra records before this invocation

# record["status"] on gate abort, per step outcome
_ABORT_STATUS = {"fail": "fail", "timeout": "fail", "error": "error"}
# Step status for steps behind a `done` step (run ended successfully early).
STEP_SKIPPED = StepStatus.SKIPPED.value
# Step results that make a run `fail` when the step had `gate: false` (skipped steps behind `done` do not).
_FAILED_STEP_STATUSES = frozenset({StepStatus.FAIL, StepStatus.TIMEOUT, StepStatus.ERROR})
# Frames kept for a step exception: enough to reach the step handler through the dispatch helpers.
_TRACEBACK_LIMIT = 7


def _eng() -> Any:
    """The engine module, resolved lazily (it imports this module; tests patch ``engine.*``)."""
    from . import engine

    return engine


def _persist_steps(rn: _Run) -> None:
    """Best-effort store update of the current step records (live progress in the overview)."""
    with contextlib.suppress(RunStoreError):
        _eng().STORE.update_fields(rn.project, rn.run_id, {"steps": rn.record["steps"]})


def _log_extra_start(rn: _Run, extra: ExtraRecord) -> None:
    """Emit and log the start of one extra visible execution."""
    rn.emit(f"▶ {extra.name} [{extra.type}]")
    rn.log.event("step_start", step_name=extra.name, step_type=extra.type)


def _log_extra_done(rn: _Run, extra: ExtraRecord) -> None:
    """Emit and log the end of one extra visible execution."""
    rn.emit(f"{'✔' if extra.status == 'pass' else '✖'} {extra.name} ({extra.duration_s}s) {extra.summary}")
    data = {"usage": extra.usage} if extra.usage else {}
    rn.log.event(
        "step_done",
        step_name=extra.name,
        step_type=extra.type,
        status=extra.status,
        duration_s=extra.duration_s,
        **data,
    )


def _log_extra_aborted(rn: _Run, name: str, step_type: str) -> None:
    """End an extra visible execution whose record was dropped, so neither log keeps it open."""
    rn.emit(_t("engine.extra_aborted", name=name), Level.WARNING)
    rn.log.event("step_done", step_name=name, step_type=step_type, status=StepStatus.ERROR.value)


def _log_extra_record(rn: _Run, extra: ExtraRecord) -> None:
    """Emit and log one extra visible execution as its own step block in the run trace."""
    _log_extra_start(rn, extra)
    _log_extra_done(rn, extra)


class _LiveExtras:
    """Publishes a step's extra records while it runs: syncs the record, logs transitions once, persists."""

    def __init__(self, rn: _Run, step_record: dict) -> None:
        self.rn = rn
        self.step_record = step_record
        self.existing = list(step_record.get(EXTRA_RECORDS_KEY) or [])
        self._started: set[tuple[str, str]] = set()
        self._done: set[tuple[str, str]] = set()

    @staticmethod
    def _key(extra: ExtraRecord) -> tuple[str, str]:
        return (extra.name, extra.type)

    def _start(self, extra: ExtraRecord) -> None:
        key = self._key(extra)
        if key in self._started:
            return
        self._started.add(key)
        _log_extra_start(self.rn, extra)

    def _finish(self, extra: ExtraRecord) -> None:
        key = self._key(extra)
        if key in self._done:
            return
        self._done.add(key)
        _log_extra_done(self.rn, extra)

    def publish(self, extras: list[ExtraRecord]) -> None:
        """Sync ``extras`` into the step record after stored ones, log transitions and persist.

        A record that was running and is missing now was dropped by its step: its end is logged."""
        self.step_record[EXTRA_RECORDS_KEY] = [*self.existing, *(extra.to_dict() for extra in extras)]
        for name, step_type in self._started - self._done - {self._key(extra) for extra in extras}:
            self._started.discard((name, step_type))
            _log_extra_aborted(self.rn, name, step_type)
        for extra in extras:
            self._start(extra)
            if extra.status != StepStatus.RUNNING.value:
                self._finish(extra)
        _persist_steps(self.rn)

    def log(self, extra: ExtraRecord) -> None:
        """Log a returned extra record once, without repeating transitions already published live."""
        self._start(extra)
        if extra.status != StepStatus.RUNNING.value:
            self._finish(extra)


def _upsert_extra(step_record: dict, extra: ExtraRecord, *, existing: int = 0) -> None:
    """Store ``extra`` by name/type among this invocation's records (``existing`` stored records stay).

    Searches from the end so a live-published slot of this invocation is replaced, and skips the first
    ``existing`` records so a record stored before a pause is never overwritten or duplicated."""
    records = step_record.setdefault(EXTRA_RECORDS_KEY, [])
    data = extra.to_dict()
    for i in range(len(records) - 1, existing - 1, -1):
        item = records[i]
        if isinstance(item, Mapping) and item.get("name") == extra.name and item.get("type") == extra.type:
            records[i] = data
            return
    records.append(data)


def _apply_extra_records(step_record: dict, res: dict, *, existing: int = 0) -> list[ExtraRecord]:
    """Move a step result's declared extra records into ``step_record`` (upsert by name/type).

    Generic ADR 0097 mechanism: the handler returns records in execution order under ``extra_records``;
    the engine upserts them (among records after the ``existing`` stored ones) so live-published records
    are replaced rather than duplicated, while stored records of an earlier invocation (e.g. after a
    resume) stay. Logging is deferred to :func:`_log_extra_records` (or routed through the live
    publisher) after the base record's block."""
    raw = res.pop(EXTRA_RECORDS_KEY, None)
    records: list[ExtraRecord] = []
    if not isinstance(raw, list):
        return records
    for item in raw:
        if isinstance(item, Mapping):
            extra = ExtraRecord.from_dict(item)
            _upsert_extra(step_record, extra, existing=existing)
            records.append(extra)
    return records


def _log_extra_records(rn: _Run, records: list[ExtraRecord]) -> None:
    live = rn.ctx.get(LIVE_EXTRAS_CTX)
    for extra in records:
        if live is not None:
            live.log(extra)
        else:
            _eng()._log_extra_record(rn, extra)


def _stored_base_record(step_record: dict, reused_waiting: bool) -> dict | None:
    """The own-record fields captured before a pause (None for a fresh/gate-placeholder record)."""
    if not reused_waiting or not any(key in step_record for key in _BASE_RECORD_FIELDS):
        return None
    return {key: step_record[key] for key in _BASE_RECORD_FIELDS if key in step_record}


def _apply_base_record(step_record: dict, res: dict, *, stored_base: dict | None = None) -> None:
    """Apply a handler's first-execution fields to its own record (kept as stored on resume)."""
    base = res.pop(_BASE_RECORD_KEY, None)
    if stored_base is not None:
        for key in _BASE_RECORD_FIELDS:
            step_record.pop(key, None)
        step_record.update(stored_base)
        return
    if not isinstance(base, dict):
        return
    for key in _BASE_RECORD_FIELDS:
        if key not in base:
            continue
        if key == "usage" and base[key] is None:
            step_record.pop(key, None)
        else:
            step_record[key] = base[key]


def _dispatch_step_with_extras(rn: _Run, eff: dict, step_record: dict) -> dict:
    """Dispatch a step with its stored extra record kinds visible (for numbering after a resume) and with
    :class:`RunningStep`, for a step whose output must be stored while it runs."""

    def save_output(output: str) -> None:
        step_record["output"] = output
        _eng().STORE.update_fields(rn.project, rn.run_id, {"steps": rn.record["steps"]})

    rn.ctx[_EXISTING_EXTRAS_CTX] = list(step_record.get(EXTRA_RECORDS_KEY) or [])
    rn.ctx[RUNNING_STEP_CTX] = RunningStep.last_of(rn.record["steps"], save_output)
    rn.ctx[CURRENT_STEP_CTX] = str(step_record.get("name") or "")
    rn.ctx[LIVE_EXTRAS_CTX] = _LiveExtras(rn, step_record)
    try:
        return _eng()._dispatch_step(rn.ctx, eff, rn.emit)
    finally:
        rn.ctx.pop(_EXISTING_EXTRAS_CTX, None)
        rn.ctx.pop(RUNNING_STEP_CTX, None)
        rn.ctx.pop(CURRENT_STEP_CTX, None)


def _step_event_result(res: dict, stored_base: dict | None, dur: float) -> tuple[dict, float]:
    """The base ``step_done`` event shows the own (first) execution's usage/duration, not later extras'."""
    base = stored_base if stored_base is not None else res.get(_BASE_RECORD_KEY)
    if not isinstance(base, dict):
        return res, dur
    event_res = dict(res)
    if "usage" in base:
        if base["usage"] is None:
            event_res.pop("usage", None)
        else:
            event_res["usage"] = base["usage"]
    if isinstance(base.get("duration_s"), (int, float)):
        dur = base["duration_s"]
    return event_res, dur


def _set_step_record(record: dict, i: int, new: dict, *, offset: int = 0) -> dict:
    """Set the step record at position i-1 plus ``offset`` (replace or append)."""
    slot = i - 1 + offset
    if slot < len(record["steps"]):
        record["steps"][slot] = new
    else:
        record["steps"].append(new)
    return new


def _step_pass(rn: _Run, step: dict, step_record: dict, i: int, res: dict, dur: float) -> None:
    """Record a successful step in the record/log."""
    sname = step_record["name"]
    step_record.update(status="pass", duration_s=dur, summary=res.get("summary", ""))
    # Builder tracking for review steps (cross-model check, pr_review fix rounds):
    # the last agent model + backend + its output as review target.
    if step["type"] == "agent":
        usage = res.get("usage") or {}
        if usage.get("provider"):
            # One unit: a step without a provider (legacy `cmd`, skipped) leaves the earlier builder as it is. The
            # connection is only its name, never the secret; empty variant = model default.
            rn.ctx.update(
                {
                    "last_agent_backend": usage["provider"],
                    "last_agent_model": usage.get("model") or "",
                    "last_agent_variant": str(step.get("variant") or "").strip(),
                    connections.BUILDER_CONNECTION_VAR: res.get(_CONNECTION_KEY) or "",
                }
            )
        rn.ctx["last_agent_output"] = res.get("output", "")
    extra = {"usage": res["usage"]} if "usage" in res else {}
    rn.log.event("step_done", step_name=sname, step_type=step["type"], status="pass", duration_s=dur, **extra)
    rn.log.checkpoint(i - 1, sname, "pass", duration_s=dur, **extra)


def _step_fail(rn: _Run, step: dict, step_record: dict, res: dict, dur: float) -> None:
    """Record a failed step (ok=False) in the record/log.

    A failed result that reports the step as ``timeout`` (e.g. an agent session that hit its timeout)
    keeps that status instead of being flattened to ``fail`` (ADR 0075, ADR 0101)."""
    sname = step_record["name"]
    status = StepStatus.TIMEOUT.value if res.get("status") == StepStatus.TIMEOUT.value else StepStatus.FAIL.value
    step_record.update(status=status, duration_s=dur, summary=res.get("summary", ""), output=res.get("output", ""))
    step_record.update(from_result(res).fields())
    extra = {"usage": res["usage"]} if "usage" in res else {}  # Usage also on failure (cost/debugging)
    rn.log.event("step_done", step_name=sname, step_type=step["type"], status=status, duration_s=dur, **extra)
    rn.emit(f"✖ {sname} failed (exit {res.get('exit_code', '?')}) — {res.get('summary', '')}", Level.WARNING)
    out = (res.get("output") or "").strip()
    if out:
        # Failure-aware excerpt into the log (markers + tail, cuts are stated): a plain tail showed only
        # package lists instead of the cause for test steps. The full output is in the record.
        rn.emit("  " + "\n  ".join(failure_excerpt(out).render().splitlines()))


def timeout_reason_of(exc: subprocess.TimeoutExpired) -> str:
    """``deadline`` for the normal timeout, ``idle`` for the ``stale_after`` rule (#675)."""
    reason = getattr(exc, "timeout_reason", "deadline")
    return reason if reason in ("deadline", "idle") else "deadline"


def _timeout_failure_result(step: dict, sname: str, exc: subprocess.TimeoutExpired, ctx: Mapping[str, object]) -> dict:
    """Failed step result of a step that hit its ``timeout`` (ADR 0101, proposed).

    The class is the step's declared ``failure_kind`` (``unknown`` when none is declared, ADR 0035) —
    a timeout does not invent a class of its own. The output read before the kill and the executed
    command go with it, redacted like a normal shell failure's output and command: a gate-fix round
    (ADR 0097) needs both for its prompt."""
    reason = timeout_reason_of(exc)
    sample = getattr(exc, "progress_sample", None) or {}
    if reason == "idle":
        running = sample.get("running_nodeids") or []
        if running:
            summary = _t(
                "engine.step_idle_timeout_tests",
                sname=sname,
                stale_after=step.get("stale_after", "?"),
                tests=", ".join(str(n) for n in running),
            )
        else:
            summary = _t(
                "engine.step_idle_timeout",
                sname=sname,
                stale_after=step.get("stale_after", "?"),
            )
    else:
        summary = _t("engine.step_timeout", sname=sname, timeout=step.get("timeout", "?"))
    eng = _eng()
    partial = eng._as_text(exc.output).rstrip()
    stderr = eng._as_text(exc.stderr).strip()
    if stderr:
        partial += ("\n" if partial else "") + "[stderr]\n" + eng._as_text(exc.stderr).rstrip()
    extra: dict[str, Any] = {"timeout_reason": reason}
    if sample:
        extra["progress"] = dict(sample)
    return eng.failed(
        summary,
        parse_kind(step.get("failure_kind")),
        status="timeout",
        output=cap_output(_redact(partial)),
        command=_redact(eng._executed_cmd(exc, step, ctx)),
        **extra,
    )


def _executed_cmd(exc: subprocess.TimeoutExpired, step: dict, ctx: Mapping[str, object]) -> str:
    """The command a timed-out step actually executed (gate-fix prompt, ADR 0097).

    The host runtime runs the command as `sh -c <cmd>`, so the exception's argv carries the executed
    command (script rewrites included). Any other runtime runs a container client whose argv holds
    env values, never the shell command — there the substituted template stands in, like the command
    of a normal shell failure."""
    argv = exc.cmd
    if isinstance(argv, (list, tuple)) and len(argv) >= 3 and tuple(argv[:2]) == ("sh", "-c"):
        return str(argv[2])
    return _substitute(str(step.get("cmd") or ""), ctx)


def _as_text(value: object) -> str:
    """``TimeoutExpired`` output arrives as bytes from ``communicate``; everything else as text."""
    if isinstance(value, bytes):
        return value.decode(errors="replace")
    return str(value or "")


def _step_canceled(
    rn: _Run, sname: str, step_type: str, step_record: dict, exc: cancellation.RunCanceled, t0: float
) -> str:
    """Book a step canceled mid-execution (ADR 0098): the partial output at the cancel point
    (ADR 0081) stays in the record and the run log. Returns the ``canceled`` outcome — the run
    ends canceled, never retried."""
    partial = (exc.output or "").rstrip()
    if exc.stderr and exc.stderr.strip():
        partial += ("\n" if partial else "") + "[stderr]\n" + exc.stderr.rstrip()
    step_record.update(status="canceled", duration_s=round(time.time() - t0, 2))
    # A cancel is no failure (ADR 0098): a step canceled after a recorded failure (gate-fix round,
    # timeout) must not keep its class — the store allows `failure_kind` only on fail/timeout/error.
    clear_failure_fields(step_record)
    if partial:
        step_record["output"] = cap_output(partial)
        rn.emit("  " + "\n  ".join(partial.splitlines()[-20:]))
    rn.log.event("step_done", step_name=sname, step_type=step_type, status="canceled")
    rn.emit(_t("engine.step_canceled", sname=sname))
    return "canceled"


def _prepare_step_record(rn: _Run, step: dict, i: int, sname: str) -> tuple[dict, dict | None]:
    """Reuse the waiting placeholder on resume, or append a fresh record; capture pre-pause base fields."""
    record = rn.record
    # On resume: reuse the waiting placeholder, do not duplicate. Name/type
    # from the current spec — it may have changed during the pause (PR #302).
    slot = i - 1 + rn.step_offset
    reused_waiting = slot < len(record["steps"]) and record["steps"][slot].get("status") == "waiting"
    if reused_waiting:
        step_record = record["steps"][slot]
    else:
        step_record = {}
        record["steps"].append(step_record)
    stored_base = _eng()._stored_base_record(step_record, reused_waiting)
    step_record.update(name=sname, type=step["type"], status="running")
    return step_record, stored_base


def _dispatch_and_collect(rn: _Run, eff: dict, step_record: dict) -> tuple[dict, list[ExtraRecord]]:
    """Dispatch once, apply its extra records and track its agent session."""
    res = _eng()._dispatch_step_with_extras(rn, eff, step_record)
    live = rn.ctx.get(LIVE_EXTRAS_CTX)
    existing = len(live.existing) if live is not None else 0
    extra_records = _eng()._apply_extra_records(step_record, res, existing=existing)
    _track_agent_session(rn, res)
    return res, extra_records


def _track_agent_session(rn: _Run, res: dict) -> None:
    agent_session = res.get("agent_session")
    if agent_session and str(agent_session) not in rn.agent_sessions:
        rn.agent_sessions.append(str(agent_session))


def _maybe_wait_for_approval(
    rn: _Run,
    eff: dict,
    step_record: dict,
    sname: str,
    res: dict,
    extra_records: list[ExtraRecord],
    i: int,
    stored_base: dict | None,
    t0: float,
    dur: float,
) -> tuple[str | None, dict, list[ExtraRecord], float]:
    """Handle a runtime ``needs_approval`` result (ADR 0010); reuses a prior gate decision if present."""
    if not res.get("needs_approval"):
        return None, res, extra_records, dur
    eng = _eng()
    approval = eng._approval_context(rn.spec, rn.trigger, reason="gate", step=eff, run_ctx=rn.ctx)
    approval = approval.merged(res.get("approval"))
    approval = eng._resolve_gate_head(rn, approval)
    if (reused := eng._reused_gate_approval(rn, approval, step_index=i, when=None)) is not None:
        eng._apply_reused_approval(rn, reused, approval)
        # The second dispatch has a publisher of its own, which would log the first one's records again.
        eng._log_extra_records(rn, extra_records)
        res, extra_records = _dispatch_and_collect(rn, eff, step_record)
        dur = round(time.time() - t0, 2)
    if res.get("needs_approval"):
        eng._apply_base_record(step_record, res, stored_base=stored_base)
        eng._log_extra_records(rn, extra_records)
        step_record.update(status="waiting")
        if (usage := current_usage()) is not None:  # the pause stores the record before the step ends
            _store_step_usage(step_record, usage)
        eng._pause_for_approval(rn, sname, approval, eng._approve_hint(rn, sname), step_index=i)
        return "waiting", res, extra_records, dur
    return None, res, extra_records, dur


def _finish_step_outcome(
    rn: _Run,
    step: dict,
    step_record: dict,
    i: int,
    res: dict,
    extra_records: list[ExtraRecord],
    stored_base: dict | None,
    dur: float,
) -> str:
    """Copy structured result fields, record pass/fail and return the step outcome."""
    eng = _eng()
    sname = step_record["name"]
    # Structured additional data from step results into the run record.
    for extra in STEP_RESULT_FIELDS:
        if extra in res:
            step_record[extra] = res[extra]
    ok = res.get("ok", True)
    event_res, event_dur = eng._step_event_result(res, stored_base, dur)
    if ok:
        eng._step_pass(rn, step, step_record, i, event_res, event_dur)
    else:
        eng._step_fail(rn, step, step_record, event_res, event_dur)
    eng._apply_base_record(step_record, res, stored_base=stored_base)
    eng._log_extra_records(rn, extra_records)
    if not ok and step.get("gate", True):
        return "fail"
    rn.emit(f"✔ {sname} ({dur}s) {res.get('summary', '')}")
    if not ok:
        return "fail"
    return "done" if res.get("done") else "pass"


def _handle_step_timeout(
    rn: _Run,
    step: dict,
    eff: dict,
    step_record: dict,
    sname: str,
    exc: subprocess.TimeoutExpired,
    t0: float,
) -> str:
    """Record a timeout and run any opted-in gate-fix rounds (ADR 0101 proposed, ADR 0097)."""
    eng = _eng()
    dur = round(time.time() - t0, 2)
    res = eng._timeout_failure_result(step, sname, exc, rn.ctx)
    reason = timeout_reason_of(exc)
    step_record.update(
        status="timeout",
        duration_s=dur,
        summary=res["summary"],
        output=res["output"],
        timeout_reason=reason,
        **Failure(parse_kind(step.get("failure_kind"))).fields(),
    )
    sample = getattr(exc, "progress_sample", None)
    if sample:
        step_record["progress"] = sample
    rn.log.event("step_done", step_name=sname, step_type=step["type"], status="timeout", duration_s=dur)
    rn.emit(res["summary"], Level.WARNING)
    # An `outcome` gate that opts into `fix_round` gets its fix rounds like any other outcome
    # failure (ADR 0097, ADR 0101 proposed); the record above stays the gate's own.
    try:
        fixed = eng._gate_fix_rounds(rn, eff, step_record, res, dur, recorded=True)
    except cancellation.RunCanceled as cancel_exc:
        # A cancel during the fix rounds (ADR 0098) must still end the run as `canceled`:
        # this call sits inside the timeout branch, the sibling `except` above cannot catch it.
        return eng._step_canceled(rn, sname, step["type"], step_record, cancel_exc, t0)
    return "timeout" if fixed is None else fixed


def _handle_step_error(rn: _Run, step: dict, step_record: dict, sname: str, e: Exception, t0: float) -> str:
    """Record an unexpected step exception as ``error`` and log it."""
    step_record.update(status="error", duration_s=round(time.time() - t0, 2), summary=str(e))
    step_record.update(classify_exception(e).fields())
    rn.log.event("step_done", step_name=sname, step_type=step["type"], status="error")
    rn.emit(_t("engine.error", sname=sname, e=e), Level.ERROR)
    # Traceback into the log: "Error: <msg>" alone does not say WHERE it hangs.
    rn.emit(traceback.format_exc(limit=_TRACEBACK_LIMIT), Level.ERROR)
    return "error"


def _execute_step(rn: _Run, step: dict, i: int) -> str:
    """Execute a step and update record/log/emit.

    Returns `pass|fail|timeout|error`, `waiting` if the step demanded
    approval at runtime (the run is then already paused, record persisted),
    or `done` if a successful step reports `done: True` (nothing left to
    do, e.g. `pr` without commits — the remaining steps are dropped)."""
    eng = _eng()
    sname = step.get("name", f"step-{i}")
    rn.emit(f"▶ {sname} [{step['type']}]")
    rn.log.event("step_start", step_name=sname, step_type=step["type"])
    step_record, stored_base = _prepare_step_record(rn, step, i, sname)
    _persist_steps(rn)
    with collect_usage(sname, StepResources.from_dict(step_record.get("resources"))) as usage:
        t0 = time.time()
        eff = step
        try:
            eff = eng.with_default_repo(rn.spec, step)
            eff = eng.effective_step(rn.spec, eff)
            res, extra_records = _dispatch_and_collect(rn, eff, step_record)
            dur = round(time.time() - t0, 2)
            waiting, res, extra_records, dur = _maybe_wait_for_approval(
                rn, eff, step_record, sname, res, extra_records, i, stored_base, t0, dur
            )
            if waiting is not None:
                return waiting
            if (fixed := eng._gate_fix_rounds(rn, eff, step_record, res, dur)) is not None:
                eng._log_extra_records(rn, extra_records)
                return fixed
            return _finish_step_outcome(rn, step, step_record, i, res, extra_records, stored_base, dur)
        except cancellation.RunCanceled as exc:
            return eng._step_canceled(rn, sname, step["type"], step_record, exc, t0)
        except subprocess.TimeoutExpired as exc:
            # A timed-out step keeps its declared failure_kind (ADR 0101, proposed); status stays `timeout`.
            return _handle_step_timeout(rn, step, eff, step_record, sname, exc, t0)
        except Exception as e:
            return _handle_step_error(rn, step, step_record, sname, e, t0)
        finally:
            _store_step_usage(step_record, usage)
            _persist_steps(rn)
            rn.ctx.pop(LIVE_EXTRAS_CTX, None)


def _store_step_usage(step_record: dict, usage: StepUsage) -> None:
    """Store the CPU/memory usage of the step's sandbox sessions (unknown stays omitted)."""
    if values := usage.total().to_dict():
        step_record["resources"] = values


def _skip_remaining(rn: _Run, loop: dict, done_i: int) -> None:
    """Write the steps after step done_i as `skipped` into the record (early run end)."""
    by = loop["steps"][done_i - 1].get("name", f"step-{done_i}")
    for j, step in enumerate(loop["steps"][done_i:], done_i + 1):
        name = step.get("name", f"step-{j}")
        _eng()._set_step_record(
            rn.record,
            j,
            {
                "name": name,
                "type": step["type"],
                "status": STEP_SKIPPED,
                "summary": _t("engine.skipped_ended_the_run", by=by),
            },
            offset=rn.step_offset,
        )
        rn.log.event("step_done", step_name=name, step_type=step["type"], status=STEP_SKIPPED)
    if done_i < len(loop["steps"]):
        rn.emit(_t("engine.nothing_left_to_do_step", by=by, v2=len(loop["steps"]) - done_i))


def _drop_running_fix_extras(rn: _Run, step_record: dict, existing: int) -> None:
    """Drop this invocation's aborted running extra placeholder(s) (cancel/timeout) and persist."""
    records = step_record.get(EXTRA_RECORDS_KEY)
    if not isinstance(records, list):
        return
    dropped = [
        item
        for item in records[existing:]
        if isinstance(item, Mapping) and item.get("status") == StepStatus.RUNNING.value
    ]
    if not dropped:
        return
    step_record[EXTRA_RECORDS_KEY] = [item for item in records if not any(item is gone for gone in dropped)]
    _persist_steps(rn)
    for item in dropped:
        _log_extra_aborted(rn, str(item.get("name") or ""), str(item.get("type") or ""))


def _start_fix_extra(rn: _Run, step_record: dict, name: str, step_type: str, existing: int = 0) -> None:
    extra = ExtraRecord(name=name, type=step_type, status=StepStatus.RUNNING.value, duration_s=0.0)
    _log_extra_start(rn, extra)
    _upsert_extra(step_record, extra, existing=existing)
    _persist_steps(rn)


def _record_fix_extra(rn: _Run, step_record: dict, extra: ExtraRecord, existing: int = 0) -> None:
    _upsert_extra(step_record, extra, existing=existing)
    _persist_steps(rn)
    _log_extra_done(rn, extra)


def _rerun_fix_gate(rn: _Run, gate_step: dict) -> dict:
    """Re-run a gate inside its fix rounds; another timeout yields the same failed result shape."""
    try:
        return _eng()._dispatch_step(rn.ctx, gate_step, rn.emit)
    except subprocess.TimeoutExpired as exc:
        # A re-run that hangs again fails with its declared kind (ADR 0101 proposed),
        # like the gate's own timeout — the rounds continue with that result.
        return _eng()._timeout_failure_result(gate_step, str(gate_step.get("name") or ""), exc, rn.ctx)


def _gate_fix_rounds(
    rn: _Run, step: dict, step_record: dict, res: dict, dur: float, recorded: bool = False
) -> str | None:
    """Engine-driven gate-fix rounds (ADR 0097) for a failed gate that opts in; None if not applicable.

    The gate's own record keeps its original failure (output never overwritten); each fix session
    and gate re-run becomes an extra visible record (:mod:`fabrikant.steprecords`). Returns the
    step outcome: ``pass``/``done`` if a re-run went green, else ``fail``. ``recorded``: the failing
    result is already in the record (a timed-out gate, ADR 0101 proposed) — skip re-recording it."""
    eng = _eng()
    if res.get("ok", True) or gate_fix.parse_fix_round(step) is None or not gate_fix.applies(res):
        return None
    for extra in STEP_RESULT_FIELDS:
        if extra in res:
            step_record[extra] = res[extra]
    if not recorded:
        eng._step_fail(rn, step, step_record, res, dur)
    existing = len(step_record.get(EXTRA_RECORDS_KEY) or [])
    hooks = gate_fix.RoundHooks(
        start=lambda name, step_type: _start_fix_extra(rn, step_record, name, step_type, existing),
        run_fix=lambda agent_step, prompt: eng._run_fix_session(
            rn.ctx, eng.effective_step(rn.spec, agent_step), prompt, rn.emit
        ),
        rerun=lambda gate_step: _rerun_fix_gate(rn, gate_step),
        record=lambda extra: _record_fix_extra(rn, step_record, extra, existing),
    )
    try:
        final = gate_fix.run_rounds(rn.ctx, step, res, rn.emit, hooks)
    except BaseException:
        _drop_running_fix_extras(rn, step_record, existing)
        raise
    if final is None or not final.get("ok", True):
        return "fail"
    return "done" if final.get("done") else "pass"


def _run_fix_session(ctx: dict, agent_step: dict, prompt: str, emit) -> dict:
    """One gate-fix agent session (ADR 0097): the agent step resolved like any dispatched step
    (named/default connection, image context). The gate-fix prompt (gate output: untrusted data) goes
    through no placeholder substitution; the builder step's effective ``extra_context`` and the run's
    human decisions are appended."""
    eng = _eng()
    agent_step, _, failure = eng._with_connection(agent_step)
    if failure is not None:
        return failure
    backend = eng.agent_backend_name(agent_step)
    if not backend:
        return eng.failed(_t("gate_fix.no_backend", agent=agent_step.get("name", "")), FailureKind.ENVIRONMENT)
    prompt = eng.with_human_decision(
        eng.with_run_note(prompt + eng.render_extra_context(ctx, agent_step, emit), ctx), ctx
    )
    with sandbox.step_image_context(agent_step):
        return eng._step_agent_backend(ctx, agent_step, emit, backend, prompt)


def _copy_cancel_request_fields(project: str, run_id: str, record: dict) -> None:
    """Keep the cancel request audit fields from the stored record (ADR 0098): the running
    record in memory may not have seen the read-modify-write request of another process."""
    try:
        stored = _eng().STORE.get_record(run_id, project)
    except RunStoreError:
        return
    if not stored or not stored.get("cancel_requested_at"):
        return
    record["cancel_requested_at"] = stored["cancel_requested_at"]
    if stored.get("cancel_requested_by"):
        record["cancel_requested_by"] = stored["cancel_requested_by"]
    if stored.get("cancel_requested_note"):
        record["cancel_requested_note"] = stored["cancel_requested_note"]


def _cancel_requested(rn: _Run) -> bool:
    """Whether a human asked to cancel this run (ADR 0098): the stored record carries a
    ``cancel_requested_at`` the orchestrator has not acted on yet. Best effort — a store error
    must not fail the run, so it is treated as "no request"."""
    token = cancellation.current(rn.project, rn.run_id)
    if token is not None and token.check(force=True):
        _eng()._copy_cancel_request_fields(rn.project, rn.run_id, rn.record)
        return True
    if token is not None:
        return False
    try:
        rec = _eng().STORE.get_record(rn.run_id, rn.project)
    except RunStoreError:
        return False
    if rec and rec.get("cancel_requested_at"):
        _eng()._copy_cancel_request_fields(rn.project, rn.run_id, rn.record)
        return True
    return False


def _builtin_handlers() -> dict[str, Callable[[dict, dict, Callable[[str], None]], dict]]:
    """Built-in step type → handler with the uniform ``(ctx, step, emit)`` signature.

    Resolved per call from the engine module's globals (tests patch ``engine._step_*``). `report` is
    inline in :func:`_dispatch_step`; third-party types live in :mod:`fabrikant.steps.registry`."""
    eng = _eng()
    return {
        "shell": eng._step_shell,
        "git": lambda ctx, step, _emit: eng._step_git(ctx, step),
        "pr": lambda ctx, step, _emit: eng._step_pr(ctx, step),
        "agent": eng._step_agent,
        "review": eng._step_review,
        "pr_review": eng._step_pr_review,
        "pr_merge": eng._step_pr_merge,
        "issue": lambda ctx, step, _emit: eng._step_issue(ctx, step),
        "human_gate": eng._step_human_gate,
        "escalation": eng._step_escalation,
        "http": eng._step_http,
        "llm": eng._step_llm,
        "notify": eng._step_notify,
        "state": eng._step_state,
        "verify": eng._step_verify,
        "alert_route": eng._step_alert_route,
        "ci_run": eng._step_ci_run,
    }


def _with_connection(step: dict) -> tuple[dict, str, dict | None]:
    """(step with its named/default connection applied (ADR 0052), connection name, environment failure or None)."""
    try:
        applied, name = connections.resolve_step(step)
    except connections.InvalidConnection as e:
        return step, "", failed(str(e), FailureKind.ENVIRONMENT)
    return applied, name, None


def _dispatch_report(step: dict, ctx: dict, emit) -> dict:
    """Inline handler of the built-in ``report`` step type."""
    text = _substitute(step.get("text", ""), ctx)
    w = step.get("write")
    if not w:
        emit(f"ℹ {text}")
        return {"ok": True, "summary": text}
    p = Path(_substitute(w, ctx))
    if not p.is_absolute():
        p = Path(ctx.get("root", ".")) / p
    p = p.resolve()
    root_res = Path(ctx.get("root", ".")).resolve()
    if root_res not in p.parents:
        return {
            "ok": False,
            "summary": _t("engine.blocked_report_path_is_outside", p=p, root_res=root_res),
        }
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text + "\n", encoding="utf-8")
    emit(f"ℹ Report written: {p}")
    return {"ok": True, "summary": f"Report: {p}"}


def _dispatch_step(ctx: dict, step: dict, emit) -> dict:
    t = step["type"]
    step, connection, failure = _eng()._with_connection(step)
    if failure is not None:
        return failure
    builtin = _eng()._builtin_handlers().get(t)
    if builtin is not None:
        with sandbox.step_image_context(step):  # the step's `image:` name for its executions (#163)
            res = builtin(ctx, step, emit)
        return {**res, _CONNECTION_KEY: connection} if t == "agent" else res
    if t == "report":
        return _dispatch_report(step, ctx, emit)
    plugin = step_registry.get_step(t)
    if plugin is not None:
        return plugin.handler(ctx, step, emit)
    raise ValueError(_t("engine.unknown_step_type", step_type=t))


__all__ = [
    "STEP_RESULT_FIELDS",
    "STEP_SKIPPED",
    "_ABORT_STATUS",
    "_FAILED_STEP_STATUSES",
    "_apply_base_record",
    "_apply_extra_records",
    "_as_text",
    "_builtin_handlers",
    "_cancel_requested",
    "_copy_cancel_request_fields",
    "_dispatch_step",
    "_dispatch_step_with_extras",
    "_execute_step",
    "_executed_cmd",
    "_gate_fix_rounds",
    "_log_extra_record",
    "_log_extra_records",
    "_run_fix_session",
    "_set_step_record",
    "_skip_remaining",
    "_step_canceled",
    "_step_event_result",
    "_step_fail",
    "_step_pass",
    "_stored_base_record",
    "_timeout_failure_result",
    "_with_connection",
    "timeout_reason_of",
]
