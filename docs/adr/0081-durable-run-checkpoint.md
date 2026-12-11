# ADR 0081: Durable Run Checkpoints — Recovery from the Failed Run's Bundle or WIP Ref

**Status:** Proposed (2026-12-10)
**Affects:** ADR 0028 (worktree per run), ADR 0036 (run retry), ADR 0054/0075 (sandbox exchange, k8s execution).

## Context

A run's worktree state exists in no durable place until the push step: the run worktree dies with the
run (an emptyDir volume on k8s, ADR 0075), and the first git push happens in `ship` — after the whole
implementation phase (agent → autofix → lint → test). A run that fails at the test gate loses the
phase; a pod death loses it with no way to resume; a retry starts from main. Observed 2026-12-03:
~20 min of builder work lost at the test gate; a fix-round commit recovered from the failure-path
bundle only by hand.

Two gaps remain even with the failure-path archive next to the log
(`<run-id>-<loop>.bundle`, ref `refs/fabrikant/runs/<run-id>` — the result-bundle family): nothing
reads those bundles back, and the failure path only runs on a *graceful* end — a pod death
(SIGKILL/preemption) writes no bundle at all.

## Decision

### Write side 1: the failure-path bundle

A run that ends failed (`fail`/`error`, ADR 0035) commits its worktree state ("worktree state at
failure") and bundles it under `refs/fabrikant/runs/<run-id>` to `<runs>/<project>/<run-id>-<loop>.bundle`
before the workdir cleanup. Best effort: a checkpoint error is logged, never fails the run.

### Write side 2: the periodic WIP ref

After *every step* (and at run end, before the cleanup) the worktree state — including the
uncommitted changes the steps leave behind — is committed as a bare WIP object (a `commit-tree`
with HEAD as the parent: the run's branch and index are never moved, so `ship` still commits and
pushes as usual) and force-pushed to the run's ref `refs/fabrikant/runs/<run-id>-wip` on origin.
The secret scan — the push path's, over every commit the ref adds since the last one pushed —
decides push vs. withhold, exactly like the result-bundle path: a ref that carries a secret is
never published.

Pod death (SIGKILL/preemption) bypasses the failure path, so the WIP ref is what a killed run
leaves behind: at most the in-flight step is lost, and a retried run resumes from it.

### Read side: recovery, at run start — not a template step

A fresh run (not a resume) for the same project/loop/issue:

1. **Locate**: the newest failed run of the same project/loop/issue whose state is durable — the
   bundle next to its log, else (a killed run writes no bundle) its WIP ref on origin. A
   `running` record matches only when its liveness lease is gone (the run died; the reaper has
   not ended it yet) — a run that is still alive keeps its own worktree. A run without an issue
   number never matches: a checkpoint of another issue must not resume into this one (the start
   variables are part of the record from the start, so a killed run carries its issue number).
2. **Fetch + verify**: the bundle (or the WIP ref) is fetched under the ref family. Prerequisite:
   the checkpoint and the current base share history (merge-base); a checkpoint already contained
   in the base, or without common history, is discarded.
3. **Secret scan**: the same scan as the push path — the added lines and commit messages of
   *every* commit in the range (`secrets.secret_shapes`, patches parsed like the push path) —
   decides recover vs. withhold: neither a bundle nor a ref can be redacted, so a checkpoint that
   contains a secret (added in one commit and removed in a later one included — the history is
   replayed) is never recovered, never published.
4. **Rebase** onto the current base (conflict → discard), and hand the result to the run as its
   starting worktree state (`ctx["checkpoint"]`, plus `ctx["checkpoint_source"]` — the
   checkpoint's tip before the rebase). The git step's branch start point uses them: the
   recovered state wins over a fresh base, and over the remote work branch while that branch is
   an ancestor of the checkpoint's *original* tip (the rebase rewrote the SHAs; the checkpoint
   carries the pushed work plus the unpushed rounds); a diverged remote branch wins — the
   checkpoint is stale then. Both context keys are engine-only: never from start variables or
   persisted record vars, so a caller cannot pick the start commit and a stale value cannot
   override a later git step's start point on resume.

The loop then starts "fresh" with the recovered state in place: the builder sees the existing
work, lint/test re-run, no step-skipping logic. Recovery is best effort end to end: any problem
discards the checkpoint and the run starts from scratch. The refs live in the
`refs/fabrikant/runs/` namespace family so no PR/CI can bind to them and tooling can tell them
from real branches.

### Consequence for retry (ADR 0036)

A retried run continues from the last checkpoint instead of from scratch — closing this issue's
checkpoint gap is the prerequisite for giving the develop loop `retry` chains (ADR 0036: "develop
bekommt retry erst, wenn das geklärt ist").

## Alternatives

- **Persistent volume instead of the emptyDir worktree**: k8s-specific, does not cover host runs,
  and still does not survive the node. Rejected as the primary mechanism.
- **Bundle upload to object storage**: covers node loss, but adds a storage dependency and still
  needs the secret scan and the resume logic — the local bundle next to the log is the smaller step
  that closes the observed losses; object storage stays an option for the node-loss gap.