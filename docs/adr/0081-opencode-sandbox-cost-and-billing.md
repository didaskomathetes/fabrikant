# ADR 0081: Cost and billing of the sandboxed opencode backend

**Status:** Proposed (2026-12-09)
**Affects:** ADR 0052 (named connections), ADR 0054 (per-run agent sandbox). Issue #289.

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

## Decision

1. **Per-model pricing comes from the connection, not from a catalog fetch.** An
   optional `FABRIKANT_LLM_<NAME>_COST_JSON` (list prices in USD per 1M tokens — the unit
   of the models.dev/opencode `cost` — `{"input": …, "output": …}`, `cache_read`/
   `cache_write` optional) is carried into the model config's `cost` field in
   `OPENCODE_CONFIG_CONTENT`, so the CLI prices the run itself. Built-in `opencode`
   provider connections carry it the same way (a model override under the provider), since
   the sandbox has no catalog entry for them either. Allowing the models-catalog download
   from `opencode.ai` was rejected: it would weaken the isolation of ADR 0054
   (`OPENCODE_DISABLE_MODELS_FETCH=1`) and still price nothing for truly custom models.
2. **No invented numbers.** Without prices the CLI still reports `cost: 0`; the step
   stays unpriced (`cost_usd` NULL, counted as `unpriced_steps`). fabrikant never
   multiplies tokens by a guessed price.
3. **Billing is derived from the connection** (`connection_billing`): an opencode Go
   endpoint (path `/inference/go`, matched on path segments) → `subscription`; otherwise a
   connection secret → `api`; else `unknown`. The endpoint decides — a Go key on a
   pay-as-you-go URL is still API billing. A built-in `opencode` provider connection (no
   endpoint) stays `unknown` unless the env declares its opencode account subscription
   (`FABRIKANT_LLM_<NAME>_SUBSCRIPTION`, any value) → `subscription`: the sandbox
   container has no opencode login of its own, so the operator declares the account.
4. **The step-level `billing:` override stays** and takes precedence over the derived
   kind (`billing.for_step`), as for the other backends and `llm` steps.

When opencode surfaces `billing_source`/`allowance` in `step-finish` parts, the
billing kind can come straight from the response instead of being derived.

## Consequences

- (+) Runs on priced connections record the API list-price equivalent of the tokens
  used; `billing` separates real money (`api`) from plan consumption
  (`subscription`).
- (+) Isolation of ADR 0054 is unchanged: no catalog download, prices come only from
  fabrikant's own configuration.
- (−) Cost accounting needs the operator to set `FABRIKANT_LLM_<NAME>_COST_JSON` per
  provider; without it the run stays unpriced (visible, not wrong).
- (−) The derived kind is an inference from the endpoint shape or the declared account, not
  from opencode's own billing metadata; a step can always pin it with `billing:`.
