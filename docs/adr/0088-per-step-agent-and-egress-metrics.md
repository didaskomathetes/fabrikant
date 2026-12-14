# ADR 0088: Per-step, agent-backend and egress request metrics

**Status:** Proposed (2026-12-14)

## Context

Issue #284 (profiling/observability umbrella) and ADR 0081: the run record
and log carry per-run evidence, but there is no aggregate, scrapeable view
of where time and tokens go — step durations by type, agent-backend
sessions/attempts/tokens/tool calls and time-to-first-token, or egress
traffic by host. The existing export (`GET /api/metrics`) had only the
reaped-runs counter and the run-store KPIs. This ADR covers the part of
#526 that does not depend on replacing the egress proxy.

## Decision

1. **Extend the in-house registry with gauges and histograms** (stdlib
   only, no new dependency): `Gauge` (set/inc/dec, finite values) and
   `Histogram` (upper-bound buckets plus `_sum`/`_count`, `le` label
   reserved). All three series types share name/label validation, and
   duplicate registration across types is rejected.
2. **Per-step duration histogram** `fabrikant_step_duration_seconds{type,status}`,
   observed once per step outcome (pass/fail/timeout/error/waiting) in the
   engine.
3. **Agent-backend metrics**, recorded live in the agent step's poll loop:
   `fabrikant_agent_sessions_active{backend}` (gauge, up on session
   creation, down exactly once at every session end),
   `fabrikant_agent_attempts_total{backend,outcome}`,
   `fabrikant_agent_tokens_total{backend,direction}` (positive deltas of
   the backends' cumulative poll counts, so scrapes during a run already
   see consumption),
   `fabrikant_agent_tool_calls_total{backend,tool}` (new tool entries per
   poll, label sanitized and bounded), and
   `fabrikant_agent_time_to_first_token_seconds{backend}` (prompt send to
   first text/tool/output token).
4. **Egress request metrics from the existing Tinyproxy log**:
   `fabrikant_egress_requests_total{profile,host,outcome}` with
   `outcome=allowed|denied`. The log is consumed incrementally on scrape
   (own byte offset, independent of `collect_denied`); allowed requests
   come from "Established connection" lines, denials from "Proxying
   refused" lines. On Kubernetes the families stay empty because the
   proxy pods log to stdout (#484 territory).
5. **Documentation**: `docs/metrics.md` is the metric catalogue.

## Explicitly out of scope

- The builtin egress proxy replacing Tinyproxy, `fabrikant_egress_bytes_total`
  (the Tinyproxy log has no transfer sizes), and any change to ADR 0051,
  the Helm egress chart or the egress configuration — the proxy decision
  is #484 (Squid). Egress bytes per host stays open in #284 until then.

## Consequences

- Operators can alert on denied egress per host, slow steps by type, and
  backend attempt/token rates without parsing run logs.
- Metrics are in-process and reset on restart; history requires scraping
  into an external store.
- Recording never fails the observed work: engine/agent hooks swallow
  metric errors and the egress scrape refresh is best-effort.
