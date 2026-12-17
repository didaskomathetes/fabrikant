# ADR 0015: Queue approvals while the project lock is held

**Status:** Accepted (2026-10-19; proposed 2026-10-19; changed by ADR 0028); references fixed 2026-11-26 and 2026-12-02; amended 2026-12-17 by ADR 0099: the CLI path no longer stays synchronous — `fabrikant approve|reject` records the decision and the server resumes the run
**Context:** Runs of a project share a worktree and are serialized by a project
lock (`runs.project_lock`). A `needs_approval` run does not hold the lock during
the pause. If it was approved while another run of the same project was running,
`_chat_resume` rejected it with "already running". The approval was lost, and the
human had to wait and then click again. With many trigger runs (on_issue/on_pr
reconcile, ADR 0014) the project is almost always busy, so approving was
effectively blocked.

## Overview

An approval given while the project lock is held is not rejected: the run is queued, a resume worker waits for the
lock, and after acquiring it the status is re-checked — a reject while waiting wins.

```mermaid
stateDiagram-v2
    [*] --> needs_approval
    needs_approval --> approval_queued: approve while the project lock is held (record gets approval_queued, resumed = true)
    approval_queued --> waiting_for_lock: resume worker waits blocking for the project lock
    waiting_for_lock --> recheck_status: lock acquired
    recheck_status --> needs_approval: reject while waiting wins (no resume)
    recheck_status --> resumed: resume the run
    resumed --> [*]
```

## Decision

- Approving while the lock is held is **accepted and queued**: the run record
  gets `approval_queued: <ISO time>` and stays `needs_approval`. A resume worker
  thread waits **blocking** for the project lock and then continues. `resumed` in
  the API response is `true`.
- After acquiring the lock the worker checks the status again: a **reject while
  waiting wins** (no resume).
- **Idempotent:** at most one worker per run per process (`_resume_workers`). A
  repeated approve reports "already approved".
- **Restart-safe:** `serve()` starts a worker again for all `needs_approval` runs
  with `approval_queued` (`requeue_approved_runs`).
- Serialization itself remains (shared worktree).

## Consequences

- Approvals are no longer lost. The UI shows the waiting state.
- A waiting worker blocks a thread until the running run ends. If that run hangs,
  the approval waits with it (the step timeout limits this).
- The CLI path (`fabrikant approve`, separate process) stays synchronous. Its lock
  is process-local and not affected by this problem. *(Amended 2026-12-17 by ADR 0099
  (#605): the CLI path no longer stays synchronous. `fabrikant approve|reject` — and
  `fabrikant requests ...` decisions on a blocking request — record the decision
  durably and return; a rejected `step_run` gate still ends the run at once (no step
  runs), while the server's resume worker (reached from the periodic
  `requeue_approved_runs`, at server start and in the scheduler) executes every
  resumed run, so the CLI process ending can no longer orphan a long gated step.)*
