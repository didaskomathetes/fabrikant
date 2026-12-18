# ADR 0099: `fabrikant approve|reject` records the decision; the server resumes the run

Status: Accepted (2026-12-17: implemented in #612; proposed 2026-12-17); amendment proposed 2026-12-18 by ADR 0100 (pending the maintainer's decision: in `dispatcher` execution mode the dispatcher, not the server's resume worker, executes approved resumes)

## Context

`fabrikant approve <run>` used to resume the approved run **inside the CLI process**
(a synchronous waker calls the engine there). When the CLI process ended before a long
gated step finished (e.g. `pr_merge` waiting for required checks after `update_branch`),
the run stayed `running` forever with no process working on it (#605). The UI/API path
never had this problem: it records the decision and a worker in the long-lived server
process resumes the run.

## Decision

Approving a gate is a decision, not a place to execute the run:

1. `fabrikant approve|reject` only records the decision durably (the `step_run`
   decision request is answered; a pre-stage-2 run gate is stored as
   `approval_queued` / rejected) and returns. It never calls the step executor.
   `--wait` optionally follows the run until it reaches a terminal status and
   `--timeout` bounds it; without a recorded decision it does not wait. `fabrikant
   requests approve|reject|answer` likewise records the decision and runs only the
   request's own effect here (in `respond`: e.g. applying an approved `git_push`).
   The CLI waker (`cli._cli_wake`) ends a gate that was not approved (rejected,
   withdrawn, stale or failed `step_run` request) in-process through
   `end_rejected_gate` — bookkeeping only, it runs no step, so this agrees with
   ADR 0078's "at once". Every resume is deferred to the server (2); a resume in
   the CLI process is never started, so exiting cannot orphan a long step.
2. The server resumes the run through the existing mechanism — the resume worker
   (`chat._start_resume_worker`), reached from `chat.requeue_approved_runs`. Besides
   server start, the scheduler now also runs that requeue periodically (~every 2 min,
   only after the kill-switch check, so a tripped kill switch starts no runs), so a
   CLI-recorded approval is picked up while the server keeps running and a CLI exit
   cannot orphan a long gated step. A resume that fails in the worker revokes the
   approval, writes the failure to the run log and the process log, and the periodic
   requeue does not spawn a worker for the same failed attempt again; an explicit
   approval or wake retries after the cause is fixed.
3. The scheduler's dead-man's switch also reaps a young `running` run whose liveness
   lease has expired — its owner process is gone — marking it `interrupted` immediately
   instead of after the stale-age limit, so retry/reconcile can pick the work up. Only
   a run with an expired **shared store lease row** is reaped as orphaned (and not held
   by any live lease): with no row (file-lease-only/degraded mode, or a foreign run) its
   liveness is not visible here and it waits for the stale-age limit. A run with a
   cancel request (`cancel_requested_at`, ADR 0098) is booked `canceled`, never retried
   and without a failure kind, instead of going through retry/alerting.

## Consequences

- A CLI approval survives the CLI process exiting immediately; with no server running,
  the run resumes at the next server start (as an approval queued while the server was
  down always did). A rejected gate still ends at once, in the server or the CLI.
- `--wait` without a running server prints a periodic "still waiting — is a server
  running?" line; `--timeout` gives up, and no wait starts if no decision was recorded.
- Amends ADR 0015: its Consequences ("The CLI path (`fabrikant approve`, separate
  process) stays synchronous") no longer applies — the CLI records the decision and
  returns, like the UI/API path; the server's resume worker executes the run.
- Amends ADR 0078: decision 6 there requires only that the response wakes the waiting
  run, with no polling by the run; it does not say the CLI resumes synchronously. The
  CLI's waker ends rejected gates in place and defers resume wakes to the server's
  periodic requeue (2). The rejection rule of ADR 0078 is unchanged: a rejected gate
  ends the run `rejected` at once, in every process.

*Amendment proposed 2026-12-18 by ADR 0100, pending the maintainer's decision:* in
`FABRIKANT_EXECUTION=dispatcher` mode the server only marks the approved resume
(`approval_queued`) and the dispatcher, not the server's resume worker, claims and
executes it; the server's resume worker executes runs only in the default `inprocess`
mode. The rest of this ADR is unchanged.
