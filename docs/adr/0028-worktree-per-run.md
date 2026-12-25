# ADR 0028: Worktree per run instead of project lock

**Status:** Accepted (2026-10-20; proposed 2026-10-20; changed 2026-10-23: worktree lease instead of single-process guarantee; amended 2026-11-28: corrections to match the implementation; references fixed 2026-12-02; amended 2026-12-08: loop-level `max_parallel`; amended 2026-12-20: a paused run releases its local branch and re-attaches on resume; amended 2026-12-21: startup cleanup honors the shared run-liveness lease so a run Job in another Pod keeps its worktree, #858; amended 2026-12-24: the state merged at a pause is the new baseline, #50)
**Amendment 2026-11-28:** `exclusive_group` for loops that must not run on the same issue/PR at once.
**Amendment 2026-12-08:** loop-level `max_parallel` for loops that must not run more than n times at once across all issues/PRs (issue #387).
**Amendment 2026-12-20:** a paused run releases its local branch and re-attaches it on resume (ADR 0106, issue #709).
**Amendment 2026-12-21:** `cleanup_orphaned_worktrees` also keeps a worktree (or orphaned lease file) while the run's shared run-liveness lease is held by another live process — e.g. a run Job in another Pod/container whose PID namespace hides its worktree-lease PID here (#858). The worktree filesystem stays host-local (only the instance whose host has them removes them); this consults the existing store lease (ADR 0075 stage 2) without implementing the broader cross-instance design of ADR 0084.
**Amendment 2026-12-24:** agent state merged at a pause becomes the baseline of the resumed run (issue #50).
**Replaces:** the project lock (`runs.project_lock`, reference in the issue: ADR 0001 §4).
**Changes:** ADR 0015 (waiting for the project lock becomes waiting for a run slot) and
ADR 0020 (`worktree: false` loops occupy no slot instead of having their own lock).
**Note:** Listed as “ADR 0019” in the original issue and PR; the number was already taken on main by
pause/resume/disable (moved to 0023 during the rebase, and to 0028 in the
number cleanup of 2026-10-20).

## Context

All loops of a project shared one worktree and ran serially through a
project lock. A `develop` run (timeout 3600 s) thus blocked `review-pr`, `pr-reply`,
`refine` and `sonar-scan` for up to an hour; cron and
poll runs that did not get the lock were dropped.

## Overview

Each run gets its own worktree with a lease file; the lease is heartbeated while the
run is alive and removed only after the agent state merge and the worktree cleanup (on pause: after the
branch release, ADR 0106).

```mermaid
stateDiagram-v2
    [*] --> Created: run start (lease + worktree)
    Created --> Running: heartbeat (every 30 s)
    Running --> Paused: needs_approval (branch + lease released)
    Paused --> Running: approval (restore + re-attach)
    Paused --> Paused: resume deferred (lease wait timeout)
    Running --> Ended: run end (pass / fail / error)
    Paused --> Ended: reject
    Ended --> Removed: agent state merge + worktree cleanup
    Removed --> [*]
    Running --> Orphaned: crash / kill
    Orphaned --> Removed: server start (lease expired)
```

- **Run start:** the lease is written first, then the worktree is added, detached at `origin/<branch>`.
- **Pause:** agent state merge with the snapshot update, pause artifacts saved, branch released (HEAD detached at the
  same commit, ADR 0106), then lease released; the worktree is kept.
- **Resume:** waits for an in-process pause to release the lease, takes a new lease, restores the saved
  workspace and re-attaches the branch when free, else stays detached at the saved commit (ADR 0106).
- **Resume deferred:** if the lease wait times out, the run stays at its gate (`needs_approval`) and can be retried.
- **Reject and cancel** of a paused run remove the worktree without another agent state merge (amendment 2026-12-24).

## Decision

- **Worktree per run:** `<WORKTREES_DIR>/<project>/<run_id>`, detached at
  `origin/<branch>`, created at run start. A resume after approval reuses the
  existing worktree (no fetch/reset to `origin/<branch>`): the saved pause workspace is restored into it
  (ADR 0075) and the local branch re-attached when free, else the run stays detached at the saved commit
  (ADR 0106). Specs without `repo:`
  keep working directly in `root` (no isolation, no cleanup), see “Specs without `repo:`”.
- **Cleanup:** At run end (pass/fail/error) and on reject the worktree is
  removed; a run in `needs_approval` keeps it. At server start,
  `cleanup_orphaned_worktrees` removes worktrees of orphaned runs (crash/kill) and
  legacy worktrees (`<project>/` as a shared worktree). Worktrees of paused
  runs stay.
- **Run slots instead of a lock:** `max_parallel` (project spec, int ≥ 1, default
  `config.DEFAULT_MAX_PARALLEL` = 3) limits concurrent runs per project.
  Trigger runs (cron/poll) over the limit are **dropped** (the next tick
  tries again). Manual/chat runs and approved resumes **wait** for
  a free slot and take priority over new trigger runs (ADR 0015).
  `worktree: false` loops (ADR 0020) occupy no slot (no worktree).
- **Dedup:** At most one active run per loop + issue/PR (`issue_number`/`pr_number`);
  at most one per loop for loops without a reference (cron). The check is
  process-local (in-memory, atomic with the slot acquisition); a paused
  `needs_approval` run does not count as active.
- **Cleanup errors:** Agent state merge and worktree cleanup are handled
  separately. Errors (`OSError`, git subprocess) and a worktree that still exists after
  removal end up as `state_merge_error` / `worktree_cleanup_error` in the
  run record and in the run log; the run status stays unchanged. If the merge
  fails at the run end, the worktree (which holds the unmerged state) stays until the next
  server start. A paused run that is rejected or canceled is the exception, see the amendment of 2026-12-24.
- **Shared agent state:** `state/replied-comments.json` and
  `state/reviewed-prs.json` live canonically under `STATE_DIR/agent/<project>/`.
  The run gets a copy in the worktree at start (a resume keeps it, see the amendment of 2026-12-24) (`<workdir>/state/`,
  agent prompts stay unchanged). At run end or on pause, only
  the **changes of the run** (new/changed/deleted keys compared with the
  snapshot) are merged into the shared state under a file lock (thread lock + `flock`)
  — parallel updates are not lost.
  The `state` step guards its read-modify-write with the same lock.

## Consequences

- Long runs no longer block short ones. The worker pool (`FABRIKANT_WORKERS`) limits
  parallelism additionally — for real parallelism it must be > 1.
- More disk space and `git fetch` load (one worktree per run); concurrent runs
  of the same project must not check out the same branch (branch names per
  issue/run; dedup covers the normal case). A paused run does not hold its branch: it detaches on pause and
  re-attaches on resume (ADR 0106).
- The slot counter is process-local: `fabrikant approve` (CLI) does not count against a
  running server. The agent state, in contrast, is locked across processes.
- Other files in `state/` (e.g. `reply-<n>.md`, `review-<n>.json`) are
  run-local and are lost with the worktree; only the two named above are
  shared. For further shared files: extend `agent_state.SHARED_FILES`.

## Worktree lease and single-process guarantee

Every run worktree has a lease file `<WORKTREES_DIR>/<project>/<run_id>.lease`
(JSON: `pid`, `heartbeat`, `token`; outside the git tree). It is written before the
worktree is created, renewed by a heartbeat thread every `config.WORKTREE_LEASE_HEARTBEAT_S` (30 s),
and deleted only after agent state merge and worktree cleanup (run end, pause) or on
worktree removal. On pause the order is: agent state merge with the snapshot update, pause artifacts, branch
release (ADR 0106), lease release; a resume in
the same process waits for that lease release (bounded by `config.WORKTREE_LEASE_TIMEOUT_S`) before it restores
the worktree. The heartbeat renews only its own lease (token); if the lease is
gone or has been taken over, it does not recreate it. Writing/renewing/deleting the lease run
under a project-wide `flock` (`gitops.lease_lock`, `<WORKTREES_DIR>/<project>.lock`);
the lock is host-local, multiple instances/hosts: issue #86 (closed), design in ADR 0084 (proposed). In cleanup, the
shared run-lease read happens before the lock; only the local check + the claim (“check lease → remove lease”) run under `lease_lock`; the actual
removal of the worktree (`remove_worktree`, under `repo_lock`) happens **outside** of
`lease_lock`, so that `lease_lock` is never held across the acquisition of `repo_lock`
(`repo_lock` can block for up to ~600 s: `git fetch` + `git worktree add` of a
parallel run). The claim is safe because worktree paths are keyed by a unique
`run_id`: a new run never writes a lease to a cleaned-up path, and the
heartbeat of the orphaned run is dead.
`cleanup_orphaned_worktrees` skips a worktree whose lease comes from
**another** process whose PID is alive and whose heartbeat is younger than
`config.WORKTREE_LEASE_TIMEOUT_S` (300 s). A missing/corrupt lease, the own PID, a dead
PID or an expired heartbeat do not protect; `needs_approval` still protects. It also keeps
the worktree while the run's shared run-liveness lease in the run store (`run_lease.is_held_elsewhere`,
ADR 0075 stage 2) is held by another live owner, so a server restart in another Pod does not
remove the worktree of a run Job whose PID is not alive in the server's PID namespace (#858).
The store read is outside `lease_lock` (the lock is host-local and only for the short file check/claim).
The timeout only has to exceed the heartbeat interval plus a buffer for a one-off
blocked heartbeat write (`300 s > 30 s + buffer`), **not** the time
`repo_lock` is held: since `lease_lock` is held only for the short check/claim,
heartbeats of live runs can never be blocked so long that a live lease
expires.

This way, a second process (server, `fabrikant run`/`approve`) no longer deletes worktrees of
running runs. **Still open** and not supported: slots (`max_parallel`),
dedup and priority waiters (`runs.claim_run`) are process-local; parallel processes on
the same project can exceed the slot limit and start the same trigger
twice. Cross-process slots/dedup are a follow-up topic (issue #86, closed; design in ADR 0084, proposed). Limitation:
the PID check only applies on the same host. The run-liveness lease in the run store (`run_lease`, ADR 0075) lets
the run reaper and cleanup see live runs of other hosts/Pods; the worktree lease file remains host-local, and only
the instance on whose host the worktree filesystem lives deletes it (ADR 0084 decision 4).

## Specs without `repo:`

Without `repo:` there is no worktree; runs work directly in `root`. Parallel runs
would overlap there (git index, files). Therefore `max_parallel: 1` is fixed for these
specs (`runs.max_parallel_for`, a configured higher value is ignored).
`worktree: false` loops are exempt from this (own scratch workdir).

**Known Gap:** The problem exists only with a shared file system (single-machine/
homelab operation). With container-based runs (sandbox per run with its own checkout,
ADR 0054) it goes away; the sync-back of changes for repo-less specs remains
open there.

## Amendment 2026-11-28: `exclusive_group`

Loops of a project that name the same `exclusive_group` never run at the same time for the same
issue/PR (for example review and reply on one PR).

- The reference is the issue/PR the run started with, recorded on the run. Runs without a reference
  (cron) are not grouped; `issue_number` and `pr_number` are different references.
- A run paused for approval keeps holding its reference for the whole group until it is decided. Trigger
  runs blocked this way are dropped; queued runs and resumes wait and re-check the run store, without
  holding back trigger runs of the project while they wait.
- If two group-mates are paused on the same reference, the older run (by run id, which starts with the
  timestamp) resumes first.
- The run store is read outside the claim lock; the lookup is repeated if a run released its claim
  meanwhile. A queued run retries an unreadable store with backoff and fails after a fixed number of
  attempts.
- Like slots and dedup, the guarantee holds only within one fabrikant process.

## Amendment 2026-11-28: corrections to match the implementation

- **Dedup and paused runs** (replaces "a paused `needs_approval` run does not count as active"): a paused run
  holds no slot and no in-memory claim, but a trigger run for the same loop and issue/PR is refused while it is
  paused (ADR 0043). Queued runs and resumes ignore paused runs of their own loop. The check against running
  runs is in-memory; paused runs are read from the run store.
- **Waiting:** manual runs from the UI, API, chat and MCP, and their approved resumes, wait for a slot. CLI
  `run`, `approve`, `replay` and `eval` do not wait; they exit if no claim can be granted.
- **Agent state on resume:** the worktree is not re-seeded. It keeps its files. What its changes are merged against
  is described in the amendment of 2026-12-24.
- **Worker pool:** `FABRIKANT_WORKERS` limits pool work (trigger runs, scheduled retries) only; priority runs
  use their own threads.
- **Lease locking:** writing, renewing, releasing and the cleanup claim run under `gitops.lease_lock`. The final
  removal of an unchanged lease in `remove_worktree` does not.
- **`repo_lock` duration:** it can be held longer than ~600 s, because `git fetch` retries transient errors. The
  lease timeout does not depend on it.
- **Lease storage:** leases remain files; the SQL run store (ADR 0034) does not replace them.
- **Issue references:** cross-process slots and dedup are not covered by this ADR (issue #86; design in ADR 0084).
- **Sandbox:** the per-run agent sandbox (ADR 0054) works on its own clone and applies the result to the host
  worktree. Specs without `repo:` remain fixed at `max_parallel: 1`.

## Amendment 2026-12-08: loop-level `max_parallel`

A loop that uses a host-wide resource (for example a local docker compose stack with a fixed project name, container
names and ports) must run at most once at a time across all issues/PRs. The project's `max_parallel` and
`exclusive_group` (per issue/PR) do not cover that, so a loop can set its own `max_parallel` (integer ≥ 1; no loop
limit by default). It mirrors the project slots:

- **Both limits apply.** A claim needs a free project slot (worktree loops) and a free loop slot. The loop slots are
  the loop's claimed runs (`runs.loop_limits`, counted from the active claim keys).
- **Trigger runs** over the loop limit are dropped like those over the project limit; with `reconcile` they fire again
  on the next poll, since no run record was written.
- **Manual, chat and API runs and approved resumes** wait for a free loop slot on their own thread (no pool worker,
  ADR 0015) and keep their approval: a resume continues the paused run and asks for nothing again.
- **Paused runs** (`needs_approval`) hold no loop slot, as they hold no project slot.
- **`worktree: false` and `lane: system` loops** are limited too: the limit is about the loop, not the worktree or the
  pool, and the system lane's cap stays a separate limit.
- **Priority:** a queued run that waits only for its loop slot does not count as a priority waiter of the project, so
  trigger runs of other loops are not held back (as for `exclusive_group` waits); trigger runs of the same loop yield
  to it. Once the loop slot is free but the project is full, it waits with priority like any queued run.
- **Visibility:** `/api/schedule` lists each loop with its own limit under `queue.loops` (`limit`, `running`,
  `waiting`); the schedule view shows it next to the project slots.
- **Process-local**, like slots, dedup and `exclusive_group`: the guarantee holds only within one fabrikant process
  (issue #86; design in ADR 0084).

## Amendment 2026-12-20: a paused run releases its local branch (ADR 0106)

Accepted 2026-12-20 by the maintainer (ADR 0106, #709): a run paused at a gate detaches its worktree HEAD
at the same commit after the pause artifacts are saved, releasing its local branch so another run can check out,
commit and push the same PR branch. Resume re-attaches the branch when free (keeping a displaced local tip under a
backup ref) or stays detached at the saved commit when another worktree holds it. A resumed merge step reports a PR
head moved by another run as approval stale (ADR 0105).

## Amendment 2026-12-24: agent state merged at a pause is the new baseline

Until now a resumed run merged its agent state against the snapshot from its first start. Changes it had already
merged at the pause were applied a second time at the end and could overwrite a newer value that another run had
written during the pause (issue #50).

- **Baseline:** after a state file was merged successfully at a pause, the run's own version of that file is the new
  snapshot. At the end, or at the next pause, the run merges only what it changed since then.
- **The baseline is the run's own state, not the merged shared state.** The worktree is still not re-seeded, so the
  run does not see values that other runs wrote meanwhile. Compared with the shared state, keys they added would look
  like deletions by this run, and values they changed would look like changes by this run.
- **Each file on its own:** the two state files are merged independently. If one fails, the other is still merged and
  gets its new snapshot. A failed merge does not keep the pause artifacts from being stored.
- **Failed merge:** the file keeps its previous snapshot, so that its changes are merged at the next pause or at the
  run end. That later merge can still overwrite a newer value of another run. If the merge failed because the shared
  file is not valid JSON, the resume fails as well until someone repairs that file, and the changes can be lost.
- **Reject and cancel:** the merge is not tried again when a paused run is rejected or canceled. Its worktree is
  removed, and changes whose merge had failed at the pause are lost. This is accepted: the run was discarded, and
  these paths stay simple.
- **Order at a pause:** the state is merged and the snapshot updated before the workspace is stored as the
  `workspace-bundle` artifact (ADR 0075). A resume restores that copy; with the old order it would bring back the
  old snapshot.
- **Unchanged:** if this run changes a value again after the pause, its value wins over a newer one from another run.
  A deletion still does not remove a value that another run has changed.
- **Remaining gaps:** if the process dies between the merge and the update of the snapshot, or the update fails (for
  example on a full disk), the old snapshot stays. The same holds once for runs that were already paused when this
  change is deployed. Their changes are then applied again, as before this amendment.
