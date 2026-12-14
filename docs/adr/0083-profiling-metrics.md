# ADR 0083: Profiling metrics — store-derived step/backend families, live tool/TTFT counters, egress requests per host

Status: Accepted (2026-12-14)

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
   already records tool-call events and polls. Metrics recording never raises into the
   step. These restart at zero per process, like the existing reaper counter.
3. **Egress: requests per host, not bytes.** The tinyproxy log records proxied requests
   and allowlist refusals but no transfer sizes, so per-host byte volume is not obtainable
   from the proxy side today. `fabrikant.egress` therefore exports
   `fabrikant_egress_requests_total{host}` and `fabrikant_egress_denied_total{host}` parsed
   from both proxies' logs (TTL-cached like the KPI export). Byte accounting stays a
   follow-up that needs a byte-logging/flow-counting proxy; exporting a fabricated
   "bytes" number from request counts was rejected.
4. **No new endpoint, no new dependency.** Everything stays behind `GET /api/metrics`
   and the stdlib-only `fabrikant.metrics` registry (extended with a `Histogram` type);
   no `prometheus_client`, no schema migration.

## Consequences

- Golden-run budgets and slow-model/lint-loop diagnosis are PromQL-expressible
  (queries in `docs/metrics.md`).
- Derived families cost one pass over the already-loaded runs per scrape (15 s cache),
  and one streaming pass over the proxy logs per egress scrape (15 s cache).
- Label cardinality grows with projects × loops × steps × backends × models — bounded by
  the deployment's own specs, same as the KPI gauges' project/loop dimension.
