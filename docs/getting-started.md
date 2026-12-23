<sub>📚 [Docs](README.md) › [Start here](README.md#-start-here)</sub>

# Getting started

Install and run the hello example as in the [README](../README.md#quick-start). Then decide which of the opt-ins
below your project needs.

## Recommended opt-ins

These are **off by default**. Some are protections that need a setup first (Docker, users, a token). Others widen
what agents read, so you should turn them on knowingly.

| Opt-in | What you get | Turn on when |
|---|---|---|
| [Agent sandbox](#agent-sandbox) | Agents and repository code run in a container without direct network access | agents work on code or issues you don't fully control; recommended for any real repository |
| [Approval before merge](#approval-before-merge) | A human decides every merge | the base branch matters |
| [API token or login](#api-token-or-login) | Writing requests need a credential; users and roles | other people or programs can reach the server |
| [Review threads as context](#review-threads-as-context) | A comment on a PR reaches the reviewing agent | everyone who can comment on the PR is trusted to steer an agent |

### Agent sandbox

Without it, agents and the lint and test commands run on your host.

1. Build the image from a checkout of this repository (it is not part of the package yet):
   `docker build -t fabrikant/agent-sandbox:latest deploy/agent-sandbox`. It needs your project's tools too.
2. Start the egress proxy: `fabrikant egress start`. Add the hosts your builds need with `FABRIKANT_EGRESS_ALLOWLIST`.
3. Set `FABRIKANT_SANDBOX=1` in `fabrikant.env` and restart the server.

Limits: the sandbox needs the root of the git worktree as the step's workdir (so no `repo.subpath`). Command-line LLM
providers run in the sandbox too and need their credential in the environment, not just a CLI login. `copilot`, the
`develop` template's default gate provider, also needs its API hosts allowed
([LLM providers](chat.md#cli-providers-and-the-sandbox)). Details:
[security layers](backends.md#security-layers-for-agent-processes).

### Approval before merge

The `develop` template pauses for a human only when `human_gate` finds a change critical, and merges otherwise. To
decide every merge yourself, insert an approval step after the gate. Replace the values under `with` with your own;
all of them are required:

```yaml
loops:
  develop:
    use: develop
    with:
      repo: owner/name
      prompt_file: prompts/develop.md
      lint_cmd: "make lint"
      test_cmd: "make test"
      builder_model: <builder model>
      reviewer_model: <a different model>
      escalate_on_fix_failure: false  # true needs an escalation loop
    insert:
      - after: gate
        steps:
          - {name: merge-approval, type: shell, approval: true, cmd: "true"}
```

Approve with `fabrikant approve <run_id> --project <name>` or in the approvals inbox of the UI (rejecting needs a
note: `fabrikant reject <run_id> --project <name> --note …`). Also protect the base branch on your code
host; `pr_merge` relies on that for required reviews.

### API token or login

By default the server listens on `127.0.0.1` only and asks for no credential. Set `FABRIKANT_TOKEN` to require a
token for writing requests, or `FABRIKANT_AUTH=local` (or `oidc`) for users and roles. Binding to another address
requires `local` or `oidc`. See [auth](auth.md).

### Review threads as context

The `pr_review` step and the `review-pr` template do not read PR comments by themselves. To hand the open review
threads to the reviewer, add them to `review_context` (works for the `develop` and `review-pr` templates; needs `gh`
on the host). `with.review_context` **replaces** the template's default list instead of extending it, so a spec
that sets it must repeat the defaults it still wants: for `review-pr` that is `linked_issues`, `quality_report` and
`adr_index` (`docs/adr/README.md`):

```yaml
loops:
  review-pr:
    use: review-pr
    with:
      repo: owner/name  # also in the commands below
      prompt_file: prompts/review.md
      reviewer_model: <review model>
      review_context:
        - name: linked_issues
          cmd: 'GH_TOKEN="${COPILOT_GITHUB_TOKEN:?COPILOT_GITHUB_TOKEN missing in the run environment}" python3 "{fabrikant_scripts}/pr-status.py" linked-issues {pr_number} --repo owner/name'
        - name: quality_report
          cmd: 'GH_TOKEN="${COPILOT_GITHUB_TOKEN:?COPILOT_GITHUB_TOKEN missing in the run environment}" python3 "{fabrikant_scripts}/sonar-pr-fetch.py" --pr {pr_number} --repo owner/name --wait 300'
          timeout: 360
          trusted: true  # only the trusted reporter's comment for the current head (sha= in the marker)
        - name: adr_index
          file: docs/adr/README.md
        - name: threads
          cmd: 'python3 "{fabrikant_scripts}/pr-status.py" threads {pr_number} --repo owner/name'
```

The `gh`-based context commands map `GH_TOKEN` from `COPILOT_GITHUB_TOKEN` per command (run-Job pods carry
only the latter). `quality_report` runs `sonar-pr-fetch.py`, which returns only the comment of the trusted posting account
(`--author`, `FABRIKANT_REVIEWER_LOGIN`, the token's account, or any bot) whose marker `sha=` matches the
PR's current head — otherwise it says there is no report for this head. That verified, head-bound report is
marked `trusted: true`; the quality step posts it through `sonar-pr-quality.sh --pr <n>`, which keeps the
scan advisory and says `quality: no report made …` with the scan's error on failure. Anyone who can comment
on the pull request then writes into the prompt of an agent, and in `develop` that prompt also reaches the
fix round, which pushes code. The other content (`threads`, `linked_issues`) is marked as untrusted data,
which lowers the risk of prompt injection but does not remove it. Leave `trusted` unset on those. Size
limits: [extra_context](steps.md#extra_context-all-llm-nodes).
