# ADR 0082: Durable Run Checkpoints — a Run-Artifact Store with Interchangeable Adapters

**Status:** Accepted (2026-12-13: hybrid run-artifact store, `directory` + `database` in 0.3.0; `codehost` in 0.4.0
(#495), `s3` later (#492)); proposed 2026-12-10; revised 2026-12-11: renumbered from 0081; revised 2026-12-13:
reduced scope for 0.3.0 — hybrid store with the `directory` and `database` adapters, no WIP ref on the code host
**Affects:** ADR 0028 (worktree per run), ADR 0035 (failure classes), ADR 0036 (run retry), ADR 0072 (configuration
registry), ADR 0075 (k8s execution, the run-artifacts port of #141), ADR 0078 (the push policy's protected paths).

## Context

A run's worktree state exists in no durable place until the push step: the run worktree dies with the run (a pod's
volume on Kubernetes), and the first git push happens in `ship` — after the whole implementation phase (agent →
autofix → lint → test). A run that fails at the test gate loses the phase; a pod death loses it with no way to
resume; a retry starts from main. Observed 2026-12-03: ~20 min of builder work lost at the test gate; a fix-round
commit recovered from a failure bundle only by hand.

## Decision

### Scope

Only loops with a pushing step take part: a read-only loop (review, scan) has no work of its own to lose and neither
writes nor recovers checkpoints. A checkpoint is stored only when the run has changes of its own (commits origin
lacks, or uncommitted changes). Replays and golden evals never recover (pinned inputs).

### The checkpoint

After every step and at a failed run's end the engine takes a *snapshot*: HEAD, or for a dirty worktree a commit of
the uncommitted changes on HEAD, built in a temporary index — the run's branch, index, staging and merge state are
never touched. Snapshot commits have fixed dates and fabrikant's identity, so the same state gives the same sha (an
unchanged state is not stored again). The snapshot is bundled under `refs/fabrikant/runs/<run-id>` with the run's own
commits; origin's commits are the bundle's prerequisites.

### The store: a run-artifacts port with interchangeable adapters

The bundle goes to a *run-artifacts* port (`fabrikant.runartifacts`, the port ADR 0075 plans for #141). The adapter is
an operator setting per installation, `FABRIKANT_CHECKPOINT_STORE` (registered per ADR 0072), never chosen by a spec:

| Adapter | Where | Default |
|---|---|---|
| `directory` | `<runs>/<project>/<run-id>.checkpoint`, or under `FABRIKANT_CHECKPOINT_DIR` | host, Docker sandbox |
| `database` | `BLOB`/`bytea` chunks of 1 MiB in the run store (`run_artifact_chunks`, SQLite and PostgreSQL) | Kubernetes |
| `codehost` | a WIP ref on the code host — opt-in, refused for public repositories; needs the ADR 0078 decision-8 exception and the instance id in the ref (#487) | 0.4.0, #495 |
| `s3` | object storage | later, #492 |

Every adapter caps an artifact at 64 MiB (a larger checkpoint is not stored; a warning in the run log). `directory`
on Kubernetes needs `ReadWriteMany` storage every run job reaches: the server start warns while runs share the
server pod's volume (launcher `inprocess`) and refuses a launcher that starts runs elsewhere without
`FABRIKANT_CHECKPOINT_DIR`.

### The same rules for every adapter

- The run record stores the checkpoint's store and sha (`runs.checkpoint_store`, `runs.checkpoint_sha`), written as
  soon as a checkpoint is stored — a killed run leaves them behind.
- Recovery reads only from the store the record names and accepts only the recorded sha (a bundle whose ref names
  another commit is refused before the fetch). Switching the setting keeps older checkpoints findable.
- The secret scan stays (defense in depth): the push path's scan over the added lines and messages of every commit.

### Recovery, at run start — not a template step

A fresh run (not a resume) for the same project/loop/issue:

1. **Locate** the newest failed run of the issue whose record names a checkpoint; a `running` record only when its
   liveness lease is gone. The search stops at a newer `pass`/`rejected` run of the issue (every older checkpoint is
   stale). The start variables are on the record from the start, so a killed run carries its issue number.
2. **Fetch + verify** the recorded sha from the recorded store; the checkpoint and the current base share history
   (else discard; already contained → discard).
3. **Protected paths**: a `block` or `decide` path of the project's push policy (ADR 0078) in the net change or in
   any commit of the history discards the checkpoint — recovery has no decision to wait for.
4. **Secret scan** (as above) → discard on a finding.
5. **Rebase** onto the current base (conflict → discard) and hand the result to the run (`ctx["checkpoint"]`,
   `checkpoint_source`, `checkpoint_onto` — engine-only, never from start or record variables). The first git step
   that starts a work branch consumes them (rebasing onto a loop `base` if set; a diverged remote work branch wins)
   and turns the snapshot commit back into uncommitted changes (`reset --mixed`): no fixed-date "run checkpoint"
   commit reaches a pull request; the commit step commits the changes as usual.

A discarded checkpoint is a warning in the run log with its reason; the run starts from scratch. Recovery never
fails a run.

### Retention (minimal)

A recovering run stores its own checkpoint at once and then deletes the source run's; a run that ends `pass` or
`rejected` deletes its own and the one it recovered from (store entry and record fields). Checkpoints of failed runs
that no later run picks up stay; the full policy is #493.

### Consequence for retry (ADR 0036)

A retried run continues from the last checkpoint instead of from scratch — the prerequisite for giving the develop
loop `retry` chains.

## Consequences

- Local (host, Docker sandbox) and Kubernetes both work: `directory` next to the run logs, `database` in the run store
  every run job reaches. A pod death loses at most the in-flight step.
- The checkpoint never leaves the installation in 0.3.0: no ref on the code host, no exception to the push service's
  policy. Node loss with `directory` on node-local storage still loses it — hence `database` on Kubernetes.
- Liveness of a `running` source run uses the run lease (#51/#165).

## Alternatives

- **WIP ref on the code host** (the first version of this ADR): publishes unreviewed agent output and needs a
  push-policy exception; moved to the opt-in `codehost` adapter (#495).
- **Persistent volume instead of the run worktree volume**: k8s-specific, does not cover host runs.
- **Object storage only**: an extra dependency for every installation; an adapter later (#492).
