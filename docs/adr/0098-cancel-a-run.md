# ADR 0098: Cancel a run

**Status:** Accepted (2026-12-17: implemented in #627; proposed 2026-12-17, #166)
**Amends:** ADR 0034 (run status), ADR 0035 (failure classification), ADR 0036 (run retry)
**Supersedes:** PR #136 (cancelled recorded as `unknown`)

## Context

A running run cannot be cancelled today; only an agent session inside a step can be. PR #136
recorded a cancelled run as `unknown` so that it would not be retried, which bends ADR 0035
(an `unknown` failure is "never handled automatically", not a human abort). ADR 0035 already
lists the missing status as an open point (its item 1: "Status `canceled` for runs aborted by a
human"); ADR 0036 needs the matching retry rule.

## Decision

1. **A new terminal run status `canceled`** joins the run state machine (ADR 0034 no. 2).
   Reachable from `queued` (removed from the queue), `running` (orchestrator books it between
   steps / while it waits for an execution) and `needs_approval` (a run waiting at a gate).
2. **A cancel request is a run-store transition**: `cancel_requested_at` / `cancel_requested_by`
   on the run record (migration 0022). Entry points only record the request and return — they
   execute nothing (the CLI must not run the loop in its process, see #605).
3. **The orchestrator checks the request** between steps and while it waits for an execution
   (agent session, shell, sandbox/pod execution). It stops the execution through the sandbox
   runtime / launcher (`stop`), then books the run as `canceled`, with the partial output
   flushed (ADR 0081).
4. **Queued runs**: cancel removes them from the queue and books them `canceled`. **Paused runs**
   (waiting at a gate): cancel ends them as `canceled`, marks their pending decision request
   stale and releases the worktree.
5. **Canceled is no failure**: no failure class, no alert, not counted as a failure in stats,
   and **never retried** (ADR 0036).
6. **The cancel goes through the launcher port (ADR 0057)** so the Kubernetes launcher (#165)
   can implement it later; the in-process launcher implements it now.

## Consequences

- A cancelled run is terminal and distinguishable from `rejected` (a gate decision) and `error`
  (a technical failure) — dashboards, KPIs and retry logic can treat it without special cases
  beyond the new status.
- Cancelling a run that has already finished is refused (the request is a transition on a
  non-terminal status).
- The Kubernetes launcher of stage 3 (ADR 0075) must implement `stop` on its port; until then a
  cancel on Kubernetes degrades to the in-process behaviour for the parts it shares.
