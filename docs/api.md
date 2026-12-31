<sub>📚 [Docs](README.md) › [Use it](README.md#-use-it)</sub>

# HTTP API

Served by `fabrikant serve` (default `127.0.0.1:8321`). The table is generated from the server's route table
(`fabrikant.server.handler.ROUTES`). Every other `GET` path serves a file of the web UI.

The same route table is published as an OpenAPI 3.1 document at `GET /api/openapi.json`; the footer's **api**
link opens the self-hosted interactive API explorer at `GET /api/docs` (no CDN, works under the server's CSP).
Both are ordinary read routes (`viewer` with login on, not public).

**Role** is the minimum role with login on (`FABRIKANT_AUTH=local` or `oidc`, [auth.md](auth.md)): `viewer` <
`operator` < `admin`. `public` needs no login. `signature` routes ignore session and token: they verify an HMAC
signature of the raw body ([triggers.md](triggers.md)).

<!-- [[[cog gen.api_routes() ]]] -->

| Route | Method | JSON body | Role | Description |
|---|---|---|---|---|
| `/api/health` | GET | — | public | Liveness |
| `/api/openapi.json` | GET | — | viewer | OpenAPI 3.1 document of this HTTP API |
| `/api/docs` | GET | — | viewer | Interactive API documentation |
| `/api/session` | GET | — | public | Auth mode and, when logged in, user, role and CSRF token |
| `/api/login` | POST | `{"user","password"}` | public | Log in with a local user; sets the session cookie (`FABRIKANT_AUTH=local`) |
| `/api/logout` | POST | — | viewer | End the session |
| `/api/login/oidc` | GET | — | public | Redirect to the identity provider (`FABRIKANT_AUTH=oidc`) |
| `/api/oidc/callback?code=&state=` | GET | — | public | Return from the identity provider (`FABRIKANT_AUTH=oidc`) |
| `/api/projects` | GET | — | viewer | Projects + loops + last run + github/notify; `pending_approvals` = runs awaiting a human decision, `queued_resumes` = approved runs waiting for a slot (as in `/api/schedule`) |
| `/api/projects` | POST | `{"path","paused"?}` | operator | Register the fabrikant spec of a target repository (ADR 0047); `paused: true` registers it paused (ADR 0019) so reconcile triggers do not fire on a second instance |
| `/api/projects/<name>` | GET | — | viewer | Project overview: spec source (path, kind, hash), repo/branch/root/folder, sandbox, worktree root, egress profile, max_parallel, roles/models from vars and agent steps (with the connection a run would use), path vars with an existence hint, and env variable names (never secret values) |
| `/api/projects/<name>/spec?raw=` | GET | — | viewer | Full (expanded) spec + `_hash` (optimistic lock). With `raw=1` the unexpanded spec (vars verbatim, `use:`/`insert:` un-inlined, all loop keys): the draft source for the UI graph editor |
| `/api/projects/<name>/spec` | PUT | `{"loops"?,"remove_loops"?,"description"?,"max_parallel"?,"base_hash"?}` | operator | Spec edit (graph view): merge + delete loops per loop, set top-level fields; `base_hash` ≠ current hash → 409. Validation + atomic write, comments preserved |
| `/api/projects/<name>/spec.yaml` | GET | — | viewer | The spec file as it is on disk (YAML) |
| `/api/projects/<name>/flow` | GET | — | viewer | Flow map (ADR 0092): how issues and PRs travel between the project's loops — nodes (loops, entries, exits), hand-off edges with certainty, and active memories by loop and by issue |
| `/api/templates/<name>/params?project=` | GET | — | viewer | Parameters (`params:` block) of a loop template; with `project`, project-local templates take precedence |
| `/api/projects/<name>/model-stats?loop=&since=` | GET | — | viewer | Run outcome statistics per loop and builder model: pass rate excluding environment/transient failures, failures by step and kind, review/fix rounds, cost/tokens and duration percentiles |
| `/api/projects/<name>/branches` | GET | — | viewer | Available branches + current branch (ADR 0004) |
| `/api/projects/<name>/branch` | POST | `{"branch"}` | admin | Switch the target branch (override, ADR 0004) |
| `/api/projects/<name>/state` | POST | `{"state","loop"?,"until"?}` | operator | Set `active`/`paused`/`disabled` for a project (or loop) (ADR 0019) |
| `/api/runs?project=&limit=&q=&from=&to=&status=&failure_kind=&loop=&cursor=` | GET | — | viewer | Run list, newest first (`limit`). With any of `q`, `from`, `to`, `status`, `failure_kind`, `loop` or `cursor`, the history search: free text (run ID, loop, trigger, status, note, who started it, step summaries; not the log), date range, status/failure class (comma-separated)/loop; cursor-paginated → `{runs, next_cursor}`; each row has the run's issue or PR as `item` (`{kind, number, title}` or `null`) and the `failed_step` (ADR 0034, 0035) |
| `/api/runs` | POST | `{"project","loop","note"?,"vars"?}` | operator | Start a run; if the project is running, it is queued (202, `queued: true`, record status `queued`) and starts with priority over trigger runs (ADR 0015). The response contains `run_id` |
| `/api/run/<id>?project=` | GET | — | viewer | Run record (steps, output) + `cost`: token/cost sum from the step usages, broken down per step and backend; `unpriced_steps` > 0 = the backend reported no cost (the sum is a lower bound). When the run's spec snapshot is available, `chain` lists the loop's planned steps in order (`name`, `type`, `repeat`). An approved run waiting for a slot (`approval_queued`) also has `queued_resume` (its entry of `queue.queued_resumes`) |
| `/api/run/<id>/log?project=&lines=` | GET | — | viewer | Raw run log as plain text (tail via `lines`) |
| `/api/run/<id>/stream?project=&offset=` | GET | — | viewer | Live log + status changes as server-sent events (`log`/`status`/`end`); reconnect via `Last-Event-ID` (byte offset); secrets redacted (ADR 0038) |
| `/api/run/<id>/transcript?project=&after=&limit=` | GET | — | viewer | Agent turns (prompt, tool calls, answers) from the SessionLog, paginated (ADR 0038) |
| `/api/run/<id>/live` | GET | — | viewer | Live run view: the recent pipeline events of a run in this process (bounded, redacted, oldest first; empty for a run not seen since the server started) (ADR 0091) |
| `/api/run/<id>/events?project=` | GET | — | viewer | Full session log as `{events, checkpoints, artifacts}` (all event kinds, redacted `data` as a JSON string) from the run-store database. Backs the web UI trace view |
| `/api/approvals?project=&kind=&status=&limit=&cursor=` | GET | — | viewer | Approvals inbox (ADR proposal 0078): open decision requests and run gates across projects, longest-waiting first; ids are namespaced (`dr_…`, `run:<id>`), each item has `kind`, `project`, `requested_at`, `link` and `actions`. With `status` other than `open`: past decision requests, newest first, cursor-paged (`next_cursor`), with `decided_by`, `decided_at`, `note`, `result` |
| `/api/start` | GET | — | viewer | Start page over all projects: `active` (running and queued runs, also approved ones waiting for a slot), `failed` (failed runs of the last `window_days` days that no later run of the loop took over and no later run merged, one per issue or PR), `finished` (last passed runs), each as rows of the `/api/runs` search, and `planned` (next cron fires of active loops and scheduled one-time runs: `project`, `loop`, `next_due`) |
| `/api/schedule` | GET | — | viewer | Schedule view: all cron loops with next fire times (`next`, `next_due`), last cron fire of this server process (`last_fire`: `at`, `due`, `late_s`), last run, state + scheduled one-time overrides; `queue` = the actual queue (running/waiting/approvals, worker pool, slot context; `queue.loops` = loops with their own `max_parallel`: limit, running, waiting). `queue.approval` = runs awaiting a human decision; `queue.queued_resumes` = approved runs waiting for a slot (`waits_for` loop/project/run, `limit`, `running`, `position`, `waiting`, `approved_by`, `approved_at`) |
| `/api/schedule/onetime` | POST | `{"project","loop","when","note"?}` | operator | Schedule a one-time run (`when`: `15:05` · `in 10 min` · ISO-8601); replaces an existing entry per loop; the scheduler fires it (disabled → dropped, paused → runs) |
| `/api/schedule/onetime` | DELETE | `{"project","loop"}` | operator | Remove a scheduled one-time run |
| `/api/approve` | POST | `{"project","run_id","note"?}` | operator | Pass a run gate: approves the `step_run` decision request the run waits on (ADR 0078); human principals only (`403` for `FABRIKANT_TOKEN`), `409` if the run waits on a request of another kind; the response contains `resumed` (bool) |
| `/api/reject` | POST | `{"project","run_id","note"}` | operator | Reject a run gate: rejects the run's `step_run` decision request, which ends the run; `note` (why) is required (`400` without), human principals only (`403`); the response contains `resumed` (bool) |
| `/api/run/<id>/cancel` | POST | `{"project"?,"note"?}` | operator | Record a cancel request for a run (ADR 0098); the orchestrator stops the execution and books the run as `canceled` (operator role). Only records the request — the response contains `status`, `cancel_requested` (always true) and `cancelled` (true once the run is booked `canceled`) |
| `/api/retry-chains?project=&state=` | GET | — | viewer | Retry chains (ADR 0036), e.g. the shelved ones |
| `/api/retry-chains/dismiss` | POST | `{"project","loop","trigger_key"}` | operator | Dismiss a retry chain |
| `/api/retry-chains/retry-now` | POST | `{"project","loop","trigger_key"}` | operator | Start an exhausted retry chain again with a full budget |
| `/api/chat` | POST | `{"message","project"?,"req_id"?,"session"?}` | operator | Chat (command or LLM): one turn of a stored chat session (#740). Without `session` a new one starts, with `project` as its scope; the answer has `session` and `req_id`. `404`: not one of the caller's sessions; `409`: the session is still answering, or belongs to another project |
| `/api/chat/cancel` | POST | `{"req_id"}` | operator | Cancel the caller's running chat request (UI button); recorded in the store, so any server process stops it. The answer has `ok` and `session` |
| `/api/chat/sessions?project=&limit=&cursor=` | GET | — | viewer | The caller's own chat sessions, last used first (`running`: a turn is being answered); keyset-paged → `{sessions, next_cursor}` |
| `/api/chat/sessions/<id>` | GET | — | viewer | One of the caller's chat sessions with its `turns` (message, answer, status, tool calls), secrets masked; `404` for any other |
| `/api/chat/sessions/<id>` | DELETE | — | operator | Delete one of the caller's chat sessions with its turns; a running turn is stopped |
| `/api/llm` | GET | — | viewer | LLM providers (with their models, never the key) + active provider/model |
| `/api/llm` | POST | `{"provider", "model"}` | admin | Set the active LLM provider and model (persisted) |
| `/api/connections` | GET | — | viewer | Named connections without their secrets, plus the selectable drivers (ADR 0052) |
| `/api/connections/<name>` | PUT | `{"kind","secret"?,"clear_secret"?,"models"?,"auth_mode"?,...}` | admin | Create or change a connection; a missing `secret` keeps the stored one, `clear_secret` deletes it; a missing `models` keeps the stored model list. A `claude_code` connection uses its secret only with `auth_mode` (`api_key` or `subscription`); a missing `auth_mode` keeps the stored one, an empty one is refused together with a secret. A driver change cannot keep a stored secret |
| `/api/connections/<name>` | DELETE | — | admin | Delete a connection |
| `/api/connections/<name>/test?kind=` | POST | — | admin | Test a stored connection without a model call (HTTP: model list or one ping; CLI installed; backend health); `kind` (`agent`/`llm`) picks between connections of the same name → `{ok, detail, elapsed_ms, verified}` |
| `/api/decision-requests?status=&kind=&project=&run_id=&order=&limit=&cursor=` | GET | — | viewer | Decision requests, without their subject: `status` comma-separated (`open` = `pending`, the default; `all`), `kind`, `project`, `run_id`; pending ones oldest first, decided ones newest first (`order` overrides); keyset-paged → `{items, next_cursor}` |
| `/api/decision-requests` | POST | `{"kind","subject","project"?,"context"?}` | operator | Create a decision request; the kind validates the subject (complete or refused) → `{id, status}` |
| `/api/decision-requests/<id>` | GET | — | viewer | One request with its rendered review and `stale_reason`; a pending one found stale is stored `stale` (its run ends) |
| `/api/decision-requests/<id>/file?path=` | GET | — | viewer | `git_push`: the full file at `base_sha` with the patch applied and `changed_lines`, derived on demand |
| `/api/decision-requests/<id>/respond` | POST | `{"response"\|"action","note"?}` | operator | Answer a pending request: human operators only — a logged-in user, or the local operator without auth; never agents or the `FABRIKANT_TOKEN` machine credential (`403`); `note` required to reject; an approval applies the subject at once (`applied`/`failed`/`stale`) and wakes the waiting run. `human_input`: `response` is the answer (one of the subject's `choices` or a text, `reject` included); `{"action": "give_up", "note"}` gives up |
| `/api/decision-requests/<id>/withdraw` | POST | `{"reason"?}` | operator | Withdraw a pending request (its source or an operator); wakes the waiting run |
| `/api/memories?project=&status=&kind=&limit=&cursor=` | GET | — | viewer | Project memories: the current version of each, newest first, without the body; `status` `active` (default), `expired` or `all`, `project`, `kind`; keyset-paged → `{items, next_cursor}`. Written only through `memory_change` decision requests |
| `/api/memories/<id>` | GET | — | viewer | One memory: `memory` (the current version), `history` (every version, newest first) and `open_requests` |
| `/api/kpis?project=&from=&to=` | GET | — | viewer | Factory KPIs ([roadmap](roadmap.md#factory-kpis-draft-5-the-definitions-fabrikant-aims-to-compute)) per project/loop + total: cycle time (start → accept, successful runs: avg/median/max), judge veto rate (runs with a review and `changes_requested`), defect escape (proxy: an outcome failure after an earlier successful run of the same loop = escaped; runs with a red `verify`/veto/outcome failure otherwise = caught). Also per group: `failed` (status `fail`/`error`), `runtime_s` (count/sum/mean/max over all finished runs), `cost` (tokens, `cost_usd`, `unpriced_steps` as in `/api/kpis/costs`) and `rounds` (fix rounds from stored gate-fix and `pr_review` extra records, with `rounds_by_step`, `round_duration_s` and `round_duration_s_by_step`; round durations cover fix sessions in seconds, gate re-run excluded), `step_cpu_seconds` (count/total/avg/max) and `step_memory_peak_bytes` (count/avg/max, no total: a sum of peaks means nothing) of sampled step pods. Rates are `null` without data |
| `/api/kpis/costs?project=&from=&to=` | GET | — | viewer | Cost rollup per project (runs, tokens, `cost_usd`, per backend) over the period (`from`/`to` as in the history, `to` as a date = the whole day) + total; the run list carries `cost` per row |
| `/api/kpis/dashboard?project=&from=&to=` | GET | — | viewer | Chart data of the dashboard view over the period: `total` (as in `/api/kpis`), `statuses`, `failure_kinds`, `series` (per UTC `day` or `month`, see `granularity`), `loops`, `shipped_commits` and `approvals` (approved/rejected/pending/rate) |
| `/api/observability/alerts?limit=` | GET | — | viewer | Alert tail: the newest warning/error events of this process (run-log lines and process log), redacted, oldest first; `limit` caps the count (ADR 0091) |
| `/api/observability/kill-switch` | GET | — | viewer | Orchestrator kill-switch (`FABRIKANT_KILL_SWITCH`): `enabled`, `consequence`, `tripped`, `blocked` and the audited `decisions` (ADR 0091) |
| `/api/metrics` | GET | — | viewer | Prometheus text format: server metrics, KPIs, per-step durations, agent-backend and egress request metrics (see [metrics](metrics.md)) |
| `/api/webhook/<project>/<loop>` | POST | — | signature | Start a run from an `on_webhook` trigger ([triggers](triggers.md)) |
| `/api/alert/<project>/<loop>` | POST | — | signature | Start a triage run from an `on_alert` trigger ([triggers](triggers.md)) |
| `/api/mcp` | POST | `JSON-RPC` | API token (role per tool) | MCP over streamable HTTP for any MCP client (`FABRIKANT_MCP_HTTP=1`, needs authentication); `Authorization: Bearer <API token>`, tools by the token user's role ([MCP](mcp.md#hosted-profile)) |
| `/api/memory-gateway` | POST | `JSON` | gateway credential + run token | One memory read of an agent session, made by the memory gateway (ADR 0095): `Authorization: Bearer <FABRIKANT_MEMORY_GATEWAY_TOKEN>` and the session's run token; 404 when unset |
| `/api/mcp` | GET | — | API token (role per tool) | `405`: no server-initiated stream (stateless) |
| `/api/mcp` | DELETE | — | API token (role per tool) | `405`: no MCP session (stateless) |
| `/api/tokens?user=&all=` | GET | — | viewer | The caller's API tokens (never their secrets); an admin may pass `user` or `all=1` |
| `/api/tokens` | POST | `{"name"?,"expires_days"?,"user"?}` | viewer | Create an API token for the hosted MCP endpoint; the answer holds its `secret`, shown only once. `user` other than the caller: admin |
| `/api/tokens/<id>` | DELETE | — | viewer | Revoke an API token (own; any as admin) |

<!-- [[[end]]] -->

## Checks on every request

Except for the `signature` routes:

- **Login off** (default): `POST`, `PUT` and `DELETE` check the origin (own host) and, if `FABRIKANT_TOKEN` is set,
  the bearer token; otherwise `403`. The roles above do not apply.
- **Login on:** routes under `/api/` that are not `public` need a session or the token (`401`) with a sufficient role
  (`403`). `FABRIKANT_TOKEN` as bearer token acts as `admin`, except that it is a machine credential for decision
  requests: it may create, read and withdraw its own, never respond (`403`, in every auth mode). Writing with a
  session also needs the CSRF header
  `X-CSRF-Token`; writing without the token needs a matching origin.
- Requests through the webhook tunnel host reach only the `signature` routes (`404`).

Run start and approval semantics (`run_id` before the worker starts, `resumed`): [runs.md](runs.md).
