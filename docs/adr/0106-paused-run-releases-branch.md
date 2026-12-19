# ADR 0106: A paused run releases its local branch

- Status: Proposed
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
   branch can still be checked out. It updates the local branch to the saved commit first (`git branch -f`) so the
   refusal to move a branch held by another worktree applies on every git version; if the branch is still held,
   the resume stays detached at the saved commit instead of failing.
3. The paused run's merge step keeps reporting a PR head moved by another run as before.

## Consequences

- A second run can check out, commit and push the same PR branch while the first run is paused at a gate.
- Resuming the paused run works; when another worktree still holds its branch, it continues detached at the saved
  commit, and its own `git`/`pr_merge` steps see the moved PR head.
