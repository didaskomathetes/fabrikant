# ADR 0092: Flow map — how issues and PRs travel between a project's loops

Status: Proposed (2026-12-15; stage 1: analysis and API)

## Context

Loops hand work to each other through issues and PRs: one loop creates or labels an item, another
loop's `on_issue`/`on_pr` trigger picks it up. These hand-offs are implicit in the spec; a typo in a
label or an `exclude_labels` entry silently breaks a pipeline, and nobody sees which triggers are
only ever fed by people.

## Decision

1. **Producers.** A pure analysis (`fabrikant.flowmap`, no I/O) of the *expanded* spec derives the
   effects of steps on issues/PRs: `issue` (`create`, `label`, `edit` incl. state changes, `close`),
   `pr` (create), `pr_merge` (merge), `human_gate` (gate), `alert_route` (starts loops directly).
   Plugins declare theirs with `register_step(..., flow_effects=callable)`.
2. **Consumers and certainty.** Effects are matched against `on_issue`/`on_pr` triggers (`labels`,
   `exclude_labels`, `states`). Labels are tracked per loop along its steps. A hand-off is *certain*
   only if every required label is known and no excluded label can be on the item; it is *possible*
   when a required or excluded label is only maybe there (`{label}` variables, `inherit_labels`,
   items from a trigger with unknown further labels) or the step is conditional.
3. **Entries and exits.** Loops with issue/PR triggers that no loop feeds for certain get an entry
   node ("from people or outside this project"); closes, merges and gates end in exit nodes.
4. **API.** `GET /api/projects/<name>/flow` (viewer) returns nodes and edges as JSON.
5. **Limits.** Only declared effects are visible; labels set by shell/agent steps or helper scripts
   are not.

## Consequences

- Broken or person-only hand-offs become visible without running anything.
- The map can under-report (undeclared effects) but never claims a certain hand-off that an
  uncertain label could block.
- Later stages: the UI view (`#/flow/<project>`), memories on loops/issues, a live view.
