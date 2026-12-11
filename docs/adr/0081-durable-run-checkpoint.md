# ADR 0081: Durable Run Checkpoints — Recovery from the Failed Run's Bundle

**Status:** Proposed (2026-12-10)
**Affects:** ADR 0028 (worktree per run), ADR 0036 (run retry), ADR 0054/0075 (sandbox exchange, k8s execution).

## Context

A run's worktree state exists in no durable place until the push step: the run worktree dies with the
run (an emptyDir volume on k8s, ADR 0075), and the first git push happens in `ship` — after the whole
implementation phase (agent → autofix → lint → test). A run that fails at the test gate loses the
phase; a pod death loses it with no way to resume; a retry starts from main. Observed 2026-12-03:
~20 min of builder work lost at the test gate; a fix-round commit recovered from the failure-path
bundle only by hand.

The failure path already archives the worktree as a git bundle next to the log
(`<run-id>-<loop>.bundle`, ref `refs/fabrikant/runs/<run-id>` — the result-bundle family).
The missing piece is the consumer: nothing ever reads those bundles back.

## Decision

### Failure path (write side)

A run that ends failed (`fail`/`error`, ADR 0035) commits its worktree state ("worktree state at
failure") and bundles it under `refs/fabrikant/runs/<run-id>` to `<runs>/<project>/<run-id>-<loop>.bundle`
before the workdir cleanup. Best effort: a checkpoint error is logged, never fails the run. Pod death
(SIGKILL/preemption) bypasses this path — the bundle is the recovery point for *failed* runs.

### Recovery (read side), at run start — not a template step

A fresh run (not a resume) for the same project/loop/issue:

1. **Locate**: the newest failed run of the same project/loop/issue whose bundle exists (run records,
   newest first). A run without an issue number never matches: a checkpoint of another issue must not
   resume into this one.
2. **Fetch + verify**: `git fetch <bundle> "refs/fabrikant/runs/<run-id>:refs/fabrikant/runs/<run-id>"`.
   Prerequisite: the checkpoint and the current base share history (merge-base); a checkpoint already
   contained in the base, or without common history, is discarded.
3. **Secret scan**: the same scan as the push path (added lines and commit messages,
   `secrets.secret_shapes`) decides recover vs. withhold — a bundle cannot be redacted, so
   a checkpoint that contains a secret is never recovered, and never published.
4. **Rebase** onto the current base (conflict → discard), and hand the result to the run as its
   starting worktree state (`ctx["checkpoint"]`). The git step's branch start point uses it: the
   recovered state wins over a fresh base, and over the remote work branch while that branch is an
   ancestor of the checkpoint (the checkpoint carries the pushed work plus the unpushed rounds); a
   diverged remote branch wins — the checkpoint is stale then.

The loop then starts "fresh" with the recovered state in place: the builder sees the existing work,
lint/test re-run, no step-skipping logic. Recovery is best effort end to end: any problem discards
the checkpoint and the run starts from scratch. The WIP ref lives in the `refs/fabrikant/runs/`
namespace family so no PR/CI can bind to it and tooling can tell it from real branches.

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
- **Periodic WIP push to a GitHub ref (`refs/fabrikant/runs/<run-id>-wip`)**: the remaining gap is
  pod death (SIGKILL writes no bundle). A scanned WIP ref would close it; it is the follow-up, not
  part of this decision (the push path's secret scan and the `refs/fabrikant/` namespace already
  define how it must look).
