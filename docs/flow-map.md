# Flow map

The flow map shows how issues and PRs travel between a project's loops (ADR 0092). It is derived
from the expanded spec only — nothing runs, nothing is fetched.

`GET /api/projects/<name>/flow` returns:

```json
{"nodes": [{"id": "develop", "type": "loop", "triggers": ["on_issue"]},
           {"id": "entry:develop", "type": "entry", "loop": "develop"},
           {"id": "exit:develop:merge", "type": "exit", "action": "merge", "loop": "develop"}],
 "edges": [{"from": "triage", "to": "develop", "kind": "issue", "certainty": "certain",
            "steps": ["create-issue"], "labels": ["ready"]}]}
```

| Step | Effect |
| --- | --- |
| `issue` `create` | new issue with its `labels` (`inherit_labels` only maybe) |
| `issue` `label` | the run's issue (or PR with `number: "{pr_number}"`) after adding/removing labels |
| `issue` `edit` | the item after the edit; `state: closed` is a close, `state: open` a reopen |
| `issue` `close`, `pr_merge` | exit node; only `on_pr` triggers with `states: [closed]` still see the item |
| `pr` | new PR with its `labels` |
| `human_gate` | exit node (waits for a person) |
| `alert_route` | starts the routed loops directly (possible when there are several routes) |
| plugin | whatever its `flow_effects` callable returns (`fabrikant.flowmap.FlowEffect`) |

**Certainty.** An edge is *certain* when every required trigger label is known to be on the item
and no `exclude_labels` entry can be; otherwise *possible*: `{label}` variables, `inherit_labels`,
items that came from a trigger (they may carry unknown labels) and conditional steps (`only_if`,
`skip_if_empty`). Loops with `on_issue`/`on_pr` triggers that no loop feeds for certain get an entry
node "from people or outside this project".

**Limits.** Only declared effects are visible: labels set by shell/agent steps or helper scripts
do not show up.
