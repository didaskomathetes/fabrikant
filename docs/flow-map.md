<sub>📚 [Docs](README.md) › [Use it](README.md#-use-it)</sub>

# Flow map

Decision and rationale: [ADR 0092](adr/0092-flow-map.md).

The flow map shows how work items (issues and pull requests) travel between a project's loops. It is derived from
the expanded spec, read-only, and answers "where does this issue go next?" without reading every trigger and step.

It is the third view mode of a project page (**List | Graph | Flow** in the header), with its own URL
`#/flow/<project>`. The data comes from
`GET /api/projects/<name>/flow` ([api.md](api.md)).

## What is on the map

| Node | Meaning |
|---|---|
| loop (green) | A loop of the project. A purple border and `◆ n`: memories bound to it. |
| entry (purple card) | A trigger that is not a work item: `manual`, `cron`, `on_webhook`, `on_alert`, `on_slack`, `on_file`. |
| dashed box | An `on_issue`/`on_pr` trigger that no loop of the project feeds for certain: fed by people, another project, a helper script, or by nothing. A missing hand-off shows here. |
| a person decides (orange) | Steps with `approval: true`, `human_gate`, `escalation`: the run waits for a person. |
| merged (blue) | `pr_merge`. |

A **hand-off** edge joins a step that creates, labels, closes or merges an item to a loop whose trigger accepts the
result, in the same repository. Its label says what changes: `new issue [fabrikant]`, `issue +ready −needs
approval`, `PR merged`.

- **Solid:** every label the trigger requires is known to be on the item, and none it excludes.
- **Dashed:** possible: the step adds some required labels and the item may carry the rest, the added labels (or an
  excluded label) come from a runtime variable (`{label}`), the item's state is unknown (a loop that may have
  started for an open or closed PR), or the item may carry labels from `inherit_labels`; a required label the item lacks is reachable
  only through an added `{label}` — each entry substitutes to exactly one label, so wildcards and `inherit_labels`
  together must explain every missing label the step does not add — or through `inherit_labels` / an incomplete item
  that the step concretely changes; a removed `{label}`, an unknown state or an unrelated step never makes a missing
  label present; an excluded label the item may still carry
  (inherited, or an unknown label of a reused item such as a PR opened again on the same branch) downgrades a solid
  edge here; a multi-trigger loop may carry the labels only some of its triggers require.
- **Red dashed:** an `alert_route` route (no work item, run to run).

The map knows the labels of the item a loop was started for (its trigger's `labels`) and of the items it creates,
and follows `label` steps along the loop. It does not see labels set by `shell` or `agent` steps or by packaged
helper scripts: those hand-offs are missing from the map, and their targets appear as dashed boxes.

## Using it

- **Click** a node: its upstream and downstream stay lit, the rest fades, and the panel shows what starts the loop,
  who feeds it, what it hands on to (with the step number) and its memories.
- **Click** an edge: the hand-offs it stands for.
- **steps ▸** or a double click: the loop's steps as a chain (**‹ all loops** in the toolbar goes back). Producing steps are yellow, gates orange; the loops a
  step starts are on the right, level with the step, the feeders on the left.
- **Find a loop:** the search field jumps to a loop (in the drill-down: into its steps).
- Edge labels are always shown; labels that would overlap are moved apart. Hand-offs carry moving dashes in the
  direction of travel (off when the system asks for reduced motion). **⤢** fits the map to the window.
- The view, the drilled loop and the selected node are in the URL: links work, and so does the back button.
- **edit in graph** opens the spec graph editor; the flow map itself never changes the spec.

## Memories

Active memories ([memory.md](memory.md)) attach through their bindings:

- scope `loop: <name>` → on that loop;
- scope `epic: #123` (or `owner/repo#123`) or the tag `issue:123` → on issue #123. The static map has no single
  issues, so these are listed under **◆ memories about issues**; the live view (next stage) will put them on the
  issue's path.

Only kind and title are shown; the body stays on the memory's own page.
