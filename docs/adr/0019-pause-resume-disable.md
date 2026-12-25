# ADR 0019: Pause/resume/disable per project and loop

**Status:** Accepted (2026-10-20; proposed 2026-10-20); amendment 2026-10-25: queued runs that have not started yet are checked again at execution time; changed 2026-10-23: worktree lease instead of single-process guarantee; amended 2026-12-14: pause state and audit trail in the run store (`loop_states`/`loop_state_changes`, migration 0018; legacy files imported once, then renamed `.migrated`); references fixed 2026-12-02; amended 2026-12-21: cleanup also honors the shared run-liveness lease for runs in other Pods/containers (#858); amended 2026-12-25: `paused` stops pushed triggers too, only a person starts manual runs

## Context

During failure cascades (e.g. `review-pr` failing every 5 minutes) or
maintenance there was no switch other than editing the spec or stopping the
server.

## Overview

Per project and per loop, a run state of `active`, `paused` or `disabled`
(optionally with `until` for auto-resume); the project state beats the loop
state, and running runs are never affected.

```mermaid
stateDiagram-v2
    [*] --> active
    active --> paused: pause (UI/CLI/chat/API)
    active --> disabled: disable
    paused --> active: resume
    paused --> disabled: disable
    disabled --> active: resume
    disabled --> paused: pause
    paused --> active: until expires (checked every tick)
    disabled --> active: until expires (checked every tick)

    note right of paused
        No trigger starts a run, polled or pushed;
        only a person starts runs.
        Checked at enqueue and again at execution:
        queued trigger runs are discarded.
    end note
    note right of disabled
        No triggers and no manual runs.
        Checked at enqueue and again at execution:
        queued trigger and manual runs are discarded.
    end note
```

## Decision

- State `active` | `paused` | `disabled`, optionally `until` (auto-resume), per
  project and per loop.
- `paused`: scheduler triggers (cron/on_file/on_issue/on_pr) neither fire nor
  poll; manual runs are allowed *(since 2026-12-25 pushed triggers are blocked too,
  and only a person starts manual runs, see below)*. `disabled`: additionally no manual runs
  (UI/CLI/chat/API). Running runs are not affected.
- The project state beats the loop state (project != `active` → applies to all
  loops).
- Persisted in the run store (`loop_states` table, one row per project/loop,
  `loop = ''` = project level), **not** in the spec → survives restarts and
  spec changes and is shared by every instance on the database. Only
  `paused`/`disabled` are stored; `active` = no row. (Was
  `state/run-states.json`; the legacy file is imported once on first use, then
  renamed aside `.migrated` — no dual write.)
- `until` is checked on every scheduler tick (`resume_expired`); expired entries
  count as `active` immediately.
- Audit trail in the store (`loop_state_changes`: ts, actor, project, loop,
  from, to, until) + stdout. (Was `state/run-state-changes.jsonl`; the legacy
  file is imported once — idempotently, keyed on the full record — then renamed
  aside `.migrated`.)
- Interfaces: `POST /api/projects/<p>/state` (`{state, loop?, until?}`), CLI
  `fabrikant pause|resume|disable`, chat, UI buttons.

**Amendment:** Pause/disable is checked not only when enqueuing
(scheduler or UI/CLI/chat/API), but again at execution time: trigger runs waiting
in the worker pool queue are discarded if the loop has become
`paused`/`disabled` in the meantime; waiting manual runs (including resume) are
discarded if the loop has become `disabled` (queued record → `error`, a resume
stays `needs_approval` and can be approved again after the loop is resumed).
Running runs are still not affected.

**Amendment 2026-12-25: `paused` means that only a person starts runs.**

- **Every trigger is blocked**, polled or pushed: `cron`, `on_file`, `on_issue`, `on_pr`, `on_slack`, `on_alert` and
  `on_webhook`. The first version named only the scheduler's triggers, and webhooks and pushed alerts still started runs.
- **A webhook or pushed alert for a paused or disabled loop is answered `409`** with the state as the reason, after its
  signature was checked, and is logged. It is not stored and not caught up after the resume: an old event would start a run
  on a state that has moved on. The sender decides whether to send it again. With `replay_protection` (ADR 0058) it must
  sign again with a new nonce, because the first attempt used the old one up. Some senders switch an endpoint off after
  repeated errors, so check them after a long pause.
- **A queued trigger run is discarded** when the loop is paused before it starts, whatever its trigger. Automatic retries are
  the exception: a due attempt waits for the resume and uses no budget (ADR 0036, decision 5).
- **A manual run is one that a person starts**: in the UI, the CLI or the chat. A start through `FABRIKANT_TOKEN`, an API
  token or an MCP client is not, and is refused with the same `409` while the loop is paused. With `auth: none` the server
  cannot tell a person from a script, so a call without a token counts as the person (ADR 0078, decision 5).
- **A one-time run that a person scheduled still starts** while the loop is paused; it is a manual run with a later start. A
  token can neither schedule one for a paused loop nor start one that it scheduled before the pause.
- **Only a person lifts a pause.** `FABRIKANT_TOKEN`, API tokens and MCP clients may pause or disable, but not resume, and
  not turn `disabled` into `paused`. Otherwise a token could resume the loop and then start it.
- **The relay dispatcher waits.** Its start call is not a person's either. It treats the `409` of a paused target loop as
  "not now" and tries again on its next tick, without an error and without counting a failure.
- **`FABRIKANT_TRIGGERS=paused` follows the same rule** for the whole server: starts by a token or an MCP client are refused
  too. One-time runs stay held back until the switch is active again, as today.
- Approving a waiting run of a paused loop still resumes it: that is a decision about a run that already exists.

## Worktree lease and single-process guarantee

Every run worktree has a lease file `<WORKTREES_DIR>/<project>/<run_id>.lease`
(JSON: `pid`, `heartbeat`, `token`; outside the Git tree). It is written before
the worktree is created, renewed by a heartbeat thread every
`config.WORKTREE_LEASE_HEARTBEAT_S` (30 s), and deleted on run end, pause and
worktree removal. `cleanup_orphaned_worktrees` skips a worktree whose lease
belongs to **another** process whose PID is alive and whose heartbeat is younger
than `config.WORKTREE_LEASE_TIMEOUT_S` (300 s). A missing/corrupt lease, the own
PID, a dead PID or an expired heartbeat do not protect; `needs_approval` still
protects. A worktree also stays while the run's shared run-liveness lease in the
run store is held by another live process (e.g. a run Job in another Pod/container;
amendment 2026-12-21, #858, details in ADR 0028).

A second process (server, `fabrikant run`/`approve`) therefore no longer deletes
worktrees of running runs. **Still open** and not supported: slots
(`max_parallel`), dedup and priority waiters (`runs.claim_run`) are
process-local; parallel processes on the same project can exceed the slot limit
and start the same trigger twice. Cross-process slots/dedup are a follow-up topic
(issue #86; design in ADR 0084). Limitation: the PID check only applies on the same host; the
shared run-liveness lease covers live runs on other hosts/Pods. Details of the
lease implementation are in ADR 0028.

## Specs without `repo:`

Specs without `repo:` work directly in `root` without isolation; parallel runs
would overlap there through the Git index and files. Therefore `max_parallel: 1`
is fixed for these specs; a higher value in the spec is ignored.
`worktree: false` loops are exempt, because they use their own scratch workdir.

**Known gap:** The problem only exists with a shared file system
(single-machine/homelab operation). With container-based runs (one sandbox per
run with its own checkout, ADR 0054) it goes away; syncing changes back for
repo-less specs remains open there.

## Consequences / non-goals

- Cron minutes missed during a pause are not caught up; `on_issue` in event mode
  re-initializes on the first poll after resume, `reconcile` triggers work
  through the existing stock.
- Roles (`operator`, later ADR 0030) do not exist yet: access = the existing
  origin/`FABRIKANT_TOKEN` check (admin fallback). The `actor` in the audit log is
  `api:<client-ip>`, `cli:<user>` or `chat`.
- A global emergency stop and a circuit breaker (auto-pause after N failures) are
  deliberately not part of this change.
