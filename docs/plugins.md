<sub>📚 [Docs](README.md) › [Contribute](README.md#-contribute)</sub>

# Installing fabrikant and writing step plugins

See [ADR 0069](adr/0069-distribution-and-plugin-contract.md) for the design.

## Install

```bash
pip install fabrikant            # or: docker run -v fabrikant-data:/data -p 8321:8321 ghcr.io/didaskomathetes/fabrikant
mkdir my-factory && cd my-factory
fabrikant init                   # projects/hello.fabrikant.yaml, fabrikant.env, plugins/ skeleton
fabrikant validate projects/hello.fabrikant.yaml
fabrikant serve                  # UI on http://127.0.0.1:8321
```

The directory containing `fabrikant.env` is the fabrikant *home* (runs, state, session log) whenever you start
fabrikant from it; elsewhere set `FABRIKANT_HOME`. Without either, an installed fabrikant uses
`~/.local/share/fabrikant`. Specs: `<home>/projects/*.fabrikant.yaml` (plus `FABRIKANT_PROJECTS_PATH`).

## Custom steps

A step plugin is a function plus an entry point in a normal Python package:

```python
# my_steps.py
from fabrikant.sdk import ok, failed, FailureKind


def greet(ctx, step, emit):
    emit("greeting")
    return ok(f"hello {step.get('who', 'world')}")
```

```toml
# pyproject.toml of the plugin package
[project.entry-points."fabrikant.steps"]
greet = "my_steps:greet"
```

After `pip install` of the package (same environment as fabrikant), `type: greet` is valid in every spec.
`fabrikant.sdk` is the only stable API: `register_step`, `StepPlugin` (entry-point target for steps with a JSON
schema or `needs_worktree`), `IntentFn`, `ok`, `failed`, `FailureKind`, `substitute`. Plugins cannot override built-in
step types, and a plugin that fails to import is logged and skipped.

Pass `intent=` to `register_step` (or set it on the `StepPlugin` entry-point target) to supply the step's
approval-card "what" line: a callable `IntentFn` — `(step, run_ctx) -> str`, with `run_ctx` the run context
(`None` when unknown) whose `{variables}` are resolved in the returned text. Without it, a plugin step
shows a generic default (`Step type: <type>`) on the approval card:

```python
from fabrikant.sdk import register_step

register_step(
    "greet",
    greet,
    intent=lambda step, run_ctx=None: f"Greet {step.get('who', 'world')}",
)
```

A non-callable `intent` is rejected at registration with `StepRegistryError`, like a non-callable handler.

A step that creates, labels, closes or merges issues or pull requests can tell the [flow map](flow-map.md) so
(ADR 0092): pass `flow_effects=` to `register_step`, a function `(step) -> [Effect]`. Without it the step adds no
edges to the map. `Effect`, `EffectOp` and `ItemKind` live in `fabrikant.flowmap`; they are not part of
`fabrikant.sdk` yet, so they carry no semantic versioning promise.

```python
from fabrikant.flowmap import Effect, EffectOp, ItemKind

register_step(
    "jira_sync",
    jira_sync,
    flow_effects=lambda step: [Effect(EffectOp.CREATE, ItemKind.ISSUE, "issue_number", ("synced",))],
)
```

## Custom hosting providers

A package adds a code host by subclassing `fabrikant.hosting.BaseProvider` and exposing a factory
`(repo, spec, role) -> Provider` ([ADR 0063](adr/0063-hosting-provider-registry.md)):

```toml
[project.entry-points."fabrikant.hosting_provider"]
codeberg = "fabrikant_codeberg:factory"
```

Subclassing is required: a provider that only has the same methods still works through a compatibility wrapper,
logs a deprecation warning and will be rejected by a later release.

`on_pr` skips a provider silently while its `has_credentials()` is false (retry chains treat it as a transient
failure and wait), so an unset token looks like "no pull requests".

Select it with `hosting: codeberg` in the spec. Set these `PullRequest` fields; both are optional to construct:

| Field | If unset |
|---|---|
| `from_fork` | `on_pr` and retries skip the pull request unless the trigger sets `forks: true` |
| `updated_at` | only new commits count as a change, not comments, labels or edits |

`on_pr` also needs `list_prs`, which `BaseProvider` leaves unsupported. Without `updated_at`, `reconcile: updated`
behaves like `reconcile: head`, and removing an `exclude_labels` label does not restart a pull request that already
ran. `reconcile: true` runs once per pull request, new commits or not.

These classes are not part of `fabrikant.sdk` yet, so they carry no semantic versioning promise.

## Docker

The image runs `fabrikant serve` with `FABRIKANT_HOME=/data`. It contains the extras `k8s` (Kubernetes sandbox
runtime) and `postgres` (PostgreSQL driver for `FABRIKANT_DB_URL`), so it can run as a server on Kubernetes (ADR
0075); `oidc` is not included. Add plugins by extending it:

```dockerfile
FROM ghcr.io/didaskomathetes/fabrikant:latest
RUN pip install my-fabrikant-steps
```
