# ADR 0081: Cost and billing of the sandboxed opencode backend

**Status:** Proposed (2026-12-09)
**Affects:** ADR 0002 (session log: raw tokens, no price table), ADR 0052 (named connections), ADR 0054 (per-run agent sandbox). Issue #289.

## Context

The sandboxed opencode backend (`backends/opencode_cli.py`, ADR 0054) recorded
`cost_usd = NULL` and `billing = unknown` for every run, even on paid endpoints:

1. **Cost.** The one-shot config defines the model as a custom provider entry without
   pricing, and the sandbox sets `OPENCODE_DISABLE_MODELS_FETCH=1` (no catalog
   download). opencode therefore cannot price the model and emits `cost: 0` in the
   `step-finish` parts; a falsy cost is dropped from `step_usage`.
2. **Billing.** `billing.from_auth()` classifies the auth fabrikant passes to the CLI
   (API key vs. subscription login). The opencode sandbox has no such single auth —
   it depends on the connection (local endpoint, API key, or opencode Go
   subscription) — so the kind stayed `unknown`.

An earlier draft of this ADR injected operator-supplied list prices
(`FABRIKANT_LLM_<NAME>_COST_JSON`) into the model config so the CLI would price the
run. That was rejected: backends and tools do not need price information, and
injecting prices contradicts ADR 0002 (the backend reports raw data; an external
exporter computes prices from it). Cost retrieval via provider usage APIs additionally
requires higher-privilege keys than the runtime keys fabrikant stores (issue #408).

## Decision

1. **No price injection — cost is taken over only when the CLI reports it itself.**
   Fabrikant never puts prices into the opencode config. A `cost` from `step-finish`
   parts is recorded as `cost_usd` when the CLI computes one (a provider it prices
   natively); a custom-configured model has no catalog entry, opencode emits
   `cost: 0`, and the run stays unpriced **by design** (`cost_usd` NULL, counted as
   `unpriced_steps`). Allowing the models-catalog download from `opencode.ai` was
   rejected: it would weaken the isolation of ADR 0054
   (`OPENCODE_DISABLE_MODELS_FETCH=1`) and still price nothing for truly custom
   models. Cost data comes from an external exporter over the raw token counts
   (ADR 0002; opt-in per-connection price fetch, issue #408) — never from a price
   table inside fabrikant.
2. **Token counts are the metric.** Input, output, cache-read and cache-write tokens
   are recorded for every run on every backend — they are the efficiency indicator of
   a run, not just a cost factor. `cost_usd` NULL never hides token usage.
3. **Billing is derived from the connection** (`connection_billing`): an opencode Go
   endpoint (path `/inference/go`, matched on path segments) → `subscription`; otherwise a
   connection secret → `api`; else `unknown`. The endpoint decides — a Go key on a
   pay-as-you-go URL is still API billing. A built-in `opencode` provider connection (no
   endpoint) stays `unknown` unless the env declares its opencode account subscription
   (`FABRIKANT_LLM_<NAME>_SUBSCRIPTION`, any value) → `subscription`: the sandbox
   container has no opencode login of its own, so the operator declares the account.
   This is an auth-derived classification — no price data flows.
4. **The step-level `billing:` override stays** and takes precedence over the derived
   kind (`billing.for_step`), as for the other backends and `llm` steps.

When opencode surfaces `billing_source`/`allowance` in `step-finish` parts, the
billing kind can come straight from the response instead of being derived.

## Consequences

- (+) ADR 0002 holds: backends report raw data only, no price table in fabrikant; the
  exported token counts are the single source any cost computation builds on.
- (+) Isolation of ADR 0054 is unchanged: no catalog download, no config enrichment.
- (+) `billing` separates real money (`api`) from plan consumption (`subscription`)
  from the connection's auth — useful without any price data.
- (−) Runs on custom-configured models stay unpriced in fabrikant (visible as
  `unpriced_steps`, never wrong); pricing them is the exporter's job.
- (−) The derived kind is an inference from the endpoint shape or the declared account, not
  from opencode's own billing metadata; a step can always pin it with `billing:`.