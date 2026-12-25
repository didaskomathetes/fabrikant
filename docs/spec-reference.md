<sub>📚 [Docs](README.md) › [Write loops](README.md#-write-loops)</sub>

# Spec reference

Machine-readable single source of truth: [`src/fabrikant/fabrikant-spec.schema.json`](../src/fabrikant/fabrikant-spec.schema.json).
This page is generated from it (`scripts/generate-spec-reference.py`) — do not edit by hand.

The schema checks the **structure** (types, enums, required fields, ranges) of the *expanded* spec
(after `vars:`/template/relay expansion). Semantic checks (backend registry,
cron-vs-retry intervals, alert route cycles, template parameters) additionally run in
`src/fabrikant/specs.py`. `fabrikant validate` runs both and warns about keys the schema doesn't know
(a typo or a key from a newer fabrikant version would otherwise silently have no effect).

The Status column says whether a field is required or optional. Types in `code`.

## Top-Level

A project spec (`*.fabrikant.yaml` / `*.fabrikant.json`) defines loops that run on the project `root`. `loops` is the only required field; all other fields are optional.

| Field | Type | Status | Description |
|---|---|---|---|
| `name` | string | optional | Project name. Defaults to the file name without suffix. Must not contain '::' (lock-key separator). |
| `root` | string | optional | Path of the project root the loops operate on (~ and env vars are expanded). Required for validation; defaults to the repo root for specs in .fabrikant/fabrikant.yaml. |
| `description` | string | optional | Human-readable project description (UI, docs). |
| `env` | object | optional | Extra run-context variables (string values) available as {name} in all steps. |
| `max_parallel` | → `numeric` | optional | Maximum parallel runs of this project (integer >= 1, default 3, ADR 0028). |
| `github` | string | optional | GitHub repo as owner/name. Default repo for on_issue/on_pr triggers, issue/pr steps and alerts. |
| `hosting` | string | optional | Code-hosting provider name, e.g. github, gitlab, or a registered third-party provider. Inferred from the repo host if omitted. |
| `gitlab_host` | string | optional | GitLab host for owner/name repos: a non-GitHub URL in the step's repo wins, then this key, then a non-GitHub URL in github, then FABRIKANT_GITLAB_HOST, else gitlab.com. git fetch/push authenticate with the GitLab token on this host only. |
| `gitlab_base_url` | string | optional | GitLab API base URL, e.g. http://gitlab.internal/api/v4 for an instance without https; overrides gitlab_host for API calls and git authentication. |
| `repo` | object | optional | Git repo of the project: every run gets a worktree detached on origin/<branch> (ADR 0028). |
| `github_env_file` | string | optional | Absolute path to a KEY=VALUE file with GitHub tokens (GITHUB_TOKEN, GITHUB_REVIEWER_TOKEN). |
| `commit_via` | `git` \| `api` | optional | How commits are made: local `git` (default) or signed commits via the GitHub API (ADR 0010 amendment). |
| `protected` | list of string | optional | Branch names the loops must not touch (legacy, informational — the engine does not enforce it; use `protected_branches`). |
| `protected_branches` | list of string | optional | Branches fabrikant never pushes, as names or globs (`*` also crosses `/`), ADR proposal 0078. Added to the repository's default branch (asked from the code host), `main`, `master` and branches the host's rulesets restrict (GitHub). Checked by every push: git step, pr_review fixer, `python -m fabrikant.push`, `git_push` requests. |
| `protected_paths` | list of object | optional | Repository paths an agent's push may not change on its own (ADR proposal 0078): every push fabrikant makes is checked. A path is covered if it or a parent directory matches a glob. `block` refuses the push; `decide` turns it into a `git_push` decision request that a human approves in the approvals inbox, after which the patch is pushed as `push_identity`. |
| `ci_identity` | string | optional | Code-host identity that starts CI runs for `ci_run` steps. On GitHub a GitHub App configured as <NAME>_APP_ID, <NAME>_APP_KEY_FILE, <NAME>_INSTALLATION_ID with only the permissions `Actions: read and write` and `Metadata: read`; it must not be the `push_identity`. Its token is minted per call (`actions: write` to start, `actions: read` for each poll) and never given to agents or steps. The token is not limited to one workflow: fabrikant's code starts only the step's `workflow`, and the app's installation limits the repositories. |
| `push_identity` | string | optional | Code-host identity that pushes an approved `git_push` request (needed by a `decide` rule). On GitHub a GitHub App configured as <NAME>_APP_ID, <NAME>_APP_KEY_FILE, <NAME>_INSTALLATION_ID; its token is minted per push and never given to agents or steps (ADR proposal 0078). |
| `notify` | object | optional | Alert channels for run events (run_failed, run_exhausted, run_passed). |
| `notify_events` | list of `run_failed` \| `run_exhausted` \| `run_passed` | optional | Legacy top-level form of notify.events. |
| `snapshot_files` | list of string | optional | Files next to the spec (paths relative to the spec directory) stored in each run's spec snapshot in addition to the prompt_file and scripts/... helpers a step names, e.g. a neighbour a named script loads. A missing file, a `..` path or a symlink out of the spec directory is refused. Stop-gap until the spec versions of ADR 0085. |
| `extra_context` | list of → `context_source` | optional | Project-level prompt context sources for LLM steps (ADR 0008). Step-level extra_context supplements these. |
| `retry` | → `retry` | optional | Retry policy for failed runs (ADR 0036). max: 0 disables retry. Loop-level retry overrides the project-level block. |
| `template_retry` | boolean | optional | true = loops that use a bundled template retry failed runs with that template's default policy; false = they do not. A `retry:` block of the loop or project replaces the default either way. Unset = false with a warning; the default becomes true in 0.6.0. |
| `vars` | object | optional | Spec-level variables substituted as {name} in all strings (ADR 0047). Keys must be identifiers and must not shadow reserved runtime variables (project, root, issue_number, ...). |
| `relay` | → `relay` | optional | Relay tasks (ADR 0037): long-running work as a chain of short audited sessions. Generates the loops relay-dispatch, relay-session and relay-audit. |
| `sandbox` | → `sandbox` | optional | Per-project execution overrides for this project's sandboxed steps; empty fields fall back to the deployment defaults (FABRIKANT_SANDBOX_*). |
| `loops` | object | required | Loop name -> loop definition. At least one loop is required. |

## Loop

A loop: a chain of steps started by triggers. Concrete loops need steps; template loops (pre-expansion) use use:/with:/insert: instead (ADR 0047).

| Field | Type | Status | Description |
|---|---|---|---|
| `description` | string | optional | Human-readable loop description (UI). |
| `steps` | list of → `step` | required | Ordered step chain. Every step stops the run on failure by default. |
| `triggers` | list of → `trigger` | optional | What starts the loop (manual, cron, on_file, on_issue, on_pr, on_webhook, on_alert, on_slack). |
| `worktree` | boolean | optional | false = no git worktree, empty scratch dir per run (ADR 0020); only allowed without worktree-requiring steps (git, pr, agent, review, pr_review). |
| `tier` | integer | optional | Risk tier as spec data (1 = lowest, 4 = highest); mapped to gates/approvals by a single mapping function. |
| `retry` | → `retry` | optional | Retry policy for failed runs (ADR 0036). max: 0 disables retry. Loop-level retry overrides the project-level block. |
| `access` | list of string / object | optional | Access profiles of the loop (ADR 0060 §4, §4a): a list of granted profile names, or a mapping profile → granted \| forbidden. Built-in profiles need no definition and are granted by default; `memory-read` lets the loop's agent sessions read project memory through the memory gateway (ADR 0095) — `memory-read: forbidden` turns that off. |
| `lane` | `default` \| `system` | optional | default = trigger runs wait for a slot in the worker pool (FABRIKANT_WORKERS). system = trigger runs use the system lane, a separate bounded pool (FABRIKANT_SYSTEM_WORKERS, default 2, with its own queue), so short housekeeping loops (token refresh, merge checks) never queue behind long agent runs. The lane's cap is the enforcement: beyond it, system-lane runs wait in the lane's queue. Shell steps without their own timeout get 120 s there. The step allowlist is descriptive, not proof that a loop is light: validation accepts only loops with worktree: false and light steps (shell without sandboxed, http, pr_merge, issue, notify, state, alert_route). |
| `max_parallel` | integer | optional | Maximum parallel runs of this loop across all issues/PRs (integer >= 1; default: no loop limit), e.g. 1 for a loop that uses a host-wide resource such as a docker compose stack with fixed names and ports. Applies on top of the project's max_parallel, also to worktree: false and lane: system loops. Same rules as the project slots: a trigger run over the limit is dropped (with reconcile it fires again on the next poll); manual, chat and API runs and approved resumes wait for a free loop slot without holding a worker and without asking again for approval; a run paused for approval holds no loop slot. Per fabrikant process (ADR 0028). |
| `exclusive_group` | string | optional | Loops with the same group never run at the same time for the same issue/PR (e.g. review-pr + pr-reply). A trigger run blocked this way is dropped like one over max_parallel (with reconcile it fires again on the next poll); queued manual runs and resumes wait. Like max_parallel and the per-loop dedup, the check for running runs is per fabrikant process (one process per project, ADR 0028); a run paused for approval holds its issue/PR across processes. |
| `use` | string | optional | Template loop (pre-expansion): name of a <name>.loop.yaml template (ADR 0047). Expanded before validation. |
| `with` | object | optional | Template loop (pre-expansion): parameter values for the template. |
| `insert` | list of object | optional | Template loop (pre-expansion): extra steps inserted after named template steps. Cannot be combined with own steps. |

## Step

One step of a loop. `type` selects the step kind; the per-type fields are listed under that type. Common fields (name, gate, approval, ...) apply to all types.

| Field | Type | Status | Description |
|---|---|---|---|
| `type` | string | required | Step kind: a built-in (shell, git, pr, agent, report, http, llm, notify, state, verify, review, pr_review, pr_merge, issue, human_gate, alert_route, escalation, ci_run) or a plugin registered via the `fabrikant.steps` entry point (ADR 0069); membership is checked at load time. |
| `name` | string | optional | Step name (run log, insert anchors, reports). |
| `gate` | boolean | optional | false = a failure of this step does NOT stop the run (default true). |
| `approval` | boolean | optional | true = pause the run for human approval before this step (ADR 0015). |
| `approval_when` | object | optional | Conditional approval (ADR 0017): mapping variable -> value or list of values; pauses only when the variable matches. Not combinable with approval: true. |
| `approval_reason` | string | optional | Template for the approval request text ({variables} allowed). |
| `failure_kind` | `transient` \| `environment` \| `outcome` | optional | Failure class (ADR 0035) for non-zero exit codes; shell steps only. A step that hits its `timeout` keeps this class (`unknown` when none is declared); its status stays `timeout` (ADR 0101, proposed). |
| `fix_round` | object | optional | shell: bounded gate-fix round (ADR 0097). On a failure classified `outcome` the gate's failing output is handed to the builder agent step named by `agent` as untrusted data; the agent fixes in the worktree, the gate is re-run, and success continues the run (to ship). Up to `max` rounds; the last failure fails the run as usual. A timed-out gate with class `outcome` gets its fix rounds too (ADR 0101, proposed). Default off (absent). |
| `done_marker` | boolean | optional | shell: true = a stdout line `::fabrikant-done::` (exit 0) ends the run successfully after this step (default false: the line stays ordinary output). Set it only on trusted gate steps. |
| `report_log` | boolean / string | optional | shell: opt-in path (relative to the step workdir, e.g. `.fabrikant-session/progress.jsonl`) of a JSON-lines structured test progress report (issue #674; true uses the default `.fabrikant-session/progress.jsonl`). Write it with the bundled pytest plugin `pytest -p fabrikant.pytest_plugin --fabrikant-report-log=<path>` (`test_start`/`test_end` with `nodeid`), or with pytest's `--report-log` format (a passed `setup` report starts a test, `call` ends it; failed/skipped `setup` starts and ends it). The engine reads only this structured file, never console text, and adds tests started/finished and running nodeids to `step.progress` events; malformed lines are ignored with a warning, a pre-existing stale file is ignored until rewritten or appended to, and exceeding the size cap clears running nodeids and sets `report_truncated`. In an effective `sandboxed: true` step the report file lives inside the sandbox and is not read from the host worktree; a warning is logged. |
| `progress_report` | boolean / string | optional | shell: opt-in path (relative to the step workdir, e.g. `.fabrikant-session/progress.jsonl`) of a JSON-lines structured test progress report (alias of `report_log`, issue #674; true uses the default `.fabrikant-session/progress.jsonl`). Write it with the bundled pytest plugin `pytest -p fabrikant.pytest_plugin --fabrikant-report-log=<path>` (`test_start`/`test_end` with `nodeid`), or with pytest's `--report-log` format (a passed `setup` report starts a test, `call` ends it; failed/skipped `setup` starts and ends it). The engine reads only this structured file, never console text, and adds tests started/finished and running nodeids to `step.progress` events; malformed lines are ignored with a warning, a pre-existing stale file is ignored until rewritten or appended to, and exceeding the size cap clears running nodeids and sets `report_truncated`. In an effective `sandboxed: true` step the report file lives inside the sandbox and is not read from the host worktree; a warning is logged. |
| `progress_log` | boolean / string | optional | shell: opt-in path (relative to the step workdir, e.g. `.fabrikant-session/progress.jsonl`) of a JSON-lines structured test progress report (alias of `report_log`, issue #674; true uses the default `.fabrikant-session/progress.jsonl`). Write it with the bundled pytest plugin `pytest -p fabrikant.pytest_plugin --fabrikant-report-log=<path>` (`test_start`/`test_end` with `nodeid`), or with pytest's `--report-log` format (a passed `setup` report starts a test, `call` ends it; failed/skipped `setup` starts and ends it). The engine reads only this structured file, never console text, and adds tests started/finished and running nodeids to `step.progress` events; malformed lines are ignored with a warning, a pre-existing stale file is ignored until rewritten or appended to, and exceeding the size cap clears running nodeids and sets `report_truncated`. In an effective `sandboxed: true` step the report file lives inside the sandbox and is not read from the host worktree; a warning is logged. |
| `test_progress` | boolean / string | optional | shell: opt-in path (relative to the step workdir, e.g. `.fabrikant-session/progress.jsonl`) of a JSON-lines structured test progress report (alias of `report_log`, issue #674; true uses the default `.fabrikant-session/progress.jsonl`). Write it with the bundled pytest plugin `pytest -p fabrikant.pytest_plugin --fabrikant-report-log=<path>` (`test_start`/`test_end` with `nodeid`), or with pytest's `--report-log` format (a passed `setup` report starts a test, `call` ends it; failed/skipped `setup` starts and ends it). The engine reads only this structured file, never console text, and adds tests started/finished and running nodeids to `step.progress` events; malformed lines are ignored with a warning, a pre-existing stale file is ignored until rewritten or appended to, and exceeding the size cap clears running nodeids and sets `report_truncated`. In an effective `sandboxed: true` step the report file lives inside the sandbox and is not read from the host worktree; a warning is logged. |
| `artifacts` | list of → `step_artifact` | optional | shell: files this step produces for later steps of the same run, stored after a successful step via the run-artifacts port with the worktree tree hash. Each entry is `{kind, path}`; kind is a free name (e.g. coverage) and path is relative to the step workdir. Never put secrets in artifacts; the port's size cap applies. |
| `inputs` | list of → `step_artifact` | optional | shell: artifacts this step needs from an earlier step, placed into the step workdir before it runs only when the stored artifact's worktree tree hash matches the current tree; otherwise the file is absent (never stale data) and the run log says why. |
| `helpers` | list of string | optional | shell (sandboxed: true only): extra script paths (e.g. companions next to `cmd`'s script) mounted read-only next to the referenced scripts, resolved like `scripts/...` references in `cmd`. Entries are literal (substituted values never add mounts); absolute and `..` paths are refused. |
| `extra_context` | list of → `context_source` | optional | Step-level prompt context sources for LLM steps (ADR 0008); false disables the project-level context for this step. |
| `cmd` | string | optional | shell: command (sh -c in the workdir; {variables} substituted). |
| `timeout` | → `numeric` | optional | Step timeout in seconds (>= 0; shell, http, llm, agent). ci_run: how long to wait for the run (>= 1, default 3600); the run itself goes on. |
| `env` | object | optional | shell: extra environment variables for the command. |
| `branch` | string | optional | git: branch to create/checkout (template allowed). |
| `commit` | object | optional | git: commit the worktree changes (add = pathspecs, message = commit message). |
| `fetch` | boolean | optional | git: fetch before checkout. |
| `push` | boolean | optional | git: push the branch after commit. |
| `track` | boolean | optional | git: track the branch. |
| `detach` | boolean | optional | git: check out the commit of `branch` on origin as a detached HEAD instead of creating a local branch. For read-only loops (review, scan, probe): never collides with another worktree that holds the branch. Not with `commit`, `push` or `track: false`. |
| `protected` | boolean | optional | git/pr_review: deprecated, no effect (a warning at load): protected branches are always refused; configure them with the project key `protected_branches`. |
| `repo` | string | optional | pr/pr_review/pr_merge/issue/human_gate/escalation/ci_run: GitHub repo as owner/name (default: project-level github:). |
| `title` | string | optional | pr: PR title. issue (create/edit): issue title. Templates allowed. |
| `body` | string | optional | http: request body (template allowed). |
| `head` | string | optional | pr: head branch (default: the run branch). |
| `base` | string | optional | git: a new `branch` starts at origin/<base> (fetched), default the workdir HEAD. pr: base branch (default: project base branch). |
| `labels` | string / list of string | optional | pr/issue: labels to set (list or comma-separated string). |
| `prompt` | string | optional | agent/llm: prompt text (template allowed). agent: exactly one of prompt/prompt_file. |
| `prompt_file` | string | optional | agent/review/pr_review: prompt file path (relative to the project root). pr_review: replaces the built-in review template. |
| `backend` | string | optional | agent/review/pr_review: agent backend name (default: installation default; must be a known backend). |
| `model` | string | optional | agent/llm/review/pr_review: model name. review/pr_review: required (must differ from the builder model, ADR 0003). |
| `endpoint` | string | optional | agent: backend endpoint override. |
| `connection` | string | optional | agent: named connection (ADR 0052) providing the backend credentials; unknown names are a warning, not an error (host state). |
| `variant` | string | optional | agent: backend variant. |
| `sandbox` | string | optional | agent with backend codex: `codex exec --sandbox` mode (default: FABRIKANT_CODEX_SANDBOX or workspace-write). pr_review: review rounds default to read-only. |
| `username` | string / number | optional | agent with backend opencode: server basic-auth user (default: FABRIKANT_AGENT_USERNAME or opencode). |
| `password` | string / number | optional | agent with backend opencode: server basic-auth password (default: FABRIKANT_AGENT_PASSWORD); with backend claude_code: the CLI's own credential instead of the server's, used only with the step's own auth_mode (without it the server's login applies and a warning is logged; a blank value counts as unset; a connection's secret uses the connection's auth_mode instead). Prefer the env var or a connection over a secret in the spec. |
| `auth_mode` | `api_key` \| `subscription` | optional | agent with backend claude_code: explicit authentication mode of the step's own password (`api_key` = Anthropic API key, sent as ANTHROPIC_API_KEY; `subscription` = claude setup-token OAuth token, sent as CLAUDE_CODE_OAUTH_TOKEN). Applies only to a password set on the step itself; when the secret comes from a connection, the connection's auth_mode decides, and without one the connection's secret is not used. Never derived from the secret's shape. |
| `tools` | string / list of string | optional | agent (claude_code, copilot): restrict the available tools. claude_code: hard limit on the built-ins that exist, passed to --tools (e.g. [Read, Grep, Edit]; MCP tools unaffected); copilot: --allow-tool value (default: all tools). |
| `available_tools` | string / list of string | optional | agent (copilot): hard limit on the tools that exist, passed to --available-tools (tool names, e.g. [view, glob, grep]). The run then never gets --allow-all-tools: approvals are tools (default: read), built-in MCP servers are off. pr_review: review rounds default to view, glob, grep. |
| `allowed_tools` | string / list of string | optional | agent (claude_code): pre-approval rules passed to --allowedTools (e.g. Edit(/.fabrikant-session/review/review.json)); the CLI then runs in dontAsk mode and denies calls that would prompt. Not an allowlist: calls needing no approval (reads, read-only Bash) and approvals from settings.json files still run; use tools for a hard limit. Default: acceptEdits + Bash. |
| `billing` | `api` \| `subscription` \| `unknown` | optional | llm/agent: billing kind (api = real cost, subscription = list-price equivalent only, unknown); overrides backend auto-detection. |
| `github_identity` | `dev` \| `reviewer` | optional | agent/shell: GitHub identity (token) for `gh`/`git` in the step (ADR 0010). Agent: pushes/PRs; shell: e.g. posting as the reviewer app. In a sandboxed shell step only this token enters the container. On agent and sandboxed shell steps the token is readable by what runs in them; from 0.3.0 this is a validation error unless the step opts in with `allow_agent_token: true`. |
| `result_branches` | string / list of string | optional | agent: branches (templated, e.g. ["{pr_head_ref}"]) whose head on the host (refs/remotes/origin/<name>, pinned at exchange start) the sandboxed result may descend from besides the base commit — for prompts that check out that branch in the container (#581, ADR 0054 amendment 2026-12-16). Unresolved or unknown branches are skipped. |
| `restart_on_lost_sandbox` | boolean | optional | agent: opt in to restarting the session after a sandbox lost midway (e.g. exit 75, a lost exec session) even when the step has `github_identity` (#1016). Without it such a failure keeps its runtime class (e.g. `transient`) but is marked `retry_blocked`, so a restart or run retry cannot repeat the agent's GitHub actions (pushes, comments, reviews, replies). A sandbox proven never-started restarts regardless of this setting. When a restarted session follows one that may have acted on GitHub, its prompt warns that the earlier session was interrupted and to check remote branches, comments and replies before repeating actions. |
| `allow_agent_token` | boolean | optional | agent/shell: opt in to the `github_identity` token being readable by the step (0.3.0, ADR 0054 amendment). Without this, a step with `github_identity` on an agent or sandboxed shell step is a validation error. Set to `true` only where the step cannot be split into a non-sandboxed part. |
| `image` | string | optional | Sandbox image NAME the operator configured (like sandbox.image; FABRIKANT_SANDBOX_IMAGE_<NAME>) for this step's executions; overrides sandbox.image. Never an image reference (ADR 0054, ADR 0075). Only takes effect when the step runs isolated (sandbox or Kubernetes): a shell step also needs sandboxed: true, an agent step a backend (its legacy cmd runs on the host). |
| `sandboxed` | boolean | optional | shell: run the command in the per-run agent container when FABRIKANT_SANDBOX is on (ADR 0054) — for steps that execute repo code (lint, tests). The container gets a clone of the worktree plus the remote default branch, the scrubbed agent env and the step's env:; changes come back via the checked bundle exchange. Without FABRIKANT_SANDBOX the step runs on the host. |
| `workdir` | string | optional | agent: working directory inside the worktree. |
| `permissions` | list of object | optional | agent (opencode): tool permission rules `{permission, pattern, action}` for the session. With rules, every built-in permission not named is denied. pr_review: review rounds default to read-only (read allowed; shell, edit, web, subagent, skill and outside-workdir permissions denied). |
| `retries` | → `numeric` | optional | agent: number of session restarts after the first attempt (integer >= 0, default 2). |
| `memory` | boolean | optional | agent: project memory exchange of the session (ADR 0095, default true): read through the memory gateway (unless the loop sets `access: {memory-read: forbidden}`) and propose changes in `.fabrikant-session/memory/requests.json`, scanned, shared with the run as unapproved notes and filed as `memory_change` requests after the run. `false` turns both off for this step. |
| `stale_after` | → `numeric` | optional | agent: seconds without progress before the session counts as stale (>= 0, default 900). |
| `text` | string | optional | report: report text (template allowed); logged, or written with write:. |
| `write` | string | optional | report: file path (inside the project root) to write the report to. |
| `url` | string | optional | http: request URL (template allowed). Required. |
| `method` | string | optional | http: HTTP method (default GET); pr_merge: squash \| merge \| rebase (default squash). |
| `headers` | object | optional | http: request headers. |
| `expect` | object | optional | http: expected response. |
| `emit` | string / object | optional | http: response parts to store as variables (variable -> body\|status). issue: name of the variable to store the result in (create: issue number, list: issue lines; default issue_number / issues). |
| `system` | string | optional | llm: system prompt. |
| `temperature` | → `numeric` | optional | llm: sampling temperature (>= 0). |
| `max_tokens` | → `numeric` | optional | llm: max completion tokens (integer >= 1). |
| `provider` | string | optional | llm: LLM provider (named connection, ADR 0052). |
| `schema` | object | optional | llm: JSON schema the response must match. |
| `untrusted` | list of string | optional | llm: variable names whose values are marked as untrusted data in the prompt (prompt-injection protection, guiding principle 7). |
| `message` | string | optional | notify: message text (template allowed). |
| `slack` | string / object | optional | notify: Slack webhook URL (string or {url: ...}). |
| `webhooks` | list of object | optional | notify: generic webhook targets (Datadog, CloudWatch, ...). |
| `action` | string | optional | state: get\|set\|add on the state file. issue: create\|create_from_file\|edit\|label\|close\|list\|block. (Other step types ignore the field; the per-type enum is enforced below.) |
| `key` | string | optional | state: state key (required). |
| `value` | None | optional | state: value to set/add (any JSON type). |
| `file` | string | optional | state: state file path (default: project state dir). issue (create_from_file): JSON issue file path relative to the step workdir (must not escape it). |
| `checks` | list of → `step` | optional | verify: check-list of steps that must all pass. |
| `target` | string | optional | review: review target (default: the worktree diff). |
| `max_rounds` | → `numeric` | optional | pr_review: max review/fix rounds (integer >= 0; 0 = review only, ADR 0039). |
| `max_findings` | → `numeric` | optional | pr_review: max findings per round (integer >= 1, ADR 0039). |
| `fix_backend` | string | optional | pr_review: backend for the fix rounds. |
| `fix_model` | string | optional | pr_review: model for the fix rounds. |
| `fix_variant` | string | optional | pr_review: backend variant for the fix rounds. |
| `fix_timeout` | → `numeric` | optional | pr_review: fix agent timeout in seconds (integer >= 1). |
| `fix_check_timeout` | → `numeric` | optional | pr_review: fix check timeout in seconds (integer >= 1). |
| `fix_checks` | list of string | optional | pr_review: shell commands that must pass after a fix round. |
| `allowed_mentions` | list of string | optional | pr_review: logins whose `@mentions` in agent text still notify (default: none; the PR author is always allowed). Other names get a zero-width space, images are not rendered. |
| `fix_checks_sandboxed` | boolean | optional | pr_review: run fix_checks in the per-run agent container when FABRIKANT_SANDBOX is on (ADR 0054), like a `sandboxed: true` shell step and without any GitHub identity. Without FABRIKANT_SANDBOX they run on the host. |
| `escalate_on_fix_failure` | boolean | optional | pr_review: when a fix_checks command is red (`outcome`), post a `fabrikant-escalate kind=exhausted` marker comment naming the check, its summary and the round's findings, and add the project's escalation label (no duplicate when the PR is already labelled). The run still ends `outcome`; environment/transient check failures do not escalate. Validation warns when no escalation loop for the PR's repository would start for the PR. |
| `comment_only` | boolean | optional | pr_review: post every verdict as a COMMENT review instead of APPROVE / REQUEST_CHANGES (the loop never approves or blocks a PR). |
| `fix_commit` | string | optional | pr_review: commit message of the fix rounds on the PR branch; `{…}` placeholders are substituted. Default: `fabrikant: review fixes ({run_id})`. |
| `pr` | string | optional | pr_review/pr_merge: PR number or owner/name#number. |
| `update_branch` | boolean | optional | pr_merge: update the branch before merging. |
| `queue` | `auto` \| `always` \| `never` | optional | pr_merge: merge queue handling. auto: merge directly, and enqueue once the host refuses a direct merge because the base requires a merge queue (remembered per repo and branch); always: detect the queue first and enqueue, fail without one; never: merge directly, a merge-queue refusal fails with a clear message. |
| `breaking_mismatch` | `host` \| `ask` \| `pr` \| `commits` \| `fail` | optional | pr_merge: with every mode except host, direct squash merges pass the PR's current title and body as the squash commit title and message (re-read at merge time); before enqueueing a PR into a merge queue the step runs the same check and decision, and with commits edits the PR title to add `!` (the queue cannot take a squash body or footers, which is logged; a failed title edit fails the step without enqueueing, and ask re-checks the re-read PR on resume); the step checks the branch commits for breaking markers (subject `type!:`/`type(scope)!:` or `BREAKING CHANGE:`/`BREAKING-CHANGE:` footer running to the end of its paragraph) against the PR text (title `!` before the colon or a body footer). When both agree the PR text is merged unchanged (including a marked PR text with or without breaking commits). On disagreement (breaking commits, unmarked PR text): host = merge and log the ignored breaking commits, and let the host build the squash title and message from its repository setting (default); ask = open a decision request listing the breaking commits (short sha, subject, footer text) and the PR's current title and pause the run instead of merging; on resume the PR is re-read: if the human corrected the PR text it is merged unchanged, if the human approved as-is the PR text is merged unchanged without a marker and the approval note is recorded with the run (the same checked mismatch — same PR, head and breaking-commit set — is not asked again, a new breaking commit asks again), and rejecting the request ends the run without merging (the default from 0.6.0); pr = merge the PR text unchanged and log the ignored breaking commits; commits = add `!` to a Conventional Commit squash title and append one deduplicated `BREAKING CHANGE:` footer per breaking commit in commit order (a `!`-only commit contributes its subject line; a non-Conventional title is left unchanged and logged); fail = fail the step as an `outcome` naming the breaking commits, without merging. A host without squash title/message support merges as today and logs that the PR text could not be passed, still running the check; if the commits cannot be read the check is skipped and the PR text is used. The step output and run log list the breaking commits (short sha and subject) and whether the PR text marks a break. |
| `delete_branch` | boolean | optional | pr_merge: delete the run's work branch on the host (and its local branch and tracking ref) after a confirmed merge, so a later feed starts from the base (default true; a failed deletion only warns). |
| `update_branch_checks_timeout` | → `numeric` | optional | pr_merge: seconds (integer >= 0) to wait for the required checks and review blockers on the head being merged — the head `update_branch` creates, or the current head without it — before merging (default 1800; 0 = don't wait, merge at once). Pending or missing required checks, a branch behind its base and host errors (5xx, 401, rate limit) are retried with backoff inside the timeout; when the timeout runs out with a blocker still there the step fails `transient`. A red required check, unresolved review threads (when the base requires conversation resolution, from rulesets or classic protection; or, when no readable source says whether resolution is required, when the PR stays `blocked` with all required checks green, no review blocker, and unresolved threads — the summary names them as the probable blocker), changes requested or a missing/dismissed required review, a conflict, or a push by someone else fail `outcome` at once. A host that reports no such signals keeps the old fallback. |
| `number` | string | optional | issue: issue number (for edit/label/close/block; default: the triggering issue). create_from_file: parent issue number (default: the triggering issue). |
| `remove_labels` | list of string | optional | issue: labels to remove. |
| `inherit_labels` | list of string | optional | issue (create): whitelist of labels inherited from the referenced issue (e.g. priority). |
| `limit` | → `numeric` | optional | issue: max items for list (integer >= 1, default 100). |
| `append` | boolean | optional | issue (edit): true = append the body to the existing one instead of replacing it. |
| `unless_contains` | string | optional | issue (edit + append): skip when the current body already contains this marker (idempotency). |
| `state` | `open` \| `closed` | optional | issue (edit/list): issue state (list default: open). |
| `comment` | string | optional | issue (close): comment posted before closing. |
| `state_reason` | string | optional | issue (close): close reason (completed \| not_planned \| duplicate; templates allowed, default: completed). |
| `duplicate_of` | string | optional | issue (close): close as duplicate of #N and re-hang blocker relations onto #N (ADR 0031). |
| `blocked_by` | string | optional | issue (block): issue references like '#12, #14' that block this issue (max 5, ADR 0031). |
| `prerequisite` | string | optional | issue (block): newly created prerequisite issue reference, always added to the blockers. |
| `only_if` | object | optional | issue: condition mapping variable -> value or list of values; the step is a no-op when any variable is missing or has none of the values (AND over variables, OR over values). |
| `skip_if_empty` | string / list of string | optional | issue: variable name(s); the step is a no-op when all of them are empty. |
| `max_files` | → `numeric` | optional | human_gate: diff heuristic — more changed files makes the gate critical (integer >= 1, default 40). |
| `max_lines` | → `numeric` | optional | human_gate: diff heuristic — more +/- lines makes the gate critical (integer >= 1, default 1500). |
| `keywords` | list of string | optional | human_gate: keywords that make the gate critical (default: GDPR/data-loss/migration terms). |
| `adr_paths` | list of string | optional | human_gate: paths whose touch always makes the gate critical (default: docs/adr). |
| `llm` | boolean | optional | human_gate: use an LLM critique in addition to the heuristics. |
| `always` | boolean | optional | human_gate: always pause for approval after running the check, even when it finds nothing critical (the request names critical reasons if there are any, otherwise that the loop always asks). |
| `routes` | object | optional | alert_route: alert category -> target loop (or none) (ADR 0045). Required; targets must be loops of this project and the route graph must be acyclic. |
| `workflow` | string | optional | ci_run: the workflow to start (literal, no variables). The code host decides whether it is required and which names are valid. GitHub: required, a workflow file name, e.g. eval.yml. |
| `ref` | string | optional | ci_run: branch or tag whose version of the workflow runs (literal, no variables; a name git accepts); use the protected default branch. |
| `ci_inputs` | object | optional | ci_run: inputs of the CI run; templates allowed. An empty value is left out, an unknown variable fails the step (see `optional_inputs`). |
| `optional_inputs` | list of string | optional | ci_run: names of `ci_inputs` that are left out when a run variable they use is not set, e.g. one that only a manual start passes. A name that is not in `ci_inputs` is refused. |
| `fallback` | string | optional | alert_route: target loop for unknown categories. |
| `item` | string | optional | escalation: the item to escalate (issue/PR reference, template allowed). |
| `label` | string | optional | escalation: label to apply (default: needs human, ADR 0059). |
| `grant_rounds` | → `numeric` | optional | escalation: fix rounds granted when a human answers (integer >= 0). |

## Trigger

What starts a loop. `type` selects the trigger kind; the per-type fields are listed under that type.

| Field | Type | Status | Description |
|---|---|---|---|
| `type` | `manual` \| `cron` \| `on_file` \| `on_issue` \| `on_pr` \| `on_webhook` \| `on_alert` \| `on_slack` | required | Trigger kind. |
| `cron` | string | optional | cron: 5-field cron expression (local time). A due minute a slow scheduler tick jumped over fires late, once (see docs/triggers.md). |
| `on_start` | boolean | optional | cron: fire once when the scheduler starts (default false). |
| `glob` | string | optional | on_file: glob pattern relative to the project root (default *). |
| `debounce` | → `numeric` | optional | on_file: seconds the newest mtime must be stable before firing (>= 0, default 60). |
| `repo` | string | optional | on_issue/on_pr: GitHub repo as owner/name (default: project-level github:; one of the two is required). |
| `labels` | list of string | optional | on_issue/on_pr: label filter (AND semantics). |
| `priority_labels` | list of string | optional | on_issue: labels used to sort candidates (first match wins, ADR 0021). |
| `exclude_labels` | list of string | optional | on_issue/on_pr: issues/PRs with any of these labels do not start the loop (ADR 0059). |
| `poll` | → `numeric` | optional | on_issue/on_pr/on_slack, on_alert with source datadog: poll interval in seconds (>= 0). |
| `reconcile` | boolean / `head` \| `updated` | optional | on_issue: fire for every matching open issue without a run record (ADR 0014). on_pr: true/false, 'head' (per head SHA, ADR 0023) or 'updated' (per observed PR state: one run per `updated_at` seen at poll time; several changes between two polls give one run). |
| `forks` | boolean | optional | on_pr: also start for PRs from forks (default false). Their text and diff come from outsiders; only enable it for loops whose agents hold no credentials. |
| `skip_blocked` | boolean | optional | on_issue with reconcile: true: skip issues with open 'blocked by' dependencies (ADR 0031). |
| `max_per_poll` | → `numeric` | optional | on_issue with reconcile: max runs started per poll (integer >= 1). |
| `states` | list of `open` \| `closed` | optional | on_pr: PR states to react to (default: open). |
| `secret_env` | string | optional | on_webhook/on_alert: name of the environment variable holding the shared HMAC secret (required, except for on_alert with source datadog). |
| `map` | object | optional | on_webhook: variable -> JSON path in the payload. |
| `replay_protection` | boolean | optional | on_webhook: require timestamp + nonce in the signature (replay protection, ADR 0058). |
| `source` | `sentry` \| `cloudwatch` \| `datadog` | optional | on_alert: alert source (required). sentry and cloudwatch send alerts to the alert route (secret_env); datadog is polled (token_env, monitors). |
| `monitors` | list of integer / string | optional | on_alert with source datadog: non-empty allowlist of Datadog monitor ids (required there). |
| `site` | `datadoghq.com` \| `us3.datadoghq.com` \| `us5.datadoghq.com` \| `datadoghq.eu` \| `ap1.datadoghq.com` \| `ap2.datadoghq.com` \| `uk1.datadoghq.com` \| `ddog-gov.com` \| `us2.ddog-gov.com` | optional | on_alert with source datadog: Datadog site; the API is https://api.<site> (default datadoghq.com). |
| `token_env` | string | optional | on_slack, on_alert with source datadog: name of the environment variable holding the bot token or Datadog access token (required there; the token itself never goes into the spec). |
| `channels` | list of string | optional | on_slack: non-empty whitelist of channel IDs like C0123ABC (required). |
| `pattern` | string | optional | on_slack: regex the alert text (message text plus block and attachment text) must match. |
| `max_pages` | → `numeric` | optional | on_slack: history pages per channel and poll (integer >= 1, default 20). |
| `max_alert_chars` | → `numeric` | optional | on_slack: alert_text is truncated beyond this (integer >= 1, default 4000). |

## Retry block

Retry policy for failed runs (ADR 0036). max: 0 disables retry. Loop-level retry overrides the project-level block.

| Field | Type | Status | Description |
|---|---|---|---|
| `max` | → `numeric` | optional | Number of ADDITIONAL attempts after the first run (integer >= 0, default 3). |
| `backoff` | list of → `duration` | optional | Wait before attempt 1..n; the last value applies to all further attempts (default 5m, 30m, 2h). |
| `on` | list of `interrupted` \| `transient` | optional | Failure kinds (ADR 0035) that may be retried (default: interrupted, transient). |
| `max_wait` | string | optional | Cap for a reported retry_after (default 24h). |

## extra_context entry

One prompt context source (extra_context entry): exactly one of file/cmd/value (ADR 0008). Untrusted by default; trusted: true only for repo-owned files and tool output.

| Field | Type | Status | Description |
|---|---|---|---|
| `name` | string | required | Variable name of the context block. |
| `file` | string | optional | File path relative to the step workdir (must not escape it). |
| `cmd` | string | optional | Shell command (sh -c) in the step workdir; only stdout counts. |
| `value` | string | optional | Template with {variables}. |
| `trusted` | boolean | optional | true = content is instruction; default false = content is marked as data (prompt-injection protection). |
| `timeout` | → `numeric` | optional | cmd timeout in seconds (>= 0, default 300). |
| `max_chars` | → `numeric` | optional | Per-source character cap (integer >= 1, default 50000). |

## Relay block

Relay tasks (ADR 0037): long-running work as a chain of short audited sessions. Generates the loops relay-dispatch, relay-session and relay-audit.

| Field | Type | Status | Description |
|---|---|---|---|
| `repo` | string | optional | GitHub repo as owner/name (default: project-level github:). |
| `allowed` | list of string | required | GitHub logins allowed to file relay tasks (briefs are agent instructions). |
| `bot_login` | string | required | Pinned bot identity for status comments (required). |
| `base` | string | optional | Base branch (default main). |
| `label` | string | optional | Issue label marking relay tasks (default: relay task). |
| `forbid` | list of string | optional | Labels that forbid a task. |
| `dispatch` | string | optional | Cron expression of the dispatcher loop (default */15 * * * *). |
| `builder` | → `agent_role` | optional | Backend/model of a relay role. |
| `reviewer` | → `agent_role` | optional | Backend/model of a relay role. |
| `max_session_minutes` | → `numeric` | optional | Session length cap from the brief (integer >= 1, default 35). |
| `verify_timeout` | → `numeric` | optional | Verify timeout in seconds (integer >= 1, default 300). |
| `verify_host_tokens` | boolean | optional | Without the sandbox: true = the verify command gets the host environment including the general hosting tokens, false = no GitHub/GitLab token and no token-file variable. Default false. |
| `audit_timeout` | → `numeric` | optional | Audit agent timeout in seconds (integer >= 1, default 1200). |
| `audit` | boolean | optional | Enable the audit loop (default true). |
| `retry` | → `retry` | optional | Retry policy for failed runs (ADR 0036). max: 0 disables retry. Loop-level retry overrides the project-level block. |
| `trail_archive` | object | optional | Where the session trail is archived before the branch goes (ADR 0037). |

## Step types: required fields

| Type | Required fields |
|---|---|
| `shell` | `cmd` |
| `http` | `url` |
| `llm` | `prompt` |
| `state` | `key` |
| `verify` | `checks` |
| `review` | `model` |
| `pr_review` | `model` |
| `alert_route` | `routes` |
| `ci_run` | `ref`, `approval` |

## Trigger types: required fields

| Type | Required fields |
|---|---|
| `on_webhook` | `secret_env` |
| `on_alert` | `source` |
| `on_slack` | `token_env`, `channels` |

_Generated from `src/fabrikant/fabrikant-spec.schema.json` — please make changes in the schema and re-run this script._
