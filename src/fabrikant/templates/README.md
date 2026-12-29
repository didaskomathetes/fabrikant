# Template Library

Curated, documented loop templates for fabrikant (ADR 0067). A template
is an [ADR 0047](../../../docs/adr/0047-spec-sources-vars-templates.md) file in this folder
(`params:` + `loop:`, optionally `default_retry:`) that a spec can instantiate with `use:`/`with:`.
`default_retry:` is the template's default retry policy (ADR 0036 amendment 2026-12-24). It applies only if the
project sets `template_retry: true` (the default from 0.6.0); loop/project `retry:` blocks replace it, and it does
not apply to cron-triggered or `insert:`/`steps:` loops. Details:
[docs/templates.md](../../../docs/templates.md#default-retry-policy).

**Resolution order** (first hit wins): the user dir (`FABRIKANT_DATA/templates`)
overrides the bundled dir (this folder) — same order as the engine.

**Discover & scaffold:**

```bash
fabrikant template list                # all templates + required parameters
fabrikant template create <name>       # scaffold <name>.fabrikant.yaml into the projects dir
fabrikant template create hotfix --project myapi --out ~/specs --force
```

`template create` writes a spec with one loop instance of the template; required
parameters (`null` defaults) come out as `param: null  # TODO`. Fill them in,
then `fabrikant validate`.

Optional `autofix_cmd` (default `true`, a no-op) of `develop` and `hotfix` runs sandboxed before `lint` and before every review fix push: put formatter fixes and generators there.

With the opt-in `escalate_on_fix_failure: true` (default `false`), `develop` and `hotfix` also ask a human when a
check is red after a review fix round: an escalation comment and the project's escalation label on the pull request.
This needs an `escalation` loop for the same repository whose `item_label` is the `pr_label` of these pull requests
(`fabrikant-develop`, `fabrikant-hotfix`; the default is `fabrikant`); validation warns when
none would start for them. The escalation label is taken from the first escalation step in spec order, so several escalation loops
must share the same `human_label`.

The builder identity has no GitHub `workflows` permission, so a change under `.github/workflows/` fails the agent step
early as `outcome` (before lint/test); a push refused by the host for the missing permission is classified as
`environment` with the refused path in the summary. Let `develop` change workflows only with a `protected_paths`
`decide` rule for `.github/workflows/` and a `push_identity` app that has the `workflows` permission (ADR proposal
0078), or let a human make the change.

## The templates

| Template | Use case | Required params | Merges automatically? |
|---|---|---|---|
| `develop` | issue → PR → cross-model review → merge (dual identity, ADR 0010) | `repo`, `prompt_file`, `lint_cmd`, `test_cmd`, `builder_model`, `reviewer_model` | yes (after `human_gate` for critical changes) |
| `review-pr` | cross-model review of labeled PRs (ADR 0003) | `repo`, `prompt_file`, `reviewer_model` | n/a (no merge step) |
| `docs` | documentation issues → PR | `repo`, `prompt_file`, `builder_model` | **no** (no merge step; PR creation needs approval) |
| `hotfix` | fast fix onto a release branch | `repo`, `prompt_file`, `lint_cmd`, `test_cmd`, `builder_model`, `reviewer_model`, `base` | yes (after a `human_gate` that always pauses; `gate_always: false`: only for critical changes) |
| `dogfood` | minimal self-hosting loop (ADR 0001 on-ramp) | `repo`, `prompt_file`, `test_cmd`, `builder_model` | **no** (no merge step; PR creation needs approval) |
| `bugfix-hitm` | bug issue → agreed failing test → root cause → fix → checks → cross-model review → PR, three engineer gates: test, root cause, push (human in the middle) | `repo`, `test_pathspec`, `lint_cmd`, `test_cmd`, `builder_model`, `reviewer_model` | **no** (no merge step; the engineer approves test, root cause and push) |
| `escalation` | `needs human` items → waiting gate run (ADR 0059) | `repo` | n/a |
| `self-improve` | read-only run/metric/memory analysis → falsifiable suggestions (preview, #684) | `model` | n/a (no code-host writes; manual trigger by default, cron example commented) |

`review-pr` ends with a deterministic escalation check on the host: it runs the packaged
`{fabrikant_scripts}/pr-status.py` as the reviewer identity (`github_identity: reviewer`). On GitHub that needs the
reviewer app token (`GITHUB_REVIEWER_TOKEN`) and `gh` on `PATH` (the server Docker image ships `gh`); without the
token the step fails. On GitLab it uses the reviewer project access token (the spec needs
`hosting: gitlab`; `python3` must be the Python fabrikant is installed in, as in the Docker image); it reads the
verdicts from merge request notes with the review marker, written by the reviewer's account. The step is
non-gating, so look for it in the run log if PRs are never escalated.

By default the review also sees the linked issue's acceptance criteria, the PR's quality report and the ADR
index: the `review_context` param ships with two `cmd` entries and a `file` entry (`docs/adr/README.md`).
Both context commands map `GH_TOKEN` from `COPILOT_GITHUB_TOKEN` (the run-Job pod carries that token, not
`GH_TOKEN`/`GITHUB_TOKEN`). `linked_issues` runs `pr-status.py linked-issues` and stays untrusted;
`quality_report` runs `sonar-pr-fetch.py --pr {pr_number} --repo "{repo}" --wait 300` (timeout 360 s), which
returns only the trusted posting account's comment whose marker `sha=` matches the PR's current head —
otherwise it reports that no quality report exists for this head — and is marked `trusted: true`. The quality step posts the
report with `sonar-pr-quality.sh --pr <n>` (a wrapper around `sonar-scan.sh --pr <n> --post`): the scan stays
advisory, but on failure its last line says `quality: no report made …` with the scan's actual error and no
report is posted for the head. GitHub-only (otherwise a log warning). Operators can replace the param with
their own entries or empty it.

Templates carry no version numbers: they are versioned by the repository history.
Every template is covered by `tests/test_templates.py`, which expands it with
sample parameters and validates the result against the spec schema.

Steps that execute repo code (lint, tests, docs checks, `fix_checks`) are marked `sandboxed: true` /
`fix_checks_sandboxed: true`. With `FABRIKANT_SANDBOX` on they run in the agent container without any GitHub
token, so the image needs the project's tools and installs go through the egress allowlist. With the sandbox
off they run on the host and log a warning.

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

`docs`, `dogfood` and `hotfix` all take a `commit_add` parameter (default `[":/"]`, the
repo root) for the paths the ship step stages; override it when the workdir is a subpath.

## Adding a template

1. `src/fabrikant/templates/<name>.loop.yaml` — ADR 0047 format (`params:` + `loop:`);
   `null` = required parameter, anything else is a default.
2. Document it in the table above (required params, auto-merge behavior).
3. Add a sample `with:` mapping to `SAMPLE_PARAMS` in `tests/test_templates.py`
   so the expansion + schema validation is covered.
