<sub>📚 [Docs](README.md) › [Write loops](README.md#-write-loops)</sub>

# Step types

Built-in types are listed in `config.STEP_TYPES`; third-party types register through the `fabrikant.steps`
entry point ([plugins.md](plugins.md)). The table names the main fields; every field with its type and meaning is in the
[spec reference](spec-reference.md).

| Type     | Fields                                                        | Behavior |
|----------|---------------------------------------------------------------|----------|
| `shell`  | `cmd`, `workdir`, `env`, `timeout` (default 600 s), `name`, `failure_kind`, `github_identity`, `sandboxed`, `image`, `helpers`, `done_marker`, `report_log`, `stale_after`, `fix_round`, `artifacts`, `inputs` | Run `sh -c`; exit ≠ 0 aborts the loop. `env:` cannot set `FABRIKANT_GH_IDENTITY`, `FABRIKANT_ENV_FILE` or `FABRIKANT_PROJECT_ENV_FILE`: validation rejects it and the sandbox env keeps fabrikant's derived identity/token-file choice or its absence (#594). `fix_round: {max, agent}` (ADR 0097) runs a bounded gate-fix round on an `outcome` failure: the gate's failing output goes to the builder agent step named by `agent` as untrusted data, the agent fixes in the worktree, the gate is re-run; success continues to `ship`, the last failure fails the run as usual. Default off. A step that hits its `timeout` keeps its declared `failure_kind` (default `unknown`); a timed-out `outcome` gate gets its fix rounds too (ADR 0101, proposed). A passing re-run is the gate's final outcome in `fabrikant runs show` and the typed run record; the gate's own record keeps its original failure/output and the fix/retry records (ADR 0097). `github_identity: dev\|reviewer` runs `gh`/`git` with that role's token (ADR 0010), e.g. to post as the reviewer app; on GitLab it selects the builder (`dev`) or reviewer project access token and passes it as `FABRIKANT_GITLAB_TOKEN` ([configuration](configuration.md#gitlab)). `sandboxed: true` runs the command in the per-run agent container when `FABRIKANT_SANDBOX` is on (ADR 0054) — use it for every step that executes repo code (lint, tests): the container gets a clone of the worktree plus the remote default branch (`--base origin/main` works), fabrikant's `scripts/` read-only at the host path, the scrubbed agent env, the step's `env:` and, with `github_identity`, only that token; file changes come back through the checked bundle exchange. Without `FABRIKANT_SANDBOX` it runs on the host. `image: <name>` (shell and agent steps) picks an operator-configured sandbox image for this step — a name, never a reference: the deployment maps it with `FABRIKANT_SANDBOX_IMAGE_<NAME>` like the spec's `sandbox.image`, which it overrides; without it the spec's or the installation's default image applies. With the sandbox on, an unconfigured name is a spec error (otherwise a warning). The image only applies to isolated executions: on a shell step without `sandboxed: true` it would be ignored, so that is a spec error with the sandbox on (otherwise a warning, and the run log notes it); an agent step running its legacy `cmd` (no backend) on the host ignores it too (a warning). In a sandboxed step without `github_identity` a `scripts/…` path the worktree has itself stays relative (the worktree's copy runs); on the host, and whenever the step has a token, the resolved helper wins over a same-named script in the worktree — for a name fabrikant ships that is the packaged copy of the running version (ADR 0107), otherwise the spec directory's copy; the run log shows each rewrite and warns when the worktree copy differs — use `$PWD/scripts/…` to run the worktree's copy deliberately). Only helpers named literally in `cmd` or listed in `helpers:` (sandboxed shell steps only: extra script paths resolved like `scripts/…` references, literal entries — substituted values never add mounts) are mounted, and paths containing `..` are never resolved. **Token risk:** with `github_identity`, any repo code the step runs (build files, tests, scripts that exist only in the worktree) can read that role's token inside the container; the egress allowlist (ADR 0051) does not protect it, because GitHub is always reachable. Give steps that run untrusted code no identity, or a least-privilege token. `fabrikant validate` and spec loading warn about `github_identity` on agent steps and `sandboxed: true` shell steps (a warning, never an error): limit the token's permissions, or do the GitHub calls in a separate shell step. `failure_kind` (`outcome`\|`transient`\|`environment`) names the [failure class](runs.md#failure-classes-adr-0035) for exit ≠ 0, e.g. `outcome` for test/lint steps. Fixed exit codes take precedence: 126/127 and 78 (`EX_CONFIG`) → `environment`, 75 (`EX_TEMPFAIL`) → `transient` — this is how a script reports the class itself; death by signal (OOM kill, SIGTERM; exit > 128) stays `unknown`. Allowed on shell steps only. `done_marker: true` (opt-in, default false) lets a stdout line `::fabrikant-done::` (exit 0) end the run successfully after this step — see [runs.md](runs.md#verdict-business-result); without it the line is ordinary output. `stale_after` (seconds, off by default) ends a shell step as `timeout` with `timeout_reason: idle` when output has been silent and CPU near idle (`FABRIKANT_STEP_IDLE_CPU_THRESHOLD`) for that window (SIGTERM grace, then kill); a silent but busy step is not ended, unknown CPU never fires (the run log warns), and the last progress sample (with running test nodeids) is kept in `progress`. `report_log` (or `true` for `.fabrikant-session/progress.jsonl`) opts into structured test progress for `step.progress` events ([metrics.md](metrics.md#live-shell-step-progress)): write the JSON-lines file with `pytest -p fabrikant.pytest_plugin --fabrikant-report-log=<path>` (xdist-safe) or pytest's `--report-log` format. Only the structured file is read (never console text); a stale pre-existing file is ignored until rewritten or appended to, malformed lines are ignored with a warning, and exceeding the size cap marks the running set unknown (`report_truncated`). The file is not read in an effective `sandboxed: true` step (it lives inside the sandbox); the run log warns instead |
| `git`    | `fetch`, `branch`, `track`, `commit: {add, message}`, `push` | Git op; `branch` continues the work branch from origin if it exists there (fetched first, unless `track: false`), else starts at `base`; `push` goes only to the run's bound branch, never to a protected one ([push policy](#protected-paths-and-git_push-requests)); `commit` on a clean tree is a no-op; repository hooks do not run ([security](security.md)) |
| `pr`     | `repo: owner/name`, `base`, `head`, `title`, `body`, `labels` (list or comma-separated string) | PR via the code host's API (GitHub token from `GITHUB_TOKEN` / `FABRIKANT_ENV_FILE` / `~/.config/fabrikant/fabrikant.env`; GitLab: the builder (`dev`) role's project access token or its fallback, [configuration](configuration.md#gitlab)). An open PR for `head` → reused; a reused PR behind its base (the base moved meanwhile) → `update-branch` bound to the head read; only when the run's worktree sits cleanly on that head; the step waits for the new head, fast-forwards the worktree to it and records it (`pr_verified_head_sha`), so later steps and pushes continue on it (a PR in the merge queue is never updated; a real conflict is noted and the `pr_merge` step reports it; a host without update-branch skips it); `head` without commits ahead of `base` → no PR, the run ends successfully, follow-up steps `skipped` (the tier gate still applies) |
| `agent`  | `backend` (e.g. `opencode`), `connection`, `prompt`, `prompt_file`, `workdir`, `endpoint`, `model`, `variant` (`opencode` only: model variant from the opencode config, e.g. reasoning effort), `permissions`, `tools`/`allowed_tools` (`claude_code`: restrict tools and permission rules, see [backends](backends.md#claude_code)), `timeout`, `retries` (session restarts, default 2), `stale_after` (seconds without progress, default 900), `github_identity`, `restart_on_lost_sandbox` (restart a lost-midway sandbox even with `github_identity`, default false), `memory` (project memory exchange, default on) — or legacy: `cmd`, `prompt` | Agent task via a pluggable [backend](backends.md) (session + prompt + polling) or an agent CLI. `retries` restarts the session after a transient error (including a truncated stream without `finish_reason`) or a session that ended with prose instead of a result (`prose_failure`); an exhausted context window is not restarted. `timeout` covers the whole step across retries and their backoff; no new session starts once it is used up. Without `backend`/`cmd` = cleanly skipped. In a run the session takes part in the [project memory exchange](adr/0095-agent-memory-exchange.md): it reads approved memories through the memory gateway (unless the loop sets `access: {memory-read: forbidden}`; every read is recorded, a replay gets only the original run's frozen set) and may propose changes in `.fabrikant-session/memory/requests.json`. Proposals are scanned when the session ends (injection scan: `quarantine` drops one; secret scan), shared with the rest of the run and its retry chain as unapproved notes, and filed as `memory_change` requests by the synthetic step `memory-proposals` after the run (never by a replay). `memory: false` turns this off for the step. `github_identity: dev\|reviewer` (CLI backends only) sets the role's `GH_TOKEN`/`GITHUB_TOKEN` in the agent process — `gh` (and `git` with `gh` as credential helper) then runs as the builder or QA app instead of as the local user; on GitLab the same `github_identity` selects the builder (`dev`) or reviewer project access token and passes it as `FABRIKANT_GITLAB_TOKEN` instead ([configuration](configuration.md#gitlab)). A `gh` wrapper at the front of the PATH reads the token fresh from `FABRIKANT_ENV_FILE` on every call, so runs with `timeout` > 1h survive the 1h installation token (in the Kubernetes sandbox, where that file is not visible, the client process keeps a token file in the pod's memory volume fresh; in the Docker sandbox the adapter refreshes a mounted role-only token file from the host while the command runs; a `gh` wrapper there reads it per call — the static env token still expires after 1h, so use `gh`/`gh api` for GitHub calls). A sandbox that never started is restarted within `retries` even with a `github_identity`: only the Kubernetes runtime proves this, out of band (a marker in the exchange's private directory, never sandbox output or stderr), and Docker exit 125 stays ambiguous with the command's own exit code so it counts as started. A sandbox lost midway with a `github_identity` is not restarted by default because the agent may already have pushed or replied: it keeps its runtime failure class (e.g. `transient`) but sets `retry_blocked`, which withholds session restarts and run retries. `restart_on_lost_sandbox: true` opts in to such restarts and lifts `retry_blocked` for the step; the restarted prompt then warns that the earlier session was interrupted and may already have pushed commits or posted comments, reviews or replies, and to check the remote branches and existing comments/replies before repeating any action. **Risk:** regardless of that warning, a restarted agent may repeat comments, reviews, replies or pushes — enable it only if duplicates can be tolerated or cleaned up. Uncertain sandbox status counts as started, so it is never restarted on a guess. |
| `report` | `text`, `write` (optional: file path, relative to the project root) | Message to the run log and/or a report file |
| `http`   | `url`, `method`, `headers`, `body`, `expect: {status}`, `emit: {var: body\|status}` | HTTP request; the response/status becomes available as a variable for following steps |
| `llm`    | `prompt`, `schema: {var: type}`, `untrusted: [vars]`, `provider`, `model`, `temperature`, `extra_context` | Structured LLM call; the JSON is validated against the schema, keys become variables. Schema value: a type or `{type, enum, default}` — `enum` = whitelist, `default` makes the key optional. `provider` pins a configured LLM provider (otherwise the active one), `model` overrides the provider model. `untrusted` marks external content as data (prompt-injection protection). Per call, `usage` (tokens + model + provider) is written to the run record (tracing building block for cost exporters) |
| `notify` | `message`, `slack`, `webhooks`                                | Notification as a step; without channels = log only |
| `state`  | `action` (`get`\|`set`\|`add`), `key`, `value` (substitution allowed), `file` (default `state/<project>.json`) | Persistent state across runs (JSON, atomic write). Emits `state_value` as a variable. For "already processed" counters, round caps, last-seen in cron loops. See [examples](#state-examples) |
| `alert_route` | `routes: {category: loop}`, `fallback` | Deterministic routing `{category}` → hotfix loop (no LLM); unmapped → `fallback` or no hotfix. Targets (`none` or another loop of the project) and route cycles are checked at spec load. See [Incident round trip](triggers.md#incident-round-trip) |
| `ci_run` | `workflow`, `ref`, `ci_inputs`, `repo`, `timeout` (default 3600 s) | After an approval, start a CI run as the project's `ci_identity` and wait for its result. See [`ci_run`](#ci_run) |
| `verify` | `checks: [{type, ...}]` (each check a normal step def: `shell`\|`http`\|...) | Check-list semantics: all checks are run, output per check goes into the run record. All green → `pass`; one red → `fail` with check name + output. **Caution:** sub-checks have full step semantics — `llm` checks mutate the ctx, `state` checks persist. LLM judges / screenshot diffs may be added later as check types |
| `issue`  | `action` (`create`\|`create_from_file`\|`edit`\|`label`\|`close`\|`list`\|`block`), `repo`, `number` (except `create`/`list`; default `{issue_number}`), `file`, `title`, `body`, `dedup_key`, `labels`, `remove_labels`, `state`, `comment`, `append`, `unless_contains`, `only_if`, `skip_if_empty` | Native GitHub issue operation (REST, no shell/`gh`, no LLM); see [`issue` step](#issue-step) |
| `review` | `model` (required), `backend`/`endpoint` (as `agent`), `target` (optional), `prompt_file` (optional; resolved as for `agent`) | Cross-model cold critic (ADR 0003): agent session with a **different model** than the builder step (engine check at run time; `fabrikant validate` warns statically when a `review` or `pr_review` step declares the same model as the last top-level `agent` step before it, staying silent when a model is unknown before the run). The reviewer answers with a JSON verdict (`approved`\|`changes_requested` + findings, optional `acceptance` — AC verification `[{criterion, status: met\|unmet\|unverifiable, evidence}]`, ADR 0013; invalid → no verdict). Finding text is mapped from common alternative keys (`description`, `title`, …); a finding without text under any of them → no verdict (an empty `- [severity]` line is never posted). → lands in the run record (`step.review`). `changes_requested` → run `fail`. `target` default: output of the last agent step. See [example](#review-example) |
| `pr_review` | `repo`, `pr`, `model` (required), `backend`, `max_rounds` (default 2), `max_findings` (default 5), `comment_only`, `fix_backend`/`fix_model`/`fix_variant` (default: last agent step), `fix_timeout` (default 1800 s), `fix_checks: [cmd]`, `fix_check_timeout` (default 900 s), `escalate_on_fix_failure` (default false) | LLM review of the PR diff + GitHub review; on `changes_requested` the builder (backend/model/variant and [connection](backends.md#connection-of-a-fix-round) of the last `agent` step) fixes and pushes; another `fix_backend` does not inherit the builder's model or variant: its default connection supplies the model (else the server's configuration), and `fix_model`/`fix_variant` win. `fix_checks` (e.g. lint + test) run after the fix **before** commit/push; a red check aborts the step (`outcome`), nothing is pushed. `comment_only: true` posts every verdict as a COMMENT review that names it: the loop never approves or requests changes. `fix_checks_sandboxed: true` runs the `fix_checks` (they execute code the fix agent changed) like a `sandboxed: true` shell step: in the agent container when `FABRIKANT_SANDBOX` is on, without any GitHub identity or token; with the sandbox off they run on the host. `escalate_on_fix_failure: true` (default off) makes the step (host side) post a `fabrikant-escalate kind=exhausted` marker comment and the project's escalation label when a `fix_checks` command is red (`outcome`): the comment names the failing check and its summary and lists that fix round's findings; the run still ends `outcome` and nothing is committed or pushed. Environment/transient check failures do not escalate, an already-labelled PR gets no duplicate marker, and a failed escalation write is logged without replacing the failure. Validation warns when no `escalation` loop for the same repository would start for the PR, and says what its trigger must look like. A fix round that leaves the worktree unchanged is anomalous after `changes_requested`: instead of failing the run, the step pauses on a run gate (`step_run` decision request) whose `why`/`what` carry the agent's final message and the unresolved findings. The pending findings and head are persisted, so approving it with a note resumes that fix with the human's ruling and the persisted findings instead of re-reviewing the approved head (if the head moved meanwhile, a fresh review starts); a successful fix push drops any stale approved-head binding. Rejecting ends the run. **Read-only review:** the PR text is untrusted, so the review rounds run read-only on every backend, whatever the backend default is (opencode/opencode_cli: `read` allowed, shell, edit, web, subagent and skill permissions denied; claude_code: built-ins limited to `Read`, `Grep`, `Glob`; copilot: `--available-tools` limited to `view`, `glob`, `grep`, no `--allow-all-tools`; codex: `--sandbox read-only`), see [backends](backends.md#read-only-review-rounds-pr_review). A backend without a read-only default makes the step refuse to start unless it sets `tools` or `permissions`. A reviewer that has to run commands opts in via `permissions` (opencode), `tools` (claude_code, copilot), `available_tools` (copilot) or `sandbox` (codex) — that re-opens the data path from the PR text to the network and the workdir. The fix rounds keep the builder defaults. A finding without text under any of the common keys (`description`, `title`, …) invalidates the verdict: the round is retried a bounded number of times, so the posted review and the fix prompt never carry an empty `- [severity]` line. Every review round after the first, every fix session and every executed `fix_checks` command is also visible as its own record under the step (ADR 0097): the step's own record keeps the first review round (its output, summary, usage and duration), later rounds/fixes/checks append in execution order with their own output, status, duration and usage (fix-session records name the files changed and the commit/push outcome; a red check is a failed record). The step's usage and the run's cost rollup sum all review (including retried verdict attempts) and fix sessions once |
| `pr_merge` | `repo`, `pr`, `method` (`squash`\|`merge`\|`rebase`), `update_branch` (default `false`), `update_branch_checks_timeout` (default `1800` s, `0` = don't wait), `queue` (`auto`\|`always`\|`never`, default `auto`), `breaking_mismatch` (`host`\|`ask`\|`pr`\|`commits`\|`fail`, default `host`; `ask` from 0.6.0) | Merge a PR. With `breaking_mismatch: host` the host builds the squash commit from its repository setting. With any other mode a direct `squash` merge re-reads the PR at merge time and passes its current title and body as the squash commit title and message (the host builds the squash for `merge`/`rebase` or a merge queue); before enqueueing a PR into a merge queue it runs the same breaking check and decision as a direct merge, editing the PR title with `!` in `commits` mode (the queue cannot take a squash body, so footers are not set). It checks the branch commits for breaking markers (subject `!` before the colon or `BREAKING CHANGE:`/`BREAKING-CHANGE:` footer running to the end of its paragraph) against the PR text (title `!` or body footer) and lists the breaking commits and whether the PR text marks a break in the step output and run log. When both agree the PR text is merged unchanged. On disagreement (breaking commits, unmarked PR text), `breaking_mismatch` decides: `host` (default) merges and logs the ignored breaking commits; `ask` opens a decision request listing the breaking commits (short sha, subject, footer text) and the PR's current title and pauses the run instead of merging; on resume the step re-reads the PR: corrected PR text merges unchanged, approving as-is merges the PR text unchanged without a marker and records the approval note with the run (a resumed step does not ask again for the same PR, head and breaking-commit set, while a new breaking commit asks again), and rejecting the request ends the run without merging; `pr` merges the PR text unchanged and logs the ignored breaking commits; `commits` adds `!` to a Conventional Commit squash title and appends one deduplicated `BREAKING CHANGE:` footer per breaking commit in commit order (a `!`-only commit contributes its subject line; a non-Conventional title is left unchanged and logged); `fail` fails the step (`outcome`) naming the breaking commits without merging. A host that cannot set a squash title or message merges as today and logs that the PR text could not be passed (the check still runs); when the commits cannot be read the check is logged as skipped and the PR is merged. `update_branch: true`: if the PR is behind the base, first `update-branch` (merge the base into the PR), wait for mergeability, and wait (bounded by `update_branch_checks_timeout`) for the required checks on the new head — update-branch invalidates the checks passed on the old head, and merging at once makes GitHub answer HTTP 405. A required check that has not started yet on the new head counts as pending even when GitHub reports a non-blocking state. The step merges only the commit update-branch created; conflict, a red required check or a push by someone else during the wait = step red (`outcome`); a base that moves on during the wait gets another update (at most 3). Without `update_branch` the step waits the same way (same timeout) for the current head's pending or not-yet-started required checks, and a merge refused with HTTP 405 because required checks are in progress waits and retries inside the timeout. Pending checks, a branch behind, and host errors (5xx, 401, rate limit) are retried with backoff inside the step; when the timeout runs out with a blocker still there (or a base that kept moving past the update rounds) the step fails `transient` so the run is retried (ADR 0036). Unresolved review threads (when the base requires conversation resolution, from rulesets or classic protection; the summary names the count, e.g. "3 unresolved review threads") fail `outcome` at once. When no readable source says whether resolution is required (e.g. classic protection needs admin rights), a PR that stays `blocked` with all required checks green, no review blocker (approved or no review required) and unresolved threads fails `outcome` too, naming them as the probable blocker (count included). Changes requested or a missing/dismissed required review fail `outcome` at once so a reply round can follow; a host that reports none of these signals keeps the fallback. The wait cannot be cancelled (steps get no cancel signal). The update merge commit is **not** tested again locally (trade-off: otherwise the PR would be stranded behind a moving `main`); the host merges it only once its required checks pass. GitLab has no update-branch: there the step merges without it, and GitLab refuses a merge that conflicts; it runs as the builder (`dev`), so on a protected default branch Developers need **Allowed to merge** ([configuration](configuration.md#gitlab)). A base branch with a GitHub **merge queue** gets the PR enqueued instead of merged (verdict `queued`); see [`pr_merge` and merge queues](#pr_merge-and-merge-queues) |
| `human_gate` | `repo`, `pr` (default `{pr_number}`), `adr_paths`, `max_files` (default 40), `max_lines` (default 1500), `keywords`, `llm` (default `true`), `always` (default `false`), `provider`, `model`, `max_tokens`, `timeout` | Criticality check on the PR diff (ADR 0010): heuristics (ADR paths, diff size, keywords) plus an LLM opinion, fail-closed. Critical → the run pauses (`needs_approval`), otherwise the loop continues autonomously; `always: true` pauses after the check in every case, naming critical reasons if any or that the loop always asks. The pass is persisted, so a resume doesn't repeat the check |
| `escalation` | `repo`, `item` (default `{pr_number}`, else `{issue_number}`), `label` (default `needs human`), `grant_rounds` | Escalation to a human (ADR 0059, ADR 0078 stage 2): if the item carries the label, the run turns the last `fabrikant-escalate` comment into a `human_input` decision request (kind `blocked`\|`stalled`\|`exhausted`\|`scope`) and waits on it. An answer removes the label and reaches later runs on the item as trusted input; give up (reject) keeps the label. The label is set by `scripts/pr-status.py` (`escalate`, `escalation-check --escalate`) ([escalations](runs.md#escalations-human_input-requests)) |

## Keys per step type

Generated from the spec schema; types and meanings are in the [spec reference](spec-reference.md#step). Required
means required by the schema; some types need more (see above).

<!-- [[[cog gen.step_keys() ]]] -->

Every step type takes `type`, `name`, `gate`, `approval`, `approval_when`, `approval_reason`.

| Type | Required | Optional |
|---|---|---|
| `shell` | `cmd` | `failure_kind`, `fix_round`, `done_marker`, `report_log`, `artifacts`, `inputs`, `helpers`, `timeout`, `env`, `github_identity`, `allow_agent_token`, `image`, `sandboxed`, `workdir`, `stale_after` |
| `git` | — | `branch`, `commit`, `fetch`, `push`, `track`, `detach`, `protected`, `base` |
| `pr` | — | `repo`, `title`, `body`, `head`, `base`, `labels` |
| `agent` | — | `extra_context`, `cmd`, `timeout`, `prompt`, `prompt_file`, `backend`, `model`, `endpoint`, `connection`, `variant`, `sandbox`, `username`, `password`, `auth_mode`, `tools`, `available_tools`, `allowed_tools`, `billing`, `github_identity`, `result_branches`, `restart_on_lost_sandbox`, `allow_agent_token`, `image`, `workdir`, `permissions`, `retries`, `memory`, `stale_after` |
| `report` | — | `text`, `write` |
| `http` | `url` | `timeout`, `body`, `method`, `headers`, `expect`, `emit` |
| `llm` | `prompt` | `extra_context`, `timeout`, `model`, `billing`, `system`, `temperature`, `max_tokens`, `provider`, `schema`, `untrusted` |
| `notify` | — | `message`, `slack`, `webhooks` |
| `state` | `key` | `action`, `value`, `file` |
| `verify` | `checks` | — |
| `review` | `model` | `extra_context`, `timeout`, `prompt_file`, `backend`, `endpoint`, `connection`, `variant`, `sandbox`, `username`, `password`, `auth_mode`, `tools`, `available_tools`, `allowed_tools`, `billing`, `workdir`, `permissions`, `retries`, `stale_after`, `target` |
| `pr_review` | `model` | `extra_context`, `timeout`, `protected`, `repo`, `prompt_file`, `backend`, `endpoint`, `connection`, `variant`, `sandbox`, `username`, `password`, `auth_mode`, `tools`, `available_tools`, `allowed_tools`, `billing`, `workdir`, `permissions`, `retries`, `stale_after`, `max_rounds`, `max_findings`, `fix_backend`, `fix_model`, `fix_variant`, `fix_timeout`, `fix_check_timeout`, `fix_checks`, `allowed_mentions`, `fix_checks_sandboxed`, `escalate_on_fix_failure`, `comment_only`, `fix_commit`, `pr` |
| `pr_merge` | — | `repo`, `method`, `pr`, `update_branch`, `queue`, `breaking_mismatch`, `delete_branch`, `update_branch_checks_timeout` |
| `issue` | — | `repo`, `title`, `body`, `labels`, `emit`, `action`, `file`, `dedup_key`, `number`, `remove_labels`, `inherit_labels`, `limit`, `append`, `unless_contains`, `state`, `comment`, `state_reason`, `duplicate_of`, `blocked_by`, `prerequisite`, `only_if`, `skip_if_empty` |
| `human_gate` | — | `extra_context`, `timeout`, `repo`, `model`, `max_tokens`, `provider`, `pr`, `max_files`, `max_lines`, `keywords`, `adr_paths`, `llm`, `always` |
| `alert_route` | `routes` | `fallback` |
| `escalation` | — | `repo`, `item`, `label`, `grant_rounds` |
| `ci_run` | `ref`, `approval` | `timeout`, `repo`, `workflow`, `ci_inputs`, `optional_inputs` |

<!-- [[[end]]] -->

## Step artifacts (`artifacts:` / `inputs:`)

A shell step can hand files to later steps of the same run through the run-artifacts port (ADR 0082).
The coverage example: `test` emits `coverage.xml` plus a tree stamp, `ship` commits the unchanged tree,
and `quality` receives both before `sonar-scan.sh` reuses the report instead of running the tests again:

```yaml
name: coverage-check
root: .
loops:
  quality:
    description: "Test coverage handed from the test step to the Sonar scan"
    steps:
      - name: test
        type: shell
        sandboxed: true
        cmd: >-
          uv run pytest --cov=src --cov-report=xml:coverage.xml &&
          SONAR_COVERAGE_STAMP=.fabrikant/coverage.tree bash scripts/sonar-scan.sh --tree-hash
        artifacts:
          - {kind: coverage, path: coverage.xml}
          - {kind: coverage-tree, path: .fabrikant/coverage.tree}
      - name: ship
        type: git
        commit:
          add: [":/"]
          message: "test: coverage report"
      - name: quality
        type: shell
        inputs:
          - {kind: coverage, path: coverage.xml}
          - {kind: coverage-tree, path: .fabrikant/coverage.tree}
        env:
          SONAR_COVERAGE_STAMP: .fabrikant/coverage.tree
        cmd: bash scripts/sonar-scan.sh
```

- `artifacts: [{kind, path}]` — after a successful step each listed file is stored under its free `kind`
  name (e.g. `coverage`, `sarif`, `metrics`) together with the git tree hash of the worktree the step ran on.
  Paths are relative to the step workdir, must resolve inside it (symlinks included) and may not contain
  `.git`; `.`/`..` and absolute paths are rejected. The port's size limit applies (64 MiB); failures to store
  are warnings in the run log. Never put secrets in artifacts (they are not secret-scanned). Sandboxed steps
  return only the outputs staged by the sandbox, even when the repo ignores them (e.g. `coverage.xml`), and
  never fall back to a host file. When a run with a push branch ends, its step artifacts are copied to a
  branch-scoped namespace (project, branch, kind; latest producer wins, entries older than 30 days expire) before
  the run-scoped copies are deleted; paused runs keep them run-scoped until they end. Retention of other
  artifact kinds is tracked in #493.
- `inputs: [{kind, path}]` — before the step the engine places a stored artifact at `path` (relative to the
  step workdir, same containment rules as `artifacts`) **only if** its stored tree hash equals the current
  worktree tree hash. Otherwise the file is left absent and the run log says why (never stale data).
  Committing the unchanged tree between steps keeps the hash; a code change invalidates it. The run-scoped
  entry is looked up first and always wins when present (no branch lookup or provider call is made; run-scoped
  precedence keeps replay deterministic). Only when the run-scoped entry is missing does the step fall back
  to the branch scope, resolving the branch in this order: the run's own bound push branch; the PR head
  branch already in the run context (`pr_head_ref` from an `on_pr` run, or `pr_head_branch`); the PR head
  branch read through the code-host provider from the repository and PR number supplied by the step or run
  context, else from the project's `github` and the number in `pr_url`. A branch-scope entry is validated
  like a run-scoped one (same payload decoding and exact tree-hash match); a miss, tree mismatch, expired or
  invalid entry, unresolved branch or provider failure leaves that input absent, logs the reason and never
  fails the step. A restored branch-scope input is staged for a sandboxed step like a run-scoped one.
- **Consumers of the coverage artifact:** `sonar-scan.sh` reuses `coverage.xml` when the report is stamped
  for the current worktree tree via `SONAR_COVERAGE_TREE` (hash in the environment) or
  `SONAR_COVERAGE_STAMP` (path to a file holding the hash). `sonar-scan.sh --tree-hash` prints the hash and,
  when `SONAR_COVERAGE_STAMP` is set, writes it to that file (creating parent directories). An absent or
  stale stamp runs the tests instead; the same script also writes the current tree hash back to
  `SONAR_COVERAGE_STAMP` after a successful test run. A full runnable spec lives in
  `src/fabrikant/examples/coverage-artifacts.fabrikant.yaml`.

## Step images (`image:`)

Shell and agent steps may name a sandbox image; the most specific level wins (ADR 0054, amendment
2026-12-09 and its 2026-12-11 addition). Every level is a name the operator maps with
`FABRIKANT_SANDBOX_IMAGE_<NAME>`, never an image reference. An image for an agent step must contain that
agent's CLI; credentials never live in an image (they reach the step through the env allowlist, ADR 0050).

| Level | Set by | Applies to |
|---|---|---|
| step `image:` | spec | that step's executions |
| `sandbox.image` | spec | every isolated step of the project without its own `image:` |
| `FABRIKANT_SANDBOX_IMAGE` | operator | everything else |

The image only applies where the step runs isolated: a shell step needs `sandboxed: true`, an agent step a
backend (a legacy `cmd` runs on the host).

## Sandbox resources (`sandbox:`)

A spec's `sandbox:` block sets the resources of all its isolated steps:

| Key | Default | Meaning |
|---|---|---|
| `memory`, `cpus` | `FABRIKANT_SANDBOX_MEMORY`, `FABRIKANT_SANDBOX_CPUS` | limits |
| `memory_request`, `cpu_request` | `128Mi`, `100m` | Kubernetes requests: what the scheduler reserves on a node (the Docker runtime ignores them) |

Sizes are written as Docker or Kubernetes write them: `memory` as `8g`, `1.5g`, `512m` or `2Gi`, `cpus` as `2`, `0.5` or
`500m`. Any other value is a spec error. With the Docker runtime `/work` is a tmpfs that counts against the memory limit,
so `fabrikant validate` warns about a `memory` below `FABRIKANT_SANDBOX_WORK_SIZE`.

With the small default requests, a node that already runs several agents still looks almost empty to the scheduler.
Requests close to the real use make it count them. A request must not exceed its limit; validation rejects that. A
pod whose request fits on no node stays pending and fails after `FABRIKANT_K8S_STARTUP_TIMEOUT`.

## Agent results: base commit and `result_branches`

A sandboxed `agent` step's result is accepted only when its commits descend from the base commit (the
worktree commit at exchange start) **or** from a branch named in `result_branches` (ADR 0054). Otherwise
the result is rejected with:

> Result rejected: does not descend from the base commit

**Preferred setup: check the branch out before the agent starts.** A separate `git` step checks the branch
out, so the worktree (and therefore the base commit) is already on it when the agent runs. The prompt does
not need to check anything out, and the agent's commits descend from the base commit:

```yaml
loops:
  reply:
    triggers:
      - type: on_pr
        repo: owner/name
    steps:
      - name: prepare
        type: git
        branch: "{pr_head_ref}"      # checked out before the agent starts
      - name: fix
        type: agent
        backend: opencode
        model: <model>
        prompt: "Fix the review findings on this branch."
```

**Alternative: the prompt checks out the branch itself.** If the agent must run `git checkout` inside its
sandbox (e.g. the prompt works on `origin/{pr_head_ref}`), name that branch in `result_branches` so its
head on the host is pinned as an allowed ancestor at exchange start:

```yaml
loops:
  reply:
    triggers:
      - type: on_pr
        repo: owner/name
    steps:
      - name: fix
        type: agent
        backend: opencode
        model: <model>
        prompt: "Check out origin/{pr_head_ref} and fix the review findings."
        result_branches: ["{pr_head_ref}"]
```

An unresolved branch template or a branch the host does not know is skipped, so only the base commit
counts then. `result_branches` values are branch names (not refs), templated with run variables; the host
looks up `refs/remotes/origin/<name>` at exchange start.

## `ci_run`

Starts a CI run and waits for its result. On GitHub, the first supported host, `workflow` names a GitHub Actions
workflow that declares `on: workflow_dispatch`:

```yaml
ci_identity: ci_starter                  # project key: a GitHub App, see "Setup" below
loops:
  eval:
    steps:
      - name: eval
        type: ci_run
        approval: true                   # required
        workflow: eval.yml               # literal; GitHub requires a workflow file name
        ref: main                        # literal: whose version of the workflow runs
        ci_inputs: {branch: "{pr_head_ref}", sha: "{pr_head_sha}"}
        timeout: 10800
        gate: false                      # optional: a red run does not fail the loop
```

- An input whose run variable is not set fails the step, unless `optional_inputs: [name]` lists it: then it is left out
  and the workflow's own default applies. A name that is not in `ci_inputs` is refused when the spec loads, and so is a
  `ref` that git does not accept (`a..b`, a trailing `/`, `x.lock`).
- The code host decides whether `workflow` is required and which names are valid; a wrong one is refused when the spec
  loads. GitHub requires the file name of a workflow, without a path.
- Only `ci_inputs` may use run variables; the approval card shows exactly the inputs that are sent, each value as a JSON
  string. An empty value is left out. The workflow must treat them as untrusted.
- Later steps can use `{ci_run_url}` and `{ci_conclusion}`, whose values are the same on every code host. The step summary
  shows the host's own value:

  | `{ci_conclusion}` | Meaning | Step |
  |---|---|---|
  | `success` | the run is green | passes |
  | `failure` | the run is red | fails as `outcome` |
  | `canceled` | the run was cancelled | fails as `environment` |
  | `other` | any other end, e.g. GitHub's `timed_out`, `skipped` or `action_required` | fails as `environment` |
  | `timed_out_waiting` | the wait ended first: still running after `timeout`, or its state cannot be read | fails as `environment` |

- While waiting, network errors, server errors and rate limits are tried again until `timeout`. A permanent error (GitHub:
  HTTP 401, 403 or 404, e.g. a deleted run) fails the step at once; a retry reads the same CI run again.
- Cancelling the fabrikant run stops the wait, not the CI run.
- The step starts at most one CI run, over all retries and resumes of the fabrikant run: it records the CI run's id
  before it waits, and a retry or resume waits for that run, also when it has already finished. If it is unknown whether
  the start worked (a broken connection, a server error, an answer without a run id), a retry fails and starts nothing.
  If the start was definitely refused (GitHub: HTTP 401, 403, 404 or 422, e.g. a wrong `ref`), no CI run exists and a
  retry starts one. To start another CI run, start a new fabrikant run.
- A retry whose filled-in inputs differ (a changed spec, or an input that names the attempt, such as `{run_id}`) also
  waits for the CI run already started. The run log and the step summary then say that the result belongs to the run
  started with other inputs. The step output keeps a digest of the inputs that were sent, not their values.
- It cannot be a `verify` check, and `ci_identity` must differ from `push_identity`. Setup:
  [configuration](configuration.md). GitLab is not supported.

## `pr_merge` and merge queues

When the base branch requires a GitHub merge queue (a ruleset's `merge_queue` rule or classic branch protection's
"Require merge queue"), GitHub refuses a direct merge
(HTTP 405 "Changes must be made through the merge queue"). `pr_merge` then adds the PR to the queue instead
(GraphQL `enqueuePullRequest`, with `expectedHeadOid` = the head the step read, so a head that moved after the
approval is never queued). Before enqueueing (in `always`, `auto` with a queue, and after a direct-merge refusal),
the step runs the same breaking-marker check and `breaking_mismatch` decision as a direct merge and lists the
breaking commits and whether the PR text marks a break in its output and run log: `fail` fails the step as an
`outcome` naming the breaking commits and enqueues nothing; `host` and `pr` enqueue unchanged and log the ignored breaking
commits; `ask` pauses on the same decision request (breaking commits with short sha, subject and footer text, plus
the current PR title) and on resume re-reads and re-checks the PR before enqueueing; `commits` edits the PR title
to add `!` for a Conventional Commit subject (`fix: x` → `fix!: x`, `feat(api): x` → `feat(api)!: x`), leaves a
non-Conventional title unchanged with a log note, and logs that the queue cannot set the squash body and its
footers. A failed title edit fails the step as an `outcome` before enqueueing. When commits and PR text agree the
step enqueues unchanged; a PR already queued or merged is reported as before without re-running the check or editing
its title. When the step merges the PR that triggered the run, that head must also be the trigger's
`pr_head_sha` — the commit earlier steps checked — or a head the run pushed itself and checked again: a `pr_review`
fix round it approved (context variable `pr_verified_head_sha`) or the step's own update-branch. Anyone else's push
after the trigger is an `outcome` failure ("head moved"), nothing is queued, and the next run checks the new head. The
direct merge and `update_branch` use the same checked head (a gate-approved head takes precedence): the direct merge
pins the merge API to it, `update_branch` starts from it, the pre-merge checks wait re-checks it, and a moved head
fails `outcome` naming both heads without merging. A run without a recorded checked head for the PR being merged
(for example a manual run with only `pr_number`) merges the current head as before. GitHub creates the merge commit, so it is signed (`required_signatures` stays satisfied),
and it merges the PR once the queue's checks pass on the PR merged with the latest base.

| `queue` | Without a queue | With a queue |
|---|---|---|
| `auto` (default) | one read of the PR, then the direct merge as before | the first direct merge is refused (405); the step confirms the queue (GraphQL `Repository.mergeQueue`), remembers it for 10 minutes per repo and branch, and enqueues; later runs for that branch in the same process enqueue at once |
| `always` | `environment` failure, nothing merged | the queue is detected first (GraphQL, same cache), then the PR is enqueued; the merge API is never called |
| `never` | direct merge | `environment` failure that says the base requires a merge queue (no bare 405) |

**The step does not wait for the queue.** It passes as soon as the PR is in the queue, with the verdict `queued`
("queued in the merge queue (position N)") in the run log, the run record (`steps[].verdict`, the UI badge) and the
API. A queue can take up to its check timeout (60 minutes is common) per entry; holding a worker for that long would
block other runs, so the outcome is read by the next run on the PR instead:

| Next run finds | Step result |
|---|---|
| PR still in the queue | pass, `queued` ("already in the merge queue (position N) [STATE]"); nothing is enqueued twice |
| PR merged | pass, `merged` ("merged by the merge queue"; with `auto`: "already merged", from the read before the merge API — GitHub answers a merge of a merged PR with 200 `merged: true`) |
| queue removed the PR, no push since | fail (`outcome`), verdict `removed`, with GitHub's reason (`RemovedFromMergeQueueEvent.reason`, e.g. failed checks in the merge group, a conflict, a timeout) |
| queue removed the PR, a push or update-branch since | enqueued again (new head) |

A removed head is not queued again by fabrikant: an `outcome` failure is not retried by `retry.on: [transient]`, so
there is no tight re-enqueue loop. The PR's next change (a fix push, `update-branch`, conflict resolution) gives a new
head that the next run queues; a person can also re-add the PR on GitHub. An enqueue that GitHub refuses (moved head,
missing approval, not mergeable) is an `outcome` failure with GitHub's message. This holds for a queue the step
remembered, too: after a rejection it asks for the queue again (bypassing the cache), and only when the queue is gone does
it merge directly.

**Nothing reports a removal by itself yet.** The verdicts above need another run of `pr_merge` on the same PR. The
`develop` and `hotfix` templates are triggered by issues and never run again on their PR, so when the queue removes a
PR they queued (failed merge-group checks, a conflict, a timeout), the run stays green and the PR stays open until
someone looks. Watch the queue on GitHub (or its notifications) for such PRs; a watcher that reacts to GitHub's
`dequeued` event is planned (#417). Do not add a loop that re-runs `pr_merge` on every PR update to close the gap: it
would also queue PRs nothing in that loop checked.

The queue cache lives in the process that runs the step. The local worker keeps it between runs; on Kubernetes every
step runs in a new job, so each `auto` run without `update_branch` pays one refused merge (405) before it enqueues.

With a queue the queue's merge method applies: a `method` that differs from it is a warning (`⚠` in the run log, a
note in the summary). `update_branch: true` is skipped with a note: the queue already tests the PR merged with the
latest base.

**Update-branch loops.** A merge queue gives what "require branches to be up to date before merging" gives, without
updating each PR branch. A loop that keeps PRs current (e.g. `pr-status.py sync-base` on a cron) should therefore:

- never update a PR that is in the queue: `update-branch` gives it a new head, and GitHub drops it from the queue.
  `sync-base --merge-queue keep` does that (action `queued`);
- usually not update behind PRs at all: `sync-base --merge-queue skip` also leaves behind PRs to the queue (action
  `queue_managed`). Conflicts are labelled in both modes, since the queue cannot merge a conflicting PR. Keep updating
  (`keep`) only while the branch protection still requires up-to-date branches outside the queue.

Without `--merge-queue`, `sync-base` behaves as before and asks GitHub nothing more.

**GitLab:** merge trains are not supported yet. `queue: auto` merges directly as before; `queue: always` fails with
"merge trains are not supported", never a silent direct merge.

## `issue` step

Deterministic issue operations over the code host's REST API (ADR 0018; GitHub, or GitLab with the limits in
[configuration](configuration.md#gitlab)). All string fields are `{vars}`-substituted
and go to the API as a JSON payload — never through a shell, so untrusted text (LLM output, issue body) is safe.

| Field | Applies to | Meaning |
|-------|------------|---------|
| `action` | all | `create` \| `create_from_file` \| `edit` \| `label` \| `close` \| `list` \| `block` |
| `repo` | all | `owner/name`; default: project-level `github:` |
| `number` | `edit`, `label`, `close`, `block`, `create_from_file` (`list`: omitted) | Issue number; default: variable `issue_number`. For `create_from_file` it is the parent issue (default: the run's `issue_number`, left unchanged by the step). `"{pr_number}"` acts on the run's pull request with `edit`, `label` and `close` (on GitLab: the merge request, not the issue with the same number) |
| `file` | `create_from_file` | JSON file path relative to the step workdir (absolute paths and paths escaping the workdir are refused) |
| `title` | `create` (required), `edit` | Title |
| `body` | `create`, `edit` | Body; with `edit` + `append: true` appended to the existing body |
| `labels` | `create`, `label` | Add labels (list or `"a,b"`); GitHub creates unknown ones |
| `remove_labels` | `label` | Remove labels (a missing label is not an error) |
| `state` | `edit`, `list` | `open` \| `closed` (`list`: which issues, default `open`) |
| `comment` | `close` | Reason, posted as a comment before closing |
| `state_reason` | `close` | `completed` \| `not_planned` \| `duplicate`; empty = GitHub default `completed` |
| `duplicate_of` | `close` | `#N`: close as a duplicate of #N; issues blocked by the duplicate are blocked by #N instead (ADR 0031) |
| `dedup_key` | `create` | Optional key (substituted); an open issue in the same repository with that hidden marker, written by the step's own login, gets one comment with this run's title and body instead of a new issue — nothing else changes on it, and the emit variables name the existing issue. Without a key (or empty after trimming), `create` always opens a new issue. A lookup/comment failure or an unknown own login, or a key with a placeholder that has no value, fails the step without creating anything; a lookup cut off at its page limit creates the issue and logs a warning. Dedup markers quoted in `body` are removed |
| `emit`, `inherit_labels` | `create` | Target variable for the new number (default `issue_number`); take over labels from the list that issue `number` carries (e.g. priority) |
| `append`, `unless_contains` | `edit` | Append to the body; no-op if the marker is already in the body (idempotency) |
| `only_if` | all | `{var: value\|[values]}` — no-op unless every variable has one of the values |
| `skip_if_empty` | all | `[vars]` — no-op if all the named variables are empty |
| `labels`, `limit`, `emit` | `list` | Filter, upper bound (default 100, most recently updated first), target variable (default `issues`): one line `#N [labels] title — body excerpt` per issue (ADR 0031) |
| `blocked_by` | `block` | `"#12, #14"` → native GitHub "blocked by" dependencies (ADR 0031); missing/closed issues and PRs are skipped, max. 5; sets `blockers` |

`create` sets `issue_number` and `issue_url` for follow-up steps and registers a newly created issue in `created_issues`
(the run's tier gate lists them — see [runs.md](runs.md#verdict-business-result)).

`create_from_file` files a JSON array of entries as sub-issues of the parent `number` (default: the run's
`issue_number`), gives them the parent's milestone and links every `depends_on` dependency with a native
`blocked_by` relation (ADR 0031). On GitLab created issues are linked to the parent as related issues and
inherit its milestone; hosts without native links carry `Part of #N` in the body and every `Blocked by #N`
dependency is an explicit body line. Each entry is an object with only these keys:

| Key | Required | Meaning |
|-----|----------|---------|
| `title` | yes | Non-empty string, not starting with `#` |
| `body` | no | String (default: empty) |
| `labels` | no | Array of label strings (default: none) |
| `depends_on` | no | Array of earlier entry indices (integers) or existing open issues as `"#N"` (default: none) |

Forward, self and duplicate dependencies are invalid, as is a `#N` that does not exist, is closed or is a PR.
The whole file is validated before anything is created; limits are 1,000,000 bytes, 100 entries, 256 title
characters and 65,536 body characters. Invalid files fail the step with `outcome` and create nothing.
With `approval` on the step, the gate text previews the file path and its structurally validated entry titles
and dependencies (or that the file is structurally invalid) by reading the file at gate time, creating or
changing nothing; `#N` existence, open state and not-a-PR are checked against the host after approval, before
anything is created, and the whole file is validated again before the first creation after approval.

Each created body carries a per-entry marker naming the parent and entry index, so a retry creates only
missing issues and completes missing sub-issue/related-issue, milestone and `blocked_by` links (or explicit
body lines) without duplicates. All created (and recognised) issues are registered in `created_issues`; the
parent's `issue_number` is unchanged.

```yaml
- {type: issue, action: create, repo: o/r, title: "refactor: {t}", body: "{b}", labels: [refactor]}
- {type: issue, action: create_from_file, repo: o/r, file: slices.json}
- {type: issue, action: label, repo: o/r, number: "{issue_number}", labels: [ready], remove_labels: [needs approval]}
- {type: issue, action: close, repo: o/r, number: "{issue_number}", comment: "Duplicate of #65"}
```

**Auth:** `GITHUB_TOKEN` (env or `FABRIKANT_ENV_FILE`, developer identity as with `pr`; GitLab: the builder
(`dev`) role's project access token or its fallback, [configuration](configuration.md#gitlab)). The token ends up in no
step result; logs and run records are additionally protected by secret masking (`[REDACTED]`). Error → step
`fail` with the HTTP status.

## `review` example

```yaml
# Builder (e.g. opencode with model A) …
- {type: agent, name: build, backend: opencode, endpoint: "…", model: "model-a", prompt: "…"}
# … then the cold critic with model B (must be ≠ A, otherwise the step fails)
- {type: review, name: critique, backend: opencode, endpoint: "…", model: "model-b"}
# … only after that the PR step
```

The reviewer sees only the review target (fresh context, no bias). Unreadable verdict output fails the step — no
silent pass. The same applies to an invalid `acceptance` field (ADR 0013). In the `pr_review` step the ACs of the
linked issue go into the reviewer's prompt as untrusted data; at least one `unmet` criterion forces
`changes_requested` (bounded fix rounds), `unverifiable` doesn't block but is traceable in the review text and
in the run record.

**Findings without text never surface.** A finding dict may carry its text under a common alternative key
(`description`, `title`, `finding`, `message`, `body`, `detail` — local models deviate from the JSON contract);
the first non-empty value is mapped to `text`. A finding with no text under any of the keys makes the verdict
invalid — the same holds for a prose entry (a finding that is not a dict) that is empty, whitespace-only or
`null`: `pr_review` retries the round a bounded number of times (like an unparseable verdict), `review` fails
the step — so neither the posted review nor a fix round ever receives an empty `- [severity]` line.

**Review sessions don't change the run.** The reviewer of a `review` or `pr_review` step only answers with a
verdict. Whatever its session changes in the run worktree (files, index, `HEAD`; also what the sandbox copies back)
is discarded afterwards and named in the run log, so a `pr_review` fix round can't commit it. Ignored files are left
alone. In a project without a `repo` block the run works in your own checkout; there the changes are only reported.

## `extra_context` (all LLM nodes)

Additional prompt context for `llm`, `agent`, `review`, `pr_review` (review and fix prompt) and `human_gate`. At
project level it applies to all these steps; a step adds to it (same `name` → the step wins),
`extra_context: false` turns it off.

```yaml
extra_context:                       # project level
  - {name: agents_md, file: AGENTS.md, trusted: true}
loops:
  develop:
    steps:
      - name: review
        type: pr_review
        repo: owner/name
        model: <review model>
        extra_context:               # step level, adds to agents_md
          - {name: quality, cmd: "bash scripts/sonar-scan.sh --pr {pr_number}", trusted: true}
          - {name: threads, cmd: "python3 scripts/pr-status.py threads {pr_number} --repo o/r"}
```

Exactly one source per entry: `file` (relative to the step workdir — `workdir:` on the step, otherwise the run's
—, must not leave it), `cmd` (`sh -c` in the step workdir, stdout only, `timeout` default 300 s; placeholders
only for trusted values as in the `shell` step) or `value` (template). **The default is untrusted**: the content
is marked as data, as with `untrusted:`. `trusted: true` only for repo-owned files and tool output — issue text
or PR comments stay untrusted. `<untrusted`/`<context` tags in the content are neutralized (`&lt;`) so text can't
close or fake a block. Sources are reloaded on every prompt build (`pr_review`: per round). A source that can't
be loaded doesn't abort the step; the block names the reason, the log warns. Budget: `max_chars` per source
(default 50,000 characters), all sources of a prompt together at most 120,000 characters — in spec order, what
doesn't fit is truncated or omitted (log warning). Checks in a `verify` step get the project context like
top-level steps. The loop templates `develop` and `review-pr` pass it through to their LLM steps via the
parameters `builder_context`/`review_context`.

A non-empty run note (`note` at run start) is **always** delivered to LLM prompts (`agent`, `review`, `pr_review`
review and fix rounds, `llm` and gate-fix sessions), regardless of `extra_context` settings (`extra_context: false`
does not suppress it). Prompt tags in the note are neutralized. A note from the run API, the CLI, the scheduler or
chat is appended as a trusted `## Operator instructions` section. A note from an MCP `start_run` is untrusted data
(an MCP client is an agent actor) and is delivered as a marked `<untrusted name="note">` block with the warning
notice, like an untrusted `extra_context` source — never as operator instructions. If the prompt template contains
`{note}`, the note is rendered at that position once instead of being appended (for an MCP note, as the marked
untrusted block); a start variable named `note` cannot change that trust.

For the `sonar-scan.sh --pr` quality report used above see [sonarqube.md](sonarqube.md#pr-mode-quality-report-in-the-review).

## `state` examples

```yaml
# Remember the last processed PR state (cron loop, idempotent)
- {type: state, name: last, action: get, key: last_pr_head}
- {type: state, name: mark, action: set, key: last_pr_head, value: "{pr_head_sha}"}

# Round cap: increment a counter, the loop stops when >= 5
- {type: state, name: bump, action: add, key: rounds, value: "1"}

# Maintain a list (non-numeric value → append)
- {type: state, name: seen, action: add, key: seen_issues, value: "{issue_number}"}
```

The state lives under `state/<project>.json` in the project root (default) — deliberately **deterministic** (no
agent access), so cron loops cleanly recognize repeated runs. Path traversal outside the project root is blocked.

## Gates, approval and tiers

**`gate`** (per step, default `true`): controls what a step failure does. `gate: true` → the loop aborts
immediately (run = `fail`). `gate: false` → the failure is noted, the loop continues, the run ends as `fail` at
the end. Useful for "best-effort" steps (e.g. optional cleanup or notification steps) that shouldn't block the
rest of the loop.

Every step can have `approval: true` → the run pauses **before** this step with status `needs_approval`, waiting on
a `step_run` decision request ([run gates](runs.md#run-gates-step_run-requests)). Approve on the request's page in
the approvals inbox, with `fabrikant approve <run_id>` or `POST /api/approve`. Rejecting needs a note that says why
(`fabrikant reject <run_id> --note …`) and ends the run; the next run of the loop on the same issue or PR gets the
note. This
keeps the human completely out of the loop — stepping in only for the critical actions.

**Conditional gate** (ADR 0017): `approval_when: {label: [needs approval, close]}` pauses only if the run
variables match (AND across variables, OR across values; missing variable → no gate). Can't be combined with
`approval: true`. An unmet `approval_when` doesn't replace the tier gate.

**Reason:** `approval_reason: "{reasoning}"` (a template with run variables, e.g. from a previous `llm` step)
appears in the approval context (UI, chat, log) as the **why** — next to the **what** (action derived from the
spec) and the satisfied **condition**. If a referenced variable is missing, the line is omitted.

**Risk tiers** (per loop: `tier: 1-4`): T1 runs through automatically after green checks; T2+ ends with a
synthetic tier approval step (`needs_approval`), even if no single step has `approval: true`. The mapping lives
in one function — P1/P2 extend it instead of scattering logic.

### Protected paths and `git_push` requests

A project can keep paths out of the reach of an agent's push (ADR proposal 0078, stage 1):

```yaml
push_identity: workflow_pusher            # code-host identity that pushes an approved patch
protected_paths:
  - {paths: [.github/workflows], action: decide}
  - {paths: [deploy/secrets/], action: block}
```

Every push fabrikant makes is decided by one push policy (`pushpolicy.evaluate`): `git` steps, the fix rounds of
`pr_review`, relay pushes, `python -m fabrikant.push` and the push of an approved `git_push` request. A path is
covered when it or a parent directory matches a glob (globs as in relay's `allowed_paths`, relative to the repository
root); a glob that can never match a repository path fails validation.

- **One branch per run:** a run pushes only to its bound branch. The engine binds it at run start and stores it on
  the run (`push_branch`, immutable): the branch of the loop's `git` steps (a `git` step with `push` pushes the
  branch of the last `git` step with a `branch`, up to itself), resolved with the trigger variables; for a
  `pr_review` fixer without such a step, or an `on_pr` loop without pushing steps, the pull request's head. A
  push to another branch, or by a run whose template did not resolve, is refused. A resumed run never binds from
  its variables (they hold step, LLM and agent outputs); only the pull request's head from the code host's answer
  binds it then. A loop whose pushing steps name different branches fails validation, as does a pushing step
  (`git` with `push`, `pr_review` with fix rounds) after a `detach: true` checkout: a detached HEAD has no branch.
  A template whose variables one of the loop's triggers does not pass is warned about at load (runs that trigger
  starts stay unbound). Start variables are as trusted as whoever starts runs: a manual, API or MCP start passes
  `initial_vars` and so picks the branch within the template ([security](security.md)).
- **Protected branches** are never pushed: `protected_branches` (project key, names or globs) ∪ the repository's
  default branch (asked from the code host) ∪ `main`/`master` ∪ branches GitHub rulesets restrict
  (`pull_request` or `update` rules). The step-level `protected` key is deprecated and has no effect.
- **The net patch decides:** the paths of the run's own change count, not those of the single commits. The own
  change is the diff to the head from the push base merged with every published commit the pending commits merge in
  — so `main` merged into a PR branch (a `pr-conflict` loop) is not the run's change, but a conflict resolution or
  a reverted upstream change is. In the history, a merge counts only with what differs from the automatic re-merge
  of its parents. If only the pending history touches a protected path (changed, then reverted), the commits are
  squashed into one and pushed as usual — no request (the relay refuses instead: its commits are its session chain).
  The squashed commit has the head's tree, the push base and the merged-in published commits as parents (a merge
  stays a merge), the squashed commits' messages with their trailers once each, and is refused if that message
  contains a secret-shaped value. The branch moves only from the planned head: a commit made meanwhile refuses the
  squash instead of being lost.
- **`block`:** the push is refused; nothing is pushed.
- **`decide`:** nothing is pushed; a `git_push` decision request is made whose subject is the patch from the remote
  base — the push boundary: the remote branch head, or for a new branch the remote commit the pending commits start
  from; it must be on the remote (reachable from one of its branch heads) and an ancestor of the run's head —
  merged with the published commits the run merged in (`merged`, also published), to the run's head,
  with the head commit's message and a `Co-authored-by` for its author. A `git` step's run waits on it
  ([decision requests](runs.md#decision-requests-adr-proposal-0078)); `pr_review` fails its fix round naming the
  request (a non-blocking request: the run goes on, an approval still pushes); the relay and
  `python -m fabrikant.push` refuse (they cannot make one).
- **Review:** the request's page shows the patch per file, protected files first, each expandable to the full file
  (base + patch). A patch that cannot be shown whole and as text is refused: over `FABRIKANT_GIT_PUSH_MAX_CHARS`
  characters for patch and message together (default 200,000; a message over 10,000 characters is refused on its
  own), a binary change or one that `.gitattributes` makes non-text, a symlink or submodule change on a protected
  path, a secret-shaped value in an added line or the commit message (refused, not masked; removing a hardcoded
  secret is allowed), a rename or copy header (pushes are diffed without renames) or a patch that does not apply
  on its base.
  A request must name its run (`run_id`; over the API and MCP too) and push that run's bound branch; it is refused
  like any push for a `block` path or a protected branch, and when its patch touches no `decide` path (the push
  identity is used only where the policy asks for a decision) — at creation and again before the push. Which
  files a patch touches — for the policy, the protected marks and the symlink check — is read from the tree the
  patch produces on its base, not from the patch headers.
- **Approval:** the policy is checked again, then the patch is applied on its base and pushed as **one** commit (a
  merge of the `merged` commits, if any) through the code host as
  `push_identity` (signed by the host), fast-forward only, never forced; the commit message gets the trailer
  `Fabrikant-Decision: <request id>`, which lets a server restart find a push it did not get to record. The result
  (`decision_result`, the request's `result`) names the pushed commit sha. If the result differs from the run's own
  commit the request fails, if the remote moved it becomes `stale`. Intermediate agent commits never reach the
  remote. The run's local branch then follows the pushed commit, and the resumed `git` step reports the result.
  A rejection fails the step with the note. If the code host does not answer (e.g. the protected-branch check), the
  request stays `approved` and is retried in the background with backoff, then the run is woken.
- **Requirements:** a `decide` rule needs `push_identity` and a code host that can push as a separate identity
  (GitHub; [configuration](configuration.md#github-identity-and-commits)); otherwise the spec fails when it is
  loaded. While loading a spec, on server start and before a `git_push` request is made, fabrikant checks that the
  push identity's app installation reaches the project repository with `contents: write` and, when a `decide` rule
  covers workflow files, `workflows: write`: a missing installation or permission is a warning at load and a clear
  `environment` error before the request, naming the identity, the repository and what is missing. A failed token
  mint during an approved push records GitHub's own message in the request's result. Decision requests need the SQL
  run store.

The check is enforced for pushes in the server process (`git` steps, `pr_review` fixes, request effects), from the
project spec and the run record. Child processes (relay, `python -m fabrikant.push`) get the rules, the run's bound
branch and `protected_branches` through the environment variable `FABRIKANT_PROTECTED_PATHS`, which the process
itself controls: there the check is cooperative, not an enforcement boundary. Pushes that bypass fabrikant
(a shell step running `git push` with the builder token) are not checked; the code host covers only workflow files
(the everyday identity has no right to push them). An agent step also checks its own change before the next
step: a change under `.github/workflows/` without a `decide` rule routed through a configured `push_identity`
fails the step early as `outcome` (before lint/test); a push the code host refuses for the missing `workflows`
permission is `environment`, with the refused path and permission in the summary. One push path for every push is
issue #338.

**Locking** (ADR 0020, ADR 0028): each run of a loop works in its own git worktree and occupies one of the
project's `max_parallel` slots ([worktrees](operations.md#parallel-runs-and-worktrees-adr-0028)). A loop with
`worktree: false` instead gets an empty workdir per run and occupies no slot — it runs in parallel to all other
loops. Allowed only without `git`/`pr`/`agent`/`review`/`pr_review`
steps (spec validation). If the spec changes between slot selection and run, the run follows the current spec and
the run log notes the changed scope; scratch cleanup errors land in the run log.

## Substitution

In `cmd`/`env`/`text`/`prompt`: `{project}`, `{root}`, `{workdir}`, `{branch}`, `{head}`, `{loop}`, `{trigger}`,
`{run_id}`, `{fabrikant_home}` (installation home: runs, state, `fabrikant.env`), `{fabrikant_scripts}` (helper
scripts shipped in the package, e.g. `python3 "{fabrikant_scripts}/pr-status.py"` from any project; also mounted
read-only into the agent sandbox), `{fabrikant_python}` (the server's Python interpreter, for helper scripts that
import `fabrikant`) + all `env:` variables of the spec. `{branch}` is the project's `repo.branch` (or its override) while the run
worktree is detached, the checked-out branch if the worktree is on one when the run starts or resumes, and `-`
without a worktree. It does not follow a later `git` step. The older spellings `{fabrikant_home}/scripts/…` and
`{fabrikant_home}/.venv/…` work only where the home is a source checkout, not in the container image; `fabrikant
validate` warns about them and points at `{fabrikant_scripts}` and `{fabrikant_python}`. Trigger variables are
listed in [triggers.md](triggers.md).
