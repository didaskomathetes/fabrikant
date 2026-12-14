# ADR 0083: Profiling metrics — store-derived step/backend families, live tool/TTFT counters, egress bytes/requests per host

Status: Accepted (2026-12-14); amended 2026-12-14: egress bytes implemented by the builtin byte-counting proxy (see point 3)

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
3. **Egress: requests and bytes per host, counted by the proxy.** The first version of this
   decision exported only request counts because the then-used tinyproxy logs no transfer
   sizes — that left the issue's "egress bytes per host (proxy side)" criterion unmet, and the
   review correctly refused to read request counts as bytes. Amended 2026-12-14: the egress
   data plane is now the builtin stdlib proxy (`fabrikant.egress_proxy`, ADR 0051 amendment),
   which keeps the tinyproxy log format (so denied-log parsing is unchanged), counts the bytes
   it relays per established connection in both directions and logs them on close.
   `fabrikant.egress` exports `fabrikant_egress_requests_total{host}`,
   `fabrikant_egress_denied_total{host}` and
   `fabrikant_egress_bytes_total{host,direction}` (`in` = received from the host,
   `out` = sent to it; handshake replies are not payload) parsed from both proxies' logs
   (TTL-cached like the KPI export). Exporting a fabricated "bytes" number from request
   counts remains rejected — the counts are the proxy's relayed byte totals.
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
