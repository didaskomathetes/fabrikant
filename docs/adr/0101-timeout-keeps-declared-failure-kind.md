# ADR 0101: A step that hits its timeout keeps its declared failure_kind

**Status:** Accepted (2026-12-25, shipped in 0.4.0; proposed 2026-12-18; amends ADR 0097; relates to ADR 0035, ADR 0081; issue #680)
**Amends:** ADR 0097 (gate-fix round); the timeout case of ADR 0035 (failure classification)

## Context

A (sandboxed) shell step that runs into its `timeout` ended with `status=timeout` and
`failure_kind=unknown`, even when the step declared `failure_kind: outcome` (e.g. a test
gate). Consequence: the gate-fix round (ADR 0097, `fix_round`) never applied to hung gates
(it acts only on `outcome`), and KPIs counted hangs as unknown failures. Hang detection
(#672) faces the same question for the classes its evidence produces.

## Decision

A step that hits its timeout keeps the `failure_kind` it declared; when none is declared
the default is unchanged (`unknown`). The status stays `timeout`. There is no distinct
timeout class: the step's own declaration is its classification (ADR 0035 decision 1 —
whoever produces the error knows what it means). A gate-fix round (ADR 0097) therefore
treats a timed-out `outcome` step like any other outcome failure: the rounds run, a green
re-run passes the gate, and the gate's own record keeps the timeout and its class.

## Consequences

- A hung `outcome` gate gets its fix rounds; a hung gate without `failure_kind: outcome`
  is unchanged (class `unknown`, no rounds).
- KPIs and run retry see the declared class of a hang (e.g. `outcome`) instead of `unknown`.
- A re-run that times out again inside a fix round fails with the gate's declared class;
  only an `outcome` class continues the rounds.
- The timeout's partial output goes into the record and the fix-round prompt (as untrusted
  data); the executed command (substituted, redacted) goes with the fix-round prompt — it stays
  in the step result, not the persisted record (like every gate failure).
