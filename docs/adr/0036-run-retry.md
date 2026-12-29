# ADR 0036: Run retry with backoff and shelving of exhausted jobs

> Originally written in German; translated to English 2026-11-30 (wording only, content unchanged).

**Status:** Accepted (2026-10-23; draft 2026-10-21, revised 2026-10-22 after review);
amendment 2026-10-26 (accepted 2026-10-28): `max_wait`, canonical trigger keys, store contract for
uniqueness and claim — the review points that did not reach `main` with the closed amendment PR; references fixed 2026-12-02;
amendment 2026-12-24 (accepted and revised the same day): default retry policy of the bundled templates (#68)
**Implementation:** shipped (`src/fabrikant/retry/`; blocked by ADR 0035 and ADR 0043)
**Builds on:** ADR 0035 (failure classification).
**Amends:** ADR 0012 (retry *within* a step), ADR 0025 (alert dedup), ADR 0034 (run model;
for the new fields see decision 8).
**Partially replaces:** ADR 0014, section "No auto-retry" (see decision 7).

## Context

`reconcile` counts every run as done, including `fail`/`error`; retry is manual (ADR 0014).
As of 2026-10-21 there were **69 issue/PR triggers** whose runs had all failed and that were never
repeated, mostly `develop`. Some only failed because of restarts, network errors or
hanging agent sessions (ADR 0035: `interrupted`, `transient`). These jobs silently drop out of
the process.

*Data basis:* run records under `runs/*/*.json`, grouped by `(project, loop, trigger)` for
`on_issue:*`/`on_pr:*`; counted are groups in which every run is `fail` or `error`. The
count ran in the course of 2026-10-21 (1,230 records → 69); the same query on the state at the
end of that day yields 1,246 records → 72 (40× `develop`).

ADR 0014 rejected auto-retry because of the danger of an endless loop with permanently broken issues.
With failure classification this danger can be ruled out in a targeted way.

## Overview

A chain holds the retry state of a job `(project, loop, trigger)`;
the events from decision 4 drive the state machine.

```mermaid
stateDiagram-v2
    [*] --> pending: run 0 fails (class in on, max > 0)
    pending --> pending: attempt n < max fails (class in on)
    pending --> exhausted: attempt max fails / class outside on
    pending --> resolved: run of the same key ends pass
    pending --> dismissed: attempt rejected at the approval gate / trigger no longer valid / dismissed in the UI
    exhausted --> pending: UI retry now (full budget)
    exhausted --> resolved: run of the same key ends pass
    exhausted --> dismissed: trigger no longer valid / dismissed in the UI
    resolved --> [*]
    dismissed --> [*]
```

## Terms

- **Run 0:** the regular run of a trigger (poll, webhook, cron tick, manual).
- **Attempt *n*** (`attempt = n`, 1 ≤ *n* ≤ `max`): the *n*-th automatic repetition.
- **Chain:** the retry state of a job `(project, loop, trigger)`. `Trigger` is the
  **stable key** of the triggering source, **not** the ID of the individual tick, event or
  webhook delivery (delivery id). Further cron ticks therefore carry the same key.
  Canonical form (fields that are immutable over the lifetime of the job):

  | Source | Key |
  |---|---|
  | Cron | `cron:<schedule-id>` (id of the schedule in the spec, not the tick) |
  | Issue (poll/webhook) | `issue:<owner>/<repo>#<number>` |
  | PR (poll/webhook) | `pr:<owner>/<repo>#<number>` |
  | Event without issue/PR/schedule reference | no key → **no chain**, failure alerts as before |

  The key's lifetime ends with the chain (terminal state, decision 4); a
  later failure of the same object opens a new chain. Different repositories or
  numbers do not collide, repetitions of the same object find the same chain.

## Decision

1. **Retry policy per loop, off by default** (bundled templates: see the amendment of 2026-12-24). Spec field `retry` at
   project or loop level. A loop `retry` replaces the project block completely (no field merge); `max: 0` at loop level
   switches off a project policy for this loop.

   ```yaml
   retry:
     max: 3                      # additional attempts after run 0 → at most 4 runs
     backoff: [5m, 30m, 2h]      # waiting time before attempt 1, 2, 3 (last value repeats)
     "on": [interrupted, transient]
     max_wait: 24h               # upper bound for retry_after (see below)
   ```

   **Validation** (spec error unless stated otherwise):

   | Field | Rule | if missing |
   |---|---|---|
   | `max` | integer ≥ 0; `0` = no retry | `3` |
   | `backoff` | non-empty list of durations > 0 (`45s`, `5m`, `2h`, `1d`). Fewer entries than `max`: the last one applies to all further ones. More entries than `max`: **warning** (no effect). | `[5m, 30m, 2h]` |
   | `max_wait` | duration > 0 (format as `backoff`); upper bound for the waiting time from `retry_after`, measured from the end of the previous run. Applies to all attempts of the chain. | `24h` |
   | `on` | non-empty subset of `interrupted`, `transient`; duplicates have no effect. `environment`, `outcome`, `unknown` are rejected. | both |
   | other | unknown keys are rejected | |

   Waiting time before attempt *n*: `backoff[min(n, len(backoff)) − 1]`, measured from the end of the
   previous run. If the failed run reports a `retry_after` (ADR 0035, e.g. the reset time
   of an LLM limit), the later of the two points in time applies:
   `next_attempt_at = max(end + waiting time n, min(retry_after, end + max_wait))`. Without a
   `retry` block (run 0, no chain yet) the default `24h` applies to the cap according to ADR 0035.
   This way attempts within
   a known limit consume no budget, and runs that failed on the same limit wait
   together for the reset (they then start simultaneously only within the limits of the worker pool).

   **YAML trap:** PyYAML (YAML 1.1) reads the unquoted key `on` as the boolean `True`. The
   parser treats `True` as `on` as long as `on` is not additionally set; examples and
   project specs quote `"on"`. Parsing and semantics live in exactly one module
   (`src/fabrikant/retry/policy.py`, `RetryPolicy`), which the relay design (ADR 0037) uses as well.

2. **Cron loops are retried like all others.** The retry follows the backoff, not the
   next tick; otherwise a weekly job would lose a week. So that retry and tick
   do not run twice:

   - As long as a chain is `pending` for the loop, a due cron tick is **skipped**
     (log entry, no run); the chain does the same work. A skipped tick is
     not made up.
   - Validation against the cron interval (shortest gap between two ticks):
     an effective `backoff` value ≥ interval is an **error** (the tick would come earlier than the
     retry); if the whole chain (sum of the first `max` waiting times) takes longer than the interval,
     that is a **warning** (ticks are skipped).

3. **Retry chains are records of their own, not new run statuses.** A chain holds
   `(project, loop, trigger)`, `state`, `next_attempt_at` and `last_run_id` (run id of the last
   run of the chain). Nothing more: attempt number and history are stored on the runs (`attempt`,
   `retry_of`, decision 8) and derived via `last_run_id` → `retry_of` → …. Per
   key there is at most one chain in state `pending`, and per chain at most one
   running attempt; both are guaranteed by the store (ADR 0034), not by the scheduler alone:

   - **Uniqueness:** unique key `(project, loop, trigger_key)` on chains with `state =
     'pending'` (SQL: partial unique index; JSON: check within the same lock).
   - **Claim:** a chain additionally carries `claimed_run_id` (`NULL` = free). A due
     attempt is started only by whoever, in a single transaction, sets `claimed_run_id` from `NULL` to the
     new run id, conditional on `state = 'pending'` and `next_attempt_at <= now` (SQL:
     `UPDATE … WHERE … RETURNING`; exactly one affected row wins). Whoever hits 0 rows
     starts nothing.
   - **Release:** the end of the attempt resets `claimed_run_id` and updates state and
     `next_attempt_at` in the same transaction. After a restart the reaper (ADR 0035)
     releases the claim of a run that is no longer running, before the scheduler starts due attempts.
   - **JSON phase:** read–check–write lies completely under the exclusive file lock on
     `state/retry-chains.json` (cross-process, `flock`); writing is atomic (temporary
     file + `rename`). Claim and uniqueness are thus the same operations as in the SQL store
     and are taken over from there unchanged.

   Finished chains remain as history; a later failure of the same key (e.g. the next cron tick) opens a
   new one. The state machine of the runs (ADR 0034) stays unchanged.

4. **State machine of the chain** (`pending → exhausted | resolved | dismissed`, `exhausted →
   pending | resolved | dismissed`):

   | Event | Effect |
   |---|---|
   | run 0 fails with a class in `on`, `max > 0` | new chain `pending`, `next_attempt_at` for attempt 1 (decision 1) |
   | attempt *n* fails with a class in `on`, *n* < `max` | stays `pending`, `next_attempt_at` for attempt *n*+1 (decision 1) |
   | attempt `max` fails, **or** an attempt fails with a class outside `on` | `exhausted` |
   | a run of the same key ends `pass` (attempt, cron tick, manual) | `resolved` |
   | an attempt ends `rejected` at the approval gate | `dismissed` (human decision) |
   | trigger no longer valid (issue closed, PR merged/closed) | `dismissed` |
   | UI *dismiss* (from `pending` or `exhausted`) | `dismissed`, `next_attempt_at` deleted; a running attempt runs to the end but schedules nothing anymore |
   | UI *retry now* (only from `exhausted`) | immediately starts a run with `attempt = 0`, `retry_of = last_run_id`; chain `pending` again with full budget |

   A server restart *during* an attempt is the core case: the reaper ends the run as
   `interrupted` (ADR 0035), that consumes the attempt, and the next one is scheduled after backoff.
   A run aborted by a human (open question `canceled` in ADR 0035) sets the chain to
   `dismissed` as soon as that status exists.

   *Amendment proposed by ADR 0098 (pending the maintainer's decision):* a run ending `canceled`
   is never retried — it consumes no attempt and never schedules a retry, and the chain treats it
   like a human decision (`dismissed`), not like a failure.

5. **The scheduler starts due attempts**, also after a restart (like
   `requeue_queued_runs`); overdue attempts start immediately, exactly one per chain (the claim from
   decision 3 succeeds for exactly one starter). An attempt
   goes through all gates again (approval, blocker). With a paused or disabled loop, a
   due attempt waits until it is released and consumes no budget.

6. **Shelf and alerts.**
   - `pending`: no `run_failed` alert for runs of the chain. Visible on the run (list, modal:
     "attempt *n*/`max`, next at …") with the action *dismiss*.
   - `exhausted`: exactly one event `run_exhausted` via the alert channels (dedup per ADR 0025) with
     class and error of the last run; `environment` is highlighted (ADR 0035). Entry in the
     UI list "Shelved" (analogous to approvals) with class, last error, number of attempts and the
     actions *retry now* and *dismiss*.
   - `dismissed` and `resolved`: no alert. *Dismiss* is a deliberate acknowledgement in the UI, in
     which the last error was visible; so no alert is lost silently.
   - Failures without a chain (loop without `retry`, class not in `on` at run 0) alert as
     before with `run_failed`.

7. **ADR 0014 stays valid at its core:** `reconcile` starts no second run for a trigger
   that already had one. Repetition happens exclusively through the retry policy, limited by
   `max`. Only the statement "retry stays manual" no longer applies.

8. **Persistence and order.** The implementation extends the run model (ADR 0034) with the optional
   fields `retry_of` (run id of the previous run of the chain) and `attempt` (0 = run 0 or
   *retry now*); existing data reads as `None`/`0`. Until the SQL store (ADR 0034), chains are stored
   as JSON under `state/` (file lock like the other `state/` files). If the SQL store lands first,
   fields and chain table are added by migration, otherwise directly into the schema; the import
   (ADR 0034, step 4) takes over the JSON chains.

9. **Precondition:** ADR 0043 (reconcile deduplicates queued and paused runs). Retry queues
   runs and would otherwise aggravate the double-run gap described there.

## Rationale

- **Bounded and targeted:** only classes where repeating plausibly changes something, and
  at most `max` additional runs per chain. An attempt with a different class ends the chain
  immediately. The endless loop from ADR 0014 is thus ruled out.
- **Opt-in per loop:** not every loop is idempotent. An aborted `develop` run may have
  left behind a branch or PR; the loop has to tolerate that before it gets `retry`.
  (Changed for bundled templates by the amendment of 2026-12-24.)
- **Chains instead of run statuses:** retry is a property of the job, not of a run. That keeps
  the state machine from ADR 0034 small. The chain stores only what cannot be derived from the
  runs.
- **Cron without a special case:** one set of rules for all triggers; the interval validation catches the
  cases in which retry and tick would collide.
- **Nothing drops out silently:** whatever does not heal ends up visibly in a list with an action.

## Rejected alternatives

- **Retry without classification:** repeats deterministic errors n times and delays the alert
  by n × backoff.
- **Run status `retrying`/`exhausted`:** mixes job and execution, enlarges the
  state machine without need.
- **Retry via `reconcile`** (do not count failed runs as done): no backoff, no
  limit, no shelf; exactly the endless loop from ADR 0014.
- **For cron, the next tick is the retry:** with long intervals (weekly) a
  whole run is lost, especially with `transient` errors that heal after minutes.
- **List of run ids in the chain:** redundant to `retry_of`/`attempt` on the runs; two sources
  that can diverge.
- **Wait for a Postgres queue with DLQ:** platform rebuild in phase 2, while the loss happens
  now. The chains can later be taken over into the store or queue.

## Consequences

- (+) Aborted and transiently failed triggers heal themselves, also across restarts.
- (+) Exhausted jobs are visible and can be kicked off again with one click.
- (−) Loops with `retry` must be idempotent (branch/PR already exists, comment already
  posted). `develop` only gets `retry` once that is clarified (idempotency keys: issue #267).
  (Changed for bundled templates by the amendment of 2026-12-24.)
- (−) Loops with an approval gate make a new approval request per attempt (up to `max` + 1 for
  the same trigger). Keep `max` small for such loops.
- (−) Cron ticks are dropped while a chain is running.
- (−) One more persistent state (chains) besides the runs; moves into the run store with the SQL store (ADR 0034).

## Amendment 2026-12-24: default retry policy of the bundled templates

**Status:** Accepted (2026-12-24); implementation: #68.

**Context.** Retry is off by default and set per loop (decision 1). No bundled template (ADR 0067) sets it, so a template
run that ends `interrupted` or `transient` strands its issue or pull request, which is the loss this ADR was written
to prevent. This ADR gave two reasons for the opt-in: a loop must tolerate what an aborted run left behind, and
`develop` was to wait until that was clarified (#267). Since then:

- ADR 0082 is implemented: a new run of a loop that produces changes continues from the last stored checkpoint of the
  failed one, if there is a usable one. This is best effort: work of the step that was running when the run ended may be
  missing, a checkpoint can be discarded, and read-only loops such as `review-pr` have none. The attempt then starts
  from scratch.
- The `pr` step returns an open pull request of the same head branch instead of creating a second one.

**Decision.**

1. **The bundled templates carry a default policy:**

   | Template | `max` | `backoff` | `on` | `max_wait` |
   |---|---|---|---|---|
   | `develop`, `hotfix` | 3 | `[5m, 30m, 2h]` | `interrupted`, `transient` | `24h` |
   | `docs`, `dogfood` | 1 | `[5m]` | `interrupted`, `transient` | `24h` |
   | `review-pr`, `bugfix-hitm`, `escalation` | none | | | |

   `docs` and `dogfood` open their pull request only after an approval, and every attempt that gets there asks again.
   `bugfix-hitm` has three human gates and is restarted by hand; `escalation` waits for a human anyway.
   `review-pr` gets no default for now. A run recognises only its own review, so an attempt that starts after the review was
   posted reviews the same commit again. Two verdicts without a new commit between them can count as a stalled pull
   request and call for a human. It can get the default once an attempt reuses the verdict of an earlier run of its
   chain and verdicts on the same commit count as one round.
2. **Precedence:** `retry` of the loop instance, then `retry` of the project, then the template default. Exactly one
   block applies as a whole, as in decision 1. A template default therefore never replaces a project policy, also not a
   project-wide `max: 0`: what counts is whether a block is present, not whether it results in a policy.
3. **The default is a template field of its own, not `retry` in the template's loop.** Expanding a template copies its
   loop into the spec, where a `retry` block could not be told apart from one the loop instance sets, and would replace
   the project policy. The field survives the expansion as a default and is only read when neither the loop instance nor
   the project has a `retry` block.
4. **Cron:** the template default does not apply to a loop with a cron trigger. The interval validation of decision 2
   could otherwise reject a spec that was valid before the upgrade. The policy belongs to the loop, not to a trigger, so
   the issue and PR triggers of such a loop get no default either; it needs a `retry` block of its own.
5. **Who gets it:** every loop that references a bundled template with `use:`, including existing specs, from 0.6.0 on
   or earlier with `template_retry: true` (see Rollout).
   A loop copied from a template and a user template that shadows a bundled name do not get it. Neither does a loop that
   adds or replaces steps (`insert:`, `steps:`): its own steps may not be safe to repeat.
6. **Everything else stays opt-in.** A loop without a bundled template has no retry unless its spec sets one. #267 is no
   longer a precondition for `develop`; it stays open for steps whose side effects are not safe to repeat.
7. **The trigger is checked again before every attempt**, for every loop with a policy. Besides an issue or pull request
   that is closed (decision 4 of this ADR), its label conditions count: if they no longer hold, for example because the issue now
   has an excluded label, the chain is `dismissed`. If the issue is blocked, the attempt waits and consumes no budget.

Decision 7 of this ADR itself is unchanged: `reconcile` starts no second run for a trigger that already had one. Triggers that failed before
the upgrade are not retried by themselves either; only `fabrikant retry-backfill`, started by hand, creates chains for them.

**Rollout (2026-12-26).** In 0.5.0 the default policy applies only if the project sets
`template_retry: true`. While the setting is missing, nothing is retried and a warning names the affected loops. In 0.6.0 the setting defaults to `true`.

**Consequences.**

- (+) Template loops recover from restarts and short outages: from 0.6.0 without any setting, in 0.5.0 with
  `template_retry: true`.
- (−) The behaviour of existing installations changes with 0.6.0, or earlier with `template_retry: true`: template loops
  start up to `max` additional runs per trigger, which costs model usage. Each run can itself restart its agent
  sessions (`retries` of the step), so one trigger can cost several times a single run. The release notes must say so
  and name `template_retry: false` (project) and `retry: {max: 0}` (loop or project) as the ways back.
- (−) From then on `fabrikant retry-backfill` covers template loops too: it creates chains for all their triggers
  whose runs have all failed, however old. The release notes must warn about it; running it is not part of the upgrade.
- (−) An attempt starts the loop from its first step. A run that failed after opening its pull request runs the builder
  again on the same branch.
- An attempt asks for an approval again, except where ADR 0104 lets it reuse one: the gate is bound to a pull request
  whose reviewed content has not changed. The gates of `docs` and `dogfood` come before the pull request and always ask.
- (−) The run-failure alert of such a run comes only when its attempts are used up (decision 6).
- #68 also updates `docs/runs.md`, which calls retry "off by default", and `docs/templates.md`.

**Rejected alternatives.**

- **Template policy as an ordinary loop `retry`:** replaces the project policy silently, also `max: 0` (decision 3).
- **Default for all loops in the engine:** also hits loops whose steps are not safe to repeat.
- **Keep the opt-in and only document it:** the loss stays the default for everyone who starts from a template.
