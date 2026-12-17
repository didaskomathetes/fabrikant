# ADR 0095: `fabrikant approve|reject` records the decision; the server resumes the run

Status: Proposed (2026-12-17)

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
   `--wait` optionally follows the run until it reaches a terminal status.
   `fabrikant requests approve|reject|answer` likewise records the decision and runs
   only the request's own effect here (in `respond`: e.g. applying an approved
   `git_push`); the wake of a run the request blocks is deferred to the server (2) —
   it never resumes the run in the CLI process.
2. The server resumes the run through the existing mechanism — the resume worker
   (`chat._start_resume_worker`), reached from `chat.requeue_approved_runs`. Besides
   server start, the scheduler now also runs that requeue periodically (with the
   stale-run sweep, ~every 2 min), so a CLI-recorded decision is picked up while the
   server keeps running.
3. The scheduler's dead-man's switch also reaps a `running` run whose liveness lease
   (`run_lease`) has expired — its owner process is gone — marking it `interrupted`
   immediately instead of after the stale-age limit, so retry/reconcile can pick the
   work up. A run whose lease is held (by any live process, including this one) is
   never reaped this way.

## Consequences

- A CLI approval survives the CLI process exiting immediately; with no server running,
  the run resumes at the next server start (as an approval queued while the server was
  down always did).
- `--wait` without a running server waits until a server appears and finishes the run.
- Amends ADR 0015: its Consequences ("The CLI path (`fabrikant approve`, separate
  process) stays synchronous") no longer applies — the CLI records the decision and
  returns, like the UI/API path; the server's resume worker executes the run.
- Amends ADR 0078. Decision 6 there requires only that the response wakes the waiting
  run, with no polling by the run; it does not say the CLI resumes synchronously. For a
  decision recorded by a CLI process the wake is the server's: the periodic requeue (2)
  starts the resume worker (or ends the run), so the run waits for that sweep instead
  of being resumed in the deciding process. "Stage 2: `step_run`", decision 3 there
  ("rejected: the run ends `rejected` at once") is amended accordingly: a rejection
  decided in the server (UI/API) still ends the run at once, but a CLI-recorded
  rejection ends it at the server's next periodic requeue (~2 min). A rejection of a
  pre-stage-2 run gate (no request of its own) is bookkeeping only and still ends the
  run in the CLI.
