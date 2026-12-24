# ADR 0092: Flow map — how work items travel between a project's loops

**Status:** Accepted (2026-12-16, #562); amendment proposed 2026-12-22 by ADR 0109 (pending the maintainer's decision: §7 live traversal)
**Relates to:** ADR 0018 (`issue` step), ADR 0010 (develop pipeline, human gate), ADR 0037 (relay), ADR 0047
(templates), ADR 0059 (escalation), ADR 0069 (step plugins), ADR 0085 (specs as database versions)

## Context

A fabrikant project is a set of loops that hand work to each other through the code host: `refine` labels an issue
`ready for development`, `develop` picks issues with that label and opens a PR, `review-pr` and `approval` pick PRs by
label, an `alert_route` step starts a hotfix loop. None of these hand-offs is written down as a hand-off. Each one is
the coincidence of a producer (a step that creates or labels an issue or PR) and a consumer (an `on_issue`/`on_pr`
trigger whose label filter matches).

The spec graph in the UI (`graph.js`) is a spec **editor**: project → loops → steps, edges coloured by trigger type.
It answers "what does this loop contain", not "where does an issue go next". To follow an issue you read every
loop's triggers and steps and match labels in your head. Whether two labels are kept apart on purpose
or by mistake is just as hard to see: in the dogfooding spec `develop` labels its PRs `fabrikant-develop` and
`review-pr` waits for `fabrikant` — on purpose, so develop PRs are not reviewed twice and cannot bypass develop's
human gate (ADR 0010) — and `approval`/`escalation` are fed only by labels a helper script sets.

The super-board skill map (MIT, after tt-a1i/archify) shows that a navigable map — drill-down views kept in the URL,
a focus panel per node, labelled edges with a condition, a node finder, a highlighted path — makes such a pipeline
understandable at a glance. We want that for fabrikant, derived from the spec instead of drawn by hand.

Two questions are related but separate:

1. **Static:** how *can* work travel through this project's loops? Derivable from the spec alone.
2. **Live:** how *did* a given issue or PR travel? Needs the run store.

This ADR decides (1) and fixes the shape that (2) will extend.

## Decision

### 1. Concept: producers, consumers, work-item states

- A **work item** is an issue or a pull request of one repository. Its **state** for the map is its set of labels and
  whether it is open, closed or merged.
- A **consumer** is a loop trigger that accepts work items: `on_issue` and `on_pr` (with `labels` = all required,
  `exclude_labels` = none allowed, `states`, `repo`).
- A **producer** is a step that changes a work item's state: `issue` (`create`, `label`, `close`, and `edit` on
  `{pr_number}`), `pr` (opens a PR with `labels`), `pr_merge` (merges it). `alert_route` hands over to another loop
  directly.
- A **flow edge** goes from the loop of a producer step to the loop of a consumer when the state the step leaves
  behind satisfies the consumer's filter, in the same repository.
- Steps declare their effects; the map does not guess from names. Built-in step types declare theirs in
  `flowmap.py`; a third-party step plugin may declare effects at registration (`register_step(..., flow_effects=...)`,
  ADR 0069). A plugin without a declaration contributes no edges.

### 2. Label analysis and certainty

For each loop the map tracks the labels known on the **current** work item along its steps: the labels of the
loop's own `on_issue`/`on_pr` trigger (the item had them to start the loop), plus labels added, minus labels removed,
step by step. A newly created item starts with exactly the labels of its `create` step.

An edge is

- **certain** when every required label of the consumer is known on the item, none of its excluded labels is, the
  repository is the same and the item state (open/closed/merged) is accepted;
- **possible** when the step adds at least one required label but the others are unknown (the item may carry them
  from elsewhere), or when the labels contain an unresolved runtime variable (`{label}`) — in the added **or the
  removed** list (the handler substitutes both, so a removed `{label}` may take a required label away), or when the
  item's state is unknown (a loop that may have started for an open or closed PR: the item may be open or closed,
  so a consumer for either state may fire but never for certain), or when an excluded label may still be present
  (inherited via `inherit_labels`, or an unknown label of an item this loop did not create), or when a multi-trigger
  loop may have started for a trigger whose required labels the item does not surely carry. A required label that
  is missing is reachable only when an added `{label}` may be it — and each added `{label}` entry substitutes to
  exactly one label, so the missing labels the wildcards and `inherit_labels` cannot between them explain block
  the edge — or when the item may still carry it (`inherit_labels`, an incomplete item) **and** the step
  concretely changes something. A removed `{label}`, an unknown state or an unrelated step never makes a missing
  label present, and an unrelated step must not re-emit an inherited label.

A label step does not change the item's state: the hand-off leaves it in the state an earlier step put it in, so a
label after a close feeds closed-state consumers, not open ones. A carried state is not a change of the step itself:
an edge needs the step to change something the consumer filters on — a new item, a required label added, an excluded
label taken away, or a state the step visibly changes. A state step (close, merge, reopen, an `edit` with a state)
changes the state only when the item is not already in that state family — closing a closed item, merging an
already merged PR or reopening an already open one is not a visible change and starts nothing; an item whose state
the loop never saw (one it did not start or create) is tracked as state-unknown, so its state steps are changes.
Labels excluded by every trigger of a kind are known-absent on the item the loop started for.

An edge is never drawn when an excluded label is known to be present or the repository differs.

### 3. Entries, exits and what the map cannot see

- **Entries:** `manual`, `cron`, `on_webhook`, `on_alert`, `on_slack` and `on_file` triggers appear as entry nodes. A
  consumer that no certain producer feeds gets an entry node "issue/PR with labels … — from people or outside this
  project": it is fed by hand, by another project, or not at all. That is the place where a broken hand-off shows.
- **Exits:** `pr_merge` ends in "merged"; `approval: true`, `human_gate` and `escalation` steps end in a **human**
  node (the run waits for a person, it does not hand off to a loop).
- **Invisible:** effects of `shell` and `agent` steps and of packaged helpers (e.g. a helper that sets
  `needs human`) are not declared and not shown. The legend says so; the map shows what the spec declares, not what a
  script might do.

### 4. Where it is computed

- A pure module `flowmap.py` builds the map from the **expanded** spec (templates inlined, generated relay loops
  included, ADR 0047/0037) into typed dataclasses (`FlowMap`, `FlowNode`, `FlowEdge`). No I/O, no code host calls.
- `GET /api/projects/{name}/flow` returns it as JSON for the active spec version (ADR 0085), read-only, same
  authorisation as reading the spec.
- The same JSON is what an agent or a test reads; a CLI/MCP surface can follow without a second implementation.

### 5. UI: a read-only flow view

- A third view mode next to the loop list and the spec graph: **Flow**. Same vendored Cytoscape, no new dependency.
- Layout top-down in the main view (Cytoscape `breadthfirst`, directed): entries above, loops in the middle, exits
  below; the drill-down into a loop lays its steps out as one vertical chain with feeders to the left and targets to
  the right (preset positions). Certain edges solid, possible edges dashed; edge label = the state
  that carries the hand-off (e.g. `issue +ready for development`, `PR merged`).
- Interaction taken over from the super-board map, adapted to Cytoscape:
  - **Focus panel** on click: what the loop does (description), what starts it, what it hands on, who feeds it,
    and the producing steps, each with its index in the loop;
  - **Path highlight**: selecting a node highlights everything upstream and downstream, dims the rest;
  - **Drill-down** into a loop: its steps as a chain, producer steps marked with what they hand on;
  - **Finder**: type to jump to a loop;
  - **URL state**: the view, the drilled loop and the selected node are kept in the URL hash, so a map position can
    be linked and the back button works.
- Editing stays in the spec graph; the flow view links to it ("edit this loop").

### 6. Memories on the map

Project memories (ADR 0079) attach to what they are about, through the bindings they already have. No new field.

- A memory **bound** to a loop (scope `{type: loop, value: <loop>}`) attaches to that loop's node: a badge with the
  count, the memories listed in the focus panel (kind, title, link to the memory).
- A memory **bound** to an issue (scope `{type: epic, value: "#123"}` or `owner/repo#123`) or **tagged** with an
  issue reference attaches to that issue. Tags cannot hold `#` (ADR 0079), so the tag form is `issue:123` (the
  project's repository). The static map has no individual issues, so these appear in the
  live view (decision 7). The static map lists them under the project ("memories about issues") with the issue number.
  A scope is a binding and a tag is a mention, so the panel shows which one applies.
- Only active memories are shown, and only their kind, title and id; the body stays behind the memory's own page.
  Memories are readable by every signed-in user (ADR 0079), as the spec is, so the flow endpoint needs no extra
  check. Once sealing (ADR 0089) is implemented, a sealed memory shows its placeholder title.
- Memories are read from the memory store at request time, not computed into the spec analysis: `flowmap.py` stays
  pure, and the endpoint attaches them.

### 7. Live traversal (next stage, outline only)

The live view overlays one work item's history on the same map: runs started for it (`issue_number`/`pr_number`),
the issues a run created (`created_issues`, #509), gates hit, where it stopped, and the memories bound to or tagged
with that issue (decision 6). It reuses node and edge ids of the static map, which is why edges are keyed by producer
step and consumer trigger rather than by position. It gets its own ADR once the run store's per-item index is
settled.

[ADR 0109](0109-flow-map-live-traversal.md) (Proposed) would settle it: the primary view becomes a per-item timeline of
runs with their spec versions; the overlay on this map stays optional. It would also settle what counts as an item's
history, how a PR is joined to its issue, what runs and producer steps record for the index, and retention.

## Consequences

- Hand-offs become visible and checkable; a missing hand-off shows as an unexpected entry node. A later `fabrikant
  validate` warning ("no loop of this project feeds trigger X") can use the same analysis.
- Step types carry one more piece of metadata (their flow effects); new built-in producers must declare theirs, or
  they are missing from the map. A test pins the declared set against `config.STEP_TYPES`.
- The map is only as good as the declarations: side effects of shell, agent and helper steps stay invisible, and the
  UI says so instead of guessing.
- Cross-project hand-offs (two projects on the same repository) are out of scope for now; they appear as "from
  outside this project" entries.

## Alternatives considered

- **Extend the spec graph editor.** Mixing editing and flow analysis in one view overloads both; the editor works on a
  raw draft, the flow map needs the expanded spec.
- **Vendor the super-board/archify renderer.** About 470 KB of standalone page with its own data format and theme;
  it would not share i18n, auth or styles with the UI. We take over the interaction patterns, not the code.
- **Infer effects from shell commands (`gh issue edit --add-label …`).** Brittle and incomplete; a declared,
  incomplete map is more useful than a guessed one that looks complete.
