# ADR 0084: Several instances on one database — run slots, scheduler, worktrees

**Status:** Proposed (2026-12-14; design for the follow-ups of issue #86 — implementation pending)
**Affects:** ADR 0019 (cross-process slots/dedup follow-up), ADR 0028 (run slots,
worktree lease), ADR 0034 ("Not part of this ADR": multiple instances, remaining
state), ADR 0075 (stage 2: state in the database, two server processes on one
PostgreSQL database). None of them is edited here beyond the 2026-12-14
persistence amendments to ADR 0004 and ADR 0019.
**Issues:** #86 (remaining file state; several instances on one database),
#51 (lease-based reaper), #70 (durable queue), epic #114.

**Terminology:** an *instance* in this ADR is a server process sharing one database. It is not the separately
identified installation of #487 (own `FABRIKANT_INSTANCE` id, own database, same target repository); that
ownership rule is not decided here.

## Context

After ADR 0034, runs live in one SQL store, but coordination does not: run slots
(`max_parallel`, dedup, `exclusive_group`, priority/loop waiters in
`runs.claim_run`) are counters in the server process, the scheduler thread
ticks per process with in-memory seen/cron state, and worktree leases are
host-local files (ADR 0019 keeps the limitation explicit). Two server processes
on one database could exceed `max_parallel`, start the same trigger twice, and
the store lease of `run_lease.py` (#51) already covers only run liveness.
ADR 0075 stage 2 requires: two server processes on one PostgreSQL database
neither lose nor double-run a trigger, a restart loses no queued run, and local
SQLite mode is unchanged. Issue #86 also asks for the remaining file state to
move into the store, one kind at a time.

## Decision

### 1. Coordination is a store transition, not a leader

There is no leader election and no instance is special. Every instance ticks
and may claim work; exactly one claim wins because claiming is a transaction
with a precondition in the shared store (ADR 0034 decision 3), on PostgreSQL
with row locks (`FOR UPDATE`, `SKIP LOCKED` where a queue is drained). A
duplicate read-only poll is tolerable; a duplicate run start is not — the run
record/dedup transition is the gate, as it already is for the pause re-check at
execution time (ADR 0019 amendment 2026-10-25).

### 2. Run slots live in the store

A `run_slots` table group (in the same store, one group per ADR 0075) replaces
the in-process counters of `claim_run`: one row per claim carrying scope
(project slot or loop slot), dedup key (`project/loop/item`), `run_id`, owner
(the per-process owner token of `run_lease.py`: hostname, pid, random part) and
a heartbeat. Claiming succeeds only if no fresh row holds the dedup key or a
group-mate's key and the fresh rows of the scope are below its limit
(`max_parallel` / loop `max_parallel`, ADR 0028); release is idempotent at run
end. Expired rows (heartbeat older than the lease timeout, same cadence as
`run_leases`, #51) no longer block and are reaped by any instance. Priority
waiters (ADR 0015 queued approvals/manual runs) stay a process-local waiting
room only: waiting holds no store slot, and the slot is claimed in the store
immediately before execution — the same re-check pattern as pause at execution.

### 3. The scheduler is leaderless, claim-at-fire

Each instance runs its scheduler tick, but every firing is claimed before it
starts anything: a cron minute, an `on_start` fire, a due one-off run or a due
retry attempt is claimed by a store transition keyed on its identity
(project/loop/minute or chain/one-off key), so exactly one instance fires it
and the others skip it. Poll triggers (`on_issue`/`on_pr`/`on_file`/`on_slack`)
keep only read-only observation per process; their seen/cursor state moves
into the store with the remaining-state follow-ups below and advances
conditionally (compare-and-set on the stored cursor), so two instances cannot
both advance past — or re-fire — the same event. Queued run records are the
queue (ADR 0075, #70); a restart loses none of them.

### 4. Worktrees stay host-local to the executing instance

A worktree is created, locked and cleaned up only by the instance that executes
the run; worktrees are never shared between instances (from ADR 0075 stage 3
the run orchestrator job owns the workspace). Cross-instance knowledge comes
from the store lease that already exists (`run_leases`): a live foreign lease
protects the run, an expired one does not, and only the instance on whose host
the worktree filesystem lives may delete it. The host-local lease file remains
the same-host fast path it is today (dual lease, `run_lease.py`); on a shared
filesystem deployments keep both, on separate hosts only the store lease
applies. A second instance therefore never deletes another instance's live
worktree, and "running at start means dead" stays replaced by the lease (#51).

### 5. Scope of the current #86 step — explicit narrowing

This ADR accompanies the step that moves **pause states (migration 0017) and
branch overrides (migration 0018)** into the store (ADR 0019/0004 amendments
2026-12-14). **This step is part of #86 — it does not resolve #86.** Those two
kinds are shared by every instance on the database from that step. The remaining
kinds are deliberately **not** moved by it; #86's acceptance ("move the remaining
state, one kind at a time") stays unmet until every kind below has moved, so #86
stays open. Each kind below needs its own follow-up issue (still to be filed —
none exists yet) with its own migration and PR ("one kind at a time"), in this
order:

| Kind | Lives today | Follow-up |
|---|---|---|
| Pause states, branch overrides | store (`loop_states`/`loop_state_changes`, `branch_overrides`) | done (this step) |
| Retry chains | `state/retry-chains.json` (`retry_chains.ChainStore`, file-locked) | `retry_chains` table; create/claim/transition are already single-transaction CAS operations and map 1:1 |
| One-off schedules | `state/onetime-runs.json` (`schedule.py`) | `onetime_runs` table; `pop_due` becomes an atomic claim (decision 3) |
| Users | `state/users.json` (`auth.py`) | `users` table (scrypt hash + role); sessions stay in-memory per process and need their own multi-instance decision in that follow-up |
| Agent state | `STATE_DIR/agent/<project>/` (`agent_state.py`) | store blobs per project/file; the copies inside a worktree remain files by design (`seed`/`merge_back`) |
| Slack cursors | `STATE_DIR/slack/<project>__<loop>.json` (`slack.py`) | store state per loop with conditional cursor advance (decision 3) |
| Trigger health | `state/trigger-health.json` (`trigger_health.py`, ADR 0077) | store entries per project/loop/trigger; ADR 0077 records this move as pending on #86 |
| Spec proposals | replaced by `spec_change` decision requests in the store (ADR 0078 stage 3); `spec_proposals.py` only migrates legacy files once | no ongoing state to move; retire the legacy migration module separately once its archive is no longer needed |

**Credentials** were excluded from the move into the database until they have their own design (#477). The `users`
table is not such a case: it holds salted password hashes, which are only verified and never read back, so it moves
with the other state. Tokens and keys that must be read back stay out of scope here.

Decisions 2–4 (slots, scheduler, worktrees) are likewise follow-up
implementations under #86/#70, not part of the pause/branch step: until they
land, slots and the scheduler remain per-process limits (ADR 0019, "Worktree
lease and single-process guarantee"), while pause and branch state are already
cross-instance. No new code may rely on in-process coordination for these three
areas (ADR 0075, compatibility).

## Alternatives (rejected)

- **Leader election** (one instance ticks, the rest idle): an extra failure
  mode (leader loss, split brain on a paused process) for a problem the store
  transition already solves claim by claim.
- **Shared filesystem for state and worktrees**: couples instances to one host
  and one filesystem semantics; the database is the shared medium ADR 0075
  stage 2 already requires.
- **Move all remaining kinds in one PR**: each kind has its own transaction
  shape (CAS claim, blob merge, hash store); one kind at a time keeps every
  migration reviewable and reversible (ADR 0034 order).

## Consequences

- (+) Two instances on one database agree on pause/branch state immediately;
  slots, scheduler and worktree safety become store decisions as the follow-ups
  land, without a new port (ADR 0075: one table group per kind).
- (+) The lease pattern of #51 (`run_leases`, heartbeat, expiry) is reused for
  slots instead of inventing a second liveness mechanism.
- (−) Until the follow-ups land, several instances remain only partly supported:
  slot limits and trigger firing are per process — deployments must run one
  server process per database or accept possible over-subscription.
- (−) Every claim is a database transaction; SQLite local mode keeps working
  because the same tables and transitions apply with one writer process.

**Acceptance for the follow-up implementations** (ADR 0075 stage 2): two server
processes on one PostgreSQL database neither lose nor double-run a trigger, a
restart loses no queued run, and local SQLite mode is unchanged.
