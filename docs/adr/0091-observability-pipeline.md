# ADR 0091: One observability pipeline — structured events, one redaction point, sinks as adapters

Status: Accepted (2026-12-17: stages 1-3 implemented — event model, emit API, run-log sink; stage 2 in #560;
stage 3 in #587; proposed 2026-12-15)

## Context

fabrikant has one channel per kind of information, each with its own format and redaction point:
run-log text lines (`emit`, ~100 call sites, redacted on write and again on read), the session log
(`sessionlog.py`, own redaction), run-record fields (`_redact_record`), unconfigured stdlib
`logging` (28 modules, WARNING+ to stderr without context), `print()` outside the CLI (#18),
`/api/metrics` (ADR 0088) and the alert `log_tail` (ADR 0026, `redact_alert_text`). `secrets.py`
offers six redaction functions used from 25 modules; every new channel is another place where
redaction can be forgotten. The same fact (e.g. #471's sandbox failure evidence) lands in several
shapes, live data (#284) has no home, and there is no uniform run/step/session correlation.

The run log already sits behind a port (ADR 0083: `file` and `database` adapters, 64 MiB cap); the
per-step/backend/egress metrics of ADR 0088 exist. This ADR builds on both, it does not replace them.

## Decision

1. **One event model, one emit API** (`fabrikant.observability`). An `Event` carries timestamp,
   level, correlation (`project`, `run_id`, `step`, `session`), a `kind` and JSON-serializable
   `attributes`. Components emit through `EventPipeline.emit`. A free-text run-log line is the
   event kind `log`. Kinds with a fixed payload get a typed attribute set where they are introduced;
   the step outcome stays ADR 0080's `StepResult` (an event references it, it does not duplicate it).
2. **Redaction once, at emit.** `redact_event` is the single redaction step: known secret values out
   of the message and every string attribute, values of secret-looking keys masked
   (`redact_secret_keys`). Sinks only ever see the redacted event. Sinks that publish outside the
   installation (alerts, public issues) may apply *stricter* output filters (PII, ADR 0026) on top;
   they never relax. Nothing is stored raw.
3. **Sinks are adapters** implementing `EventSink.handle(event)`. A failing sink is logged and
   isolated; it never fails the run or the other sinks. Planned adapters: run log (rendered text
   through the ADR 0083 port), session log, run-record fields, Prometheus (rendering ADR 0088's
   families from the stream where they are live counters), the alert tail, and later an
   OpenTelemetry exporter.
4. **Own port, OpenTelemetry as an adapter.** The internal API is this small port, not the OTel SDK:
   no hard dependency on the SDK in every process, and the event model maps one-to-one onto OTel
   logs/metrics/traces, so an exporter adapter is cheap when needed.
5. **Live consumers read the same stream** (live run view, the orchestrator's kill-switch of #284:
   trusted signals only, missing samples count, hysteresis, defined consequences, audited) — as
   sinks/subscribers of the pipeline, specified when #284 is implemented.
6. **Process logging configured once** at the composition root (#18): level and format from the
   environment, JSON on stderr (`Event.to_dict`) for cluster log collectors; `print()` outside the
   CLI replaced.
7. **Retention and caps per sink**: the run log keeps ADR 0083's per-run cap (the sink goes quiet at
   the cap, the run continues); other sinks declare their caps when they are migrated.

## Migration

- **Stage 1 (this change):** event model, emit API, single redaction, the run-log sink; every run-log
  writer goes through the pipeline — the engine's `emit` and the chat/CLI writer of rejection lines
  (`chat._append_run_log`, which carries human-written notes). The run-log bytes are unchanged
  (`[HH:MM:SS] message`). Stage 1 does not finish #472: decisions 3 (except the run-log sink), 5 and
  6 are delivered in stages 2 and 3, tracked as follow-ups of #472.
- **Stage 2:** session log and run-record evidence (#471 stores its evidence once, as structured
  step fields, and renders run-log lines from it).
- **Stage 3:** Prometheus live counters and the alert tail as sinks; process logging setup (#18);
  per-step live metrics and kill-switch consumers (#284).
- The per-channel redaction helpers in `secrets.py` are retired once their channel is a sink.

## Consequences

- One place to audit redaction; a new output channel is a new sink, not a new redaction call.
- Uniform correlation keys across all channels.
- During the migration two paths coexist (pipeline and the remaining legacy channels).
- Redaction on read of the run log (`stream.py`) stays as defence in depth for logs written before
  stage 1 and for lines from other writers.
