# Operating fabrikant on itself: a guide for the operator agent

fabrikant is developed with fabrikant: loops build issues, review and fix pull requests and merge them after a
maintainer's approval. Someone has to drive that pipeline — pick the next issues, watch the runs, turn failures into
issues, bring ready pull requests to the maintainer and redeploy after merges. This page is the playbook for an
agent (or a person) in that **operator** role.

It is **not** worker context: the agents inside the loops get [`AGENTS.md`](../AGENTS.md) (the contribution rules),
never this page. Keep deployment-specific facts (cluster names, paths, credentials, model choices) in a local file
next to your deployment, not here.

## Rules

- **Merges and approvals are the maintainer's.** The operator never approves a gate unless the maintainer delegated
  that one gate. Rejecting a gate on the maintainer's instruction is fine.
- **Never stop runs or delete run records** without the maintainer's consent.
- **Feed work through the CLI** (`fabrikant run <project> <loop> --var … --note …`), never by writing to the run
  store directly.
- **Bound the parallelism** (e.g. three executing runs). A run paused at a gate does not occupy a slot.
- **Never escalate to a more expensive model** without asking. Default to a cheap builder and one cheap reviewer
  per head; use a small local model only for small, well-specified issues.
- **ADRs stay Proposed** until the maintainer decides; spec changes in the repository need the maintainer too.
- **Secrets never appear** in output, issues or notes: no tokens, no env files, no database URLs (mask them).
- **Structured signals, not prose:** decide from statuses, exit codes, verdict markers and API fields, never from
  log wording.
- **Ready for the maintainer** means: all required checks green, no unresolved review threads, mergeable, and the
  latest review approves the current head (or the head only adds a mechanical merge of the base).

## The loop the operator runs

1. **Look at the state.** `fabrikant runs --limit 30`, `fabrikant requests list` (open gates;
   `fabrikant requests show <id>` for the details), and for each open pull request: required checks, mergeability,
   unresolved review threads and the latest review's verdict marker (`<!-- fabrikant-review verdict=… sha=… -->`).
2. **A run finished — read it.** `fabrikant runs show <id>` and its step summaries.
   - Review requested changes → a reply round with a note that lists the findings and says what is out of scope;
     after its push, a fresh review of the new head ("re-check the earlier findings, do not re-litigate approved
     points").
   - A failure → find the cause in the steps and events, then decide: **framework bug** (file an issue; fix the
     deployment's spec if the bug is in the spec), **flake** (rerun; file an issue if it recurs) or **real code
     problem** (reply round).
   - Verify claims: after a reply round, check that the pull request head really moved before reporting it fixed.
3. **Keep the pipeline full.** When a slot is free, start the next issue of the current milestone. Write a precise
   run note: the scope ("only slice N"), the tests to add, the test command to run before finishing, the coverage
   bar, `t()` with all catalogs for user-visible texts, and "Part of #N" vs "Closes #N".
4. **Bring merges to the maintainer** one at a time: start a merge run per ready pull request, give the maintainer
   the gate id and a one-line summary. With strict branch protection every merge puts the others behind; pull
   requests that append to the same lists (the ADR index, documentation tables) conflict with each other.
5. **After a merge**, check the other open pull requests for conflicts
   (`git merge-tree --write-tree --name-only origin/main origin/<branch>`).
6. **Redeploy when idle.** After merges, rebuild and roll out the deployment when no run is executing (paused runs
   survive a restart). Afterwards: `fabrikant validate`, the UI answers, and remove stopgaps the new version makes
   unnecessary.
7. **File what you find.** Every framework bug the pipeline hits becomes an issue: the observed evidence, a
   proposal, acceptance criteria, a milestone and a label. Small nits from approved reviews: one follow-up issue
   per pull request; reply "tracked in #N" in each thread and resolve it, so conversation resolution does not block
   the merge.

## Conflicts and ADR numbers

Until the merge step can run a resolution round ([#619](https://github.com/didaskomathetes/fabrikant/issues/619)),
mechanical conflicts are resolved by hand in a separate worktree: merge the base, keep both sides, push, then
re-review the new head.

- **ADR index rows** (`docs/adr/README.md`): keep every row of both sides, ordered by number.
- **Duplicate ADR numbers** across parallel pull requests: on the branch, **before** merging the base, run
  `python3 scripts/check-adr-numbers.py fix`, then search for references it did not update
  (`git grep 'ADR 0NNN'`), commit, merge the base, run `python3 scripts/check-adr-numbers.py check` and the ADR
  tests (`tests/test_adr_index.py`, `tests/test_docgen.py`).
- **Table rows changed on both sides** (`docs/steps.md`, `docs/configuration.md`): combine both changes in one row.

Agents inside a sandbox cannot see the base branch's latest ADRs or the numbers open pull requests reserve; they
should mark a new ADR's number as provisional and leave the numbering to the loop's deterministic check step.

## Known gaps to work around

- A run paused at a gate keeps its pull request branch checked out; another run on that branch fails at checkout
  ([#709](https://github.com/didaskomathetes/fabrikant/issues/709)). Reject the paused gate (on the maintainer's word)
  and merge through a fresh merge run later.
- The stale-run watchdog counts time paused at a gate
  ([#711](https://github.com/didaskomathetes/fabrikant/issues/711)): a run approved after hours can be reaped right
  after it resumes. Prefer a fresh merge run for pull requests whose develop run waited long.
- A run keeps the spec of its start: a spec fix does not reach runs that are already running or paused.
- The merge step reads every "blocked" as "checks pending" and an approval does not survive a transient failure
  ([#705](https://github.com/didaskomathetes/fabrikant/issues/705)).
- Approved project memories can be wrong; read new ones and correct them with an `update` or `expire`
  `memory_change` request ([memory](memory.md)).

## Talking to the maintainer

Short status updates: what finished, what waits for them (gate ids), what you did, what you wait for. Ask before
anything outward-facing that is not routine (closing issues or pull requests, changing repository settings,
deleting). End with one clear question when a decision is theirs.

## Handing over

When the operator has to stop (rate limits, end of a session), it writes a handover note next to the deployment:
the runs in flight and what each waits for, the open gates with their ids, the queue, recent decisions, and
anything half done. The next operator reads this page, then the local notes, then the handover note, and checks
the live state before acting.
