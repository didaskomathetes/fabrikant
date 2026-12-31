# ADR 0102: Execution mode — the server only enqueues runs when `FABRIKANT_EXECUTION=dispatcher`

**Status:** Accepted (2026-12-25, shipped in 0.4.0; proposed 2026-12-18); corrected 2026-12-25: `fabrikant run` only enqueues in
`dispatcher` mode

**Amends:** ADR 0099 (decision 2 / Consequences: in `dispatcher` mode the dispatcher, not the server's resume worker, executes approved resumes)

**Amendment proposed 2026-12-30 by ADR 0111 (pending):** the dispatcher also starts the chat session pods.

## Context

ADR 0075 separates the server (UI, API, scheduler, approvals) from the dispatcher that claims queued runs
from the run store and executes them. Today the server still starts runs itself in-process (manual runs,
trigger runs, resumes after approval, retry attempts), so killing or restarting the server also kills or
interrupts its runs. Operators need an explicit switch to keep the server out of execution.

## Decision

Add `FABRIKANT_EXECUTION` with two values:

1. `inprocess` (default, unchanged): the server executes runs as before.
2. `dispatcher`: the server only writes run requests as `queued` records to the run store; `fabrikant
   dispatch` claims and executes them. Every server start path funnels into that single enqueue path:
   manual/priority runs, trigger runs, approved resumes (marked `approval_queued` on their existing
   `needs_approval` record) and retry attempts. The server starts no worker threads, resolves no launcher and
   does not requeue queued records on startup (they are already the dispatcher's queue). In this mode the
   dispatcher executes approved resumes in place of the server's resume worker (amends ADR 0099 decision 2).
3. The dispatcher handles queued records and approved resumes through the same claim/lease/run-request path.
   A disabled loop's queued resume revokes the queued approval without consuming the run; a manual retry keeps
   manual priority semantics (runs while paused) even when its trigger names the original event.
4. Invalid values fail configuration validation with a user-visible message (`en`/`de`). The setting is
   documented in `docs/configuration.md` and `fabrikant.env.example`.

## Consequences

- Killing the server does not stop a dispatcher-executed run; the UI and API continue to read run state from
  the database.
- The default deployment is unchanged: without the setting, runs execute in the server process.
- Pre-existing standards remain: queued records are the queue, claiming is a compare-and-set transition, and
  the dispatcher hands its run lease to the engine.
- `fabrikant run` only enqueues in `dispatcher` mode, like every other start path; the dispatcher executes the run.
  Replay and eval still execute in the CLI process. (Corrected 2026-12-25: the first version said that
  `fabrikant run` executes in the CLI process in both modes.)
