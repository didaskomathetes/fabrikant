# ADR 0096: Detached fallback when another worktree holds the branch

**Status:** Proposed (2026-12-17, #611)
**Relates to:** ADR 0028 (run worktrees), ADR 0078 (push policy, one bound branch per run)

## Context

A branch can be checked out in one worktree only. A paused run (e.g. a `develop` run waiting at its
`human_gate` after opening the PR) keeps its worktree and with it the PR branch. A `reply-pr` run that needs
to fix that PR then fails at its `checkout` step: `git checkout -B <branch> origin/<branch>` reports the
branch "already used by worktree". That is exactly the moment a fix round is most useful — while the gate
waits. Read-only loops already avoid the collision with `detach: true`, but that mode forbids `commit` and
`push` by design.

## Decision

When a `git` step's `branch` checkout would collide with another worktree, the step detaches at the same
start point it would have checked out, instead of failing:

- The target branch is remembered on the run context (`detached_push_branch`, persisted like every run
  variable, so a resume still finds it; a normal branch checkout and a read-only `detach: true` checkout
  clear it). A detached `HEAD` with no remembered target — a run worktree's initial state, a `detach: true`
  checkout — is refused as before: only a recorded fallback target may be pushed to.
- A later `push` sends `HEAD:<branch>`. The push entry points (`push_branch`, `pushpolicy.authorize`/
  `plan_push`, the API pusher, `gitops._git_push`) gain an optional source ref: the *target* branch is
  still what the policy binds (the run's bound branch) and protects; only the head is read from the
  detached HEAD.
- The other worktree and the shared local branch ref are never touched: no `worktree add --force`, no
  reset, no ref move. A squash moves this worktree's HEAD by compare-and-set; an API push aligns only
  this worktree's HEAD to the signed commit; a `git_push` decision push does the same for a detached `HEAD`
  still at the planned head (the request context carries the source ref and worktree) and leaves a moved
  `HEAD` untouched. The paused run, once approved, merges the pushed head
  through the code host — the remote head, not its stale local state.

The fallback is automatic: it only triggers where the checkout previously hard-failed, and the start
point, checkpoint handling and summary of the normal path are mirrored. `detach: true` stays read-only;
the spec validation that forbids pushing after it is unchanged.

## Consequences

- A reply/fix run can work on a PR whose branch a paused run holds, and push to it.
- `HEAD` in such a run is detached: agent steps see no branch name (`python -m fabrikant.push` on a
  detached HEAD still refuses — it has no target to name).
- A repeated `branch` step in the same run re-detaches at the start point, mirroring the `-B` reset of
  the normal path.

## Alternatives considered

- **Run-local branch name** (e.g. `<branch>-<run_id>`): needs a reliable local→target mapping at push
  time (in the branch name, the run context, or the bound branch) and still pushes `<local>:<branch>`;
  the detached HEAD is the same mapping with the target named explicitly, and it leaves no stray local
  branch behind.
- **`git worktree add --force` / taking over the branch:** disturbs the paused run's worktree — rejected.
- **Fail and retry after the gate:** the fix round is needed while the gate waits; rejected.
