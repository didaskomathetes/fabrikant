# ADR 0078: Force-push run-owned work branches on re-trigger

**Status:** Proposed (2026-12-03)
**Affects:** ADR 0010 (dual-identity pipeline), issue #267 (idempotent re-runs), issue #298 (durable checkpoint)

## Context

A develop run creates one work branch per issue (`<branch_prefix>/<issue_number>`) and pushes it in `ship`.
If a later step (`wait-ci`, `merge`, …) fails, the remote branch and its pull request stay behind. A
re-trigger starts with a fresh worktree that does not contain the remote commits, so a normal `git push`
is rejected as non-fast-forward. The run cannot be retried without deleting the branch (which closes the
PR) or merging manually.

The run owns that branch: only the work branch of the same run uses this name, and a re-trigger is meant
to replace the failed attempt. A force-push is therefore safe *for this branch*, unlike for shared branches.

## Decision

1. The `git` step gets an opt-in `force: true` next to `push: true`. It passes the flag to
   `apicommit.push_branch` (git and API path).
2. Git mode uses `git push --force-with-lease`, not plain `--force`. Before pushing, the remote-tracking
   ref is fetched because a fresh worktree may not have it; the lease still refuses an unexpected remote
   state that appeared after that fetch.
3. API mode already fetches the remote head and passes `force` to the ref update.
4. The bundled `develop` template sets `force: true` on `ship`, so re-triggering an issue is idempotent.
   The `pr` step already reuses an open PR for the same head branch, so no duplicate PR is created.

`force` stays opt-in: loops whose branch is shared or not owned by the run must not set it. Protected
branches remain blocked.

## Consequences

- A failed develop run can be re-triggered without manual branch cleanup; the new attempt replaces the
  old remote branch and the existing PR is reused.
- Force-pushing rewrites the previous attempt's commits. Anyone who already based work on that branch
  must expect this; the branch is run-owned, so that is intentional.
- `--force-with-lease` still catches concurrent pushes after fabrikant fetched the branch, instead of
  silently overwriting them.
