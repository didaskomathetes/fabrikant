<sub>📚 [Docs](README.md) › [Write loops](README.md#-write-loops)</sub>

# Template Library

Curated, documented loop templates for fabrikant (ADR 0067). A template
is an [ADR 0047](adr/0047-spec-sources-vars-templates.md) file in
`src/fabrikant/templates/` (`params:` + `loop:`) that a spec can instantiate with
`use:`/`with:`.

**Resolution order** (first hit wins): the user dir (`FABRIKANT_DATA/templates`)
overrides the bundled dir (the package's `templates/` folder) — same order as the
engine.

**Discover & scaffold:**

```bash
fabrikant template list                # all templates + required parameters
fabrikant template create <name>       # scaffold <name>.fabrikant.yaml into the projects dir
fabrikant template create hotfix --project myapi --out ~/specs --force
```

`template create` writes a spec with one loop instance of the template; required
parameters (`null` defaults) come out as `param: null  # TODO`. Fill them in,
then `fabrikant validate`.

## The templates

| Template | Use case | Merges automatically? |
|---|---|---|
| `develop` | issue → PR → cross-model review → merge (dual identity, ADR 0010) | yes (after `human_gate` for critical changes) |
| `review-pr` | cross-model review of labeled PRs (ADR 0003) | n/a (no merge step) |
| `docs` | documentation issues → PR | **no** (no merge step; PR creation needs approval) |
| `hotfix` | fast fix onto a release branch | yes (after a `human_gate` that always pauses; `gate_always: false`: only for critical changes) |
| `dogfood` | minimal self-hosting loop (ADR 0001 on-ramp) | **no** (no merge step; PR creation needs approval) |
| `escalation` | `needs human` items → a `human_input` request the run waits on (ADR 0059, ADR 0078 stage 2) | n/a |
| `bugfix-hitm` | bug issue → agreed failing test → root cause → fix → checks → cross-model review → PR, three engineer gates: test, root cause, push (human in the middle) | **no** (no merge step; the engineer approves test, root cause and push) |

`review-pr` ends with a deterministic escalation check on the host: it runs the packaged
`{fabrikant_scripts}/pr-status.py` as the reviewer identity (`github_identity: reviewer`), the account that posted
the review. On GitHub that requires the reviewer app token (`GITHUB_REVIEWER_TOKEN`) and an authenticated `gh` on
`PATH` (the server Docker image ships `gh`); on GitLab it uses the reviewer project access token (the spec needs
`hosting: gitlab`; `python3` must be the Python fabrikant is installed in, as in the Docker image). It reads the
verdicts from merge request notes with the review marker, written by the reviewer's account. The step is
non-gating, so look for it in the run log if PRs are never escalated. Roles and tokens:
[GitLab](configuration.md#gitlab).

The review itself is a `pr_review` step with `max_rounds: 0` (review-only, ADR 0071 s.2): the agent holds no host
token — the engine collects the verdict and posts the review with the reviewer identity (head binding, verdict
marker stamped with the run id, own PRs → `COMMENT`, inline findings). The run stamp (ADR 0094, proposed) means a second
review loop on the same PR/SHA posts its own review instead of being satisfied by the first loop's. A posted `changes_requested` is a successful run; a review that
could not be posted is a failure. A custom `prompt_file` replaces the built-in review template and must contain
the `{target}` placeholder (the engine fills it with the PR diff) and the JSON verdict contract the engine parses. The agent has no token, so it cannot load the linked issue or the quality report; the review does not check acceptance criteria until the engine passes them in.

The posted review text comes from an agent that read the PR — it is sanitized before posting: `@login` and
`@org/team` are neutralized with a zero-width space (the host does not notify), markdown images lose their `!`
and raw HTML `<img>` is shown as code (no images are rendered); `#123` references and bare links are left as they
are. The `allowed_mentions` parameter of
the `pr_review` step lists logins whose mentions still notify; the PR author is always allowed.

`bugfix-hitm` asks the engineer three times (agree the failing test, approve the root cause, approve the push
after the review); the checks in between fail the run instead of asking. Agents must not commit: the run records
the commit after `prepare` and the pinned test commit, diffs against them and fails if HEAD moved. Both are refs
in the run worktree's repository, which an agent running on the host (not sandboxed) could re-point; pins in the
run record are #211. Things to know before you turn it on:

- A rejected or failed run is not restarted automatically. `reconcile` only starts runs for issues the loop has
  never had a run for; start a new run on the issue by hand (a rejection note reaches it).
- `fails_for_right_reason` (the judge's verdict on the failing test) is shown at gate 1 but does not block: a
  `no` or `unclear` still reaches the engineer, who decides.
- `max_per_poll: 1` starts one new run per poll, not one run at a time. Runs waiting at a gate do not hold the
  trigger back, so with a backlog of bug issues waiting runs pile up at gate 1.
- Files ignored by `.gitignore` stay invisible to the scope check and the snapshot (`git add` skips them): an
  ignored production file can influence the intent test run without appearing in any check, and an ignored test
  file under the test pathspec is shown at gate 1 (`show-test` lists ignored files after its emptiness guard)
  but is never committed. Same at the fix stage: an ignored helper the fix imports passes the in-worktree
  `check`, and `show-fix` lists it (informational, bytecode filtered) so gate 3 sees it — but it never reaches
  the shipped commit, so the PR can still be broken on a fresh checkout. Do not put code the fix depends on in
  ignored paths. Both stages' ignored listings show path *names* only, never file contents: the check stage
  leaves ignored tool caches (ruff/pytest/coverage) and generated trees (`.tox`, `htmlcov`,
  `.mypy_cache`) behind, and the intent stage runs the test command before `show-test`, so diffing their
  contents would flood `intent.diff`/`fix.diff` with generated files.
- Narrowing `commit_add` ships a subset of what gate 3 approved: `show-fix` and the review judge the whole-tree
  diff against the pin, while the ship commit stages only the `commit_add` paths. A narrowed ship can leave a PR
  that is broken on a fresh checkout (a file the fix touched outside the narrowed paths never ships). Keep the
  default (`:/`, the repo root) unless you know exactly which paths the fix touched.
- The host shell steps run git plumbing on the agent-controlled worktree: `.gitattributes` clean/filter and
  diff drivers and the repository's git config can fire on `git add`/`git status`/`git diff`, and every host
  step writes through the agent-writable `.fabrikant-notes` path. Every step that writes through the notes
  path rejects a symlinked `.fabrikant-notes` (re-checked, not only at intent-scope) and the test log is
  truncated as a fresh file; the residual driver risk stays on the host.

On GitLab, `develop`, `review-pr` and `escalation` work; set `skip_blocked: false` for `develop` there. Details and
the GitHub-only features: [GitLab](configuration.md#gitlab).

Every template is covered by `tests/test_templates.py`, which expands it with
sample parameters and validates the result against the spec schema.

## Default retry policy

Bundled templates carry a default run retry policy (ADR 0036, amendment 2026-12-24). A loop that uses a
bundled template with `use:` gets it when the project sets `template_retry: true`. While the setting is missing,
nothing is retried and `fabrikant validate` and the server log name the affected loops; from 0.6.0 the default is
`true`. The policies:

| Template | `max` | `backoff` | `on` | `max_wait` |
|---|---|---|---|---|
| `develop`, `hotfix` | 3 | `[5m, 30m, 2h]` | `interrupted`, `transient` | `24h` |
| `docs`, `dogfood` | 1 | `[5m]` | `interrupted`, `transient` | `24h` |
| `review-pr`, `bugfix-hitm`, `escalation` | none | — | — | — |

The default is a template field (`default_retry:`), not a loop `retry:` block. Precedence is the loop's own
`retry:` block, then the project `retry:` block, then the template default — exactly one block applies as a
whole, and a present block counts even with `max: 0`. A loop with any cron trigger gets no template default
(neither do its issue/PR triggers); set `retry:` on the loop to retry it. Loops copied from a template, user
templates shadowing a bundled name, and loops with `insert:` or `steps:` get no default either.

To switch it off for the project, set `template_retry: false`; for one loop, set `retry: {max: 0}` on it.
Before every attempt the trigger is checked again: changed label conditions dismiss the chain, and an issue with
unresolved blockers waits (under `skip_blocked: true`) without consuming budget.

## Parameters

For repositories that require [Conventional Commits](https://www.conventionalcommits.org/), set `title_prefix`
of `develop` or `hotfix` to `"{issue_commit_type}"`. Each issue run then takes the type from the issue's labels:
`enhancement` gives `feat`, `bug` or `hotfix` gives `fix`, `documentation` gives `docs`, anything else `chore`. With
several of these labels, `feat` wins over `fix`, and `fix` over `docs`. Mark a breaking change by editing the title before the merge.
Dotted slice references in an issue title (`#165.6 …`) are rendered without `#` (`165.6 …`) in generated PR titles and commit
subjects so a closing-keyword prefix such as `fix:` cannot close the parent issue `#165` when the slice merges.

Generated from the `params:` block of each bundled template; the comment next to a parameter is its description.

<!-- [[[cog gen.template_parameters() ]]] -->

### `bugfix-hitm`

| Parameter | Default | Meaning |
|---|---|---|
| `repo` | **required** | owner/name — issue and pull request |
| `test_pathspec` | **required** | git pathspec (a directory or file, e.g. tests) the intent stage may write; also what the intent commit stages |
| `lint_cmd` | **required** | lint command (check stage) |
| `test_cmd` | **required** | test command; must fail after the intent stage and pass after the fix |
| `intent_fail_rc` | `"1"` | exit codes of test_cmd that count as "the bug is reproduced" (a red test); 126/127 always win. |
| `builder_model` | **required** | model of the intent, root-cause and fix agents (ADR 0022) |
| `builder_variant` | `""` | opencode: model variant (reasoning effort); empty = model default |
| `builder_backend` | `"claude_code"` | agent backend of the intent, root-cause and fix agents |
| `reviewer_model` | **required** | cross-model reviewer: ≠ builder (ADR 0001) |
| `reviewer_backend` | `"copilot"` | agent backend of the reviewer |
| `base` | `"main"` | base branch of the pull request |
| `branch_prefix` | `"fabrikant/bugfix"` | work branch is <prefix>/<issue number> |
| `title_prefix` | `"fix"` | starts the PR title and commit subject; "{issue_commit_type}" follows the issue label |
| `issue_label` | `"bug"` | issues with this label are picked up |
| `pr_label` | `"fabrikant-bugfix"` | label of the pull requests this loop opens |
| `commit_add` | `[":/"]` | what the fix commit stages; narrowing it ships a subset of what gate 3 approved. |
| `builder_context` | `[]` | extra_context of the agent steps (e.g. AGENTS.md) |
| `review_context` | `[]` | extra_context of the review step |
| `builder_timeout` | `3600` | timeout of each agent step, in seconds |
| `intent_timeout` | `900` | timeout of the intent test run (intent-fails), in seconds |
| `test_timeout` | `900` | timeout of the full test suite in the check stage, in seconds |
| `lint_timeout` | `300` | timeout of the lint run in the check stage, in seconds |
| `review_timeout` | `1800` | timeout of the cross-model review step, in seconds |
| `poll` | `60` | seconds between two polls of the trigger |
| `skip_blocked` | `true` | skip issues with unresolved "blocked by" dependencies (ADR 0031); false on GitLab |
| `priority_labels` | `["p0", "p1", "p2", "p3"]` | pick order by label, first is most urgent (ADR 0021) |
| `human_label` | `"needs human"` | do not (re)pick up escalated issues (ADR 0059) |

### `develop`

| Parameter | Default | Meaning |
|---|---|---|
| `repo` | **required** | owner/name — issues, PR, review, merge |
| `prompt_file` | **required** | builder prompt (relative to the spec, falls back to FABRIKANT_HOME) |
| `autofix_cmd` | `"true"` | command that fixes what a linter or generator can fix, run before the lint step and every fix push; "true" = no-op |
| `lint_cmd` | **required** | lint command; also run before every fix push |
| `test_cmd` | **required** | test command; also run before every fix push |
| `builder_model` | **required** | builder model = configuration (ADR 0022) |
| `builder_variant` | `""` | opencode: model variant (reasoning effort, e.g. medium); empty = model default |
| `reviewer_model` | **required** | cross-model reviewer: ≠ builder (ADR 0001) |
| `builder_backend` | `"claude_code"` | agent backend that writes the change |
| `reviewer_backend` | `"copilot"` | agent backend of the reviewer |
| `gate_provider` | `"copilot"` | pinned: a UI toggle must not switch the merge gate |
| `gate_timeout` | `180` | timeout of the human_gate LLM criticality check, in seconds |
| `base` | `"main"` | base branch of the pull request |
| `branch_prefix` | `"fabrikant/auto"` | work branch is <prefix>/<issue number> |
| `title_prefix` | `"fabrikant"` | starts the PR title and commit subject; "{issue_commit_type}" follows the issue label |
| `issue_label` | `"ready for development"` | issues with this label are picked up |
| `pr_label` | `"fabrikant-develop"` | develop PRs; review-pr/pr-reply filter on `fabrikant` (manual/refactor PRs) — deliberately separate, otherwise double review + human-gate bypass |
| `adr_paths` | `["docs/adr"]` | repo-relative (monorepo: subdirectory prefix) |
| `commit_add` | `[":/"]` | repo root — workdir can be a subpath |
| `review_rounds` | `2` | fix rounds after the reviewer requests changes |
| `escalate_on_fix_failure` | `false` | opt-in: a red check after a fix round posts an escalation comment and label on the PR; needs an `escalation` loop for these PRs |
| `breaking_mismatch` | `"host"` | a commit marks a breaking change, the PR text does not: host = merge, the host writes the squash text; pr = merge with the PR text; ask = a person decides; commits = mark the merge; fail. `ask` becomes the default in 0.6.0 |
| `fix_timeout` | `1800` | timeout per fix round of the PR review (builder session), s |
| `builder_timeout` | `3600` | timeout of the builder agent step, in seconds |
| `test_timeout` | `1800` | timeout of the test step and of each fix check of the PR review, in seconds |
| `poll` | `60` | seconds between two polls of the trigger |
| `priority_labels` | `["p0", "p1", "p2", "p3"]` | pick order by label, first is most urgent (ADR 0021) |
| `builder_context` | `[]` | extra_context of the builder step (changes) |
| `review_context` | `[]` | extra_context of the review step (pr_review: review and fix prompt) |
| `human_label` | `"needs human"` | do not (re)pick up escalated issues (ADR 0059) |
| `skip_blocked` | `true` | wait for unresolved "blocked by" dependencies (ADR 0031); GitLab has none: set false |

### `docs`

| Parameter | Default | Meaning |
|---|---|---|
| `repo` | **required** | owner/name — issue, PR |
| `prompt_file` | **required** | docs prompt (relative to the spec, fallback FABRIKANT_HOME) |
| `builder_model` | **required** | model choice is configuration (ADR 0022) |
| `builder_variant` | `""` | opencode: reasoning effort; empty = model default |
| `builder_backend` | `"claude_code"` | agent backend that writes the change |
| `verify_cmd` | `"true"` | optional docs check (lint, link check); "true" = no-op |
| `base` | `"main"` | base branch of the pull request |
| `branch_prefix` | `"fabrikant/docs"` | work branch is <prefix>/<issue number> |
| `issue_label` | `"docs"` | issues this loop picks up |
| `pr_label` | `"fabrikant-docs"` | label of the pull requests this loop opens |
| `builder_timeout` | `1800` | timeout of the builder agent step, in seconds |
| `commit_add` | `[":/"]` | repo root — workdir may be a subpath |
| `poll` | `60` | seconds between two polls of the trigger |

### `dogfood`

| Parameter | Default | Meaning |
|---|---|---|
| `repo` | **required** | owner/name — issue, PR |
| `prompt_file` | **required** | builder prompt (relative to the spec, fallback FABRIKANT_HOME) |
| `test_cmd` | **required** | test command; also run before every fix push |
| `builder_model` | **required** | model choice is configuration (ADR 0022) |
| `builder_variant` | `""` | opencode: reasoning effort; empty = model default |
| `builder_backend` | `"claude_code"` | agent backend that writes the change |
| `base` | `"main"` | base branch of the pull request |
| `branch_prefix` | `"fabrikant/dogfood"` | work branch is <prefix>/<issue number> |
| `issue_label` | `"fabrikant"` | issues this loop picks up |
| `pr_label` | `"fabrikant-dogfood"` | label of the pull requests this loop opens |
| `builder_timeout` | `3600` | timeout of the builder agent step, in seconds |
| `commit_add` | `[":/"]` | repo root — workdir may be a subpath |
| `poll` | `120` | seconds between two polls of the trigger |

### `escalation`

| Parameter | Default | Meaning |
|---|---|---|
| `repo` | **required** | GitHub or GitLab repository, owner/name |
| `item_label` | `"fabrikant"` | fabrikant PRs only (AND with human_label) |
| `human_label` | `"needs human"` | items with this label wait for a human |
| `poll` | `60` | seconds between two polls of the trigger |

### `hotfix`

| Parameter | Default | Meaning |
|---|---|---|
| `repo` | **required** | owner/name — issue, PR, review, merge |
| `prompt_file` | **required** | fix prompt (relative to the spec, fallback FABRIKANT_HOME) |
| `autofix_cmd` | `"true"` | command that fixes what a linter or generator can fix, run before the lint step and every fix push; "true" = no-op |
| `lint_cmd` | **required** | lint command; also run before every fix push |
| `test_cmd` | **required** | test command; also run before every fix push |
| `builder_model` | **required** | model choice is configuration (ADR 0022) |
| `builder_variant` | `""` | opencode: reasoning effort; empty = model default |
| `builder_backend` | `"claude_code"` | agent backend that writes the change |
| `reviewer_model` | **required** | cross-model reviewer ≠ builder (ADR 0001) |
| `reviewer_backend` | `"copilot"` | agent backend of the reviewer |
| `gate_provider` | `"copilot"` | pinned: a UI toggle must not switch the merge gate |
| `gate_timeout` | `180` | timeout of the human_gate LLM criticality check, in seconds |
| `base` | **required** | release branch — hotfixes rarely target main |
| `branch_prefix` | `"fabrikant/hotfix"` | work branch is <prefix>/<issue number> |
| `title_prefix` | `"hotfix"` | starts the PR title and commit subject; "{issue_commit_type}" follows the issue label |
| `issue_label` | `"hotfix"` | issues this loop picks up |
| `pr_label` | `"fabrikant-hotfix"` | label of the pull requests this loop opens |
| `adr_paths` | `["docs/adr"]` | repo-relative (monorepo: subdirectory prefix) |
| `commit_add` | `[":/"]` | repo root — workdir may be a subpath |
| `review_rounds` | `1` | fix rounds after the reviewer requests changes |
| `escalate_on_fix_failure` | `false` | opt-in: a red check after a fix round posts an escalation comment and label on the PR; needs an `escalation` loop for these PRs |
| `breaking_mismatch` | `"host"` | a commit marks a breaking change, the PR text does not: host = merge, the host writes the squash text; pr = merge with the PR text; ask = a person decides; commits = mark the merge; fail. `ask` becomes the default in 0.6.0 |
| `fix_timeout` | `900` | timeout per fix round, in seconds |
| `builder_timeout` | `1800` | timeout of the builder agent step, in seconds |
| `poll` | `30` | seconds between two polls of the trigger |
| `gate_always` | `true` | a person approves every merge; false = only critical ones |

### `review-pr`

| Parameter | Default | Meaning |
|---|---|---|
| `repo` | **required** | GitHub or GitLab repository, owner/name |
| `prompt_file` | **required** | review template (relative to the spec, falls back to FABRIKANT_HOME); replaces the built-in one — must contain {target} and the JSON verdict contract |
| `reviewer_model` | **required** | ≠ builder model (guiding principle 4) |
| `reviewer_backend` | `"copilot"` | agent backend of the reviewer |
| `pr_label` | `"fabrikant"` | manual/refactor PRs; develop PRs carry `fabrikant-develop` (no double review, ADR 0010) |
| `poll` | `300` | seconds between two polls of the trigger |
| `timeout` | `1800` | timeout of the review agent session, in seconds |
| `review_context` | `[{"name": "linked_issues", "cmd": "GH_TOKEN=\"${COPILOT_GITHUB_TOKEN:?COPILOT_GITHUB_TOKEN missing in the run environment}\" python3 \"{fabrikant_scripts}/pr-status.py\" linked-issues {pr_number} --repo \"{repo}\""}, {"name": "quality_report", "cmd": "GH_TOKEN=\"${COPILOT_GITHUB_TOKEN:?COPILOT_GITHUB_TOKEN missing in the run environment}\" python3 \"{fabrikant_scripts}/sonar-pr-fetch.py\" --pr {pr_number} --repo \"{repo}\" --wait 300", "timeout": 360, "trusted": true}, {"name": "adr_index", "file": "docs/adr/README.md"}]` | extra_context of the review step: linked issue + quality report + ADR index |
| `human_label` | `"needs human"` | do not review escalated PRs (ADR 0059) |
| `stall_rounds` | `2` | this many changes_requested rounds without a builder commit → escalation `stalled` |

### `self-improve`

| Parameter | Default | Meaning |
|---|---|---|
| `model` | **required** | analysis model (configuration, ADR 0022) |
| `backend` | `"claude_code"` | agent backend of the analysis |
| `runs` | `20` | number of last runs to export |
| `followups` | `3` | number of earlier suggestion files included for follow-up verdicts |
| `prompt_file` | `"prompts/self_improve.prompt.md"` | bundled prompt (resolved in the package) |
| `timeout` | `1800` | timeout of the analysis agent session, in seconds |

<!-- [[[end]]] -->

**Failed fix rounds (`develop`, `hotfix`):** with the opt-in `escalate_on_fix_failure: true` (default `false`), when a
check is red after a fix round of the review step, the run fails and the step also asks a human: it posts an escalation
comment on the pull request and adds the project's escalation label
([escalations](runs.md#escalations-human_input-requests)). An `escalation` loop turns that into a request. Its
`item_label` must match the `pr_label` of the loop that opened the pull request, and its default `fabrikant` does not:

```yaml
loops:
  escalation-develop:
    use: escalation
    with:
      repo: owner/name
      item_label: fabrikant-develop  # pr_label of `develop`; `hotfix`: fabrikant-hotfix
```

The answer removes the label, but no bundled loop continues a `develop` or `hotfix` pull request after it: do that by hand.

Validation warns when `escalate_on_fix_failure` is on and no `escalation` loop for the same repository would start for
these pull requests, and says what its trigger must look like. The trigger must ask for the escalation label itself: with
`reconcile: head` a loop runs once per head and does not start again when the label arrives. The escalation label is taken from the first
escalation step for the repository in spec order, so several escalation loops must share the same `human_label`; the
`human_label` of `develop` does not change it.

**Workflow files (`develop`):** the builder identity deliberately has no GitHub `workflows` permission
([configuration](configuration.md#github-identity-and-commits)). A change under `.github/workflows/` therefore fails
the `changes` agent step early as `outcome` (before lint/test), and a push the host refuses for the missing permission
is classified as `environment` with the refused path in the summary. To let `develop` change workflows, configure a
`protected_paths` `decide` rule for `.github/workflows/` together with a `push_identity` app that has the `workflows`
permission (ADR proposal 0078); otherwise let a human make the workflow change. Projects hosted elsewhere are not
checked.

## Examples

### docs — documentation PRs

```yaml
name: mydocs
description: "Docs PRs from labeled issues"
root: ~/repos/mydocs
loops:
  docs:
    use: docs
    with:
      repo: owner/mydocs
      prompt_file: prompts/docs.prompt.md
      builder_model: llama/my-model
      verify_cmd: bash scripts/check-links.sh   # optional; default "true" = no-op
      issue_label: docs                          # issues with this label
      commit_add: [":/"]                          # paths staged by the ship step (default: repo root)
```

### hotfix — fast path onto a release branch

```yaml
name: myapi
description: "Hotfix pipeline for the 1.x line"
root: ~/repos/myapi
loops:
  hotfix:
    use: hotfix
    with:
      repo: owner/myapi
      prompt_file: prompts/hotfix.prompt.md
      autofix_cmd: ruff check --fix . && ruff format .   # optional, runs before lint
      lint_cmd: ruff check .
      test_cmd: pytest -q
      builder_model: llama/my-model
      reviewer_model: llama/other-model
      base: release/1.0                          # required — release branch
```

The work branch starts at `origin/<base>`, so the pull request carries only the fix, whatever branch the project
runs on.

Hotfixes cut ahead of dependency gates (`skip_blocked: false`). The `human_gate` runs its criticality check and
always asks (`gate_always`, default `true`), so a person approves every merge before it happens: a critical change
names its reasons in the request, a non-critical one says the loop always asks. The loop is tier 1, so there is no
second approval after the merge. For the behaviour of 0.4.x, where only a critical change waits before the merge,
set `gate_always: false` under `with:` and `tier: 2` on the loop. A loop that set only `gate_always: false` for
0.4.2 must add `tier: 2`: otherwise nobody approves a non-critical hotfix, and `fabrikant validate` and the server
log warn about it. An explicit `tier: 1` keeps it that way without the warning.

### dogfood — the on-ramp for new projects

```yaml
name: myproj
description: "fabrikant on myproj"
root: ~/repos/myproj
loops:
  dogfood:
    use: dogfood
    with:
      repo: owner/myproj
      prompt_file: prompts/build.prompt.md
      test_cmd: pytest -q
      builder_model: llama/my-model
      issue_label: fabrikant
```

Deliberately minimal: one loop, no refine, no review loop, no auto-merge. Grow
from here (`develop` + `review-pr` + two `escalation` loops, one for `fabrikant`
PRs and one for `fabrikant-develop` PRs, is the full dogfooding shape; see
`projects/fabrikant.fabrikant.yaml`).

## Adding a template

1. `src/fabrikant/templates/<name>.loop.yaml` — ADR 0047 format (`params:` + `loop:`);
   `null` = required parameter, anything else is a default.
2. Add it to the table above (use case, auto-merge behavior), give every parameter a comment and run
   `uv run python scripts/docgen.py`.
3. Add a sample `with:` mapping to `SAMPLE_PARAMS` in `tests/test_templates.py`
   so the expansion + schema validation is covered.
