# ADR 0082: Durable Run Checkpoints — Recovery from the Failed Run's Bundle or WIP Ref

**Status:** Proposed (2026-12-10; revised 2026-12-11: renumbered from 0081, scope, push policy, cleanup,
Kubernetes durability gaps)
**Affects:** ADR 0028 (worktree per run), ADR 0036 (run retry), ADR 0054/0075 (sandbox exchange, k8s execution),
ADR 0078 (decision 8: the push service's policy, which the WIP push passes).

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

### Scope

Only loops with a pushing step take part: a read-only loop (review, scan) has no work of its own to lose
and neither writes nor recovers checkpoints. A WIP push happens only when the run has commits origin
lacks (a review run on a pull request's head has none).

### The snapshot

Both write sides store a *snapshot*: HEAD, or for a dirty worktree a commit of it on HEAD, built in a
temporary index (`GIT_INDEX_FILE`, a copy of the real one). The run's branch, index, staging and merge
state are never touched, so `ship` still commits and pushes as usual. Snapshot commits have fixed dates,
so the same state gives the same commit id (the "unchanged since the last push" guard); the recovery
rebase never uses fixed dates.

### Write side 1: the failure-path bundle

A run that ends failed (`fail`/`error`, ADR 0035) takes a snapshot ("worktree state at
failure") and bundles it under `refs/fabrikant/runs/<run-id>` to `<runs>/<project>/<run-id>-<loop>.bundle`
before the workdir cleanup. Best effort: a checkpoint error is logged, never fails the run.

### Write side 2: the periodic WIP ref

After *every step* (and at a failed run's end, before the cleanup) the snapshot — including the
uncommitted changes the steps leave behind — is force-pushed to the run's ref
`refs/fabrikant/runs/<run-id>-wip` on origin, if it changed since the last push. Two checks decide
push vs. withhold, judged like a branch push (the run's own change since the published base):

- **Protected paths** (ADR 0078, decision 8): the project's policy via `pushpolicy.evaluate_paths`. A
  `block` or `decide` path — including one that is only in the pending history — withholds the
  checkpoint: a checkpoint is never reviewed, so it never publishes what a human must decide on.
- **Secret scan**: the push path's, over the run's own pending commits since the published base: a ref
  that carries a secret is never published.

A withheld or failed push is logged as a warning with its reason; it never fails the run.

Pod death (SIGKILL/preemption) bypasses the failure path, so the WIP ref is what a killed run
leaves behind: at most the in-flight step is lost, and a retried run resumes from it.

### Cleanup

A run deletes its WIP ref when it ends `pass` or `rejected` (its work is on its branch, or a human turned
it down). A recovering run first pushes its own WIP ref, which carries the recovered work, and only then
deletes the source run's — the work is on origin at every moment. Remaining gap: orphaned refs of a
killed run that no later run recovered; a sweep is a follow-up.

### Read side: recovery, at run start — not a template step

A fresh run (not a resume) for the same project/loop/issue:

1. **Locate**: the newest failed run of the same project/loop/issue whose state is durable — the
   bundle next to its log, else (a killed run writes no bundle) its WIP ref on origin. A
   `running` record matches only when its liveness lease is gone (the run died; the reaper has
   not ended it yet) — a run that is still alive keeps its own worktree. The search stops at a newer
   finished run (`pass` or `rejected`) of the same issue: every older checkpoint is stale. A run without an issue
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
   checkpoint's tip before the rebase — and `ctx["checkpoint_onto"]` — the commit it was rebased onto).
   The first git step that starts a work branch consumes all three, so a later git step does not reset
   its branch to the checkpoint again. With a loop `base`, the recovered commits (since
   `checkpoint_onto`) are rebased onto the fetched base; a conflict discards the checkpoint. The git step's branch start point uses them: the
   recovered state wins over a fresh base, and over the remote work branch while that branch is
   an ancestor of the checkpoint's *original* tip (the rebase rewrote the SHAs; the checkpoint
   carries the pushed work plus the unpushed rounds); a diverged remote branch wins — the
   checkpoint is stale then. All three context keys are engine-only: never from start variables or
   persisted record vars, so a caller cannot pick the start commit and a stale value cannot
   override a later git step's start point on resume.

The loop then starts "fresh" with the recovered state in place: the builder sees the existing
work, lint/test re-run, no step-skipping logic. Recovery is best effort end to end: any problem
discards the checkpoint and the run starts from scratch. The refs live in the
`refs/fabrikant/runs/` namespace family so no PR/CI can bind to them and tooling can tell them
from real branches.

### Consequence for retry (ADR 0036)

A retried run continues from the last checkpoint instead of from scratch — closing this issue's
checkpoint gap is the prerequisite for giving the develop loop `retry` chains (ADR 0036: "`develop`
only gets `retry` once that is clarified").

## Consequences

- On Kubernetes the failure bundle lives next to the run log in the run's storage; its durability
  depends on the run-artifacts port that ADR 0075 still lacks (issue #141). Today only the WIP ref on
  origin survives the loss of a node.
- Liveness of a `running` source run uses the host-local `run_lease`; a cluster-wide lease is #51/#165.
  Until then the "still alive" check is only reliable on one host.

## Alternatives

- **Persistent volume instead of the emptyDir worktree**: k8s-specific, does not cover host runs,
  and still does not survive the node. Rejected as the primary mechanism.
- **Bundle upload to object storage**: covers node loss, but adds a storage dependency and still
  needs the secret scan and the resume logic — the local bundle next to the log is the smaller step
  that closes the observed losses; object storage stays an option for the node-loss gap.