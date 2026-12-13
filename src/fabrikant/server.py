"""HTTP API + UI (ThreadingHTTPServer, Default 127.0.0.1; Auth/Rollen: ADR 0030)."""

from __future__ import annotations

import contextlib
import hmac
import json
import mimetypes
import os
import signal
import threading
import time
import urllib.parse
from collections.abc import Callable
from dataclasses import asdict
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import parse_qs, urlsplit

import yaml

from . import (
    alerts,
    auth,
    branches,
    config,
    connections,
    costs,
    dashboard,
    inbox,
    kpis,
    metrics,
    oidc,
    pause,
    procs,
    retry_chains,
    runartifacts,
    runsearch,
    sandbox,
    schedule,
    secrets,
    sessionlog,
    spec_proposals,
    stream,
    trigger_health,
    webhook,
)
from . import llm as llm_registry
from .chat import (
    _cancel_chat,
    _chat,
    _finish_chat,
    _register_chat,
    decide_run_gate,
    requeue_approved_runs,
    start_decision_recovery,
    wake_decided_runs,
    wake_waiting_run,
)
from .connection_check import check_connection
from .decisions import api as decision_api
from .decisions import kinds as decision_kinds
from .decisions import service as decision_service
from .decisions import step_run
from .decisions import store as decision_store
from .decisions.model import Actor, DecisionError
from .decisions.runlink import waiting_on
from .engine import (
    pool_status,
    queued_trigger_snapshot,
    requeue_queued_runs,
    set_decision_waker,
    shutdown_launcher,
    start_priority_run,
)
from .execution import registry
from .execution.registry import create_runtime
from .gitops import cleanup_orphaned_worktrees
from .i18n import t
from .i18n import t as _t
from .memory import api as memory_api
from .routes import Route, find_route
from .runmeta import run_meta
from .runmodel import DecisionStatus
from .runs import (
    LOCK_KEY_SEP,
    awaits_human,
    get_run,
    get_run_log,
    get_run_log_path,
    is_queued_resume,
    last_run_per_loop,
    list_runs,
    load_records,
    loop_limits,
    max_parallel_for,
    parse_runs,
    queued_resumes,
    reap_orphaned_runs,
    select_pending_approvals,
    slot_snapshot,
)
from .scheduler import Scheduler
from .spec_expand import _load_template
from .specs import SpecConflict, SpecUpdate, load_projects, load_spec_raw, save_spec, spec_hash, spec_path
from .steps.escalation import migrate_waiting_runs

# Parameters that switch GET /api/runs into the paginated search mode.
_RUN_SEARCH_PARAMS = ("q", "from", "to", "status", "loop", "cursor", "failure_kind")
LEGACY_RUNS_LIMIT = 50  # default `limit` of the simple /api/runs list


def _chains_or_empty() -> list[retry_chains.RetryChain]:
    """All retry chains for the overview; an unreadable store (ADR 0036)
    does not cripple the dashboard — empty + log."""
    try:
        return retry_chains.ChainStore().all()
    except (OSError, ValueError) as e:
        print(t("server.chains_unreadable", error=e))
        return []


DECISIONS_PATH = "/api/decision-requests"
MEMORIES_PATH = "/api/memories"
APPROVALS_PATH = "/api/approvals"
# Routes with their own HMAC auth that stay reachable via the tunnel host.
INTAKE_PATH_PREFIXES = (webhook.WEBHOOK_PATH_PREFIX, alerts.ALERT_PATH_PREFIX)


class RunStartResult(NamedTuple):
    """Response of `_start_run`: JSON payload and HTTP status."""

    payload: dict[str, Any]
    status: int


class FabrikantHandler(BaseHTTPRequestHandler):
    server_version = "fabrikant/0.3"

    def log_message(self, format: str, *args: object) -> None:  # quieter (name as in the base class)
        pass

    _who: auth.Principal | None = None  # Aufrufer des aktuellen Requests (None = auth none/anonym)
    _via_token = False  # the caller authenticated with FABRIKANT_TOKEN (a machine credential, ADR proposal 0078)

    def _json(self, obj, code=200, headers: dict[str, str] | None = None):
        body = json.dumps(obj, indent=1, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self._cors_headers()
        self.end_headers()
        # Client has already closed the connection (e.g. cancel)
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            self.wfile.write(body)

    def _read_json(self) -> dict[str, Any] | None:
        """Read the request body as a JSON object (empty → ``{}``).

        On invalid JSON or an invalid ``Content-Length`` (non-numeric/negative)
        a 400 is sent itself and ``None`` returned."""
        try:
            length = int(self.headers.get("Content-Length", 0))
            if length < 0:
                raise ValueError(length)
            payload = json.loads(self.rfile.read(length).decode() or "{}")
        except (ValueError, UnicodeDecodeError):  # JSONDecodeError is a ValueError
            self._json({"error": t("api.invalid_json")}, 400)
            return None
        if not isinstance(payload, dict):
            self._json({"error": t("api.invalid_json")}, 400)
            return None
        return payload

    def _query_params(self) -> dict[str, str]:
        """Query string of the request as dict (URL-decoded, last value wins)."""
        return dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(self.path).query, keep_blank_values=True))

    def _origin_ok(self) -> bool:
        """Allow POST requests only from the own origin (or with token).

        Protects the local API against drive-by RCE: any web page in the
        operator's browser could otherwise fire `fetch('http://localhost:PORT/api/runs')`
        and trigger shell steps. Without CORS headers the browser blocks
        cross-origin POSTs (same-origin policy)."""
        origin = self.headers.get("Origin", "")
        if not origin:
            return True  # CLI / curl / same-origin without Origin header
        try:
            host = self.headers.get("Host", "")
            return origin.rstrip("/") in (f"http://{host}", f"https://{host}")
        except Exception:
            return False

    def _tunnel_blocked(self, path: str) -> bool:
        """Requests via the tunnel host reach only the webhook route."""
        return webhook.tunnel_matches(self.headers.get("Host", "")) and not path.startswith(INTAKE_PATH_PREFIXES)

    def _cors_headers(self):
        """CORS only for the configured tunnel origin (never `*`)."""
        allowed = webhook.tunnel_origin()
        on_webhook = self.path.startswith(webhook.WEBHOOK_PATH_PREFIX)
        if allowed and on_webhook and self.headers.get("Origin", "").rstrip("/") == allowed:
            self.send_header("Access-Control-Allow-Origin", allowed)
            self.send_header("Vary", "Origin")

    def do_OPTIONS(self):
        """CORS preflight: only for the webhook route and the tunnel origin."""
        path = self.path.split("?")[0]
        if self._tunnel_blocked(path):
            self._json({"error": t("api.unknown_route")}, 404)
            return
        self.send_response(204)
        if path.startswith(webhook.WEBHOOK_PATH_PREFIX):
            self._cors_headers()
            self.send_header("Access-Control-Allow-Methods", "POST")
            allow = (webhook.SIGNATURE_HEADER, webhook.TIMESTAMP_HEADER, webhook.NONCE_HEADER)
            self.send_header("Access-Control-Allow-Headers", ", ".join(("Content-Type", *allow)))
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _read_intake(self, path: str, prefix: str) -> tuple[str, str, bytes]:
        """Shared intake head for webhook/alert: split `<prefix><project>/<loop>`
        and read the raw body. Invalid path → 401 (no oracle, like missing auth)."""
        parts = path[len(prefix) :].split("/")
        length = webhook.parse_content_length(self.headers.get("Content-Length"))
        body = self.rfile.read(length) if length else b""
        if len(parts) != 2 or not all(parts):
            raise webhook.WebhookError(401, t("api.invalid_signature"))
        return parts[0], parts[1], body

    def _webhook(self, path: str):
        """POST /api/webhook/<project>/<loop>: verify HMAC, map payload, start run."""
        try:
            name, lname, body = self._read_intake(path, webhook.WEBHOOK_PATH_PREFIX)
            found = webhook.find_trigger(load_projects().get(name), lname)
            trig = webhook.authenticate(
                found,
                body,
                webhook.header_value(self.headers, webhook.SIGNATURE_HEADER),
                timestamp=webhook.header_value(self.headers, webhook.TIMESTAMP_HEADER),
                nonce=webhook.header_value(self.headers, webhook.NONCE_HEADER),
            )
            vars_ = webhook.map_payload(body, trig.get("map") or {})
        except (webhook.WebhookError, ValueError) as e:
            code = e.status if isinstance(e, webhook.WebhookError) else 400
            self._json({"error": str(e)}, code)
            return
        self._json(*self._start_run(name, lname, "webhook", vars_ or None, "on_webhook", actor="webhook"))

    def _alert(self, path: str):
        """POST /api/alert/<project>/<loop>: verify HMAC, normalize alert, start triage run."""
        try:
            name, lname, body = self._read_intake(path, alerts.ALERT_PATH_PREFIX)
            found = alerts.find_trigger(load_projects().get(name), lname)
            trig = alerts.authenticate(
                found,
                body,
                webhook.header_value(self.headers, webhook.SIGNATURE_HEADER),
                self.headers.get(alerts.SENTRY_SIGNATURE_HEADER, ""),
            )
            alert = alerts.parse_alert(trig["source"], body)
        except webhook.WebhookError as e:
            self._json({"error": str(e)}, e.status)
            return
        if alert is None:
            self._json({"ignored": True, "reason": t("api.not_an_incident")}, 200)
            return
        self._json(*self._start_run(name, lname, "alert", alert.to_vars(), alerts.TRIGGER_TYPE, actor="alert"))

    # ---- decision requests (ADR proposal 0078, decision 12) ----
    @property
    def _decision_actor(self) -> Actor:
        """Who calls (ADR proposal 0078, decision 5; the gate already checked role and CSRF):

        - ``FABRIKANT_TOKEN`` → a machine actor: creates, reads and withdraws its own requests, never responds. A
          shared token proves no human presence (an agent or script that can read it would approve its own push).
        - a session user (login) → a person with their role (ADR 0030).
        - mode ``none`` without a token → the local operator, as for the run-gate endpoints. This is a local
          single-user convenience, not a boundary against an agent with shell access on the same host (#341).

        Runs, MCP and the chat copilot act in-process as agent actors and never reach this."""
        if self._via_token:
            return Actor.machine(f"api:{auth.TOKEN_USER}")
        if self._who is not None:
            return Actor.human(self._who.name, self._who.role)
        return Actor.human(f"api:{self.client_address[0]}", auth.OPERATOR)

    def _decision_response(self, produce: Callable[[], dict]) -> None:
        try:
            self._json(produce())
        except DecisionError as e:
            self._json({"error": str(e)}, e.status)
        except ValueError as e:
            self._json({"error": str(e)}, 400)

    def _list_decisions(self) -> None:
        """GET /api/decision-requests"""
        self._decision_response(lambda: decision_api.list_payload(self._query_params()))

    def _create_decision(self) -> None:
        """POST /api/decision-requests"""
        payload = self._read_json()
        if payload is not None:
            self._decision_response(lambda: decision_api.create_payload(payload, self._decision_actor))

    def _get_decision(self, request_id: str) -> None:
        """GET /api/decision-requests/<id>: the request with its rendered review; a pending request found stale is
        stored ``stale`` and its waiting run ended."""
        self._decision_response(lambda: decision_service.detail(request_id, wake=wake_waiting_run))

    def _get_decision_file(self, request_id: str) -> None:
        """GET /api/decision-requests/<id>/file?path=: a full file, base + patch, changed lines marked."""
        path = self._query_param("path") or ""
        self._decision_response(lambda: decision_service.file_view(request_id, path))

    def _respond_decision(self, request_id: str) -> None:
        """POST /api/decision-requests/<id>/respond"""
        payload = self._read_json()
        if payload is not None:
            actor = self._decision_actor
            self._decision_response(
                lambda: decision_api.respond_payload(
                    request_id, payload, actor, wake_waiting_run, start_decision_recovery
                )
            )

    def _withdraw_decision(self, request_id: str) -> None:
        """POST /api/decision-requests/<id>/withdraw"""
        payload = self._read_json()
        if payload is not None:
            actor = self._decision_actor
            self._decision_response(lambda: decision_api.withdraw_payload(request_id, payload, actor, wake_waiting_run))

    # ---- project memory (ADR 0079): read by every signed-in user; written only through memory_change requests ----
    def _list_memories(self) -> None:
        """GET /api/memories"""
        self._decision_response(lambda: memory_api.list_payload(self._query_params()))

    def _get_memory(self, memory_id: str) -> None:
        """GET /api/memories/<id>: the current version, the version history and open requests."""
        self._decision_response(lambda: memory_api.detail_payload(memory_id))

    def _get_approvals(self) -> None:
        """GET /api/approvals[?project=&kind=&status=&cursor=]: the approvals inbox."""
        params = self._query_params()
        kind = params.get("kind") or None
        if kind and kind not in {*inbox.InboxKind, *decision_kinds.kind_names()}:
            self._json({"error": t("api.unknown_inbox_kind", kind=kind)}, 400)
            return

        def payload() -> dict:
            if inbox.is_open_filter(params.get("status")):
                items = inbox.open_items(params.get("project") or None, kind)
                return {"items": [i.to_dict() for i in items], "count": len(items), "next_cursor": None}
            items, cursor = inbox.past_items(params)
            return {"items": [i.to_dict() for i in items], "count": len(items), "next_cursor": cursor}

        self._decision_response(payload)

    def _auth_ok(self) -> bool:
        """Optional bearer token (FABRIKANT_TOKEN). If empty → origin check only."""
        token = os.environ.get("FABRIKANT_TOKEN", "").strip()
        if not token:
            return True
        auth = self.headers.get("Authorization", "")
        return hmac.compare_digest(auth, f"Bearer {token}")

    @property
    def _actor(self) -> str | None:
        """Audit name of the caller (``started_by``/``approved_by``); None without auth."""
        return self._who.name if self._who else None

    @property
    def _audit_actor(self) -> str:
        """Trigger for audit logs: ``user:<name>``, without auth ``api:<ip>``."""
        return f"user:{self._actor}" if self._actor else f"api:{self.client_address[0]}"

    def _gate(self, method: str, path: str) -> bool:
        """Check auth + role (ADR 0030) and set ``self._who``.

        Sends 401/403 itself on rejection and then returns False.
        Mode ``none``: GET open, POST as before origin + optional token."""
        self._who = auth.token_principal(self.headers.get("Authorization", ""))
        self._via_token = self._who is not None
        if path.startswith(INTAKE_PATH_PREFIXES):
            # Webhooks/Alerts use their own raw-body HMAC authentication (ADR 0027/0030),
            # not browser/session authentication.
            return True
        writes = method not in ("GET", "HEAD")
        if auth.mode() == auth.MODE_NONE:
            if writes and not (self._origin_ok() and self._auth_ok()):
                self._json({"error": "zugriff verweigert (Origin/Token)"}, 403)
                return False
            return True
        # Token callers (CLI/automation) are not a browser: no origin/CSRF requirement.
        if writes and self._who is None and not self._origin_ok():
            self._json({"error": "zugriff verweigert (Origin)"}, 403)
            return False
        self._who = self._who or self._session()
        required = auth.required_role(method, path)
        if required is None:
            return True
        if self._who is None:
            self._json({"error": t("api.login_required")}, 401)
        elif not self._who.allows(required):
            self._json({"error": t("api.role_required", role=required)}, 403)
        elif writes and not auth.csrf_ok(self._who, self.headers.get(auth.CSRF_HEADER, "")):
            self._json({"error": t("api.csrf_invalid")}, 403)
        else:
            return True
        return False

    def _session(self) -> auth.Principal | None:
        return auth.session_principal(auth.cookie_value(self.headers.get("Cookie", "")))

    def _session_payload(self) -> dict:
        who = self._session() if auth.mode() != auth.MODE_NONE else None
        return {
            "mode": auth.mode(),
            "user": who.name if who else None,
            "role": who.role if who else None,
            "csrf": who.csrf if who else None,
        }

    def _login(self):
        """POST /api/login {user, password} → Session-Cookie + CSRF-Token."""
        payload = self._read_json()
        if payload is None:
            return
        if auth.mode() != auth.MODE_LOCAL:
            self._json({"error": _t("server.login_only_in_fabrikant_auth")}, 400)
            return
        result = auth.login(str(payload.get("user", "")), str(payload.get("password", "")))
        if result is None:
            self._json({"error": t("api.bad_credentials")}, 401)
            return
        sid, who = result
        self._json(
            {"user": who.name, "role": who.role, "csrf": who.csrf},
            headers={"Set-Cookie": auth.set_cookie_header(sid)},
        )

    def _redirect(self, location: str, cookies: tuple[str, ...] = ()):
        """302 to ``location``; ``cookies`` are ``Set-Cookie`` values (one header each)."""
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        for cookie in cookies:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()

    def _oidc_login(self):
        """GET /api/login/oidc → 302 to the IdP (Authorization Code + PKCE, ADR 0046)."""
        try:
            start = oidc.begin_login(oidc.OidcConfig.from_env())
            self._redirect(start.url, (start.state_cookie(),))
        except oidc.OidcError as e:
            self._json({"error": str(e)}, 502)

    def _oidc_callback(self):
        """GET /api/oidc/callback?code&state → session cookie + 302 to the UI."""
        params = self._query_params()
        if params.get("error"):
            self._json(
                {
                    "error": t(
                        "api.idp_error", error=params["error"], description=params.get("error_description", "")
                    ).strip()
                },
                401,
            )
            return
        try:
            cfg = oidc.OidcConfig.from_env()
            browser_state = auth.cookie_value(self.headers.get("Cookie", ""), oidc.STATE_COOKIE)
            name, role = oidc.complete_login(cfg, params.get("code", ""), params.get("state", ""), browser_state)
        except oidc.NoRoleError as e:
            self._json({"error": str(e)}, 403)
            return
        except oidc.OidcError as e:
            self._json({"error": str(e)}, 401)
            return
        sid, _ = auth.create_session(name, role)
        self._redirect("/", (auth.set_cookie_header(sid), oidc.clear_state_cookie()))

    def _logout(self):
        auth.logout(auth.cookie_value(self.headers.get("Cookie", "")))
        self._json({"ok": True}, headers={"Set-Cookie": auth.set_cookie_header("", clear=True)})

    def _start_run(
        self,
        name: str,
        lname: str,
        note: str,
        initial_vars: dict[str, str] | None,
        trigger: str,
        actor: str | None = None,
    ) -> RunStartResult:
        """Start a run with initial variables (the only internal start function).

        Shared for `POST /api/runs` and `on_webhook` (no separate webhook
        code path). Returns `(payload, http_code)`."""
        # Generate the run id BEFORE the worker start: the response goes out
        # before the worker writes the record to disk. The UI needs the
        # id to follow the new run via /api/run/<id> — otherwise its
        # "newest run of the loop" finds the OLD run in a race.
        run_id = f"{config.now_id()}-{lname}"
        # Busy project → queue instead of 409; the run waits with priority
        # over trigger runs (ADR 0015).
        try:
            queued = start_priority_run(
                name, lname, trigger, run_id=run_id, note=note, initial_vars=initial_vars, actor=actor
            )
        except RuntimeError as e:
            # 5xx with a clear message so clients react deterministically.
            return RunStartResult({"error": f"Worker-Start fehlgeschlagen: {e}"}, 500)
        payload = {"started": not queued, "queued": queued, "project": name, "loop": lname, "run_id": run_id}
        return RunStartResult(payload, 202 if queued else 200)

    def _static(self, rel: str):
        # The request only picks one of the files found in WEB_DIR; it never builds a path.
        files = {p.relative_to(config.WEB_DIR).as_posix(): p for p in config.WEB_DIR.rglob("*") if p.is_file()}
        f = files.get(rel or "index.html")
        # is_relative_to: `parent !=` would also refuse subdirectories under WEB_DIR
        # (e.g. web/css/app.css).
        if f is None or not f.resolve().is_relative_to(config.WEB_DIR.resolve()):
            self.send_response(404)
            self.end_headers()
            return
        ctype = mimetypes.guess_type(str(f))[0] or "application/octet-stream"
        body = f.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        # Dev tool: never cache UI files (app.js, style.css, …) heuristically,
        # otherwise the browser keeps running the old version after a code change
        # until someone hard-reloads manually. no-cache → revalidate on every load
        # (without a validator here: complete re-fetch, fast locally).
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            self.wfile.write(body)

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_PUT(self):
        self._dispatch("PUT")

    def do_DELETE(self):
        self._dispatch("DELETE")

    def _dispatch(self, method: str) -> None:
        """Serve a request by ``ROUTES``. Signed routes authenticate themselves; everything else passes the
        tunnel and auth checks first, also unknown paths. An unknown GET is a UI file."""
        path = self.path.split("?")[0]
        found = find_route(ROUTES, method, path)
        if found is None or not found.route.signed:
            if self._tunnel_blocked(path):
                self._json({"error": t("api.unknown_route")}, 404)
                return
            if not self._gate(method, path):
                return
        if found is not None:
            found.route.handler(self, *found.args)
        elif method == "GET":
            self._static(path.lstrip("/"))
        else:
            self._json({"error": t("api.unknown_route")}, 404)

    def _get_session(self) -> None:
        """GET /api/session"""
        self._json(self._session_payload())

    def _get_oidc_login(self) -> None:
        """GET oidc.LOGIN_PATH; outside OIDC mode the path is an unknown static file."""
        if auth.mode() == auth.MODE_OIDC:
            self._oidc_login()
        else:
            self._static(oidc.LOGIN_PATH.lstrip("/"))

    def _get_oidc_callback(self) -> None:
        """GET oidc.CALLBACK_PATH; outside OIDC mode the path is an unknown static file."""
        if auth.mode() == auth.MODE_OIDC:
            self._oidc_callback()
        else:
            self._static(oidc.CALLBACK_PATH.lstrip("/"))

    def _get_projects(self) -> None:
        """GET /api/projects"""
        self._json(self._projects_payload())

    def _get_schedule(self) -> None:
        """GET /api/schedule"""
        self._json(self._schedule_payload())

    def _run_log(self, rid: str) -> None:
        """GET /api/run/<id>/log"""
        # Raw run log (from runs/<project>/<id>.log) as plain text.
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
            retry = self._run_retry_info(r)
            if retry:
                r = {**r, "retry": retry}
            r = {**r, "meta": run_meta(load_projects().get(str(r.get("project") or "")), r)}
            parsed = parse_runs([r], str(r.get("project") or ""))
            if parsed:
                r = {**r, "cost": costs.run_cost(parsed[0]).as_dict()}
            if decision := _waiting_decision(r):
                r = {**r, "decision": decision}
            if is_queued_resume(r):
                project = str(r.get("project") or "")
                line = queued_resumes(load_records(project), {project: load_projects().get(project) or {}})
                r = {**r, "queued_resume": next((e for e in line if e["id"] == r.get("id")), None)}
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

    def _get_health(self) -> None:
        """GET /api/health"""
        self._json({"ok": True, "time": config.utcnow().isoformat()})

    def _get_metrics(self) -> None:
        """GET /api/metrics: KPI export (Prometheus text format) for scrape tools."""
        body = (metrics.render() + kpis.prometheus_text() + "\n").encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            self.wfile.write(body)

    def _get_llm(self) -> None:
        """GET /api/llm"""
        self._json(self._llm_payload())

    def _get_connections(self) -> None:
        """GET /api/connections"""
        self._json(self._connections_payload())

    def _get_spec_file(self, name: str) -> None:
        """GET /api/projects/<name>/spec.yaml"""
        # The path comes from the loaded project, never from the request.
        spec = load_projects().get(name)
        p = Path(spec["_path"]) if spec else None
        if p and p.is_file():
            body = p.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/yaml; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                self.wfile.write(body)
        else:
            self._json({"error": t("api.unknown_project")}, 404)

    def _get_spec(self, name: str) -> None:
        """GET /api/projects/<name>/spec[?raw=1]"""
        specs = load_projects()
        if name not in specs:
            self._json({"error": t("api.unknown_project")}, 404)
            return
        # The path comes from the loaded project, never from the request.
        p = Path(specs[name]["_path"])
        if self._query_params().get("raw") == "1":
            # Raw (non-expanded) spec as draft source for the
            # UI graph editor: vars literal, use:/insert: un-inlined, all
            # loop keys preserved. + _hash for the optimistic lock.
            if not p.is_file():
                self._json({"error": t("api.unknown_project")}, 404)
                return
            raw = load_spec_raw(p)
            raw["_hash"] = spec_hash(p)
            self._json(raw)
        else:
            expanded = dict(specs[name])
            expanded["_hash"] = spec_hash(p)
            self._json(expanded)

    def _get_branches(self, name: str) -> None:
        """GET /api/projects/<name>/branches"""
        spec = load_projects().get(name)
        if not spec or spec.get("_error"):
            self._json({"error": t("api.unknown_project")}, 404)
            return
        repo = spec.get("repo") or {}
        b = branches.list_branches(spec["root"]) if repo else []
        self._json({"branches": b, "current": repo.get("branch", "-")})

    def _get_template_params(self, tname: str) -> None:
        """GET /api/templates/<name>/params[?project=]"""
        # Template parameters (params block) for the UI graph editor:
        # shows which with: keys a template knows + their defaults.
        # ?project=<name> → template resolution as in expansion
        # (project-local <spec folder>/templates take precedence).
        q = self._query_params()
        proj = q.get("project")
        if proj and proj not in load_projects():
            self._json({"error": t("api.unknown_project")}, 404)
            return
        proj_path = spec_path(proj) if proj else None
        try:
            tpl = _load_template(tname, proj_path)
        except (ValueError, OSError, yaml.YAMLError) as e:
            self._json({"error": str(e)}, 404)
            return
        self._json({"name": tname, "params": tpl.get("params") or {}})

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

        blocked = pause.manual_block_reason(name, lname)
        if blocked:
            self._json({"error": blocked}, 409)
            return

        self._json(*self._start_run(name, lname, note, initial_vars, "manual", actor=self._actor))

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

    def _post_state(self, name: str) -> None:
        """POST /api/projects/<name>/state"""
        payload = self._read_json()
        if payload is None:
            return
        loop = str(payload.get("loop") or "") or None
        try:
            res = pause.set_state(
                name,
                loop,
                str(payload.get("state", "")),
                until=payload.get("until"),
                actor=self._audit_actor,
            )
        except pause.UnknownTargetError as e:
            self._json({"error": str(e)}, 404)
            return
        except ValueError as e:
            self._json({"error": str(e)}, 400)
            return
        if res["state"] != pause.DISABLED:  # runs whose decided request found the loop disabled are woken now
            wake_decided_runs(name, loop)
        self._json({"ok": True, **res})

    def _post_branch(self, name: str) -> None:
        """POST /api/projects/<name>/branch"""
        payload = self._read_json()
        if payload is None:
            return
        branch = str(payload.get("branch", "")).strip()
        spec = load_projects().get(name)
        if not spec or spec.get("_error"):
            self._json({"error": t("api.unknown_project")}, 404)
            return
        if not spec.get("repo"):
            self._json({"error": t("api.no_repo")}, 400)
            return
        if not branch:
            self._json({"error": t("api.branch_required")}, 400)
            return
        available = branches.list_branches(spec["root"])
        if available and branch not in available:
            self._json({"error": t("api.branch_missing", branch=branch, available=", ".join(available))}, 400)
            return
        branches.save_override(name, branch)
        self._json({"ok": True, "project": name, "branch": branch})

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

    def _put_spec(self, name: str) -> None:
        """PUT /api/projects/<name>/spec (graph view): merge loops per loop, delete loops, update top-level fields.

        Validation, atomic write and optimistic lock live in specs.save_spec (comments are preserved)."""
        payload = self._read_json()
        if payload is None:
            return
        base_hash = payload.get("base_hash")
        if base_hash is not None and not isinstance(base_hash, str):
            self._json({"error": _t("server.base_hash_must_be_a")}, 400)
            return
        try:
            update = SpecUpdate.from_payload({k: v for k, v in payload.items() if k != "base_hash"})
            saved = save_spec(name, update, base_hash=base_hash)
        except KeyError:
            self._json({"error": t("api.unknown_project")}, 404)
            return
        except SpecConflict as e:
            self._json({"error": str(e)}, 409)
            return
        except ValueError as e:
            self._json({"error": str(e)}, 400)
            return
        self._json({"ok": True, "project": name, "spec": saved})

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

    def _delete_connection(self, name: str) -> None:
        """DELETE /api/connections/<name>"""
        if connections.delete_connection(name):
            self._json({"ok": True})
        else:
            self._json({"error": t("api.unknown_connection")}, 404)

    def _post_connection_test(self, name: str) -> None:
        """POST /api/connections/<name>/test?kind=: try the stored connection; the outcome (`ok`, `detail`,
        `elapsed_ms`, `verified`) is the answer, a failing connection is not an HTTP error. ``kind`` picks
        between an agent and an LLM connection of the same name (env and UI connections may share one)."""
        kind = self._query_params().get("kind", "")
        try:
            wanted = connections.ConnectionKind(kind) if kind else None
        except ValueError:
            self._json({"error": t("api.connection_not_found")}, 404)
            return
        conn = next((c for c in connections.list_connections(wanted) if c.name == name), None)
        if conn is None:
            self._json({"error": t("api.connection_not_found")}, 404)
            return
        self._json(check_connection(conn).as_dict())

    def _connection_put(self, name: str) -> None:
        """PUT /api/connections/<name>: create/change. A missing ``secret`` keeps the stored one,
        ``clear_secret: true`` deletes it. A missing ``models`` keeps the stored model list (a
        client that does not send models must not wipe them)."""
        payload = self._read_json()
        if payload is None:
            return
        keep_secret = payload.get("secret") in (None, "") and not payload.get("clear_secret")
        keep_models = "models" not in payload
        try:
            conn = connections.Connection.from_payload(name, str(payload.get("kind", "")), payload)
            saved = connections.save_connection(conn, keep_secret=keep_secret, keep_models=keep_models)
        except connections.InvalidConnection as e:
            self._json({"error": str(e)}, 400)
            return
        self._json({"ok": True, "connection": saved.public()})

    @staticmethod
    def _connections_payload() -> dict:
        """Connection list (never emit secrets) + selectable drivers per kind for the UI."""
        from . import llm_cli
        from .backends.registry import known_backends

        return {
            # Decrypted (only this way `secret_unreadable` is detectable); public() emits no secret.
            "connections": [c.public() for c in connections.list_connections()],
            "min_masked_secret_len": secrets.MIN_SECRET_LEN,
            "drivers": {
                connections.ConnectionKind.AGENT.value: known_backends(),
                connections.ConnectionKind.LLM.value: [connections.DRIVER_HTTP, *llm_cli.CLIS],
            },
        }

    def _run_stream(self, rid: str):
        """GET /api/run/<id>/stream: log + status as server-sent events.

        Reconnect via ``Last-Event-ID`` (header, otherwise ``?offset=``) = byte offset."""
        project = self._query_param("project")
        # Only check existence (path), do not read the whole log file.
        if get_run(rid, project) is None and get_run_log_path(rid, project) is None:
            self._json({"error": t("api.run_not_found")}, 404)
            return
        offset = stream.parse_offset(self.headers.get("Last-Event-ID") or self._query_param("offset"))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            for chunk in stream.iter_run_events(rid, project, offset):
                self.wfile.write(chunk.encode("utf-8"))
                self.wfile.flush()

    def _run_transcript(self, rid: str):
        """GET /api/run/<id>/transcript?after=<event-id>&limit=N: agent turns from the SessionLog."""
        if get_run(rid, self._query_param("project")) is None:
            self._json({"error": t("api.run_not_found")}, 404)
            return
        params = self._query_params()
        try:
            after = max(0, int(params.get("after") or 0))
            limit = int(params.get("limit") or sessionlog.TRANSCRIPT_PAGE)
        except ValueError:
            self._json({"error": t("api.after_limit_numeric")}, 400)
            return
        if limit < 1:
            self._json({"error": _t("server.limit_must_be_1")}, 400)
            return
        entries = sessionlog.transcript(rid, after, min(limit, sessionlog.TRANSCRIPT_PAGE))
        self._json({"entries": [e.to_dict() for e in entries], "next_after": entries[-1].id if entries else after})

    def _run_events(self, rid: str):
        """GET /api/run/<id>/events: full session log (events, checkpoints, artifacts).

        Backs the web UI trace view (#128), read from the run-store database
        (``session_log_dump``). The
        ``data`` field of each event is the redacted JSON string as stored."""
        if get_run(rid, self._query_param("project")) is None:
            self._json({"error": "Run not found"}, 404)
            return
        self._json(sessionlog.session_log_dump(rid))

    def _query_param(self, name: str) -> str | None:
        """Last value of the query parameter `name` (URL-decoded) or None."""
        vals = parse_qs(urlsplit(self.path).query).get(name)
        return vals[-1] or None if vals else None

    def _runs_response(self):
        """GET /api/runs. Without search/filter/cursor parameters the simple list (`limit`);
        otherwise the paginated search (`runsearch`) → {"runs", "next_cursor"}."""
        qs = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
        params = {k: v[-1] for k, v in qs.items()}
        proj = params.get("project") or None
        if not any(k in params for k in _RUN_SEARCH_PARAMS):
            try:
                limit = int(params.get("limit") or LEGACY_RUNS_LIMIT)
            except ValueError as e:
                self._json({"error": str(e)}, 400)
                return
            self._json(list_runs(proj, limit))
            return
        try:
            limit = int(params.get("limit") or runsearch.DEFAULT_PAGE_SIZE)
            self._json(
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
                )
            )
        except ValueError as e:
            self._json({"error": str(e)}, 400)

    def _llm_payload(self):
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

    def _chain_payload(self, chain: retry_chains.RetryChain) -> dict:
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

    def _run_retry_info(self, r: dict) -> dict | None:
        """Retry-chain info for a run (ADR 0036, decision 6).

        State + next attempt, so the modal can show "Attempt n/max, next
        at …". None if the run has no chain (no
        canonical trigger), the chain has already ended or the run
        is not the chain's current attempt (``last_run_id``/
        ``claimed_run_id``) — older attempts of the same key show
        no chain info."""
        project = str(r.get("project") or "")
        loop = str(r.get("loop") or "")
        spec = load_projects().get(project)
        key = retry_chains.key_for_record(spec, loop, r)
        if not key:
            return None
        try:
            chain = retry_chains.ChainStore().get(project, loop, key)
        except (OSError, ValueError) as e:  # corrupt store: run view without chain info
            print(t("server.chains_unreadable", error=e))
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

    def _projects_payload(self):
        projects = []
        exhausted_by_project: dict[str, list[retry_chains.RetryChain]] = {}
        for c in _chains_or_empty():  # read once, not per project
            if c.state is retry_chains.ChainState.EXHAUSTED:
                exhausted_by_project.setdefault(c.project, []).append(c)
        pending_spec_changes = _pending_spec_changes()  # one query for every project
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
            shelved = [self._chain_payload(c) for c in exhausted_by_project.get(name, [])]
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
                    "pending_spec_changes": pending_spec_changes.get(name, []),
                }
            )
        return projects

    def _queue_payload(self, records: list[dict], specs: dict[str, dict]) -> dict:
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
            """Record-`started` (naive UTC-ISO) → lokale ISO-String; defekt → ''."""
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
            "loops": self._loop_limit_payload(specs, snap),
            "running": running,
            "queued": queued,
            "approval": approval,
            "queued_resumes": resumes,
            "priority_waiters": snap["priority_waiters"],
        }

    @staticmethod
    def _loop_limit_payload(specs: dict[str, dict], snap: dict) -> list[dict]:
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

    def _schedule_payload(self) -> dict:
        """GET /api/schedule: cron outlook + one-time overrides (schedule view, :func:`schedule.outlook`), plus the
        run queue."""
        specs = load_projects()
        records = load_records()
        return {**schedule.outlook(specs, records), "queue": self._queue_payload(records, specs)}


_H = FabrikantHandler
_PROJECT = "/api/projects/<name>"
_DECISION = DECISIONS_PATH + "/<id>"
_CONNECTION = auth.CONNECTIONS_PREFIX + "/<name>"
_ONETIME = "/api/schedule/onetime"

#: Every route of the HTTP API; ``docs/api.md`` is generated from it (``scripts/docgen.py``).
ROUTES: tuple[Route, ...] = (
    # Login and liveness
    Route("GET", "/api/health", _H._get_health, "Liveness"),
    Route("GET", "/api/session", _H._get_session, "Auth mode and, when logged in, user, role and CSRF token"),
    Route(
        "POST",
        "/api/login",
        _H._login,
        "Log in with a local user; sets the session cookie (`FABRIKANT_AUTH=local`)",
        body='{"user","password"}',
    ),
    Route("POST", "/api/logout", _H._logout, "End the session"),
    Route("GET", oidc.LOGIN_PATH, _H._get_oidc_login, "Redirect to the identity provider (`FABRIKANT_AUTH=oidc`)"),
    Route(
        "GET",
        oidc.CALLBACK_PATH,
        _H._get_oidc_callback,
        "Return from the identity provider (`FABRIKANT_AUTH=oidc`)",
        query="code=&state=",
    ),
    # Projects, specs, templates
    Route(
        "GET",
        "/api/projects",
        _H._get_projects,
        "Projects + loops + last run + github/notify; `pending_approvals` = runs awaiting a human decision, "
        "`queued_resumes` = approved runs waiting for a slot (as in `/api/schedule`)",
    ),
    Route(
        "GET",
        f"{_PROJECT}/spec",
        _H._get_spec,
        "Full (expanded) spec + `_hash` (optimistic lock). With `raw=1` the unexpanded spec (vars verbatim, "
        "`use:`/`insert:` un-inlined, all loop keys): the draft source for the UI graph editor",
        query="raw=",
    ),
    Route(
        "PUT",
        f"{_PROJECT}/spec",
        _H._put_spec,
        "Spec edit (graph view): merge + delete loops per loop, set top-level fields; `base_hash` ≠ current hash "
        "→ 409. Validation + atomic write, comments preserved",
        body='{"loops"?,"remove_loops"?,"description"?,"max_parallel"?,"base_hash"?}',
    ),
    Route("GET", f"{_PROJECT}/spec.yaml", _H._get_spec_file, "The spec file as it is on disk (YAML)"),
    Route(
        "GET",
        "/api/templates/<name>/params",
        _H._get_template_params,
        "Parameters (`params:` block) of a loop template; with `project`, project-local templates take precedence",
        query="project=",
    ),
    Route("GET", f"{_PROJECT}/branches", _H._get_branches, "Available branches + current branch (ADR 0004)"),
    Route(
        "POST",
        f"{_PROJECT}/branch",
        _H._post_branch,
        "Switch the target branch (override, ADR 0004)",
        body='{"branch"}',
    ),
    Route(
        "POST",
        f"{_PROJECT}/state",
        _H._post_state,
        "Set `active`/`paused`/`disabled` for a project (or loop) (ADR 0019)",
        body='{"state","loop"?,"until"?}',
    ),
    # Runs
    Route(
        "GET",
        "/api/runs",
        _H._runs_response,
        "Run list, newest first (`limit`). With any of `q`, `from`, `to`, `status`, `failure_kind`, `loop` or "
        "`cursor`, the history search: free text (run ID, loop, trigger, status, note, step summaries; not the "
        "log), date range, status/failure class (comma-separated)/loop; cursor-paginated → `{runs, next_cursor}` "
        "(ADR 0034, 0035)",
        query="project=&limit=&q=&from=&to=&status=&failure_kind=&loop=&cursor=",
    ),
    Route(
        "POST",
        "/api/runs",
        _H._post_run,
        "Start a run; if the project is running, it is queued (202, `queued: true`, record status `queued`) and "
        "starts with priority over trigger runs (ADR 0015). The response contains `run_id`",
        body='{"project","loop","note"?,"vars"?}',
    ),
    Route(
        "GET",
        "/api/run/<id>",
        _H._get_run,
        "Run record (steps, output) + `cost`: token/cost sum from the step usages, broken down per step and "
        "backend; `unpriced_steps` > 0 = the backend reported no cost (the sum is a lower bound). An approved run "
        "waiting for a slot (`approval_queued`) also has `queued_resume` (its entry of `queue.queued_resumes`)",
        query="project=",
    ),
    Route(
        "GET", "/api/run/<id>/log", _H._run_log, "Raw run log as plain text (tail via `lines`)", query="project=&lines="
    ),
    Route(
        "GET",
        "/api/run/<id>/stream",
        _H._run_stream,
        "Live log + status changes as server-sent events (`log`/`status`/`end`); reconnect via `Last-Event-ID` "
        "(byte offset); secrets redacted (ADR 0038)",
        query="project=&offset=",
    ),
    Route(
        "GET",
        "/api/run/<id>/transcript",
        _H._run_transcript,
        "Agent turns (prompt, tool calls, answers) from the SessionLog, paginated (ADR 0038)",
        query="project=&after=&limit=",
    ),
    Route(
        "GET",
        "/api/run/<id>/events",
        _H._run_events,
        "Full session log as `{events, checkpoints, artifacts}` (all event kinds, redacted `data` as a JSON "
        "string) from the run-store database. Backs the web UI trace view",
        query="project=",
    ),
    # Schedule, approvals, retry chains
    Route(
        "GET",
        APPROVALS_PATH,
        _H._get_approvals,
        "Approvals inbox (ADR proposal 0078): open decision requests and run gates across projects, "
        "longest-waiting first; ids are namespaced (`dr_…`, `run:<id>`), each item has `kind`, "
        "`project`, `requested_at`, `link` and `actions`. With `status` other than `open`: past decision requests, "
        "newest first, cursor-paged (`next_cursor`), with `decided_by`, `decided_at`, `note`, `result`",
        query="project=&kind=&status=&limit=&cursor=",
    ),
    Route(
        "GET",
        "/api/schedule",
        _H._get_schedule,
        "Schedule view: all cron loops with next fire times (`next`, `next_due`), last cron fire of this server process "
        "(`last_fire`: `at`, `due`, `late_s`), last run, state + scheduled one-time overrides; "
        "`queue` = the actual queue (running/waiting/approvals, worker pool, slot context; `queue.loops` = loops "
        "with their own `max_parallel`: limit, running, waiting). `queue.approval` = runs awaiting a human decision; "
        "`queue.queued_resumes` = approved runs waiting for a slot (`waits_for` loop/project/run, `limit`, `running`, "
        "`position`, `waiting`, `approved_by`, `approved_at`)",
    ),
    Route(
        "POST",
        _ONETIME,
        _H._post_onetime,
        "Schedule a one-time run (`when`: `15:05` · `in 10 min` · ISO-8601); replaces an existing entry per "
        "loop; the scheduler fires it (disabled → dropped, paused → runs)",
        body='{"project","loop","when","note"?}',
    ),
    Route("DELETE", _ONETIME, _H._delete_onetime, "Remove a scheduled one-time run", body='{"project","loop"}'),
    Route(
        "POST",
        "/api/approve",
        _H._post_approve,
        "Pass a run gate: approves the `step_run` decision request the run waits on (ADR 0078); human principals "
        "only (`403` for `FABRIKANT_TOKEN`), `409` if the run waits on a request of another kind; the response "
        "contains `resumed` (bool)",
        body='{"project","run_id","note"?}',
    ),
    Route(
        "POST",
        "/api/reject",
        _H._post_reject,
        "Reject a run gate: rejects the run's `step_run` decision request, which ends the run; `note` (why) is "
        "required (`400` without), human principals only (`403`); the response contains `resumed` (bool)",
        body='{"project","run_id","note"}',
    ),
    Route(
        "GET",
        "/api/retry-chains",
        _H._get_retry_chains,
        "Retry chains (ADR 0036), e.g. the shelved ones",
        query="project=&state=",
    ),
    Route(
        "POST",
        "/api/retry-chains/dismiss",
        _H._post_chain_dismiss,
        "Dismiss a retry chain",
        body='{"project","loop","trigger_key"}',
    ),
    Route(
        "POST",
        "/api/retry-chains/retry-now",
        _H._post_chain_retry,
        "Start an exhausted retry chain again with a full budget",
        body='{"project","loop","trigger_key"}',
    ),
    # Chat and settings
    Route(
        "POST",
        "/api/chat",
        _H._post_chat,
        "Chat (command or LLM); answers with `req_id`",
        body='{"message","project"?,"req_id"?}',
    ),
    Route(
        "POST", "/api/chat/cancel", _H._post_chat_cancel, "Cancel a running chat request (UI button)", body='{"req_id"}'
    ),
    Route("GET", "/api/llm", _H._get_llm, "LLM providers (with their models, never the key) + active provider/model"),
    Route(
        "POST",
        "/api/llm",
        _H._post_llm,
        "Set the active LLM provider and model (persisted)",
        body='{"provider", "model"}',
    ),
    Route(
        "GET",
        auth.CONNECTIONS_PREFIX,
        _H._get_connections,
        "Named connections without their secrets, plus the selectable drivers (ADR 0052)",
    ),
    Route(
        "PUT",
        _CONNECTION,
        _H._connection_put,
        "Create or change a connection; a missing `secret` keeps the stored one, `clear_secret` deletes it; "
        "a missing `models` keeps the stored model list",
        body='{"kind","secret"?,"clear_secret"?,"models"?,...}',
    ),
    Route("DELETE", _CONNECTION, _H._delete_connection, "Delete a connection"),
    Route(
        "POST",
        _CONNECTION + "/test",
        _H._post_connection_test,
        "Test a stored connection without a model call (HTTP: model list or one ping; CLI installed; backend health); "
        "`kind` (`agent`/`llm`) picks between connections of the same name → `{ok, detail, elapsed_ms, verified}`",
        query="kind=",
    ),
    # Decision requests (ADR proposal 0078)
    Route(
        "GET",
        DECISIONS_PATH,
        _H._list_decisions,
        "Decision requests, without their subject: `status` comma-separated (`open` = `pending`, the default; "
        "`all`), `kind`, `project`, `run_id`; pending ones oldest first, decided ones newest first (`order` "
        "overrides); keyset-paged → `{items, next_cursor}`",
        query="status=&kind=&project=&run_id=&order=&limit=&cursor=",
    ),
    Route(
        "POST",
        DECISIONS_PATH,
        _H._create_decision,
        "Create a decision request; the kind validates the subject (complete or refused) → `{id, status}`",
        body='{"kind","subject","project"?,"context"?}',
    ),
    Route(
        "GET",
        _DECISION,
        _H._get_decision,
        "One request with its rendered review and `stale_reason`; a pending one found stale is stored `stale` "
        "(its run ends)",
    ),
    Route(
        "GET",
        f"{_DECISION}/file",
        _H._get_decision_file,
        "`git_push`: the full file at `base_sha` with the patch applied and `changed_lines`, derived on demand",
        query="path=",
    ),
    Route(
        "POST",
        f"{_DECISION}/respond",
        _H._respond_decision,
        "Answer a pending request: human operators only — a logged-in user, or the local operator without auth; "
        "never agents or the `FABRIKANT_TOKEN` machine credential (`403`); `note` required to reject; an approval "
        "applies the subject at once (`applied`/`failed`/`stale`) and wakes the waiting run. `human_input`: "
        "`response` is the answer (one of the subject's `choices` or a text, `reject` included); "
        '`{"action": "give_up", "note"}` gives up',
        body='{"response"|"action","note"?}',
    ),
    Route(
        "POST",
        f"{_DECISION}/withdraw",
        _H._withdraw_decision,
        "Withdraw a pending request (its source or an operator); wakes the waiting run",
        body='{"reason"?}',
    ),
    # Project memory (ADR 0079)
    Route(
        "GET",
        MEMORIES_PATH,
        _H._list_memories,
        "Project memories: the current version of each, newest first, without the body; `status` `active` (default), "
        "`expired` or `all`, `project`, `kind`; keyset-paged → `{items, next_cursor}`. Written only through "
        "`memory_change` decision requests",
        query="project=&status=&kind=&limit=&cursor=",
    ),
    Route(
        "GET",
        f"{MEMORIES_PATH}/<id>",
        _H._get_memory,
        "One memory: `memory` (the current version), `history` (every version, newest first) and `open_requests`",
    ),
    # KPIs
    Route(
        "GET",
        "/api/kpis",
        _H._get_kpis,
        "Factory KPIs ([roadmap](roadmap.md#factory-kpis-draft-5-the-definitions-fabrikant-aims-to-compute)) per "
        "project/loop + total: cycle time (start → accept, successful runs: avg/median/max), judge veto rate (runs "
        "with a review and `changes_requested`), defect escape (proxy: an outcome failure after an earlier "
        "successful run of the same loop = escaped; runs with a red `verify`/veto/outcome failure otherwise = "
        "caught). Also per group: `failed` (status `fail`/`error`), `runtime_s` (count/sum/mean/max over all "
        "finished runs) and `cost` (tokens, `cost_usd`, `unpriced_steps` as in `/api/kpis/costs`). Rates are "
        "`null` without data",
        query="project=&from=&to=",
    ),
    Route(
        "GET",
        "/api/kpis/costs",
        _H._get_costs,
        "Cost rollup per project (runs, tokens, `cost_usd`, per backend) over the period (`from`/`to` as in the "
        "history, `to` as a date = the whole day) + total; the run list carries `cost` per row",
        query="project=&from=&to=",
    ),
    Route(
        "GET",
        "/api/kpis/dashboard",
        _H._get_dashboard,
        "Chart data of the dashboard view over the period: `total` (as in `/api/kpis`), `statuses`, `failure_kinds`, "
        "`series` (per UTC `day` or `month`, see `granularity`), `loops`, `shipped_commits` and `approvals` "
        "(approved/rejected/pending/rate)",
        query="project=&from=&to=",
    ),
    Route(
        "GET",
        "/api/metrics",
        _H._get_metrics,
        "Prometheus text format: server metrics and the KPIs as `fabrikant_kpi_*{project,loop}` gauges",
    ),
    # Intake from other servers
    Route(
        "POST",
        webhook.WEBHOOK_PATH_PREFIX + "<project>/<loop>",
        _H._webhook,
        "Start a run from an `on_webhook` trigger ([triggers](triggers.md))",
        signed=True,
    ),
    Route(
        "POST",
        alerts.ALERT_PATH_PREFIX + "<project>/<loop>",
        _H._alert,
        "Start a triage run from an `on_alert` trigger ([triggers](triggers.md))",
        signed=True,
    ),
)


EXIT_SIGNALS = (signal.SIGTERM, signal.SIGHUP)


def _exit_on_signals() -> None:
    """SIGTERM/SIGHUP (systemd stop, terminal closed) → `SystemExit`, so `finally`/
    `atexit` run; the Python default would end the process without cleanup."""

    def _exit(signum, _frame):
        raise SystemExit(128 + signum)

    for sig in EXIT_SIGNALS:
        signal.signal(sig, _exit)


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


def _check_sandbox_runtime() -> None:
    """At start, before the first run: report why the isolated runtime cannot work, and remove its orphans.

    Never fails the start: a runtime problem fails the sandboxed steps (class `environment`), not the server."""
    try:
        runtime = create_runtime()
    except sandbox.SandboxError as e:
        print(t("server.sandbox_runtime_problem", name=registry.configured_runtime(), problem=e))
        return
    if problem := runtime.diagnose():
        print(t("server.sandbox_runtime_problem", name=runtime.name, problem=problem))
    if n := runtime.sweep():
        print(f"[fabrikant] removed {n} orphaned sandbox executions")


def _pending_spec_changes() -> dict[str, list[dict[str, str]]]:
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


def _migrate_spec_proposals() -> None:
    """Move the old pending JSON spec proposals into ``spec_change`` requests (once; idempotent)."""
    try:
        for done in spec_proposals.migrate_pending():
            if done.request_id:
                print(t("server.proposal_migrated", id=done.proposal_id, request=done.request_id))
            else:
                print(t("server.proposal_not_migrated", id=done.proposal_id, reason=done.reason))
    except DecisionError as e:  # a store failure: the proposals wait for the next start
        print(t("server.proposals_not_migrated", error=e))


def serve(port: int | None = None, host: str | None = None):
    """Start the server. A non-loopback bind without auth raises ``auth.AuthError`` (ADR 0030); a sandbox
    runtime chosen while the sandbox is off raises ``sandbox.SandboxError``; a checkpoint store run jobs cannot reach raises
    ``runartifacts.ArtifactStoreError``."""
    # Signal handlers as early as possible: even a SIGTERM/SIGHUP during setup
    # (auth check, worktree cleanup, requeue) should trigger an orderly end.
    _exit_on_signals()
    host = host or os.environ.get("FABRIKANT_HOST", "").strip() or config.DEFAULT_HOST
    port = config.serve_port(port)
    auth.check_bind(host)
    from .copilot import mcp_http  # local: the copilot's tools import the MCP server, which imports chat

    mcp_http.check_config()  # no chat MCP endpoint without authentication (ADR 0064 "Profiles")
    if auth.mode() == auth.MODE_OIDC:
        oidc.check_ready()  # report a missing extra/config early instead of at the first login
    registry.check_sandbox_switch()  # a chosen runtime with the sandbox off would run everything on the host
    for warning in runartifacts.check_setup():  # the checkpoint store (ADR 0082): refuses what run jobs cannot reach
        print(warning)
    server = ThreadingHTTPServer((host, port), FabrikantHandler)
    if listener := mcp_http.start_listener():  # the chat MCP endpoint's own listener, only that path
        host_port = listener.server_address[:2]
        print(t("server.chat_mcp_listening", address=f"{host_port[0]}:{host_port[1]}"))
    if sandbox.sandbox_enabled():
        _check_sandbox_runtime()
    reap_orphaned_runs()  # before scheduler/worker: no 'running' corpses from the previous run
    for wt in cleanup_orphaned_worktrees():  # Reste gecrashter Runs (ADR 0028)
        print(f"[fabrikant] removed orphaned worktree: {wt}")
    # Register the priority waiters first, THEN start the scheduler — otherwise
    # its first poll grabs the lock before the queued runs.
    for rid in migrate_waiting_runs():  # ADR 0078 stage 2: open escalation runs wait on a human_input request
        print(t("server.escalation_migrated", run_id=rid))
    _migrate_spec_proposals()  # ADR 0078 stage 3: the old JSON proposals become spec_change requests
    for rid in step_run.migrate_waiting_runs():  # ADR 0078 stage 2: open run gates wait on a step_run request
        print(t("server.gate_migrated", run_id=rid))
    set_decision_waker(wake_waiting_run)  # a gate decided while its run was still pausing is woken after the pause
    start_decision_recovery()  # in the background: interrupted effects wake their runs themselves once settled
    for rid in requeue_approved_runs():
        print(t("server.approval_still_waiting", run_id=rid))
    for rid in requeue_queued_runs():
        print(t("server.queued_still_waiting", run_id=rid))
    sched = Scheduler()
    sched.start()
    workers = config.configured_workers()
    print(
        f"fabrikant: http://{host}:{port}  (Auth: {auth.mode()}, Specs: {config.PROJECTS_DIR} (+ FABRIKANT_PROJECTS_PATH, registrierte Zielrepos), Runs: {config.RUNS_DIR}, Workers: {workers})"
    )
    try:
        with contextlib.suppress(KeyboardInterrupt):
            server.serve_forever()
    finally:
        _shutdown()


def _shutdown() -> None:
    """Server end: drain the system lane, then kill every step process group — the kill always runs.

    Order: drain first, kill second. The running system-lane runs (token refresh, merge checks) are short and
    should end with their real result; killing first would turn each of them into a failed run, and the drain
    would then only wait for the failures to be written. Queued system-lane runs are dropped, not started.

    The kill is guaranteed: a second SIGTERM/SIGHUP/Ctrl+C during the drain raises inside it (an impatient
    operator cuts the wait short), and the inner ``finally`` still kills the step process groups, which run
    in their own process groups (procs) and would otherwise keep running orphaned on the host. Further exit
    signals are ignored while the kill runs, so it is not interrupted halfway (the handlers are restored after it)."""
    try:
        shutdown_launcher()
    finally:
        previous = _ignore_exit_signals()
        try:
            if n := procs.kill_all():
                print(f"[fabrikant] {n} laufende Step-Prozessgruppe(n) beendet")
        finally:
            for sig, handler in previous.items():
                if handler is not None:  # None: installed outside Python, cannot be restored
                    signal.signal(sig, handler)


def _ignore_exit_signals() -> dict:
    """Ignore SIGTERM/SIGHUP/SIGINT for the final kill; returns the previous handlers to restore afterwards."""
    previous = {}
    for sig in (*EXIT_SIGNALS, signal.SIGINT):
        with contextlib.suppress(ValueError):  # not the main thread: nothing to shield
            previous[sig] = signal.signal(sig, signal.SIG_IGN)
    return previous
