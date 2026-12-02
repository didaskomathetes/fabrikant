# ADR 0043: Reconcile dedup — queued triggers and paused runs

> Originally written in German; translated to English 2026-11-30 (wording only, content unchanged).

**Status:** Accepted (2026-12-02: implemented — queued-trigger dedup in `src/fabrikant/engine.py`, paused-run dedup in `runs.claim_run`; proposed 2026-10-23); references fixed 2026-12-02
**Decided by:** Fabrikant (dogfooding)
**Amends:** ADR 0028 (dedup), ADR 0011 (approval), ADR 0015 (priority claim)
**Out of scope:** issue #70 (trigger runs survive a restart) — deliberately not part
of this ADR, see "Rejected alternatives".

## Context

Dogfooding E2E of an ADR PR (`Workers: 1`): two `approval` runs for the same `on_pr` key.
Causes: (1) the run record is only created once `work()` runs in the pool; the
`reconcile` comparison (`loop_run_triggers`) does not see waiting jobs and queues the
trigger again on the next poll. (2) A paused `needs_approval` run releases
its claim (ADR 0028: "does not count as active"), so a second run of the same
loop + reference can start.

## Overview

Queued triggers are deduplicated in memory; at claim time a paused
`needs_approval` run blocks the same reference, except for the resume of that very run.

```mermaid
flowchart TD
    A["trigger fires (poll tick)"] --> B{"trigger (project, loop, trigger) already queued?"}
    B -- "yes" --> C["drop the second enqueue (in-memory dedup)"]
    B -- "no" --> D["enqueue (entry is removed as soon as work() starts)"]
    D --> E["claim_run"]
    E --> F{"blocking (manual run)?"}
    F -- "yes" --> G["claim is not blocked"]
    F -- "no" --> H{"needs_approval run for the same loop + reference?"}
    H -- "no" --> I["claim OK"]
    H -- "yes" --> J{"own run (exclude_run_id)?"}
    J -- "yes" --> I
    J -- "no" --> K["claim = None (blocked until approve/reject)"]
```

## Decision

- `_safe_run` remembers queued triggers `(project, loop, trigger)` in memory and
  does not queue the same trigger again. The entry is removed as soon as `work()` starts
  (from then on the claim and the record protect); it is process-local like slots and dedup.

  ```
  Pool (1 worker):  [running: on_pr:#7]  [waiting: on_pr:#8]

  poll tick fires on_pr:#8 again:
    without dedup:  [running: #7]  [waiting: #8]  [waiting: #8]   ← double run
    with dedup:     [running: #7]  [waiting: #8]                  ← second enqueue dropped
  ```

- A non-blocking `claim_run` returns `None` if a run in status
  `needs_approval` exists for the same loop + `dedupe_key` (`issue_number`/`pr_number`).
  Loops without a reference are exempt. The priority claim (`blocking=True`,
  manual runs) is not blocked.

  ```
  r1 (approval, pr_number=5): needs_approval   ← claim free, reference taken

  new trigger on_pr:#5 → claim_run → None    (blocked until approve/reject)
  new trigger on_pr:#6 → claim_run → OK      (different reference)
  ```

- The **resume of a paused run** does not block itself: `claim_run`
  accepts `exclude_run_id`, through which the resumed run removes its own
  `needs_approval` record from the check (CLI approve claims
  non-blocking; the chat/server resume goes through `blocking=True`).

  ```
  CLI: fabrikant approve r1        (r1 = needs_approval, pr_number=5)

  claim_run(vars={pr_number: 5})                          → None  ✖ (own record)
  claim_run(vars={pr_number: 5}, exclude_run_id="r1")     → claim ✔
  ```

## Rationale

- **In-memory dedup for waiting jobs:** the state "queued, no record
  yet" exists only in the process; an in-memory set has exactly the same
  lifetime as the pool queue it deduplicates. Persistence would only be
  needed if the job had to survive restarts — that is issue #70.
- **Paused runs keep holding the reference:** a `needs_approval` run has already
  prepared its work (e.g. the PR branch); a second run for the same
  reference would do the same work twice and create two approval
  requests. Blocking until approve/reject is the expected behavior, not an
  edge case.
- **`exclude_run_id` instead of a status change before the claim:** setting the record to
  `running` before the claim would reorder the state machine (the claim
  can return `None` → the record would have to be reset). The exception rule
  stays local and touches no other paths.

## Rejected alternatives

- **Persist waiting triggers as `queued` records:** would also solve the
  restart loss (issue #70), but needs the central start use case and
  the start policy from issue #70 — too large for this fix. Until then the
  entry stays process-local; after a restart the waiting job is lost
  (as today), and the next poll/cron tick queues it again.
- **Resume via status change (`needs_approval` → `running`) before the claim:**
  see rationale; it would complicate the claim-failure path.
- **Count `needs_approval` runs as active (do not release the claim):** would
  occupy slots (`max_parallel`) that the paused run does not use, and
  would repeal ADR 0028 ("does not count as active").

## Consequences

- No duplicate approval requests / duplicate work in `refine`/`develop`.
- A paused run blocks new triggers for the same reference until approve/reject;
  `claim_run` reads the project's run records for this (file I/O per claim —
  acceptable until the SQL store of ADR 0034 replaces the records).
- Event triggers (`on_pr` without `reconcile`) are dropped as long as the same trigger is still
  waiting; the waiting job carries the older variables.
- Regression tests in `tests/test_run_slots.py` (claim dedup) and
  `tests/test_cli.py` (resume with `vars`).
