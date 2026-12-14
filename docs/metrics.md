# Metrics

`GET /api/metrics` (control plane, viewer role) exports Prometheus text
format: the in-process metric families from `fabrikant.metrics` plus the
run-store KPIs (`fabrikant_kpi_*`, see `kpis.py`). The registry is
deliberately minimal (stdlib only, no `prometheus_client`); counters,
gauges and histograms share label validation so an invalid name or label
 can never corrupt the whole export. See ADR 0088.

## Metric catalogue

| Metric | Type | Labels | Meaning |
|---|---|---|---|
| `fabrikant_reaped_runs_total` | counter | `reason` | Runs reaped by the dead-man's switch |
| `fabrikant_step_duration_seconds` | histogram | `type`, `status` | Step execution duration; `status` is `pass`/`fail`/`timeout`/`error`/`waiting`, observed once per step outcome |
| `fabrikant_agent_sessions_active` | gauge | `backend` | Agent-backend sessions currently running (incremented on session creation, decremented at every session end) |
| `fabrikant_agent_attempts_total` | counter | `backend`, `outcome` | Agent attempts by outcome (`done`/`failed`/`timeout`/`error`); restarts count as their own failed attempt |
| `fabrikant_agent_tokens_total` | counter | `backend`, `direction` | Agent tokens (`input`/`output`), counted live from positive per-poll deltas of the cumulative backend counts |
| `fabrikant_agent_tool_calls_total` | counter | `backend`, `tool` | Live tool calls by backend and (sanitized) tool name |
| `fabrikant_agent_time_to_first_token_seconds` | histogram | `backend` | Seconds from prompt send to the first text, tool call or output token of a session |
| `fabrikant_egress_requests_total` | counter | `profile`, `host`, `outcome` | Egress proxy requests per host (first 100 distinct hosts per profile keep their label, hosts beyond that collapse into `other`); `outcome` is `allowed`/`denied`, `profile` is `agent`/`chat` |
| `fabrikant_kpi_*` | gauge | `project`, `loop` | Run-store KPIs over stored runs (see `kpis.py`) |

Label values are always bounded sets (step types, outcomes, backends;
egress hosts are capped per profile — see the catalogue) — never run ids,
prompts or other unbounded data.

## Egress metrics

Locally (Docker) the egress counters are refreshed on scrape: the
Tinyproxy log of each profile (`agent`, and `chat` when configured) is
consumed incrementally with its own byte offset
(`egress-metrics.offset`), independent of the denied-event
reconciliation. Allowed requests come from the proxy's "Established
connection" lines, denials from its "Proxying refused" lines.
`fabrikant_egress_bytes_total` is **not** part of this export yet: the
Tinyproxy log carries no transfer sizes (expected to follow with the
proxy work of #484).

On Kubernetes the egress families are empty: the proxy pods log to
stdout, not to a file the control plane can read.

## Notes

- Metrics are in-process and reset on restart; scrape them into a
  long-term store (e.g. Prometheus) for history.
- Recording a metric never fails the work it observes: the step/agent
  hooks swallow metric errors, and the egress refresh on scrape is
  best-effort per profile.
