# Prometheus metrics (`GET /api/metrics`)

`GET /api/metrics` serves one Prometheus text export. It combines three sources:

1. **Process counters/histograms** (`fabrikant.metrics`) — what the running process observed since start.
2. **Store-derived families** (`fabrikant.kpis`) — recomputed from all stored runs on every scrape
   (TTL-cached 15 s), so they cover history, not only the current process. Values are gauges even
   when the name ends in `_total` (the recomputed total is the value; there is no monotonic
   in-process counter behind them).
3. **Egress counters** (`fabrikant.egress`) — parsed from both proxy logs (agent + chat),
   TTL-cached 15 s.

## KPI gauges

`fabrikant_kpi_*` per `{project, loop}`: cycle-time average, judge veto rate, defects
caught/escaped and escape rate, failed runs, summed runtime, tokens and cost of all stored runs.

## Per-step duration

| Metric | Type | Labels |
|---|---|---|
| `fabrikant_step_duration_seconds` | histogram (`_bucket{le}`, `_sum`, `_count`) | `project`, `loop`, `step`, `step_type` |

One observation per stored step with a recorded, finite, non-negative `duration_s`.
Answers *which step dominates the cycle time* (e.g. a test step that runs long, a lint step
that re-runs). Steps without a recorded duration (skipped/waiting) are excluded.

## Agent backend metrics

Derived from stored steps that carry a usage record (`result` from the step status;
`backend` = usage provider, `model` = usage model):

| Metric | Type | Labels | Meaning |
|---|---|---|---|
| `fabrikant_agent_sessions_total` | gauge | `project`, `loop`, `backend`, `model`, `result` (`passed`/`failed`/raw status) | stored agent steps = sessions' final attempts |
| `fabrikant_agent_attempts_total` | gauge | `project`, `loop`, `backend`, `model` | sessions across all results (internal backend retries are folded into the usage carry, not stored separately) |
| `fabrikant_agent_tokens_total` | gauge | `project`, `loop`, `backend`, `model`, `direction` (`in`/`out`) | prompt/completion token sums |

Live process metrics (not persisted on the run record, so not derivable from the store;
they restart at zero with the process):

| Metric | Type | Labels | Meaning |
|---|---|---|---|
| `fabrikant_agent_tool_calls_total` | counter | `backend`, `model`, `tool` | tool calls the agent step recorded, per tool |
| `fabrikant_agent_time_to_first_token_seconds` | histogram | `backend`, `model` | seconds from session start until first model output (text or tool call) |

Together these answer *which model is slow, flaky or expensive*: compare p95 step duration,
failure share and tokens per `backend`/`model`.

## Egress metrics

| Metric | Type | Labels | Meaning |
|---|---|---|---|
| `fabrikant_egress_requests_total` | counter | `host` | proxied (allowed) requests per host, parsed from the proxy log; refused attempts are subtracted and counted only in `fabrikant_egress_denied_total` |
| `fabrikant_egress_denied_total` | counter | `host` | requests the allowlist refused, per host (injection signal, cf. ADR 0051) |
| `fabrikant_egress_bytes_total` | counter | `host`, `direction` (`in`/`out`) | payload bytes the proxy relayed per host: `in` = received from the host (downloads), `out` = sent to the host (requests/uploads) |

**Bytes:** the builtin egress proxy (`fabrikant.egress_proxy`) counts the bytes it relays in both
directions and logs them per established connection (`Closed connection to host "…": N bytes received,
M bytes sent`); refused hosts never establish a connection and carry no byte counts. The proxy's own
handshake replies (the `CONNECT` 200) are not counted — only payload. Constant re-downloads (uv/pip)
show up as high `direction="in"` bytes against package-index hosts. (The Docker sandbox proxies write
these lines to the log file this export reads; on Kubernetes the proxy pods log to stdout, which is
not scraped into `/api/metrics`.)

## Suggested Grafana/PromQL queries

Slowest step types by p95 (last 24 h of stored history is all-time — the gauges are totals):

```promql
histogram_quantile(0.95, sum by (project, loop, step, step_type, le) (fabrikant_step_duration_seconds_bucket))
```

Share of a step type in exported step time:

```promql
sum by (step_type) (rate(fabrikant_step_duration_seconds_sum[24h]))
```

Failed agent sessions per backend/model:

```promql
fabrikant_agent_sessions_total{result="failed"}
sum by (backend, model) (fabrikant_agent_sessions_total)  # denominator for the failure share
```

Tokens per backend/model (rate of change needs the totals to grow between scrapes):

```promql
fabrikant_agent_tokens_total{direction="out"}
```

Tool-call mix and model latency (live, since process start):

```promql
sum by (tool) (rate(fabrikant_agent_tool_calls_total[1h]))
histogram_quantile(0.95, sum by (backend, model, le) (fabrikant_agent_time_to_first_token_seconds_bucket))
```

Egress hot spots:

```promql
topk(10, sum by (host) (rate(fabrikant_egress_requests_total[1h])))
fabrikant_egress_denied_total
topk(10, sum by (host) (rate(fabrikant_egress_bytes_total{direction="in"}[1h])))  # download hot spots
```

## Golden runs

The per-step durations and token totals define a loop's golden envelope: record the
reference values for a known-good run set, then alert when e.g. a step's `_sum` grows
beyond the golden budget or a model's token total deviates. The metrics above are the
input; alert rules live in the monitoring setup, not in fabrikant.
