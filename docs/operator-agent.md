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
   run note: the scope ("only slice N"), the merged pull requests it builds on, the tests to add,
   `t()` with all catalogs for user-visible texts, and "Part of #N" vs "Closes #N". Leave out how to run the suite
   or what coverage to reach (see [Issues, notes and prompts](#issues-notes-and-prompts-are-the-agents-input)).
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

## Issues, notes and prompts are the agent's input

How fast a run is and how good its result is depend mostly on the text the agent gets. That text is the issue title
and body, the run note and the loop's prompt. A vague or overloaded issue costs more than any model or timeout
setting. Observed in this pipeline:

- Well-scoped slices run in one pass. A broad issue leads to long exploration, feature creep and review rounds.
- One stray sentence in an issue ("run the full unit suite green") made agents run the whole suite inside their
  session, one of them serially, polling for the output. Each run lost tens of minutes. The loop's prompt said the
  opposite, and the issue text won.

**Writing an issue that an agent will implement:**

- **One outcome per issue.** If it needs "and" in the title, split it. A slice fits one small pull request.
- **Scope and out of scope, explicitly.** Name what is not part of it, and which issue covers that.
- **Context with stable references only:** the ADRs and doc sections that describe the behaviour, the merged pull
  requests and issues it builds on, and the affected area (for example "the `pr_merge` step", "the scheduler's
  stale-run check"). No function names, line numbers or test names. They go stale with every refactor, they are
  often wrong even when the issue is written, and they fix the solution in advance. The implementing agent finds
  the code itself.
- **Dependencies:** "Depends on #N". Start a slice only when its dependencies are merged.
- **Acceptance criteria that can be checked:** observable behaviour, each with how it can be observed (a test of
  that behaviour, a command output, a run result). Describe the behaviour, not the name of a test. Not "works
  well", not "is robust".
- **No process instructions.** Leave out how to run tests or lint, and coverage targets. The loop's steps enforce
  them, and the agent reads any such sentence as a task. The same goes for instructions that belong to the
  operator, not the implementer.
- **Titles:** describe the change. Do not start them with `#N.M`. A pull request title such as `fix: #165.6 …`
  reads as "fix #165" and closes the parent issue when merged
  ([#719](https://github.com/didaskomathetes/fabrikant/issues/719)). Use "Part of #N" in the body of slices.
- **Evidence for bugs:** the observed output (step summary, error, run id), not an interpretation of it.

**Run notes** add only what the issue cannot know: what was merged since, the result of an earlier attempt, or a
trap seen in another run. Concrete code locations belong here, if anywhere: the note is written when the run starts,
so it is current. They do not repeat the issue.

**Prompts** are short and concrete. They say what to do and what not to do, not why the loop is built the way it
is. When a run goes wrong because of its input, fix the source (the issue or the prompt). Do not add an override to
the prompt that argues against the issue.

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
- The merge step classifies a blocker and reports it: pending checks/branch-behind/host errors wait with backoff and
  fail `transient` at the deadline; red checks, unresolved review threads, changes requested, a missing/dismissed
  review and conflicts fail `outcome` at once with the reason. An approved PR run gate survives a transient
  retry while the reviewed head is unchanged (a head from the run's own update-branch counts as unchanged; any other
  new commit asks again, #705/#745).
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
