# ADR 0109: Work item history — items in progress and their timelines, the flow map overlay as an option

- Status: Proposed (pending the maintainer's decision)
- Date: 2026-12-22, revised 2026-12-24 and 2026-12-25 after review
- Issue: #726 (slice 1 of #624)
- Builds on: ADR 0092 (flow map), ADR 0036 (trigger keys), ADR 0075 (spec snapshot per run), ADR 0076 (code host and
  issue host ports), ADR 0079 (project memory), ADR 0085 (spec versions)
- Would amend: ADR 0092 §7 (this ADR would settle the outline of live traversal)

## Context

The flow map (ADR 0092, #562) shows how work items *can* travel between a project's loops, derived from the spec.
Epic #624 wants the other half: how one issue or change request *did* travel. Which runs worked on it, in which
order, with which result, where it waits or stopped. ADR 0092 §7 outlined this as an overlay on the static map and
deferred it until the run store's per-item index was settled.

Terms follow ADR 0076. A **change request** is what a code host calls a pull request or a merge request; it lives on
the project's **code host** (`CodeHost` port). An **issue** lives on the project's **issue host** (`IssueHost` port),
which may be a different host and a different repository than the code. ADR 0076 is accepted, but these two ports and
the `issues:` spec field are not built yet: `main` has one `Provider` per project plus optional capability classes
(`hosting/base.py`). Until they exist, both kinds of item are keyed by the project's one host. The spec vocabulary
keeps its existing names (`on_pr`, the `pr` and `pr_merge` step types, the `pr_number` variable); they mean a change
request on any code host.

Two findings shape this ADR:

- **An overlay on the static map shows little for many real specs.** It can only highlight hand-off edges, and the
  map only has those where a producer step's labels match another loop's trigger filter (ADR 0092 §1). Specs that
  start loops by hand, keep review and merge inside one loop, or label with deliberately separate labels have no
  hand-off edges at all. Their items would show runs on nodes and nothing in between. The overlay also breaks at
  every spec change that renumbers a step or a trigger, because it may only match ids of an unchanged spec version.
- **A per-item timeline works for every spec.** It needs no edges, only "which runs worked on this item". And the run
  store already keeps which spec a run ran with: a snapshot of the expanded spec and of the deployment's own prompt
  files and scripts it names (ADR 0075, table `spec_snapshots`), with a hash over all of that inside the snapshot.
  Prompts and helper scripts that ship with fabrikant are left out on purpose (5.3 names the gap). So a spec change
  between two runs is a fact the timeline can show and link to, not a break in the picture. The run's `spec_hash`
  field is not enough for this: it covers only the spec file, neither templates nor prompts (ADR 0085). Runs older
  than the snapshot table have no snapshot.

What the run store records today is still not enough to build that timeline without guessing:

- A run names its subject only indirectly. `trigger_key` (ADR 0036) names the item for `on_issue` and `on_pr` runs, as
  `<owner>/<repo>#<number>` without a host. Its repository is always that of the loop's first trigger of that type, so
  it is wrong for an item that a second trigger found in another repository. A cron run's key names the schedule, and
  webhook, alert, Slack and file triggers have no key. Runs started
  by hand, through the CLI or MCP, carry the item only as a start variable whose name the spec chooses
  (`issue_number`, `pr_number` in the bundled templates). Reading those names would derive behaviour from a naming
  convention.
- Producer steps don't record which work item they changed. The `pr` step sets `pr_number` in the run context, and
  issue-creating steps append to `created_issues` (#509). A step that labels or closes an item leaves no structured
  trace of its target.
- Nothing links a change request to its issue except the run that opened it. Branch names and titles look like
  links, but they are naming conventions that a project's spec chooses.

## Decision

The primary views are the **items in progress** list and the **item timeline** (decision 5). The **flow map
overlay** (decision 7) stays possible on the same records, but it's optional and comes later.

### 1. A work item and its key

A work item is identified by **(port, host, repository, kind, number)**:

- `kind` is `issue` or `change_request`. It is always explicit, even on hosts where issues and change requests share
  one number space (ADR 0076 decision 1: no caller passes one where the other is meant).
- `port`, `host` and `repository` say where the item lives. An issue is keyed by the project's issue host and its
  repository or tracker. A change request is keyed by the project's code host and the code repository. The two may
  differ (ADR 0076 decision 1, `issues:` in the spec).
- A run's host comes from the hosting configured in the run's own spec snapshot, never from the current spec. The
  repository is the one of the trigger that fired, which the engine records at run start (decision 4). For older runs
  it comes from `trigger_key`, and only if the loop has a single trigger of that type. For an older run without a
  `trigger_key`, it is the `repo` of the loop's trigger for that item kind in the run's own spec snapshot, else the
  snapshot's `github` field. This is the order `main` uses today (`_issue_repo`, `trigger_repo`). The run is skipped
  if there is neither, or if such triggers name different repositories.

The key is normalized by the hosting layer. The core never builds or parses a host URL to obtain it (ADR 0076
decision 2).

### 2. What counts as an item's history

An item's history is the set of runs that have at least one **index row** for it, plus what hangs off those runs.
The index rows, each with the run id and the step index where it applies:

| Role | Meaning | Recorded by |
|---|---|---|
| `subject` | the run was started for this item | the engine at run start (decision 4) |
| `created` | a step of the run created the item | the steps that fill `created_issues`, and the `pr` step for the change request it opens |
| `changed` | a step changed the item's state (labels, open/closed/merged) | the producer steps ADR 0092 §1 lists (`issue` label/close/edit, `pr`, `pr_merge`), `pr_review` when it escalates a failed fix round (it adds a label), `escalation` (it removes labels), and plugins that declare flow effects |

What hangs off those runs: their steps (status, verdict, timing), their gates and decision requests (by `run_id`),
and the memories bound to or tagged with the item (ADR 0092 §6).

For an **issue**, the history also contains the history of every change request **linked** to it (decision 3). So an
issue's timeline continues from the run that opened its change request into the review, reply and merge runs of that
change request.

The `issue` action `create_from_file` creates several issues at once and records a `created` row for each. The parent
and child relation between them is not used for the history. `ci_run`
changes no item and records none. Alert issues that `notify` opens for failed runs are not part of an item's history.

Nothing else counts. A run that only mentions the item in a note, a prompt or its output is not part of its history.

### 3. How a change request is joined to its issue

A change request is linked to an issue only through **structured data**, each link recorded with its source:

- `opening_run`: the change request was opened (`created`) by a run whose `subject` is the issue. If the `pr` step
  reuses an open change request, it records a `changed` row and the same link, because its run worked for the issue.
- `closing_reference`: the issues the code host itself records as closed by the change request, through an optional
  `CodeHost` capability that returns normalized issue keys. Adapters implement it from their host's structured field.
  For example, the GitHub adapter would read the pull request's closing issue references and the GitLab adapter the
  issues a merge request closes. It's read when an indexed run touches the change request. An adapter without the
  capability, or a reference to an issue on another issue host that the adapter can't normalize, contributes no
  link. ADR 0076 decision 3 applies: the capability is checked early and its absence is declared, not faked.

Branch names, titles and descriptions are never parsed for issue numbers, not even for closing keywords. Where a
host interprets such keywords itself, fabrikant takes its structured result through the adapter, or nothing. Each
link is shown with its source, so an operator sees why two items are joined.

### 4. How a run gets its subject

- **`on_issue` and `on_pr` runs:** from the item that fired the trigger. The run also records **which trigger started
  it** (the trigger's index in its loop, next to the existing `trigger` text) and that trigger's repository. The
  timeline shows the trigger; the overlay needs it (decision 7). A retry (ADR 0036) takes both over from the run it
  repeats.
- **Runs of other triggers** (cron, webhook, alert, Slack, file): from the loop's `subject` declaration, described in
  the next point. Without one they have no `subject` row.
- **Runs started by hand, through the CLI, the API or MCP:** the start request names the subject explicitly (kind and
  number). The host comes from the project's hosting. The repository follows the order of decision 1: the `repo` of
  the loop's trigger for that item kind, else `github`; if such triggers name different repositories, the start
  request must name one. Or the loop declares which of its start variables holds its subject, as explicit spec config
  (for example `subject: {issue: issue_number}`). The bundled templates get that declaration. A run without either has
  no `subject` row. It still appears in the histories of the items its steps created or changed.
- **Producer steps** write their `created` and `changed` rows when they act, with the step index and the effect
  (labels added and removed, the state set), keyed by the item's normalized key.
- **Backfill** for existing runs uses only facts the run record proves. The record does not keep the start variables
  apart: `record["vars"]` holds the final values, and a step may have overwritten them. For example, `issue` with
  `action: create` puts the **new** issue into `issue_number`, and `pr_number` may come from the trigger, from a new
  change request or from a reused one. So the backfill takes the subject from `trigger_key`. For runs without one, the
  command takes an **operator-given mapping** (loop → variable → item kind). The key the engine records for run
  deduplication (`_fabrikant_claim_dedupe_key`) comes from the start variables, but it is built from fixed variable
  names (`config.DEDUPE_VARS`), so it counts only for loops that the mapping confirms. For a mapped variable with
  another name, the final value counts only where no step of the run writes that variable. `created` rows come from
  `created_issues` entries that name a repository, without a step index; the `pr` step does not write there. Ambiguous
  runs are skipped and counted in the command's output. Old runs get no `changed` rows and no trigger index. Where an
  old run's host can't be resolved from its spec snapshot, the backfill skips it rather than assuming the current
  hosting.

### 5. The item views

Two views read the index: the **items in progress** list across the project, and the **timeline** of one item. Both
show a **progress bar** per item.

#### 5.1 Items in progress

The list answers "what is being worked on, and what needs me":

- **Which items:** every item with an index row from a run in a configurable window (default 7 days) that is still
  open. An issue without a row of its own is also in the list when a change request linked to it has one. "Open" is
  the item's state as the hosting layer reports it, never inferred from labels. The filter and the counts need the
  state of every item in the window, not only of one page, and today's `Provider` reads items one by one or as paged
  lists. So the server reads the open items per repository, intersects them with the index and stores the last seen
  state with its time (decision 6). The lists don't say why an item is no longer open: when a change request in the
  index drops out of them, linked or not, the server reads it once (`get_pr`, `PullRequest.merged`) and stores
  "merged" or "closed". If the host can't be reached, the list shows that stored state and its age. A change request
  linked to an issue (decision 3) is shown under that issue; an unlinked change request is its own row.
- **Now:** derived from all runs that have the item, or a change request linked to it, as their `subject`. Runs that
  only created or changed the item don't count. The first matching state applies: *waiting* (a run waits at a gate,
  with a link to its decision request), *running* (a run is running, with its current step, or queued, or approved and
  waiting for a slot, or a retry is pending), *stopped* (the latest finished run failed, or was rejected or canceled),
  *idle* (it passed), *not started* (no run has the item as its subject, for example an issue that a run only
  created). So a later run that passes never hides a waiting gate.
- **Per row:** the item and its linked change requests, "now", the progress bar (5.2), a strip of its runs' results in
  start order (the latest twelve), the snapshot hash of its latest run with a note when it's older than the active
  version, and the last activity.
- **Order and filters:** waiting first, then running, stopped, idle and not started, each by last activity. Counts per
  state head the list and work as filters.
- Each row opens the item's timeline (5.3).

#### 5.2 Progress bar

A fixed sequence of milestones, the same for every spec, each reached only by a recorded fact:

| Milestone | Reached when |
|---|---|
| Change request opened | any change request is linked to the issue (decision 3), also one a person opened |
| Merged | a `changed` row that merged a linked change request, or the code host reports it merged |
| Done | the hosting layer reports the issue closed; for a change request without an issue: it is merged or closed |

The current state from 5.1 (running, waiting, stopped) is drawn at the first milestone not yet reached. The bar has
no per-loop stages and doesn't read loop or step names, so it means the same for every spec. Items that are change
requests without an issue show only the last two milestones.

#### 5.3 Timeline

The timeline is the item's history in start order. It is shown as a table and as swimlanes, one lane per loop on a
time axis, with long quiet stretches folded:

- **One entry per run:** start and end time, loop, how it started (the trigger, or "manual" with who started it),
  which item the run was for (the issue itself or "change request #n", with the link's source from decision 3),
  status and verdict, the failing step of a failed run, the effects its producer steps recorded (labels set, change
  request opened, merged, issues created), and links to the run view and to the item on its host. Item links come from
  the hosting layer (`issue_url`, the change request URL), never from a URL pattern in the UI.
- **Where it stands:** a waiting run shows its gate with a link to the decision request, wherever it is in the
  timeline. The head of the timeline shows the item's state as defined under "Now" in 5.1.
- **Spec version per run:** each entry shows the short form of the run's snapshot hash, which phase 1 copies from the
  snapshot into a column of the run, and links to the spec this run ran with. Today that is the stored snapshot
  (ADR 0075). The snapshot table is a stop-gap that the version tables of ADR 0085 replace in 1.0.0; the endpoint is
  defined as "the spec this run ran with", so it stays the same. Links of older runs work only as long as their
  snapshot is kept or moved over. Where the run ran from a spec version, the entry also names the version id.
- **Spec changes are marked:** when an entry's snapshot hash differs from the previous entry's, the timeline marks the
  change. The mark says whether the run's own loop changed (its entry under the loop's key, or a prompt file or script
  that entry names, differs between the two snapshots) or only other parts of the spec. It links to a diff of the two
  snapshots. The comparison uses the loop key and the snapshots only, never step names across versions.
  Files listed under the top-level `snapshot_files` belong to no loop and count as other parts of the spec. **Gap:** a
  fabrikant upgrade that changes a bundled prompt or helper script leaves the hash unchanged and shows no mark.
- **Memories** bound to or tagged with the item are listed beside the timeline (ADR 0092 §6).
- **Retention:** when a run has no snapshot (any more), the entry shows the hash, if there is one, without a link.
  When a run is gone, the entry is gone (decision 6).

The timeline needs no flow map and no hand-off edges. So it works the same for specs whose loops are started by hand
and for specs whose loops trigger each other.

### 6. Storage, access and retention

- The index lives in the run store: one table for item rows and one for change-request-to-issue links, both keyed by
  the normalized item key of decision 1, with no host-specific columns. Every row references its run, so deleting a
  run deletes its rows. A third table, keyed by the item, holds the last seen state of 5.1 with its time; phase 3
  creates it. Its row goes when neither the item nor a change request linked to it has an index row left. It must work
  on SQLite and PostgreSQL. The migration of the first two tables and the backfill are phases 1 and 2 (decision 9).
- **Part of the index can't be rebuilt** from today's run records: `changed` rows, the trigger index, a subject named
  in the start request, `closing_reference` links and the operator's mapping. So the backfill command only adds
  missing rows; it never clears the index and never replaces a recorded row. Whether these facts are also stored with
  the run, so that the index becomes fully derived, is open question 2.
- The index has no retention policy of its own: it follows the run retention that #493 settles. History older than the
  retained runs is gone. An `opening_run` link goes with the opening run: if that run is deleted first, the issue
  loses the review and merge runs of its change request, unless a `closing_reference` also links them.
- Reading the items list, an item's timeline, and a run's spec snapshot needs the same role as reading the project's
  runs. There are no roles per project today (ADR 0030), so this means every viewer. A snapshot also contains prompt
  files and scripts (open question 6).
- Items can lie outside the project's own repository, because a trigger or an `issue` step can name its own `repo`.
  They are indexed with their real key. Whether the project's history serves them is open question 4; until that is
  decided, only items of the project's own code repository and issue host are served, and the list says how many items
  it leaves out.

### 7. The flow map overlay (optional, later)

The overlay draws an item's history on the static flow map. It's not part of phases 1–6. It's built later, as its own
slice under #624, if the maintainer wants it once the timeline is in use. Decisions 2–4 already record what it needs.
Its rules are fixed here so that it can't drift into guessing:

- It is drawn on the map of the **active** spec version and matches only that map's node and edge ids, never
  positions, labels or names.
- **Nodes:** a run is placed on the node of its loop (the loop's spec key). A run of a loop that no longer exists in
  the active spec is listed under "not on the current map".
- **Edges:** a hand-off edge `<A>#<s>-><B>@<t>` is **taken** for the item only when all of these hold:
  - a run of `A` has a `created` or `changed` row for the item (or for a change request linked to it) at step `s`;
  - a later run of `B` has the item as its `subject` and was started by trigger `t`;
  - the edge id exists in the map of the spec version the run of `A` ran with, and step `s` of `A` and trigger `t` of
    `B` are unchanged between that version and the active one.

  Otherwise the hand-off is listed as "taken under an earlier spec version", or not at all, and isn't highlighted.
  Correlating by time alone (A ended, B started) is never enough.
- **Entries:** a manual start, or a trigger the map treats as an entry, marks that entry edge.
- The overlay only highlights edges where the spec declares hand-offs. For other specs it shows runs on nodes, and the
  timeline remains the view that tells the story.

### 8. Shape of the API and UI (fixed here, built in phases 3–6)

- The API serves the items in progress, one page at a time with the counts per state, and an item's timeline (#728).
  The item is named by its kind and number within the project, so callers
  never send a host or URL. A second read serves a run's stored spec snapshot, and the diff of two runs' snapshots.
- The UI adds an **Items** view with the list (5.1), the item view with the timeline (5.3), reached from the list,
  an item picker and "history of this item" links on the run view and on issue and change request references (#729,
  #730). User-visible texts go through `t()` with English
  and German keys. The UI uses the host-neutral words "issue" and "change request" where it doesn't show the host's
  own term.
- If the overlay is built (decision 7), its API returns the static map unchanged plus an overlay keyed by node id and
  edge id, so the static and the live map share one rendering.

### 9. Phases

Each phase ships on its own and leaves the product consistent. A later phase only adds to what an earlier one
records or shows. The slice issues of #624 are rescoped to match once this ADR is decided.

| Phase | Scope | Usable result | Issue |
|---|---|---|---|
| 1. Record | Index tables and migration; the snapshot hash as a column of the run; `subject` rows from the trigger that fired, from the start request and from a loop's `subject` declaration (declared in the bundled templates); `created` rows from the `pr` step and `created_issues`; `changed` rows from `pr_merge` and from a `pr` step that reuses an open change request; `opening_run` links; trigger index and trigger repository on runs. May be split into two PRs: recording, and the `subject` declaration | New runs are attributed; a CLI command prints an item's runs as plain text | #727 |
| 2. Backfill | Command that adds missing rows, with the operator-given mapping for old manual runs | Retained runs appear under the item they were started for. Old runs have no `created` row for a change request and no `opening_run` link, so an old issue's timeline ends at its develop run; old review and merge runs appear only under the change request | #727 |
| 3. Items in progress | The state table and its migration; reading and storing the items' open state (5.1); list API with counts; Items view with "now", progress bar, run strip and filters (5.1, 5.2) | One place that shows what is being worked on and what waits for a decision | #728, #729 |
| 4. Timeline | Timeline API; item view with table and swimlanes, status, failing step, waiting gate and decision request link; "history of this item" links from the run view and item references | The timeline of 5.3, without spec marks and effects | #728, #729, #730 |
| 5. Spec versions | Read endpoint for a run's spec snapshot and the diff of two; hash link, version id and change marks in the timeline | Spec changes visible and explained per entry | new slice |
| 6. Effects and links | `changed` rows from all producer steps (pinned by a test per step type and action); effects shown per entry; optional closing-reference capability, first in the GitHub adapter (with a query of its own that also returns the repository; the helper `src/fabrikant/scripts/_pr_status_replies.py` keeps its copy until ADR 0076 stage 3 decides how it reaches the ports) | Labels, merges and closes visible; change requests opened by hand link to their issues where the host records it | new slice |
| 7. Overlay (optional) | The flow map overlay of decision 7 | Taken hand-offs on the map, for specs that declare them | new slice, only if wanted |

Phases 1 and 2 can ship in one release. Phase 3 needs phase 1; it comes first among the views because it shows
every item at a glance. Phase 4 needs phase 1. Phases 5 and 6 need phase 4 and are independent of each other. Phase 7
needs phases 1 and 6 (trigger index and `changed` rows) and is decided separately.

## Consequences

- An item's history is visible for every spec, whether its loops trigger each other or are started by hand.
- The items list gives one place for what is being worked on and what waits for a decision, without opening runs.
  It reads the items' open or closed state from the hosting layer, so the list costs host reads per repository, and it
  can show a stored state with its age.
- The view shows only what the store can prove. Runs that the index can't attribute (old manual runs outside the
  backfill mapping, hand-offs a person made outside fabrikant) are missing or appear without a link, not as a made-up
  history.
- Spec changes don't cut the history. They appear as marked entries with a link to both snapshots and their diff.
- Producer step handlers grow one responsibility: recording their effect on the work item. New built-in producers
  must do it too. Like the declared flow effects (ADR 0092), a test pins this, per step type and action.
- Manual starts need an explicit subject, through the start request or the loop's `subject` declaration. A loop
  without either contributes its runs only through what its steps created or changed.
- The code host adapter gains one optional capability (closing references). A host without it links change requests to
  issues only through the run that opened them.
- Runs gain a trigger index, a trigger repository and a snapshot hash. Retry chains (ADR 0036) and the existing
  `trigger` text are unaffected; an attempt inherits the first two.
- The run's spec snapshot becomes user-visible through a read endpoint. It follows the run's access rules and
  retention.
- Projects whose issues live on another host than their code are supported as soon as ADR 0076 stage 2 provides the
  separate issue host. The key already names the host. The cross-host `closing_reference` stays empty unless an
  adapter can normalize it.

## Alternatives considered

- **The flow map overlay as the primary view** (the first draft of this ADR). Precise, but it shows nothing between
  loops for specs without declared hand-offs, and every renumbering spec change cuts the path. It stays as the
  optional decision 7.
- **Read the item from start variables by name** (`issue_number`, `pr_number`). It works for the bundled templates,
  but the names are per-spec choices. A loop that calls it `ticket` silently drops out, and a variable that happens
  to be called `pr_number` attaches a run to the wrong item.
- **Parse branch names and titles** (`<prefix>/<number>`, `(Issue #N)`). Cheap and wrong: the patterns are
  per-project spec choices, a renamed branch breaks the link silently, and a title can name several issues.
- **Correlate runs by time and loop order.** It would draw a plausible history for every item, including wrong ones
  whenever two items move through the same loops at the same time. Plausible-but-wrong is worse than incomplete.
- **Compute the history at request time from the run records without an index.** No schema change, but the variables
  hold no host and no step effects, so it would have to guess, and it would scan every run on every request.
- **Key items by repository and number only.** Simpler, but it can't tell an issue from a change request on hosts
  with separate number spaces, nor an issue host that differs from the code host (ADR 0076).
- **Mark spec changes by comparing step names across versions.** It would say "step review changed", but a renamed
  step would read as removed and added, and a reused name would hide a real change. The loop key and the snapshot
  diff are explicit.

## Open questions

1. **Scope of #624:** timeline first, with the overlay optional? The epic's acceptance criteria describe the overlay.
2. **Primary data:** should effects and subjects be stored with the run, so that the index can be rebuilt completely,
   or is the index itself the primary record of these facts?
3. **Phase 5:** build on the interim snapshots, or wait for the version tables of ADR 0085?
4. **Other repositories:** should items in other repositories that the project's runs worked on be visible in its
   history?
5. **`subject` and deduplication:** should the `subject` declaration also replace the variable names (`issue_number`,
   `pr_number`) by which the engine allows only one active run per item (`config.DEDUPE_VARS`)?
6. **Snapshot contents:** may every viewer read the prompt files and scripts in a snapshot?
