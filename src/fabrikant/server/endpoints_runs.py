"""Run/chat/schedule/report endpoints for the HTTP API.

Extracted from :class:`fabrikant.server.handler.FabrikantHandler` (issue: split the god
class): the handler composes this mixin, so ``ROUTES`` references keep
resolving unchanged. ``RunStartResult``, ``_chains_or_empty`` and
``_waiting_decision`` live here with the run endpoints that use them."""

from __future__ import annotations

import contextlib
import threading
from collections.abc import Callable
from dataclasses import asdict
from datetime import datetime
from typing import Any, NamedTuple

from .. import (
    auth,
    cancellation,
    config,
    costs,
    dashboard,
    egress,
    kpis,
    metrics,
    observability_live,
    pause,
    retry_chains,
    schedule,
)
from .. import llm as llm_registry
from ..chat import _cancel_chat, _chat, _finish_chat, _register_chat, decide_run_gate
from ..decisions import api as decision_api
from ..decisions import service as decision_service
from ..decisions.model import DecisionError
from ..decisions.runlink import waiting_on
from ..engine import start_priority_run
from ..i18n import t
from ..i18n import t as _t
from ..observability import mask_run_state
from ..run_chain import chain_from_snapshot
from ..runmeta import run_meta
from ..runs import get_run, get_run_log, is_queued_resume, load_records, parse_runs, queued_resumes
from ..runstore import STORE, PreconditionError, RunStoreError
from ..specs import load_project, run_var_conflict
from . import payloads as server_payloads
from .handler_base import HandlerBase


class RunStartResult(NamedTuple):
    """Response of `_start_run`: JSON payload and HTTP status."""

    payload: dict[str, Any]
    status: int


def _chains_or_empty() -> list[retry_chains.RetryChain]:
    """All retry chains for the overview (delegates to :func:`fabrikant.server.payloads.chains_or_empty`)."""
    return server_payloads.chains_or_empty()


def _with_planned_chain(record: dict[str, Any], run_id: str) -> dict[str, Any]:
    """``record`` plus the planned step ``chain`` of its stored spec snapshot; unchanged without a readable one."""
    try:
        snapshot = STORE.get_spec_snapshot(str(record.get("id") or run_id))
    except (RunStoreError, OSError):
        return record
    chain = chain_from_snapshot(snapshot, str(record.get("loop") or ""))
    return {**record, "chain": chain} if chain else record


def _waiting_decision(record: dict) -> dict | None:
    """The decision request a ``needs_approval`` run waits on, as a list item (summary, status label) — the run's
    approval record holds only the reference (ADR 0078 stage 2); ``None`` if it waits on none or it is unreadable."""
    request_id = waiting_on(record)
    if not request_id:
        return None
    try:
        return decision_api.list_item(decision_service.get(request_id))
    except DecisionError:
        return None


class RunEndpointsMixin(HandlerBase):
    """Run lifecycle (start/run/chat/approvals), schedule/onetime, LLM selection, retry chains and reports."""

    def _start_run(
        self,
        name: str,
        lname: str,
        note: str,
        initial_vars: dict[str, str] | None,
        trigger: str,
        actor: str | None = None,
        *,
        operator_note: str | None = None,
    ) -> RunStartResult:
        """Start a run with initial variables (the only internal start function).

        Shared for `POST /api/runs` and `on_webhook` (no separate webhook
        code path). Returns `(payload, http_code)`."""
        # Generate the run id BEFORE the worker start: the response goes out
        # before the worker writes the record to disk. The UI needs the
        # id to follow the new run via /api/run/<id> — otherwise its
        # "newest run of the loop" finds the OLD run in a race.
        run_id = config.new_run_id(lname)
        # Busy project → queue instead of 409; the run waits with priority
        # over trigger runs (ADR 0015).
        try:
            queued = start_priority_run(
                name,
                lname,
                trigger,
                run_id=run_id,
                note=note,
                operator_note=operator_note,
                initial_vars=initial_vars,
                actor=actor,
            )
        except RuntimeError as e:
            # 5xx with a clear message so clients react deterministically.
            return RunStartResult({"error": f"{_t('engine.worker_start_failed')}: {e}"}, 500)
        payload = {"started": not queued, "queued": queued, "project": name, "loop": lname, "run_id": run_id}
        return RunStartResult(payload, 202 if queued else 200)

    def _get_start(self) -> None:
        """GET /api/start"""
        self._json(server_payloads.start_payload())

    def _get_schedule(self) -> None:
        """GET /api/schedule"""
        self._json(self._schedule_payload())

    def _run_log(self, rid: str) -> None:
        """GET /api/run/<id>/log"""
        # Raw run log (through the run log port, ADR 0083) as plain text.
        # Optional ?lines=N → only the last N lines (tail).
        log = get_run_log(rid, self._query_param("project"))
        if log is None:
            self._json({"error": t("api.log_not_found")}, 404)
            return
        params = self._query_params()
        if params.get("lines"):
            with contextlib.suppress(ValueError):
                log = "\n".join(log.splitlines()[-max(1, int(params["lines"])) :])
        body = log.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            self.wfile.write(body)

    def _get_run(self, rid: str) -> None:
        """GET /api/run/<id>"""
        r = get_run(rid, self._query_param("project"))
        if r:
            project = str(r.get("project") or "")
            spec = load_project(project) if project else None
            retry = self._run_retry_info(r, spec, spec_loaded=True)
            if retry:
                r = {**r, "retry": retry}
            r = {**r, "meta": run_meta(spec, r)}
            parsed = parse_runs([r], project)
            if parsed:
                r = {**r, "cost": costs.run_cost(parsed[0]).as_dict()}
            if decision := _waiting_decision(r):
                r = {**r, "decision": decision}
            if is_queued_resume(r):
                line = queued_resumes(load_records(project), {project: spec or {}})
                r = {**r, "queued_resume": next((e for e in line if e["id"] == r.get("id")), None)}
            r = mask_run_state(_with_planned_chain(r, rid))
        self._json(r, 200 if r else 404)

    def _report_response(self, report: Callable[..., Any]) -> None:
        """A KPI or cost report over `project`/`from`/`to`."""
        try:
            self._json(
                report(
                    self._query_param("project"),
                    date_from=self._query_param("from") or "",
                    date_to=self._query_param("to") or "",
                )
            )
        except ValueError as e:
            self._json({"error": str(e)}, 400)

    def _get_kpis(self) -> None:
        """GET /api/kpis"""
        self._report_response(kpis.kpis_report)

    def _get_costs(self) -> None:
        """GET /api/kpis/costs"""
        self._report_response(costs.costs_report)

    def _get_dashboard(self) -> None:
        """GET /api/kpis/dashboard"""
        self._report_response(dashboard.dashboard_report)

    def _get_metrics(self) -> None:
        """GET /api/metrics: KPI export (Prometheus text format) for scrape tools."""
        # kpis/egress texts have no trailing newline: keep a separator between
        # sections so the last sample and the next HELP line are not glued.
        body = (metrics.render() + kpis.prometheus_text() + "\n" + egress.prometheus_text() + "\n").encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            self.wfile.write(body)

    def _get_alerts(self) -> None:
        """GET /api/observability/alerts[?limit=] (a non-numeric ``limit`` is ignored, as ``lines`` of the log)"""
        limit = self._query_param("limit") or ""
        count: int | None = None
        if limit.lstrip("-").isdigit():
            try:
                count = int(limit)
            except ValueError:  # e.g. beyond Python's int string-digit limit or a non-ASCII digit
                count = None
        self._json({"alerts": observability_live.ALERT_TAIL.tail(count)})

    def _get_kill_switch(self) -> None:
        """GET /api/observability/kill-switch"""
        self._json(observability_live.kill_switch_status())

    def _run_live(self, rid: str) -> None:
        """GET /api/run/<id>/live"""
        self._json({"run_id": rid, "events": observability_live.LIVE_RUN_VIEW.events(rid)})

    def _get_llm(self) -> None:
        """GET /api/llm"""
        self._json(self._llm_payload())

    def _get_retry_chains(self) -> None:
        """GET /api/retry-chains[?project=&state=]"""
        # Retry chains (ADR 0036) for the UI ("Filed away" list). Optional
        # ?project=<name> filters; ?state=<state> filters the state.
        params = self._query_params()
        proj = params.get("project")
        state = params.get("state")
        if state is not None:
            try:
                state = retry_chains.ChainState(state)
            except ValueError:
                self._json({"error": t("api.unknown_state", state=repr(state))}, 400)
                return
        chains = [
            asdict(c)
            for c in _chains_or_empty()
            if (proj is None or c.project == proj) and (state is None or c.state is state)
        ]
        self._json({"chains": chains})

    def _post_run(self) -> None:
        """POST /api/runs"""
        payload = self._read_json()
        if payload is None:
            return
        name, lname = payload.get("project"), payload.get("loop")
        if not name or not lname:
            self._json({"error": t("api.project_loop_required")}, 400)
            return
        note = payload.get("note", "")
        operator_note = payload.get("operator_note")
        if operator_note is not None and not isinstance(operator_note, str):
            self._json({"error": _t("runrequest.invalid_field", field="operator_note")}, 400)
            return
        # Optional initial variables (K=V), e.g. issue_number for
        # issue-driven loops — manual runs otherwise have no
        # issue context (the on_issue trigger provides the variables).
        # Validation BEFORE the claim: a 400 must never hold a run slot
        # (the handler thread would otherwise die without release).
        raw_vars = payload.get("vars")
        if raw_vars is not None and not isinstance(raw_vars, dict):
            self._json({"error": _t("server.vars_must_be_an_object")}, 400)
            return
        initial_vars = {str(k): str(v) for k, v in (raw_vars or {}).items()} or None
        # A payload var that names a spec `vars:` key would be silently ignored (spec_expand
        # substitutes it when the spec loads) — refuse with 400 before the claim.
        conflict = run_var_conflict(name, initial_vars or {})
        if conflict:
            self._json({"error": t("runs.var_is_spec_var", var=conflict)}, 400)
            return

        blocked = pause.manual_block_reason(name, lname)
        if blocked:
            self._json({"error": blocked}, 409)
            return

        self._json(
            *self._start_run(name, lname, note, initial_vars, "manual", actor=self._actor, operator_note=operator_note)
        )

    def _post_onetime(self) -> None:
        """POST /api/schedule/onetime"""
        payload = self._read_json()
        if payload is None:
            return
        name, lname = payload.get("project"), payload.get("loop")
        if not name or not lname:
            self._json({"error": t("api.project_loop_required")}, 400)
            return
        try:
            when = schedule.parse_when(payload.get("when", ""), datetime.now())
            entry = schedule.add_onetime(name, lname, when, str(payload.get("note", "")))
        except schedule.NotFoundError as e:
            self._json({"error": str(e)}, 404)
            return
        except ValueError as e:
            self._json({"error": str(e)}, 400)
            return
        self._json({"ok": True, "onetime": entry})

    def _post_chat(self) -> None:
        """POST /api/chat"""
        payload = self._read_json()
        if payload is None:
            return
        msg = str(payload.get("message", "")).strip()
        if not msg:
            self._json({"error": t("api.message_required")}, 400)
            return
        # The client may send its own req_id (so it can cancel immediately
        # before the response is there); otherwise we generate one.
        req_id = str(payload.get("req_id", "")).strip() or config.now_id()
        project = str(payload.get("project", ""))
        cancel_event = _register_chat(req_id)  # cancellable immediately, even before the LLM start
        reply: str | None = None
        who = self._who
        # The copilot's tools only for a logged-in user (ADR 0064 "Profiles", ADR 0078 "Chat copilot"): a session,
        # never auth mode `none`, never the shared API token.
        tool_user = who if auth.mode() != auth.MODE_NONE and not self._via_token else None
        done = threading.Event()

        def work():
            nonlocal reply
            try:
                reply = _chat(msg, project, req_id=req_id, who=who, tool_user=tool_user)
            except Exception as e:
                reply = f"✖ {e}"
            finally:
                done.set()
                _finish_chat(req_id)

        threading.Thread(target=work, daemon=True).start()
        # Wait for the worker, but exit immediately if the user cancels.
        # (The LLM call runs to completion in the background — daemon thread, result discarded.)
        while not done.wait(timeout=0.2):
            if cancel_event.is_set():
                self._json({"reply": t("chat.cancelled"), "req_id": req_id})
                return
        self._json({"reply": reply, "req_id": req_id})

    def _post_chat_cancel(self) -> None:
        """POST /api/chat/cancel"""
        payload = self._read_json()
        if payload is None:
            return
        rid = str(payload.get("req_id", "")).strip()
        if not rid:
            self._json({"error": t("api.req_id_required")}, 400)
            return
        ok = _cancel_chat(rid)
        self._json({"ok": ok, "cancelled": ok})

    def _decide_approval(self, approved: bool) -> None:
        """Approve or reject the gate of a run: a thin wrapper over its ``step_run`` request (ADR 0078, "Stage 2:
        ``step_run``", 7). Human principals only (``403``); ``/api/reject`` needs a ``note`` (``400``)."""
        payload = self._read_json()
        if payload is None:
            return
        name, run_id = payload.get("project"), payload.get("run_id")
        if not name or not run_id:
            self._json({"error": t("api.project_run_required")}, 400)
            return
        actor = self._decision_actor
        try:
            reply, resumed = decide_run_gate(name, run_id, approved, payload.get("note"), actor=actor)
        except DecisionError as e:
            self._json({"error": str(e)}, e.status)
            return
        except Exception as e:
            self._json({"error": str(e)}, 400)
            return
        # resumed: True only if the resume worker was started.
        # The UI then polls the run (with needs_approval grace), because the
        # worker writes "running" to disk only shortly after this response.
        # Project at its limit (max_parallel) → approval is queued (ADR 0015), resumed
        # stays True. False (thread start error) → the UI shows the reason.
        self._json({"ok": True, "reply": reply, "resumed": resumed})

    def _post_approve(self) -> None:
        """POST /api/approve"""
        self._decide_approval(True)

    def _post_reject(self) -> None:
        """POST /api/reject"""
        self._decide_approval(False)

    def _post_cancel(self, rid: str) -> None:
        """POST /api/run/<id>/cancel (ADR 0098): record a cancel request.

        Only records the request and returns — the orchestrator acts on it between steps / while it
        waits for an execution. Operator role (write route); the actor is audited
        (``cancel_requested_by``)."""
        payload = self._read_json()
        if payload is None:
            return
        project = str(payload.get("project") or self._query_param("project") or "")
        run = get_run(rid, project or None)
        if not run:
            self._json({"error": t("api.run_not_found", run_id=rid)}, 404)
            return
        try:
            note = str(payload.get("note") or "") or None
            record = cancellation.request_cancel(run["project"], rid, actor=self._actor or self._audit_actor, note=note)
        except PreconditionError as e:
            self._json({"error": str(e)}, 409)
            return
        status = record.get("status")
        self._json(
            {
                "ok": True,
                "cancel_requested": True,
                "cancelled": status == "canceled",
                "run_id": rid,
                "status": status,
            }
        )

    def _post_llm(self) -> None:
        """POST /api/llm: set the active provider (and optionally its model). One persisted active
        choice (ADR 0052 §5 + amendment): ``{"provider": name, "model": model}``; ``model`` optional."""
        payload = self._read_json()
        if payload is None:
            return
        name = str(payload.get("provider", "")).strip()
        if not name:
            self._json({"error": t("api.provider_required")}, 400)
            return
        model = str(payload.get("model", "") or "").strip()
        try:
            llm_registry.set_active(name, model)
        except ValueError as e:
            self._json({"error": str(e)}, 400)
            return
        self._json(self._llm_payload())

    def _act_on_chain(self, dismiss: bool) -> None:
        """UI actions on a retry chain (ADR 0036, decision 4): *dismiss* (pending/exhausted → dismissed) or
        *retry now* (exhausted → immediate run with the full budget)."""
        payload = self._read_json()
        if payload is None:
            return
        name, lname, tkey = payload.get("project"), payload.get("loop"), payload.get("trigger_key")
        if not name or not lname or not tkey:
            self._json({"error": t("api.chain_key_required")}, 400)
            return
        if dismiss:
            chain = retry_chains.dismiss_chain(name, lname, tkey, actor=self._audit_actor)
            if chain is None:
                self._json({"error": t("api.chain_not_retryable")}, 404)
                return
            self._json({"ok": True, "chain": asdict(chain)})
        else:
            try:
                # Bare name as with POST /api/runs: ends up in started_by (ADR 0030).
                run_id = retry_chains.retry_now(name, lname, tkey, actor=self._actor)
            except retry_chains.RetryBlocked as e:
                self._json({"error": str(e)}, 409)
                return
            if run_id is None:
                self._json({"error": t("api.chain_not_exhausted")}, 404)
                return
            self._json({"ok": True, "run_id": run_id})

    def _post_chain_dismiss(self) -> None:
        """POST /api/retry-chains/dismiss"""
        self._act_on_chain(dismiss=True)

    def _post_chain_retry(self) -> None:
        """POST /api/retry-chains/retry-now"""
        self._act_on_chain(dismiss=False)

    def _delete_onetime(self) -> None:
        """DELETE /api/schedule/onetime"""
        payload = self._read_json()
        if payload is None:
            return
        name, lname = payload.get("project"), payload.get("loop")
        if not name or not lname:
            self._json({"error": t("api.project_loop_required")}, 400)
            return
        entry = schedule.remove_onetime(name, lname)
        if entry is None:
            self._json({"error": t("api.no_onetime")}, 404)
            return
        self._json({"ok": True, "onetime": entry})
