# ADR 0045: Incident roundtrip (Sentry/CloudWatch → triage → hotfix PR)

> Originally written in German; translated to English 2026-11-30 (wording only, content unchanged).

**Status:** Accepted (2026-11-13); references fixed 2026-11-26 and 2026-12-02
**Related:** `docs/roadmap.md` phase 3, ADR 0027 (`on_webhook`), ADR 0011 (approval),
`on_slack` (ADR 0040), `on_datadog` (not implemented; Datadog as an `on_alert` source: issue #266).

## Context

Phase 3 requires the cycle alert → triage → workflow → hotfix PR → verify → merge.
Alert sources are Sentry and CloudWatch. `on_webhook` (ADR 0027) provides auth and
payload→variables, but knows no alert formats and no triage.

## Overview

An alert is authenticated, normalized and classified by a triage loop; a
deterministic `alert_route` mapping decides whether a hotfix run starts, which ends behind the
existing gates.

```mermaid
flowchart TD
    A["alert source (Sentry / CloudWatch)"] --> B["intake: on_alert route (HMAC auth)"]
    B --> C{"auth / payload valid?"}
    C -- "no" --> X1["401 / 400 / 422"]
    C -- "yes" --> D["normalization to alerts.Alert (alert_* variables)"]
    D --> E{"CloudWatch state = ALARM?"}
    E -- "no" --> X2["200 ignored, no run"]
    E -- "yes" --> F["triage loop (llm step, read-only)"]
    F --> G["category: bug / infra / noise / unknown"]
    G --> H["alert_route: deterministic mapping via spec table"]
    H -- "unmapped / unknown" --> X3["fallback (default none): no hotfix, run ends pass"]
    H -- "mapped (e.g. bug → hotfix)" --> I["hotfix run (own run, own gates)"]
    I --> J["fix (agent) → verify → pr"]
    J --> K["gates: pr_review / human_gate / pr_merge"]
    K --> L["merge"]
```

## Decision

- **Intake:** new trigger `on_alert` (`source: sentry|cloudwatch`, `secret_env`) and route
  `POST /api/alert/<project>/<loop>`. Auth as in ADR 0027 (HMAC-SHA256 over the raw body,
  `X-Fabrikant-Signature`; for Sentry additionally `Sentry-Hook-Signature`); everything else → uniformly
  401. Like the webhook, the route is exempt from origin/token checks and reachable via the tunnel host.
  Payloads are normalized into `alerts.Alert` and passed as `alert_*` variables to the triage loop through the shared
  run start function (`_start_run`). CloudWatch state ≠ `ALARM` →
  200 `ignored`, no run. Invalid JSON 400, missing required fields 422.
- **Triage:** a normal loop with an `llm` step (read-only: no tool/file access, alert fields
  as `untrusted`). The schema enforces `category ∈ {bug, infra, noise, unknown}` (enum, default
  `unknown`) — the LLM only classifies.
- **Deterministic mapping:** a new step `alert_route` maps `category` via a spec table
  (`routes: {bug: hotfix}`) to a loop of the same project. Same category → same loop;
  no LLM decision about the target workflow. Unmapped/`unknown` categories → `fallback`
  (default `none`: no hotfix, run ends `pass` with a note). Self-routing and
  route cycles across several loops (e.g. `a → b → a`) are rejected at spec load —
  they would otherwise start endlessly nested runs.
- **Hotfix:** the target loop runs synchronously as its own run (`trigger: alert:<triage-run>`, own
  record, own tier/approval gates) with `alert_*` + `category`. Typical: fix (agent) → `verify` →
  `pr`. Merge stays behind the existing gates (`pr_review`, `human_gate`, `pr_merge`).
  If the hotfix waits for approval (`needs_approval`), the triage run counts as successful.
- **Scope:** `on_slack` and `on_datadog` (issue #266) are further intake sources; they can
  reuse `alerts.Alert` / `alert_route`, but are not part of this decision.
  No replay protection (as in ADR 0027).

## Consequences

Triage runs occupy a worker until the hotfix run ends. Dedup of recurring alerts
(`alert_fingerprint` is available) is not part of this step.

The hotfix run is started directly via `run_loop` (not through the worker pool/`claim_run`)
and therefore does **not** count against `max_parallel` — a deliberate decision: the triage run
blocks its worker until the hotfix ends anyway, and an additional slot booking would
only complicate the `max_parallel` semantics without protecting additional capacity.
