# ADR 0037: Relay tasks — long-running tasks as a chain of short agent sessions

> Originally written in German; translated to English 2026-11-30 (wording only, content unchanged).

**Status:** Accepted (2026-12-02: implemented in `src/fabrikant/relay/`, see `docs/relay.md`; draft 2026-10-21; revised 2026-10-27: references switched to ADR 0035/0036,
`retry` extended by `max_wait`/`retry_after`, exit code classes of the relay steps, label requirement for
authorization, `bot_login` check, audit writes only the report; 2026-11-03 addendum: archive of the
audit trail, removing the trail from the PR); references fixed 2026-12-02
**Implementation:** `src/fabrikant/relay/`, `prompts/relay/`
**Builds on:** ADR 0008 (untrusted input in shell steps), ADR 0010 (dual identity), ADR 0020
(worktree-free loops), ADR 0028 (worktree per run).
**Uses:** ADR 0035 (failure classification) and ADR 0036 (run retry). Relay takes over their
failure classes and the `retry` semantics (`max`, `backoff`, `on`, `max_wait`); only the retry
state lives on the task instead of in a chain of its own.

## Context

Some tasks do not fit into one run: a historical data import, a migration, an
analysis taking hours or days. A run lasts at most `FABRIKANT_STALE_HOURS` (locally 1 h). A
server restart aborts running runs, and a long run occupies the only worker. Such
tasks are also rarely code with a PR: often only ad-hoc scripts, SQL and data in a
target system result. A classic code review then does not apply.

What is needed is a **project-neutral tool**: a task is described and runs in many
short sessions that start at different times. Progress is visible to the team, and
success is checked independently.

## Overview

The dispatcher starts due sessions deterministically; every session runs as a
short run (checkout → agent → checkin → publish). On `done` an
independent, blind audit checks the success.

```mermaid
sequenceDiagram
    autonumber
    participant D as Dispatcher (relay-dispatch, cron)
    participant S as Session run (relay-session)
    participant A as Agent (builder identity)
    participant B as Branch fabrikant/relay/N
    participant AU as Audit (relay-audit, reviewer identity)
    participant H as Human

    D->>D: pick due task (max. one relay run per project)
    D->>S: start run (POST /api/runs)
    S->>B: checkout: check authorization, continue handoff
    S->>A: agent works in small units
    A-->>S: handoff updated after every unit
    S->>B: checkin: verify, stall/scope check
    S->>B: publish: commit relay directory, push, status comment
    opt task is done
        AU->>AU: phase 1 blind: check invariants with own queries
        AU->>B: phase 2: check scripts/logs against own measurements
        AU->>B: audit-publish: only AUDIT.md + audit/
        AU-->>H: verdict (advisory): pass → relay: audited, fail → blocked
        H->>H: human signs off
    end
```

## Decision

1. **Issue = job, branch = state.** An issue with an opt-in label (default `fabrikant-relay`) is
   the *brief*. Mandatory sections are `## Goal`, `## Session` (how a session works) and
   `## Verify` (invariants, optionally with a ```` ```verify ```` command). Optional:
   `## Audit access` (read-only access for the auditor) and `## Settings` (`max_sessions`,
   `session_minutes`, `scope`). The state lives on the branch `fabrikant/relay/<N>` in
   `.fabrikant/relay/<N>/`:
   - `HANDOFF.md`: YAML front matter (`status: active|blocked|done`, `session`, `progress`,
     `not_before`, …) plus Markdown (`## State`, `## Next`, `## Audit facts`, `## Log`)
   - `scripts/`: every executed script and SQL
   - `sessions/s<k>.md`: what session k executed
   - `AUDIT.md`, `audit/`: audit report and blind queries

   Pushes go only to this branch, never to protected branches.

2. **A feature instead of project loops.** A project enables relay with a `relay:` block.
   `specs.load_spec` generates the loops `relay-dispatch`, `relay-session` and `relay-audit` from it
   (names reserved); the prompts are generic. Project knowledge comes from brief and repo,
   project configuration from the block:

   ```yaml
   relay:
     allowed: [alice]              # required: who may authorize briefs
     forbid: [infrastructure/**]   # never commit
     builder: {model: …}           # sessions (identity dev)
     reviewer: {model: …}          # audit (identity reviewer)
     bot_login: my-builder-app     # required: trust the status comment only from this identity; commit author
   ```

3. **Dispatcher without an agent.** `relay-dispatch` (cron, worktree-free) checks all open
   relay issues deterministically and starts at most **one** run per project via
   `POST /api/runs` (`vars.issue_number`, `note: relay #N sK`). The due task that has been
   waiting longest is chosen. If nothing is due, no agent costs arise. `not_before` in the handoff
   postpones the next session (rate limits, expired credentials, external jobs).
   The "one run per project" check scans the project's **complete** run history for
   active relay runs (not just the newest N — a window would, with many runs of other
   loops, miss a running relay run and start a second one).

4. **Session = checkout → agent → checkin → publish.**
   - `checkout` checks the authorization again, continues the handoff and creates `.fabrikant-session/`
     (git-ignored): brief, deadlines, scope.
   - The agent (`gate: false`) works in small units, logs everything and updates
     the handoff after every unit; a kill loses at most one unit.
   - `checkin` repairs the handoff, resets harness fields, runs the verify command
     (it is skipped if the handoff is invalid — the task is `blocked` immediately anyway), detects
     stalls (2 sessions without a change of the evidence → `blocked`) and changes outside
     the scope; the latter are **discarded** (tracked → HEAD, untracked → deleted), so that
     after unblocking the same paths do not block again.
   - `publish` commits only the relay directory and `scope` (author and committer = bot from
     `bot_login`), pushes as builder, mirrors the status as a label
     (`relay: blocked`, `relay: done`) and updates **the one status comment**. On `done`
     it shows the `## Result` section of the handoff, after the audit its summary
     (`## Audit`, written only by `audit-publish`; checkin reverts agent changes to
     it). A separate result comment is not needed.

   A human unblocks by removing the label; this is also the approval of checkpoints.

   If `publish` creates the status comment anew, it checks its author against `bot_login`. If it
   differs (misconfigured), the comment is deleted and the step fails with `environment`;
   otherwise the dispatcher would never find the comment again, would create a new one on every tick and would lose
   the state (`failures_seen`, `verify_pending`).

5. **Fixed invariants.** The first session pins the hash of `## Verify`. If the
   section changes, the task blocks. If a human then removes the label, the new version is
   adopted. Neither the agent nor later edits can thus move the goal unnoticed.

6. **Independent audit on `done`.**
   - `relay-audit` runs with the reviewer identity and a different model.
   - **Phase 1, blind:** all branch files are hidden. The auditor checks every invariant
     with its own queries (counts, anti-joins, chunk checksums, a sample it draws itself) and only
     with the read-only access from `## Audit access`.
   - **Phase 2:** the worker's scripts and logs are checked against the auditor's own measurements.
   - The auditor writes only the report: `audit-publish` resets the handoff to the state from
     `audit-prepare` and discards all changes except `AUDIT.md` and `audit/`.
   - Report `AUDIT.md` with a verdict marker. `pass` sets `relay: audited`; `fail` or a missing
     report sets the task back to `blocked`.
   - The verdict is advisory; a human signs off, for instance by spot check in the target system or as a
     PR if code was produced.

7. **Authorization of the brief.** A brief is an instruction to an agent with a shell on the
   host. Dispatcher and `checkout` only execute it if **the opt-in label is set**, **was set by
   an `allowed` login** and the **current body version comes from an `allowed` login**.
   A removed label stops the task, also for a run started by hand. An edit by others only takes effect once the label is set again afterwards. The dispatcher
   reads the status comment only from the builder identity.

8. **Repetition following run retry (ADR 0036).** `relay.retry` has the same form and
   meaning as `retry` in ADR 0036 (shared module `src/fabrikant/retry.py`), off by default:

   ```yaml
   retry:
     max: 3                    # additional attempts after the failed run (at most 4 runs)
     backoff: [5m, 30m, 2h]    # waiting time before attempt 1..n, the last value repeats
     "on": [interrupted, transient]
     max_wait: 24h             # upper bound for a reported retry_after
   ```

   - **Failure** = a relay run whose `publish`/`audit-publish` did not complete (nothing on
     the branch). An agent timeout with a successful `publish` is normal operation; stalls
     are detected by checkin.
   - **Class** = `failure_kind` of the run (ADR 0035). Only classes from `on` are repeated.
     `unknown`, `environment`, `outcome` and runs without a class (existing data) block immediately.
     This follows ADR 0035: `unknown` means "do not handle automatically".
   - **The relay steps classify at the source** via the exit code (ADR 0035): 75
     (`EX_TEMPFAIL`) = `transient` (network, GitHub 5xx, rate limit), 78 (`EX_CONFIG`) = `environment`
     (401/403, wrong `bot_login`), otherwise 1 = `unknown`.
   - **Backoff is independent of the dispatcher cadence.** The dispatcher only checks whether
     `next_attempt_at` has been reached: `end of the last failure + backoff[n]`, moved
     later by a reported `retry_after` (at most `end + max_wait`, ADR 0036). Without an
     end time the task blocks (fail closed). The cadence determines the resolution, not the interval.
   - **State without a chain of its own:** the attempts follow from the run history (failed
     runs of the task since the last success). The status comment only stores the run id of the
     last acknowledged failure.
   - After `max` repetitions: `blocked`. Unblocking acknowledges all failures so far,
     and counting starts anew.

9. **History in three layers, without duplication:**

   | Layer | Content |
   |---|---|
   | Status comment | current state (edited in place) |
   | Branch | permanent history, visible to the team |
   | Run history | operations: duration, timeouts, logs; searchable via `relay #N` in note and step summary |

## Rationale

- **Short sessions instead of long runs:** they fit the dead man's switch, restarts and a
  single worker. An abort costs at most one unit.
- **Branch instead of local state:** visible to the team and survives the machine. A human can
  check out the branch, run a session locally (e.g. with Claude Code) following the same protocol and
  hand it back.
- **Deterministic harness, agent only for the work:** code, not the model, decides about authorization, stalls, scope, pins and
  the failure brake. The agent supplies claims, the harness
  evidence.
- **Blind audit:** two independently written checks that agree are evidence. Whoever
  reads the worker's code first adopts its mistakes.

## Rejected alternatives

- **One long run with a high timeout:** fails on `FABRIKANT_STALE_HOURS` and restarts and
  blocks the worker.
- **Handoff locally in the fabrikant state:** invisible to the team, lost with the machine.
- **Cron directly on `relay-session`:** starts an agent every quarter hour, even without a due
  task; agent steps cannot be skipped conditionally.
- **One comment per session:** too noisy. The history belongs on the branch, the comment shows
  the current state.
- **Audit by reading the worker scripts alone:** checks plausibility, not the result.
- **A retry chain of its own (record) as in ADR 0036:** the job is the task, not the run.
  Attempts can be derived from the run history; a second source would be redundant. The
  semantics (`max`, `backoff`, `on`) are the same nonetheless.
- **The next dispatcher tick as retry:** repeats without backoff and without regard to the
  failure class; contradicts ADR 0035 (do not handle `unknown` automatically).

## Consequences

- (+) A new tool for every project: a `relay:` block is enough.
- (+) Success is checked against fixed invariants and independently; ad-hoc work stays
  traceable.
- (−) Security depends on the allowlist and on `bot_login`. The agent still runs without a sandbox
  as the OS user (ADR 0010 precondition); harness checks protect against drift, not against a
  malicious agent.
- (−) The project has to provide read-only access for the auditor; fabrikant cannot
  enforce it. Without it the audit aborts and reports that.
- (−) One relay run per project at a time; several tasks take turns.
- Session length (`max_session_minutes`) plus audit timeouts must stay below `FABRIKANT_STALE_HOURS`.

## Open questions

- Should `done` optionally open a PR if `scope` contains code?
- Once run retry (ADR 0036) is implemented: may relay loops additionally have a `retry`?
  No. Repetition belongs to the task, otherwise double runs arise. ADR 0036 allows
  `retry` at project level as well; the run retry implementation must exempt the generated relay loops
  from it (or reject a loop `retry` on them).
- Run retention: the run history is not cleaned up today. With the run store (ADR 0034) a
  rule is needed that keeps relay runs long enough.

## Addendum 2026-11-03: Archive of the audit trail, removing the trail from the PR

**Context.** The trail (`.fabrikant/relay/<N>/`: handoff, scripts, session logs, `AUDIT.md`,
`audit/`) lives on the branch `fabrikant/relay/<N>` according to decision 1. If code with a PR is produced,
the trail ends up in the PR diff and, with the merge, on `main`. In the first productive tasks
(two production specs, each issue → PR)
42 and 41 of 48 files respectively were trail. The PR descriptions promised "will be removed before the
merge", but there was no mechanism for it; a squash merge takes over all files. At the same time
the trail has to be preserved: it is the evidence the audit verdict refers to, and a
renewed audit or another session needs it. For data tasks it can also
contain query results and samples from production data that do not belong in a git repo.

**Decision.**

1. **Two separate steps: archive, then remove.**
   - *Archiving* stores the trail permanently. How and where depends on the provider and on the data
     and is exchangeable.
   - *Removing* is a normal deletion commit of `.fabrikant/relay/<N>/` on the relay branch
     (same path as every relay push, so also `commit_via: api`). It is the same for all providers.
   - **Removal happens only after a successful, verified archive.** Without an archive the trail stays on
     the branch; the status comment then warns that the PR still contains the trail.

2. **The archive method is a mandatory interface.** Every method implements:
   - `archive(issue, commit) → TrailRef` with `uri` (where the trail is), `sha256` (hash over the
     trail content, canonical: sorted paths + file hashes), `commit` (state of the branch) and
     timestamp
   - `restore(ref) → files` (restores `.fabrikant/relay/<N>/`)
   - `exists(ref) → bool`

   A method must guarantee **immutable** storage (no overwriting of an existing
   archive); every audit creates a new archive with a sequential number `audit-<k>`.

3. **The verdict is bound to the content hash, not to the storage location.** `audit-publish` writes
   the `sha256` of the audited trail into the status comment (state block) and into `AUDIT.md`. A
   restored trail is checked against this hash; if it differs, the step fails
   (`environment`) instead of continuing to work with a modified trail. For verifiability it
   therefore does not matter whether the trail is in a git ref, in S3 or local.

4. **Flow.**
   - `audit-publish` with verdict `pass` and a configured method: push audit commit →
     `archive` → check `exists` + hash → push deletion commit → status comment with link
     (`uri`), hash and archive number.
   - If an audit or a session is due and `HANDOFF.md` is missing on the branch while the
     state block names an archive: first `restore` + hash check, as a commit on the branch,
     then as before. Without a readable archive the task blocks.
   - `verdict=fail` archives and removes nothing; the trail stays on the branch for the next
     session.

5. **Configuration** in the `relay:` block, optional:

   ```yaml
   relay:
     trail_archive:
       type: git-ref        # git-ref | s3 | local
       # s3: bucket, prefix, region (credentials from the host's environment)
   ```

   Without the block nothing is archived and nothing removed (behavior as before, plus a warning in the
   status comment if a PR from the branch exists).

6. **Methods.**
   - `git-ref` (first implementation, GitHub): hidden ref `refs/fabrikant/relay/<N>/audit-<k>` on the
     audited commit, created via `POST /git/refs`. It does not appear in tag or branch lists,
     is not fetched by `git clone`/`git fetch` without an explicit refspec, triggers no
     tag workflows and keeps the commit reachable even after the branch is deleted. `uri` is
     the commit link (`…/tree/<sha>`). Tested on 2026-11-03 via
     API and `git push`; to be checked once in the target organization before first use.
   - `local` (first implementation, development/tests): archive as a directory under
     `FABRIKANT_DATA/relay-archive/<project>/<N>/audit-<k>/`. Not suitable for teams: only on this
     machine.
   - `s3` (planned, data tasks): `s3://<bucket>/<prefix>/<project>/<N>/audit-<k>.tar.gz` with a
     manifest (commit, hash, verdict). Immutability via S3 Object Lock or a
     bucket policy without overwriting; the bucket governs encryption and retention.
   - Further providers (GitLab, …) are added as methods of their own. Whether they allow hidden refs
     has to be checked per provider; otherwise `s3` or `local` remain.

**Rationale.**
- The risk is the trail in the PR diff; a deletion commit is enough for that. What has to be exchangeable
  is only the storage location, so only that is abstracted.
- Archiving before removal and hash binding prevent evidence from being lost silently or being changed
  unnoticed after the audit.
- Data tasks need a storage location outside git (access rights, encryption,
  retention); S3 is therefore not a stopgap but the intended method for them.

**Rejected alternatives.**
- **Tags** (`fabrikant-relay/<N>/audit-<k>`): visible in tag and release lists, disturb tools
  that sort all tags, and trigger `on: push: tags` workflows in the target repo.
- **Archive branch:** mutable and appears in the branch list.
- **A GitHub Action in the target repo that removes `.fabrikant/` before the merge:** has to go into every team repo,
  depends on the provider, and the evidence is lost with the merge.
- **Trail on a separate orphan branch from the start:** cleanest PR, but a rework of
  decision 1 (handoff location, push, checkout, audit read from two branches). Remains an option
  for later.
- **Only the commit history** (the trail is the parent of the deletion commit, GitHub keeps it via
  `refs/pull/<PR>/head`): only with a PR, only on GitHub, no stable name.

**Consequences.**
- (+) PR diff and merge contain only the actual change; the `ruff.toml` in the relay directory
  only has an effect until removal.
- (+) The verdict is bound via the hash to exactly the audited trail, independent of the storage location.
- (−) One more step in `audit-publish` and a restore path in dispatcher/checkout.
- (−) `s3` needs write access of the host to a bucket; that aggravates the open
  sandbox topic (the agent runs as the OS user with access to cloud credentials).
- (−) In the GitHub UI, hidden refs can only be found via the link in the status comment, the API
  or `git ls-remote`.

**Open questions.**
- Retention: how long does an archive stay (ref, S3 object), and who cleans up?
- Should a project without `trail_archive` be allowed to open a PR from the relay branch at all?
- Behavior of other providers (GitLab: hidden refs presumably only via `git push`, not via
  API; unverified).
