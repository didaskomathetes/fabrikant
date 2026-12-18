# ADR 0104: Gate step record shows the final outcome after a fix round

**Status:** Proposed (2026-12-18, #767)
**Amends:** ADR 0097 (gate-fix round), decision 1

## Context

ADR 0097 kept a failed gate's own record at status `fail` and put its fix/retry executions in
`extra_records`. `fabrikant runs show` (and every record consumer reading a step's base row)
therefore still printed a ✖ for a gate whose retry had passed and whose run continued to `pass`
and merge. Operators saw a resolved failure as current.

## Decision

When a gate re-run passes, the engine updates the base step record to the final outcome: status
`pass`, the passing re-run's summary, and no `failure_kind`/`retry_after`. The original failing
output stays on the base record, and the fix/retry executions remain in `extra_records` (the
`step_records` table) for the full history. If every round stays red, the base record keeps its
failing state unchanged.

`steprecords.effective_status`/`effective_summary` resolve the deciding attempt for records
written before this change; `runs show` and the typed read model (`parse_run`) use them, so a
stored fail → fix → retry-pass sequence also displays and reads as `pass`.

## Consequences

A `pass` run shows no ✖ gate step unless the failure is explicitly historical; still-failing
gates keep their failure class and status. No schema or migration change.
