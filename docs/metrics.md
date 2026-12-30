<sub>📚 [Docs](README.md) › [Operate it](README.md#-operate-it)</sub>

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
caught/escaped and escape rate, failed runs, summed runtime, tokens and cost of all stored runs,
and fix rounds used (`fabrikant_kpi_rounds_total`).

## Per-step duration

| Metric | Type | Labels |
|---|---|---|
| `fabrikant_step_duration_seconds` | histogram (`_bucket{le}`, `_sum`, `_count`) | `project`, `loop`, `step`, `step_type` |

One observation per stored step with a recorded, finite, non-negative `duration_s`.
Answers *which step dominates the cycle time* (e.g. a test step that runs long, a lint step
that re-runs). Steps without a recorded duration (skipped/waiting) are excluded.

## Live shell-step progress

Opt-in with `FABRIKANT_STEP_PROGRESS_INTERVAL` (default `0`, disabled). While a shell step runs,
samples every interval update two live gauges (`step.progress` events through the observability
pipeline, ADR 0088/0091); both series are removed when the step ends. A shell step can also opt into
a structured test-progress report with `report_log` (`docs/spec-reference.md`): the `step.progress`
events then additionally carry `tests_started`, `tests_finished`, and the currently running test
nodeids (`running_tests`/`running_nodeids`), read only from the JSON-lines report file (never from
console text). Write it with the bundled pytest plugin
(`pytest -p fabrikant.pytest_plugin --fabrikant-report-log=.fabrikant-session/progress.jsonl`; it
writes `test_start`/`test_end` lines from the controller, so pytest-xdist workers are not duplicated)
or use pytest's `--report-log` format. Malformed lines are ignored with a warning; a stale file that
already exists before the step starts is ignored until rewritten or appended to; exceeding the size
cap marks the running set unknown (`report_truncated: true`, running lists empty, last counts kept).
In an effective `sandboxed: true` step the report file lives inside the sandbox, not the host
worktree: `report_log` is ignored with a warning and no test progress attributes are emitted
(issue #674).

| Metric | Type | Labels | Meaning |
|---|---|---|---|
| `fabrikant_step_last_output_age_seconds` | gauge | `project`, `run_id`, `step` | seconds since the last stdout/stderr output of a running shell step |
| `fabrikant_step_cpu_rate` | gauge | `project`, `run_id`, `step` | CPU seconds per wall second of a running shell step; absent when the CPU source is unknown |
| `fabrikant_shell_step_timeouts_total` | counter | `project`, `loop`, `step`, `reason` | shell-step timeouts derived from the run store, by reason `deadline` or `idle` (issue #675) |

## Shell-step idle rule (hang detection)

A shell step can set `stale_after` (seconds, off by default). It ends the step as `timeout` with
`timeout_reason: idle` when its output has been silent and its CPU near idle
(`FABRIKANT_STEP_IDLE_CPU_THRESHOLD`) for that window; a silent but busy step is not ended. Unknown
CPU never fires the rule and the run log warns. Before ending, the process group gets SIGTERM and
`FABRIKANT_STEP_IDLE_GRACE` seconds before SIGKILL. The step keeps its declared `failure_kind` and
records the last progress sample (`progress`, including still-running test nodeids from `report_log`).
A normal timeout records `timeout_reason: deadline`. Records without the field stay valid.

**Kubernetes run Jobs (`FABRIKANT_LAUNCHER=k8s-job`):** the interval is forwarded to the run Job pod,
so the orchestrator samples its shell steps, but the gauges live in the memory of that run Job process.
`/api/metrics` renders the server process's registry, and `RunLogSink` only persists `log` events, so
in this execution mode the live per-step gauges are not exposed by the server.

## Step pod resource usage (preview, issue #681)

Optional and off by default: with the steps chart's `metrics.enabled=true` and
`FABRIKANT_K8S_POD_METRICS=true`, the Kubernetes runtime samples each step pod's CPU and memory from
`pods.metrics.k8s.io` every 15 seconds and stores peak and average values next to `step_usage` (missing
samples stay unknown, never zero). CPU seconds are an estimate: the first sample stands for one interval
at most, so they are too low when the metrics API delivers its first values late. A step that ends before
the first sample has no values. Fix rounds of a gate count towards the gate's step.

The stored values are exported from `/api/metrics` and summarized in `/api/kpis`:

| Metric | Type | Labels | Meaning |
|---|---|---|---|
| `fabrikant_step_cpu_seconds` | gauge | `project`, `loop`, `step`, `step_type` | sampled CPU seconds of stored sandbox steps |
| `fabrikant_step_memory_peak_bytes` | gauge | `project`, `loop`, `step`, `step_type` | highest sampled memory over the stored runs (a maximum, not a sum) |

## Fix rounds

Derived from stored extra step records by their stable `kind` (ADR 0097, ADR 0039): one round per
gate fix session and per `pr_review` fix session; gate retries, review iterations and total
executions are not rounds. Steps with no fix rounds emit no rounds series.

| Metric | Type | Labels | Meaning |
|---|---|---|---|
| `fabrikant_step_rounds_total` | gauge | `project`, `loop`, `step` | fix rounds of the step |
| `fabrikant_step_round_duration_seconds` | histogram | `project`, `loop`, `step` | duration of each fix-session record (`_sum`/`_count`; gate re-runs excluded) |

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
| `fabrikant_agent_time_to_first_token_seconds` | histogram | `backend`, `model` | seconds from session start until first model output (text, tool call or output token), measured at the poll that sees it, so it is quantised by the poll interval (up to 15 s, an upper bound) and not recorded if first seen on the terminal poll (fast sessions are under-represented, ADR 0088) |

Together these answer *which model is slow, flaky or expensive*: compare p95 step duration,
failure share and tokens per `backend`/`model`.

## Model outcome metrics (issue #939)

Derived from stored runs per `project`, `loop`, `backend`, `model` of the loop's builder agent
step (the recorded usage of the last top-level `agent` step). Fix-round usage stays with the
builder step's model; review rounds are additionally attributed to the reviewer's
`backend`/`model` (`reviewers` in the JSON row and the reviewer gauges below). Infrastructure
failures (`failure_kind` `environment` or `transient`) are excluded from the pass-rate
denominator and counted separately; the denominator contains only decided runs (passed or
failed), so runs that are still running, waiting for approval, canceled or rejected add to
`runs` and the averages but not to the pass rate. The same table is served as JSON by
`GET /api/projects/<name>/model-stats?loop=&since=` and shown sortable in the project view,
with a date filter for the time window.

| Metric | Type | Labels | Meaning |
|---|---|---|---|
| `fabrikant_model_runs_total` | gauge | `project`, `loop`, `backend`, `model` | Attributed stored runs |
| `fabrikant_model_runs_passed_total` | gauge | `project`, `loop`, `backend`, `model` | Runs that passed |
| `fabrikant_model_pass_rate` | gauge | `project`, `loop`, `backend`, `model` | Passed / eligible runs (infrastructure failures excluded) |
| `fabrikant_model_environment_failures_total` | gauge | `project`, `loop`, `backend`, `model` | Failed runs with `failure_kind=environment` |
| `fabrikant_model_transient_failures_total` | gauge | `project`, `loop`, `backend`, `model` | Failed runs with `failure_kind=transient` |
| `fabrikant_model_failures_total` | gauge | `project`, `loop`, `backend`, `model`, `step`, `failure_kind` | Failures by decisive step and class |
| `fabrikant_model_review_rounds_total` | gauge | `project`, `loop`, `backend`, `model` | Review rounds of `pr_review` steps (first round + later rounds) |
| `fabrikant_model_review_rounds_avg` | gauge | `project`, `loop`, `backend`, `model` | Review rounds per run |
| `fabrikant_model_reviewer_rounds_total` | gauge | `project`, `loop`, `backend`, `model`, `reviewer_backend`, `reviewer_model` | Review rounds per reviewer model for the builder row |
| `fabrikant_model_reviewer_rounds_avg` | gauge | `project`, `loop`, `backend`, `model`, `reviewer_backend`, `reviewer_model` | Review rounds per run per reviewer model |
| `fabrikant_model_fix_rounds_total` | gauge | `project`, `loop`, `backend`, `model` | Gate-fix and `pr_review` fix rounds |
| `fabrikant_model_fix_rounds_avg` | gauge | `project`, `loop`, `backend`, `model` | Fix rounds per run |
| `fabrikant_model_cost_usd_total` | gauge | `project`, `loop`, `backend`, `model` | Known run cost in USD |
| `fabrikant_model_tokens_total` | gauge | `project`, `loop`, `backend`, `model` | Run tokens |
| `fabrikant_model_cost_usd_per_run` | gauge | `project`, `loop`, `backend`, `model` | Known cost per run |
| `fabrikant_model_tokens_per_run` | gauge | `project`, `loop`, `backend`, `model` | Tokens per run |
| `fabrikant_model_cost_usd_per_passed_run` | gauge | `project`, `loop`, `backend`, `model` | Known cost per passed run |
| `fabrikant_model_tokens_per_passed_run` | gauge | `project`, `loop`, `backend`, `model` | Tokens per passed run |
| `fabrikant_model_builder_duration_median_seconds` / `_p95_seconds` | gauge | `project`, `loop`, `backend`, `model` | Builder step duration median and p95 |
| `fabrikant_model_run_duration_median_seconds` / `_p95_seconds` | gauge | `project`, `loop`, `backend`, `model` | Whole-run duration median and p95 |

## Egress metrics

| Metric | Type | Labels | Meaning |
|---|---|---|---|
| `fabrikant_egress_requests_total` | counter | `host` | proxied (allowed) requests per host, parsed from the proxy log; refused attempts are subtracted and counted only in `fabrikant_egress_denied_total`. Per family the first 100 distinct hosts keep their own label, further ones are summed as `other`; denied hosts have their own quota |
| `fabrikant_egress_denied_total` | counter | `host` | requests the allowlist refused, per host (injection signal, cf. ADR 0051); own 100-host label quota. Derived from the current proxy log, so rotation/truncation shows as a counter reset |
| `fabrikant_egress_max_clients_refused_total` | counter | — | refusals because `MaxClients` connections were open (tinyproxy's "Maximum number of connections reached" line; the stall signature of #111). Derived from the current proxy log, so rotation/truncation shows as a counter reset |
| `fabrikant_egress_idle_timeouts_total` | counter | — | connections the proxy closed after the idle timeout (`FABRIKANT_EGRESS_IDLE_TIMEOUT`, "Idle Timeout" line). Derived from the current proxy log, so rotation/truncation shows as a counter reset |
| `fabrikant_egress_connection_seconds` | histogram | — | connection lifetimes, accept and close lines paired by file descriptor (unpaired, malformed or backwards-stamped lines are skipped). The share above a candidate timeout bounds what that timeout could cut. Derived from the current proxy log, so rotation/truncation shows as a reset |

**No bytes per host yet:** the proxy log has no transfer sizes (ADR 0088, #284). The counts are
parsed from the log files of the Docker sandbox proxies; on Kubernetes the proxy pods log to
stdout, which is not scraped into `/api/metrics`, so there the per-host families and the lifetime
histogram have no samples and the two lifecycle counters read a constant 0 (not a real measurement).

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
```

## Golden runs

The per-step durations and token totals define a loop's golden envelope: record the
reference values for a known-good run set, then alert when e.g. a step's `_sum` grows
beyond the golden budget or a model's token total deviates. The metrics above are the
input; alert rules live in the monitoring setup, not in fabrikant.
