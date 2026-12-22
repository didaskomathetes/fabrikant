# ADR 0045: Incident roundtrip (Sentry/CloudWatch → triage → hotfix PR)

> Originally written in German; translated to English 2026-11-30 (wording only, content unchanged).

**Status:** Accepted (2026-11-13); references fixed 2026-11-26 and 2026-12-02; amended 2026-12-22
(Datadog as a polled `on_alert` source)
**Related:** `docs/roadmap.md` phase 3, ADR 0027 (`on_webhook`), ADR 0011 (approval),
`on_slack` (ADR 0040), Datadog as an `on_alert` source (issue #266, amendment below).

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
    A["push source (Sentry / CloudWatch)"] --> B["intake: on_alert route (HMAC auth)"]
    B --> C{"auth / payload valid?"}
    C -- "no" --> X1["401 / 400 / 422"]
    C -- "yes" --> D["normalization to alerts.Alert (alert_* variables)"]
    D --> E{"CloudWatch state = ALARM?"}
    E -- "no" --> X2["200 ignored, no run"]
    E -- "yes" --> F["triage loop (llm step, read-only)"]
    P["polled source (Datadog monitors, amendment)"] --> Q["scheduler poll (token from env, monitor allowlist)"]
    Q -- "401 / 403 / no token" --> X4["trigger health (ADR 0077)"]
    Q --> R{"new last_triggered_ts of a group?"}
    R -- "no, or first poll (baseline)" --> X5["state updated, no run"]
    R -- "yes" --> N["alert_* variables, dedup via trigger string"]
    N --> F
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
- **Scope:** `on_slack` is a further intake source; it can reuse `alert_route`, but is not part of this
  decision. Datadog was added later (amendment below).
  No replay protection (as in ADR 0027).

## Consequences

Triage runs occupy a worker until the hotfix run ends. Dedup of recurring alerts
(`alert_fingerprint` is available) is not part of this step.

The hotfix run is started directly via `run_loop` (not through the worker pool/`claim_run`)
and therefore does **not** count against `max_parallel` — a deliberate decision: the triage run
blocks its worker until the hotfix ends anyway, and an additional slot booking would
only complicate the `max_parallel` semantics without protecting additional capacity.

## Amendment 2026-12-22: Datadog monitors, polled

Issue #266 proposed a push webhook for Datadog, with polling only if push is not usable. Push needs an address Datadog
can reach. Installations without one (a private network, no tunnel) cannot receive it, and Datadog webhooks do not
sign the body, so the HMAC of the alert route would not apply.

**Decision:** `on_alert` gets `source: datadog`, which the scheduler polls; Sentry and CloudWatch stay push. It is a
source of `on_alert`, not a trigger type of its own: the loop sees the same `alert_*` variables and `alert_route` works
unchanged.

- **Request:** `GET https://api.<site>/api/v1/monitor/<id>?group_states=all` for each id of the required allowlist
  `monitors`, with an access token from the env variable `token_env` as `Authorization: Bearer`. `site` is an enum of
  Datadog's sites and redirects are not followed, so a spec cannot send the token elsewhere.
- **Transition:** a new `last_triggered_ts` of a monitor group. The current state would miss alerts that recover
  between two polls. The key monitor + group + timestamp is in the run's trigger string, so the engine's dedup of
  one-off triggers applies too.
- **State:** the last handled trigger per group and the transitions without a started run, in a state file as for
  `on_slack` (ADR 0040). The first poll of a monitor only sets the baseline.
- **Pause:** a paused or disabled loop drops the state, so a resume sets a new baseline and starts no burst of runs.
  This differs from `on_slack`, which catches up on what was posted during the pause.
- **Errors:** 401/403 and a missing token go to the trigger health (ADR 0077); other errors leave the state as it is,
  and the next poll catches up.

**Consequences:** the latency is up to the poll interval. Several triggers of one group between two polls give one run,
because Datadog keeps only the latest timestamp. The alert's own status and value at trigger time are not available.
Push remains possible as a further option for installations with a public address. The overview diagram shows the
polled path next to the push path.
