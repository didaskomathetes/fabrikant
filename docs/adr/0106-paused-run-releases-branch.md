# ADR 0106: A paused run releases its local branch

- Status: Accepted (2026-12-20: implemented in #798; proposed 2026-12-19)
- Date: 2026-12-19
- Issue: #709
- Amends: ADR 0028

## Context

A run paused at a gate keeps its worktree for the resume, and with it its local branch checked out. A branch can
be checked out in one worktree only, so another run on the same PR branch fails at checkout (or, on older git,
`checkout -B` silently resets the branch under the paused worktree). The paused run should not block other runs on
that branch, and resuming it afterwards must still work.

## Decision

1. On pause, after saving the pause artifacts and recording them, the run detaches its worktree HEAD at the same
   commit. The worktree, its uncommitted changes and the saved workspace bundle stay as they are; the bundle
   metadata keeps the branch name. If saving or recording the pause artifacts fails, the branch stays attached so
   the existing worktree remains usable for the resume.
2. On resume, the workspace restore detaches at the saved commit and re-attaches the saved branch only when the
   branch can still be checked out. Before it updates the local branch to the saved commit (`git branch -f`, so the
   refusal to move a branch held by another worktree applies on every git version), a local branch tip that differs
   from the saved commit is preserved under a backup ref (`refs/fabrikant/branch-backup/<run_id>/<sha>`). If the
   branch is still held, the resume stays detached at the saved commit instead of failing. A failed branch release
   on pause or re-attach on resume is logged as a warning naming the branch and the error. The restore's branch and
   ref updates and checkout run under the shared repository lock, like the pause-side release.
3. The paused run's merge step keeps reporting a PR head moved by another run as before: with ADR 0105 the gate's
   approval is bound to the approved head, so `pr_merge` fails the step as `steps.pr_merge.approval_stale`
   ("approval stale (head moved X → Y)") instead of merging the new head.

## Consequences

- A second run can check out, commit and push the same PR branch while the first run is paused at a gate.
- Resuming the paused run works; when another worktree still holds its branch, it continues detached at the saved
  commit, and its own `git`/`pr_merge` steps see the moved PR head (reported as approval stale under ADR 0105).
- When another run advanced the released local branch and it is free again at resume, `git branch -f` still rewinds
  the local branch to the saved commit; the displaced tip is preserved under
  `refs/fabrikant/branch-backup/<run_id>/<sha>`. The cost is stale backup refs in the shared repo: they are not
  pruned automatically and accumulate until removed, so an operator must recover or delete them.
- The pause/release race with a concurrent resume is bounded: the pause writes `needs_approval`, saves the pause
  artifacts, releases the branch and only then releases the worktree lease (keeping the run lease until the
  transition ends). Another process cannot resume the run while that run lease is held; an in-process reentrant
  resume waits (bounded by `config.WORKTREE_LEASE_TIMEOUT_S`) for the pausing process's worktree lease release
  before restoring and re-attaching the branch, so the release cannot run after the restore. If the wait times out,
  the resume is deferred with a warning naming the run and the lease; the run stays at its gate with its worktree
  and pause artifacts kept, and the resume can be retried once the lease is free.
