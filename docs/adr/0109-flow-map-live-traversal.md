# ADR 0109: Flow map live traversal — one work item's history on the static map

- Status: Proposed (pending the maintainer's decision)
- Date: 2026-12-22
- Issue: #726 (slice 1 of #624)
- Builds on: ADR 0092 (flow map), ADR 0036 (trigger keys), ADR 0076 (code host and issue host ports), ADR 0079
  (project memory), ADR 0085 (spec versions)
- Amends: ADR 0092 §7 (the outline of live traversal is settled here)

## Context

The flow map (ADR 0092, #562) shows how work items *can* travel between a project's loops, derived from the spec.
The live view is meant to show how one issue or change request *did* travel: which loops ran for it, in which order,
which runs it spawned, where it waits or stopped. ADR 0092 §7 outlined this and deferred it until the run store's
per-item index was settled.

Terms follow ADR 0076. A **change request** is what a code host calls a pull request or a merge request; it lives on
the project's **code host** (`CodeHost` port). An **issue** lives on the project's **issue host** (`IssueHost` port),
which may be a different host and a different repository than the code. The spec vocabulary keeps its existing names
(`on_pr`, the `pr` and `pr_merge` step types, the `pr_number` variable); they mean a change request on any code host.

What the run store records today is not enough to draw a path without guessing:

- A run names its subject only indirectly. `trigger_key` (ADR 0036) names the item for triggered runs. Runs started
  by hand or through the CLI carry it only as a start variable (`issue_number`, `pr_number`), without the host or the
  repository.
- The `trigger` text names the kind and number but not *which* trigger of a loop fired. Multi-trigger loops exist,
  and the map's hand-off edges end at a trigger (`<loop>#<step>-><loop>@<trigger>`).
- Producer steps don't record which work item they changed. The `pr` step sets `pr_number` in the run context, and
  issue-creating steps append to `created_issues` (#509). A step that labels or closes an item leaves no structured
  trace of its target.
- Nothing links a change request to its issue except the run that opened it, which was started for the issue. Branch
  names and titles look like links, but they are naming conventions that a project's spec chooses.

## Decision

### 1. A work item and its key

A work item is identified by **(port, host, repository, kind, number)**:

- `kind` is `issue` or `change_request`. It is always explicit, even on hosts where issues and change requests share
  one number space (ADR 0076 decision 1: no caller passes one where the other is meant).
- `port`, `host` and `repository` say where the item lives. An issue is keyed by the project's issue host and its
  repository or tracker. A change request is keyed by the project's code host and the code repository. The two may
  differ (ADR 0076 decision 1, `issues:` in the spec).
- A run's hosts and repositories come from its `trigger_key` or, for runs without one, from the hosting the spec
  configured at the version the run ran with (`spec_hash`, ADR 0085). They never come from the current spec.

The key is normalized by the hosting layer. The core never builds or parses a host URL to obtain it (ADR 0076
decision 2).

### 2. What counts as an item's history

An item's history is the set of runs that have at least one **index row** for it, plus what hangs off those runs.
The index rows, each with the run id and the step index where it applies:

| Role | Meaning | Recorded by |
|---|---|---|
| `subject` | the run was started for this item | the engine at run start, from `trigger_key` or the start variables |
| `created` | a step of the run created the item | the steps that fill `created_issues`, and the `pr` step for the change request it opens |
| `changed` | a producer step changed the item's state (labels, open/closed/merged) | the producer steps ADR 0092 §1 lists (`issue` label/close/edit, `pr`, `pr_merge`), and plugins that declare flow effects |

What hangs off those runs: their steps (status, verdict, timing), their gates and decision requests (by `run_id`),
and the memories bound to or tagged with the item (ADR 0092 §6).

For an **issue**, the history also contains the history of every change request **linked** to it (decision 3), so
the path continues from the develop run into the review, reply and merge runs of its change request.

Nothing else counts. A run that only mentions the item in a note, a prompt or its output is not part of its history.

### 3. How a change request is joined to its issue

A change request is linked to an issue only through **structured data**, each link recorded with its source:

- `opening_run`: the change request was opened (`created`) by a run whose `subject` is the issue.
- `closing_reference`: the issues the code host itself records as closed by the change request, through an optional
  `CodeHost` capability that returns normalized issue keys. Adapters implement it from their host's structured field.
  For example, the GitHub adapter would read the pull request's closing issue references and the GitLab adapter the
  issues a merge request closes. It's read when an indexed run touches the change request. An adapter without the
  capability, or a reference to an issue on another issue host that the adapter can't normalize, contributes no
  link. ADR 0076 decision 3 applies: the capability is checked early and its absence is declared, not faked.

Branch names, titles and descriptions are never parsed for issue numbers, not even for closing keywords. Where a
host interprets such keywords itself, fabrikant takes its structured result through the adapter, or nothing. Each
link is shown with its source, so an operator sees why two items are joined.

### 4. The run records what the index needs

So the overlay never has to guess:

- A run records **which trigger started it**: the index of the trigger in its loop, next to the existing `trigger`
  text. Runs started by hand, through the CLI or MCP, have no trigger index; they enter the path as manual starts.
- Producer steps write their `created` / `changed` index rows when they act, with the step index and the effect
  (labels added and removed, the state set), keyed by the item's normalized key.
- A **backfill** builds rows for existing runs only from what the run record already holds: `trigger_key`, the start
  variables, `created_issues`, a `pr_number` set by the run's `pr` step. Old runs get no `changed` rows and no trigger
  index. Their runs appear on the nodes, but they mark no edges (decision 5). Where an old run's hosts can't be
  resolved from its spec version, the backfill skips it rather than assuming the current hosting.

### 5. The overlay matches on the static map's ids

The overlay is drawn on the map of the **active** spec version and matches only on its node and edge ids, never on
positions, labels or names:

- **Nodes:** a run is placed on the node of its loop (the loop's name is the spec key, an explicit id). A run of a
  loop that no longer exists in the active spec is listed under "not on the current map" with its loop name.
- **Edges:** a hand-off edge `<A>#<s>-><B>@<t>` is **taken** for the item when all of these hold:
  - a run of `A` has a `created` or `changed` row for the item (or for a change request linked to it) at step `s`;
  - a later run of `B` has the item as its `subject` and was started by trigger `t`;
  - the edge id exists in the map of the spec version the run of `A` ran with, and step `s` of `A` and trigger `t` of
    `B` are unchanged between that version and the active one.

  If the spec changed in between, the hand-off is listed as "taken under an earlier spec version" and is not
  highlighted.
- **Entries:** a run with a manual start, or with a trigger the map treats as an entry, marks that entry edge.
- **Where it stands:** the latest run per node shows its status. A run that is waiting marks its gate with the
  decision request, a failed run marks the failing step, and an item with no run after its last hand-off shows where
  it stopped.

An edge that matches none of these rules is not highlighted. Correlating by time alone (A ended, B started) is not
enough.

### 6. Storage, access and retention

- The index lives in the run store: one table for item rows and one for change-request-to-issue links, both keyed by
  the normalized item key of decision 1, with no host-specific columns. Every row references its run, so deleting a
  run deletes its rows. It must work on SQLite and PostgreSQL. The migration and the backfill are slice 2 (#727).
- The index is **derived data**. It has no retention policy of its own: it follows the run retention that #493
  settles, and it can be rebuilt from the run records at any time (the same code as the backfill). History older
  than the retained runs is simply gone.
- Reading an item's overlay needs the same role as reading the project's runs. Only items of the project's own code
  repository and issue host are served. A key on any other host or repository returns nothing, not someone else's
  history.

### 7. Shape of the API and UI (fixed here, built in slices 3–5)

- The API returns the static map unchanged plus an overlay keyed by node id and edge id (#728). The item is named by
  its kind and number within the project, so callers never send a host or URL. The map's JSON doesn't change, so the
  static view and the live view share one rendering.
- The UI adds an item picker to the flow view, highlights the taken path in order, and links each run to its run view
  and each waiting gate to its decision request (#729). Links to the item itself come from the hosting layer
  (`issue_url`, the change request URL), never from a URL pattern in the UI. The run view and the issue and change
  request references get "show in flow map" links (#730). User-visible texts go through `t()` with English and German
  keys, and the UI uses the host-neutral words "issue" and "change request" where it doesn't show the host's own term.

## Consequences

- The live view shows only what the store can prove. Hand-offs that ran before this index, or that happened outside
  fabrikant (a person labelling an issue), show up as runs on a node without a highlighted edge, not as a made-up path.
- Producer step handlers grow one responsibility: recording their effect on the work item. New built-in producers
  must do it too. Like the declared flow effects (ADR 0092), a test pins this against the step types.
- `CodeHost` gains one optional capability (closing references). A host without it links change requests to issues
  only through the run that opened them.
- Runs gain a trigger index. Retry chains (ADR 0036) and the existing `trigger` text are unaffected.
- A spec change that renumbers steps or triggers cuts the highlighted path at the change. The history isn't lost: it
  moves to "taken under an earlier spec version". That is deliberate: matching across versions by step names would
  be the naming convention this ADR rules out.
- Change-request-to-issue links depend on fabrikant having opened the change request, or on the code host's
  structured closing references. A change request a person opened by hand without either stays unlinked. The view
  shows it as its own item.
- Projects whose issues live on another host than their code are supported from the start, because the key names the
  host. The cross-host `closing_reference` stays empty unless an adapter can normalize it.

## Alternatives considered

- **Parse branch names and titles** (`<prefix>/<number>`, `(Issue #N)`). Cheap and wrong: the patterns are
  per-project spec choices, a renamed branch breaks the link silently, and a title can name several issues.
- **Correlate runs by time and loop order.** It would draw a plausible path for every item, including wrong ones
  whenever two items move through the same loops at the same time. Plausible-but-wrong is worse than incomplete.
- **Compute the history at request time from the run records without an index.** No schema change, but the variables
  hold no host and no step effects, so it would have to guess, and it would scan every run on every request.
- **Key items by repository and number only.** Simpler, but it can't tell an issue from a change request on hosts
  with separate number spaces, nor an issue host that differs from the code host (ADR 0076).
- **Match edges by loop and step name across spec versions.** It keeps old paths highlighted after a renumbering, at
  the cost of the explicit-id rule; a renamed step would silently re-attach history to a different step.
