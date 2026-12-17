# ADR 0088: Profiling metrics — store-derived step/backend families, live tool/TTFT counters, egress requests per host

Status: Accepted (2026-12-17: implemented in #540 and #578; proposed 2026-12-14; revised 2026-12-15: review findings, per-client egress waits for ADR 0087)

## Context

`GET /api/metrics` exported only per-(project, loop) KPI gauges. Per-step durations and
token usage existed only as log text / run-record fields, so "which step is slow, which
model is flaky" required reading logs. The issue asks for per-step durations, agent-backend
session/tool metrics and egress volume per host, as the input for golden runs and
self-improvement suggestions. Function-level profiling and OpenTelemetry traces are
explicit follow-ups, not part of this decision.

## Decision

1. **Derive from the run store what the store persists.** The KPI export
   (`fabrikant.kpis.render_prometheus`) additionally emits, from the same stored runs:
   a `fabrikant_step_duration_seconds` histogram per `{project, loop, step, step_type}`
   and `fabrikant_agent_sessions_total` / `fabrikant_agent_attempts_total` /
   `fabrikant_agent_tokens_total{direction}` gauges per `{project, loop, backend, model}`
   (`backend` = usage provider, `model` = usage model, `result` from the step status).
   A stored agent step is a session's final attempt; internal backend retries are folded
   into the usage carry and are not stored separately, so "attempts" counts stored steps
   across results. Derived values are gauges (recomputed totals), following the existing
   KPI gauges — no new persistence, no schema change, history included.
2. **Count live what the store does not persist.** Tool calls and time-to-first-token
   exist only in the session log / poll loop. The agent step increments process counters
   (`fabrikant_agent_tool_calls_total{backend,model,tool}`) and a TTFT histogram
   (`fabrikant_agent_time_to_first_token_seconds{backend,model}`) at the points where it
   already records tool-call events and polls. The one-shot CLI backends parse their output so far on each
   poll, so their tool calls and first output are seen while they run. Metrics recording never raises into the
   step. These restart at zero per process, like the existing reaper counter.
   **TTFT bias:** the time is taken at the first *poll* that sees model output, with polls
   backing off up to 15 s. It is therefore quantised by the poll interval (a value is an upper
   bound, at most one interval too large) and sessions whose first output is only seen on the
   terminal poll are dropped, not recorded, so very fast sessions are under-represented.
   Read it as a coarse, upward-biased signal until budgets rely on it, not as exact latency.
3. **Egress: requests and denials per host, from the proxy log.** `fabrikant.egress` parses the
   logs of both proxies (TTL-cached like the KPI export) and exports
   `fabrikant_egress_requests_total{host}` and `fabrikant_egress_denied_total{host}`.
   The host comes from untrusted traffic: per family (requests, denied) the first 100 distinct
   hosts keep their own label, the rest are summed as `other`. The quotas are separate, so
   request hosts cannot crowd denied hosts (the injection signal) out of their labels; each
   family is bounded at 101 series.
   **Bytes per host are not exported:** the Tinyproxy log has no transfer sizes, and request
   counts are not read as bytes. That criterion of #284 stays open until the egress proxy of
   #484 (currently Squid, which logs transferred bytes) is in place. **Per client:** Tinyproxy identifies a client only by its subnet, so requests cannot be
   split by run or project; that needs the client-aware proxy with per-run credentials of ADR 0087 (planned for
   0.4.x), and this family is reworked then. On Kubernetes the proxy
   pods log to stdout, which is not scraped, so the egress families are empty there.
4. **No new endpoint, no new dependency.** Everything stays behind `GET /api/metrics`
   and the stdlib-only `fabrikant.metrics` registry (extended with a `Histogram` type);
   no `prometheus_client`, no schema migration.

## Consequences

- Golden-run budgets and slow-model/lint-loop diagnosis are PromQL-expressible
  (queries in `docs/metrics.md`).
- Derived families cost one pass over the already-loaded runs per scrape (15 s cache),
  and one streaming pass over the proxy logs per egress scrape (15 s cache). The egress
  counters are derived from the current log file: after log rotation or truncation the
  `_total` values drop, which `rate()` reads as a counter reset.
- While a one-shot CLI session runs, its output so far is re-parsed per poll only up to
  64 KiB; beyond that only after the output grew by 25 % since the last parse, so the total
  parse work stays linear in the session output. The live tool-call/token view of a large
  session may lag by that growth; the terminal result is always parsed in full.
- Label cardinality grows with projects × loops × steps × backends × models — bounded by
  the deployment's own specs, same as the KPI gauges' project/loop dimension.
