"""HTTP API + UI (ThreadingHTTPServer, default 127.0.0.1; auth/roles: ADR 0030)."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import signal
import urllib.parse
from http.server import ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

from .. import (
    alerts,
    auth,
    config,
    egress,
    mcp_hosted,
    observability_live,
    oidc,
    procs,
    retry_chains,
    runartifacts,
    sandbox,
    secrets,
    spec_proposals,
    webhook,
)
from ..chat import (
    requeue_approved_runs,
    start_decision_recovery,
    wake_waiting_run,
)
from ..decisions import step_run
from ..decisions.model import DecisionError
from ..engine import (
    requeue_queued_runs,
    set_decision_waker,
    shutdown_launcher,
)
from ..execution import registry
from ..execution.registry import create_runtime
from ..gitops import cleanup_orphaned_worktrees
from ..i18n import t
from ..logsetup import configure_logging
from ..memory import gateway as memory_gateway
from ..routes import Route, find_route
from ..runs import (
    reap_orphaned_runs,
)
from ..scheduler import Scheduler
from ..steps.escalation import migrate_waiting_runs
from . import payloads as server_payloads
from . import streaming as server_streaming
from .endpoints_auth import INTAKE_PATH_PREFIXES, AuthEndpointsMixin
from .endpoints_chat import ChatEndpointsMixin
from .endpoints_connections import ConnectionEndpointsMixin
from .endpoints_decisions import DecisionEndpointsMixin
from .endpoints_mcp import TOKENS_PATH, McpEndpointsMixin
from .endpoints_projects import ProjectEndpointsMixin
from .endpoints_runs import RunEndpointsMixin

_logger = logging.getLogger(__name__)

DECISIONS_PATH = "/api/decision-requests"
MEMORIES_PATH = "/api/memories"
APPROVALS_PATH = "/api/approvals"
CHAT_SESSIONS_PATH = "/api/chat/sessions"
# INTAKE_PATH_PREFIXES (own HMAC auth, reachable via the tunnel host) lives with the auth endpoints.


class FabrikantHandler(
    AuthEndpointsMixin,
    DecisionEndpointsMixin,
    ProjectEndpointsMixin,
    RunEndpointsMixin,
    ChatEndpointsMixin,
    ConnectionEndpointsMixin,
    McpEndpointsMixin,
):
    """HTTP handler: plumbing/dispatch in this class, endpoints in the ``endpoints_*`` mixins."""

    server_version = "fabrikant/0.3"

    def log_message(self, format: str, *args: object) -> None:  # quieter (name as in the base class)
        pass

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
            return origin.rstrip("/") in (
                f"http://{host}",  # NOSONAR # local UI origin check (loopback HTTP server)
                f"https://{host}",
            )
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

    def _static(self, rel: str):
        """Serve a UI file from ``WEB_DIR`` (serving: :func:`fabrikant.server.streaming.serve_static`)."""
        server_streaming.serve_static(self, rel)

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_PUT(self):
        self._dispatch("PUT")

    def do_DELETE(self):
        self._dispatch("DELETE")

    def _dispatch(self, method: str) -> None:
        """Serve a request by ``ROUTES``. Signed routes authenticate themselves; bearer routes too, after the tunnel
        check; everything else passes the tunnel and auth checks first, also unknown paths. An unknown GET is a UI
        file."""
        path = self.path.split("?")[0]
        found = find_route(ROUTES, method, path)
        if found is None or not found.route.signed:
            if self._tunnel_blocked(path):
                self._json({"error": t("api.unknown_route")}, 404)
                return
            if not (found is not None and found.route.bearer) and not self._gate(method, path):
                return
        if found is not None:
            found.route.handler(self, *found.args)
        elif method == "GET":
            self._static(path.lstrip("/"))
        else:
            self._json({"error": t("api.unknown_route")}, 404)

    def _run_stream(self, rid: str):
        """GET /api/run/<id>/stream (serving: :func:`fabrikant.server.streaming.serve_run_stream`)."""
        server_streaming.serve_run_stream(self, rid)

    def _run_transcript(self, rid: str):
        """GET /api/run/<id>/transcript (serving: :func:`fabrikant.server.streaming.serve_run_transcript`)."""
        server_streaming.serve_run_transcript(self, rid)

    def _run_events(self, rid: str):
        """GET /api/run/<id>/events (serving: :func:`fabrikant.server.streaming.serve_run_events`)."""
        server_streaming.serve_run_events(self, rid)

    def _query_param(self, name: str) -> str | None:
        """Last value of the query parameter `name` (URL-decoded) or None."""
        vals = parse_qs(urlsplit(self.path).query).get(name)
        return vals[-1] or None if vals else None

    def _runs_response(self):
        """GET /api/runs (payload shaping: :func:`fabrikant.server.payloads.runs_response`)."""
        params = {k: v[-1] for k, v in parse_qs(urlsplit(self.path).query, keep_blank_values=True).items()}
        payload, code = server_payloads.runs_response(params)
        self._json(payload, code)

    def _llm_payload(self):
        """Provider list for the UI (shaping: :func:`fabrikant.server.payloads.llm_payload`)."""
        return server_payloads.llm_payload()

    def _chain_payload(self, chain: retry_chains.RetryChain) -> dict:
        """A retry chain for the UI (shaping: :func:`fabrikant.server.payloads.chain_payload`)."""
        return server_payloads.chain_payload(chain)

    def _run_retry_info(self, r: dict, spec: dict | None = None, *, spec_loaded: bool = False) -> dict | None:
        """Retry-chain info for a run (shaping: :func:`fabrikant.server.payloads.run_retry_info`)."""
        if spec_loaded:
            return server_payloads.run_retry_info(r, spec, spec_loaded=True)
        return server_payloads.run_retry_info(r)

    def _projects_payload(self):
        """Project list for the UI (shaping: :func:`fabrikant.server.payloads.projects_payload`)."""
        return server_payloads.projects_payload()

    def _queue_payload(self, records: list[dict], specs: dict[str, dict]) -> dict:
        """Queue snapshot for the schedule view (shaping: :func:`fabrikant.server.payloads.queue_payload`)."""
        return server_payloads.queue_payload(records, specs)

    @staticmethod
    def _loop_limit_payload(specs: dict[str, dict], snap: dict) -> list[dict]:
        """Loops with their ``max_parallel`` (shaping: :func:`fabrikant.server.payloads.loop_limit_payload`)."""
        return server_payloads.loop_limit_payload(specs, snap)

    def _schedule_payload(self) -> dict:
        """GET /api/schedule payload (shaping: :func:`fabrikant.server.payloads.schedule_payload`)."""
        return server_payloads.schedule_payload()


_H = FabrikantHandler
_PROJECT = "/api/projects/<name>"
_ID = "/<id>"
_DECISION = DECISIONS_PATH + _ID
_CHAT_SESSION = CHAT_SESSIONS_PATH + _ID
_CONNECTION = auth.CONNECTIONS_PREFIX + "/<name>"
_ONETIME = "/api/schedule/onetime"

#: Every route of the HTTP API; ``docs/api.md`` is generated from it (``scripts/docgen.py``).
ROUTES: tuple[Route, ...] = (
    # Login and liveness
    Route("GET", "/api/health", _H._get_health, "Liveness"),
    Route("GET", "/api/openapi.json", _H._get_openapi, "OpenAPI 3.1 document of this HTTP API"),
    Route("GET", "/api/docs", _H._get_api_docs, "Interactive API documentation"),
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
        "POST",
        "/api/projects",
        _H._post_projects,
        "Register the fabrikant spec of a target repository (ADR 0047); `paused: true` registers it paused "
        "(ADR 0019) so reconcile triggers do not fire on a second instance",
        body='{"path","paused"?}',
    ),
    Route(
        "GET",
        _PROJECT,
        _H._get_project,
        "Project overview: spec source (path, kind, hash), repo/branch/root/folder, sandbox, worktree root, "
        "egress profile, max_parallel, roles/models from vars and agent steps (with the connection a run would "
        "use), path vars with an existence hint, and env variable names (never secret values)",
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
        f"{_PROJECT}/flow",
        _H._get_flow,
        "Flow map (ADR 0092): how issues and PRs travel between the project's loops — nodes (loops, entries, "
        "exits), hand-off edges with certainty, and active memories by loop and by issue",
    ),
    Route(
        "GET",
        "/api/templates/<name>/params",
        _H._get_template_params,
        "Parameters (`params:` block) of a loop template; with `project`, project-local templates take precedence",
        query="project=",
    ),
    Route(
        "GET",
        f"{_PROJECT}/model-stats",
        _H._get_model_stats,
        "Run outcome statistics per loop and builder model: pass rate excluding environment/transient "
        "failures, failures by step and kind, review/fix rounds, cost/tokens and duration percentiles",
        query="loop=&since=",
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
        "`cursor`, the history search: free text (run ID, loop, trigger, status, note, who started it, step summaries; not the "
        "log), date range, status/failure class (comma-separated)/loop; cursor-paginated → `{runs, next_cursor}`; each row "
        "has the run's issue or PR as `item` (`{kind, number, title}` or `null`) and the `failed_step` (ADR 0034, 0035)",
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
        "backend; `unpriced_steps` > 0 = the backend reported no cost (the sum is a lower bound). When the run's "
        "spec snapshot is available, `chain` lists the loop's planned steps in order (`name`, `type`, `repeat`). "
        "An approved run waiting for a slot (`approval_queued`) also has `queued_resume` (its entry of "
        "`queue.queued_resumes`)",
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
        "/api/run/<id>/live",
        _H._run_live,
        "Live run view: the recent pipeline events of a run in this process (bounded, redacted, oldest first; "
        "empty for a run not seen since the server started) (ADR 0091)",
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
        "/api/start",
        _H._get_start,
        "Start page over all projects: `active` (running and queued runs, also approved ones waiting for a slot), `failed` (failed runs of the last "
        "`window_days` days that no later run of the loop took over and no later run merged, one per issue or PR), "
        "`finished` (last passed runs), each as rows of the `/api/runs` search, and `planned` (next cron fires of "
        "active loops and scheduled one-time runs: `project`, `loop`, `next_due`)",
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
        "POST",
        "/api/run/<id>/cancel",
        _H._post_cancel,
        "Record a cancel request for a run (ADR 0098); the orchestrator stops the execution and books the run "
        "as `canceled` (operator role). Only records the request — the response contains `status`, "
        "`cancel_requested` (always true) and `cancelled` (true once the run is booked `canceled`)",
        body='{"project"?,"note"?}',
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
        "Chat (command or LLM): one turn of a stored chat session (#740). Without `session` a new one starts, with "
        "`project` as its scope; the answer has `session` and `req_id`. `404`: not one of the caller's sessions; `409`: "
        "the session is still answering, or belongs to another project",
        body='{"message","project"?,"req_id"?,"session"?}',
    ),
    Route(
        "POST",
        "/api/chat/cancel",
        _H._post_chat_cancel,
        "Cancel the caller's running chat request (UI button); recorded in the store, so any server process stops it. "
        "The answer has `ok` and `session`",
        body='{"req_id"}',
    ),
    Route(
        "GET",
        CHAT_SESSIONS_PATH,
        _H._list_chat_sessions,
        "The caller's own chat sessions, last used first (`running`: a turn is being answered); keyset-paged → "
        "`{sessions, next_cursor}`",
        query="project=&limit=&cursor=",
    ),
    Route(
        "GET",
        _CHAT_SESSION,
        _H._get_chat_session,
        "One of the caller's chat sessions with its `turns` (message, answer, status, tool calls), secrets masked; "
        "`404` for any other",
    ),
    Route(
        "DELETE",
        _CHAT_SESSION,
        _H._delete_chat_session,
        "Delete one of the caller's chat sessions with its turns; a running turn is stopped",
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
        "a missing `models` keeps the stored model list. A `claude_code` connection uses its secret "
        "only with `auth_mode` (`api_key` or `subscription`); a missing `auth_mode` keeps the stored one, an empty "
        "one is refused together with a secret. A driver change cannot keep a stored secret",
        body='{"kind","secret"?,"clear_secret"?,"models"?,"auth_mode"?,...}',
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
        "finished runs), `cost` (tokens, `cost_usd`, `unpriced_steps` as in `/api/kpis/costs`) and `rounds` "
        "(fix rounds from stored gate-fix and `pr_review` extra records, with `rounds_by_step`, "
        "`round_duration_s` and `round_duration_s_by_step`; round durations cover fix sessions in seconds, "
        "gate re-run excluded), `step_cpu_seconds` (count/total/avg/max) and `step_memory_peak_bytes` (count/avg/max, "
        "no total: a sum of peaks means nothing) of sampled step pods. Rates are `null` without data",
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
        "/api/observability/alerts",
        _H._get_alerts,
        "Alert tail: the newest warning/error events of this process (run-log lines and process log), "
        "redacted, oldest first; `limit` caps the count (ADR 0091)",
        query="limit=",
    ),
    Route(
        "GET",
        "/api/observability/kill-switch",
        _H._get_kill_switch,
        "Orchestrator kill-switch (`FABRIKANT_KILL_SWITCH`): `enabled`, `consequence`, `tripped`, `blocked` "
        "and the audited `decisions` (ADR 0091)",
    ),
    Route(
        "GET",
        "/api/metrics",
        _H._get_metrics,
        "Prometheus text format: server metrics, KPIs, per-step durations, agent-backend and egress "
        "request metrics (see [metrics](metrics.md))",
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
    # Hosted MCP profile (ADR 0064) and its per-user API tokens
    Route(
        "POST",
        mcp_hosted.PATH,
        _H._post_mcp,
        "MCP over streamable HTTP for any MCP client (`FABRIKANT_MCP_HTTP=1`, needs authentication); "
        "`Authorization: Bearer <API token>`, tools by the token user's role ([MCP](mcp.md#hosted-profile))",
        body="JSON-RPC",
        bearer=True,
    ),
    Route(
        "POST",
        memory_gateway.PATH,
        _H._post_memory_gateway,
        "One memory read of an agent session, made by the memory gateway (ADR 0095): "
        "`Authorization: Bearer <FABRIKANT_MEMORY_GATEWAY_TOKEN>` and the session's run token; 404 when unset",
        body="JSON",
        bearer=True,
        docs_auth="gateway credential + run token",
    ),
    Route("GET", mcp_hosted.PATH, _H._mcp_not_allowed, "`405`: no server-initiated stream (stateless)", bearer=True),
    Route("DELETE", mcp_hosted.PATH, _H._mcp_not_allowed, "`405`: no MCP session (stateless)", bearer=True),
    Route(
        "GET",
        TOKENS_PATH,
        _H._get_tokens,
        "The caller's API tokens (never their secrets); an admin may pass `user` or `all=1`",
        query="user=&all=",
    ),
    Route(
        "POST",
        TOKENS_PATH,
        _H._post_token,
        "Create an API token for the hosted MCP endpoint; the answer holds its `secret`, shown only once. "
        "`user` other than the caller: admin",
        body='{"name"?,"expires_days"?,"user"?}',
    ),
    Route("DELETE", TOKENS_PATH + _ID, _H._delete_token, "Revoke an API token (own; any as admin)"),
)


EXIT_SIGNALS = (signal.SIGTERM, signal.SIGHUP)


def _exit_on_signals() -> None:
    """SIGTERM/SIGHUP (systemd stop, terminal closed) → `SystemExit`, so `finally`/
    `atexit` run; the Python default would end the process without cleanup."""

    def _exit(signum, _frame):
        raise SystemExit(128 + signum)

    for sig in EXIT_SIGNALS:
        signal.signal(sig, _exit)


def _check_sandbox_runtime() -> None:
    """At start, before the first run: report why the isolated runtime cannot work, and remove its orphans.

    A runtime problem is normally a warning: it fails the sandboxed steps (class `environment`), not the
    server. An unreachable Kubernetes API at startup raises :class:`sandbox.SandboxError` (logged first),
    so the process exits non-zero with the endpoint and causes in its log, unless
    ``FABRIKANT_K8S_API_REQUIRED=false``."""
    try:
        runtime = create_runtime()
    except sandbox.SandboxError as e:
        _logger.warning(t("server.sandbox_runtime_problem", name=registry.configured_runtime(), problem=e))
        return
    try:
        problem = runtime.diagnose()
    except sandbox.SandboxError as e:
        _logger.error(t("server.sandbox_runtime_problem", name=runtime.name, problem=e))
        raise
    if problem:
        _logger.warning(t("server.sandbox_runtime_problem", name=runtime.name, problem=problem))
    if runtime.name in egress.LOCAL_RUNTIMES and not problem:
        _ensure_egress_proxies()
    if n := runtime.sweep():
        _logger.info("removed %s orphaned sandbox executions", n)


def _ensure_egress_proxies() -> None:
    """Start the local egress proxies at server start when they are down (logs the outcome; never fatal)."""
    for profile in egress.local_proxy_profiles():
        try:
            state = egress.ensure_running(profile)
        except egress.EgressProxyError as e:
            _logger.warning(t("server.egress_proxy_problem", proxy=profile.container, error=e))
        else:
            _logger.info(t("server.egress_proxy_ok", proxy=profile.container, state=state))


def _pending_spec_changes():
    """Backward-compatible alias (logic: :func:`fabrikant.server.payloads.pending_spec_changes`)."""
    return server_payloads.pending_spec_changes()


def _migrate_spec_proposals() -> None:
    """Move the old pending JSON spec proposals into ``spec_change`` requests (once; idempotent)."""
    try:
        for done in spec_proposals.migrate_pending():
            if done.request_id:
                _logger.info(t("server.proposal_migrated", id=done.proposal_id, request=done.request_id))
            else:
                _logger.warning(t("server.proposal_not_migrated", id=done.proposal_id, reason=done.reason))
    except DecisionError as e:  # a store failure: the proposals wait for the next start
        _logger.warning(t("server.proposals_not_migrated", error=e))


def serve(port: int | None = None, host: str | None = None):
    """Start the server. A non-loopback bind without auth raises ``auth.AuthError`` (ADR 0030); a sandbox
    runtime chosen while the sandbox is off raises ``sandbox.SandboxError``; an unreachable Kubernetes API at
    startup raises ``sandbox.SandboxError`` after logging the endpoint and causes if it is required; a
    checkpoint store run jobs cannot reach raises ``runartifacts.ArtifactStoreError``."""
    configure_logging()  # the server keeps the INFO default unless FABRIKANT_LOG_LEVEL says otherwise
    secrets.refresh_source_snapshot()  # prime store-free process-log redaction before any startup log (ADR 0091)
    # Signal handlers as early as possible: even a SIGTERM/SIGHUP during setup
    # (auth check, worktree cleanup, requeue) should trigger an orderly end.
    _exit_on_signals()
    host = host or os.environ.get("FABRIKANT_HOST", "").strip() or config.DEFAULT_HOST
    port = config.serve_port(port)
    auth.check_bind(host)
    auth.session_cookie_name()  # invalid FABRIKANT_COOKIE_NAME is refused at startup
    if cookie_warning := auth.cookie_name_warning():
        _logger.warning(cookie_warning)
    from ..copilot import mcp_http  # local: the copilot's tools import the MCP server, which imports chat

    mcp_http.check_config()  # no chat MCP endpoint without authentication (ADR 0064 "Profiles")
    mcp_hosted.check_config()  # nor the hosted MCP endpoint (ADR 0064 "Hosted profile")
    if auth.mode() == auth.MODE_OIDC:
        oidc.check_ready()  # report a missing extra/config early instead of at the first login
    registry.check_sandbox_switch()  # a chosen runtime with the sandbox off would run everything on the host
    for warning in runartifacts.check_setup():  # the checkpoint store (ADR 0082): refuses what run jobs cannot reach
        _logger.warning(warning)
    from ..specs import load_projects  # logs spec warnings, including push-identity installation checks

    load_projects()
    server = ThreadingHTTPServer((host, port), FabrikantHandler)
    if listener := mcp_http.start_listener():  # the chat MCP endpoint's own listener, only that path
        _logger.info(t("server.chat_mcp_listening", url=mcp_http.listener_url(listener)))
    if mcp_hosted.active():
        url = f"http://{host}:{port}{mcp_hosted.PATH}"  # NOSONAR # local loopback listener URL in log
        _logger.info(t("server.mcp_hosted", url=url))
    if sandbox.sandbox_enabled():
        _check_sandbox_runtime()
    reap_orphaned_runs()  # before scheduler/worker: no 'running' corpses from the previous run
    for wt in cleanup_orphaned_worktrees():  # remnants of crashed runs (ADR 0028)
        _logger.info("removed orphaned worktree: %s", wt)
    # Register the priority waiters first, THEN start the scheduler — otherwise
    # its first poll grabs the lock before the queued runs.
    for rid in migrate_waiting_runs():  # ADR 0078 stage 2: open escalation runs wait on a human_input request
        _logger.info(t("server.escalation_migrated", run_id=rid))
    _migrate_spec_proposals()  # ADR 0078 stage 3: the old JSON proposals become spec_change requests
    for rid in step_run.migrate_waiting_runs():  # ADR 0078 stage 2: open run gates wait on a step_run request
        _logger.info(t("server.gate_migrated", run_id=rid))
    set_decision_waker(wake_waiting_run)  # a gate decided while its run was still pausing is woken after the pause
    start_decision_recovery()  # in the background: interrupted effects wake their runs themselves once settled
    for rid in requeue_approved_runs():
        _logger.info(t("server.approval_still_waiting", run_id=rid))
    for rid in requeue_queued_runs():
        _logger.info(t("server.queued_still_waiting", run_id=rid))
    sched = Scheduler(observability_live.configure_kill_switch(os.environ))  # FABRIKANT_KILL_SWITCH
    sched.start()
    workers = config.configured_workers()
    _logger.info(
        "fabrikant: http://%s:%s  (Auth: %s, Specs: %s (+ FABRIKANT_PROJECTS_PATH, registered target repos), "  # NOSONAR # local loopback server URL
        "Runs: %s, Workers: %s)",
        host,
        port,
        auth.mode(),
        config.PROJECTS_DIR,
        config.RUNS_DIR,
        workers,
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
                _logger.info("terminated %s running step process group(s)", n)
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
