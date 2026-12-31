<sub>📚 [Docs](README.md) › [Agents](README.md#-agents)</sub>

# Agent backends

Agent steps (`backend:` in the step) use a pluggable backend interface, the structural `AgentBackend` protocol in
`backends/port.py` (adapters do not inherit from it): `name`, `health()`,
`create_task(workdir, title, permissions) → session_id`, `send_prompt(session_id, prompt, directory)`,
`poll(session_id, directory) → {status, text, tokens, cost, tools}`, `cancel(session_id, directory)`. Dispatch:
`steps/agent.py` — `step.backend` (or `FABRIKANT_AGENT_BACKEND`) selects the backend;
`model`/`endpoint` come from the step or the environment. Legacy paths (without `backend`) are unaffected:
`step.cmd` (your own CLI via shell).

## Design notes

- **Model routing.** Cost follows the difficulty: small models for
  triage, strong models for the build, and a *different* model with fresh
  context (ideally a different vendor) for the review — the Cold Critic
  (ADR 0003). Model choice is configuration, not architecture
  (ADR 0022).
- **Interface history.** An early design draft
  proposed a frozen `AgentBackend` base class with
  `create_session`/`run`/`resume`/`health`/`budget`. That design was never
  frozen: the interface above is a structural protocol (no base class) and shaped by
  what the backends actually support. There is no per-session `resume`;
  recovery is run-level (ADR 0036). See the [roadmap](roadmap.md) for the
  full reconciliation.
- **Cost & usage.** `poll()` reports `tokens: {input, output, cache_read,
  cache_write}` (`fabrikant.tokens.TokenCounts`). `input` is the whole prompt
  *including* the cache share. An agent re-reads its context every turn, so
  on long sessions most of `input` is cheap cache reads. A 1M-token run can
  cost about $0.50; check `cost_usd`, not the token count. What each backend
  can report:

  | Backend | input/output | cache_read | cache_write | USD |
  |---|---|---|---|---|
  | `claude_code` | ✓ | ✓ | ✓ | ✓ (`total_cost_usd`) |
  | `opencode` (API + CLI) | ✓ (reasoning counts as output) | ✓ | ✓ | ✓ when opencode reports a cost (`0` = unknown, see below) |
  | `codex` | ✓ | ✓ (`cached_input_tokens`) | ✓ (`cache_write_input_tokens`) | – (credits/limits only in the rollout file, not in `--json`) |
  | `copilot` | – (only `premium_requests`) | – | – | – |
  | `llm` step, HTTP | ✓ | ✓ (`prompt_tokens_details.cached_tokens`) | ✓ where reported (`prompt_tokens_details.cache_write_tokens`) | – |

  Token usage is recorded for every run, whatever the billing. Usage without
  `cost_usd` counts as `unpriced_steps`, and the summed cost is then a lower bound.
- **Billing (`usage.billing`).** `cost_usd` is computed from API list prices.
  It is only real money when the CLI runs on an API key. On a subscription
  login it is an API-equivalent estimate, and the run uses up plan limits or
  credits instead (`fabrikant.billing`):

  | Backend | `api` when | `subscription` when |
  |---|---|---|
  | `claude_code` | `ANTHROPIC_API_KEY` passed (wins in `-p` mode), or the connection's secret has `auth_mode: api_key` | only `CLAUDE_CODE_OAUTH_TOKEN`, or the connection's secret has `auth_mode: subscription` |
  | `codex` | only `OPENAI_API_KEY` | only `CODEX_AUTH_JSON_B64` (ChatGPT login) |
  | `copilot` | – | always (premium requests) |
  | `opencode` (sandbox CLI) | connection has a secret (pay-as-you-go key) | endpoint is opencode Go (`/inference/go`) or the env declares the opencode account subscription (`FABRIKANT_LLM_<NAME>_SUBSCRIPTION`) |
  | `opencode` (serve), `llm` | – | – (provider-dependent: set it in the spec) |

  Anything else is `unknown`. A step can pin it with `billing: api |
  subscription | unknown`; for `llm` steps that is the only source. `cost_usd`
  is recorded only as far as the agent reports a real cost. opencode reports
  `cost: 0` for a model it has no price for (every custom-configured model) and
  when the endpoint charged nothing (opencode Go within the plan limits). For
  the sandbox CLI, fabrikant then prices the tokens itself when the connection's
  `models` entry for the model carries prices (`input`, `output`, optional
  `cache_read`/`cache_write`, USD per 1M tokens; missing cache prices bill at
  `input`) — the API list-price equivalent. Without such prices the run keeps
  `cost_usd` unknown, never a fake `0` (issue #289). The UI shows
  subscription cost as `≈ $x API-equiv. (subscription limit)`. Fabrikant cannot see how much of a plan limit is left. Codex reports a
  reached workspace/member limit or depleted credits as an error, which is
  classified as `environment` (no announced reset).

One-shot CLI backends (`claude_code`, `codex`, `copilot`) drain stdout/stderr from spawn on via a background
thread (`backends/_oneshot.py`): a pipe that is only read after the process ends fills up at ~64 KiB, and the
CLI then blocks or drops the rest of the stream on shutdown (copilot: exit 0, JSONL without a `result` event).

A session that fails because the model's context window is exhausted (`prompt is too long`,
`context_length_exceeded`, `maximum context length`, … in the backend's error text, not in the stderr tail, where
CLIs echo the prompt) is not restarted, even if the backend marks it retryable: the same input fails again. The
run log shows a warning to rescope the work (smaller ask, split the PR/issue, or point the agent at the relevant
files), and the step fails as `outcome`.

| Backend | Transport | Model | Notes |
|---|---|---|---|
| `opencode` | HTTP (`opencode serve`, 1.19+) | `FABRIKANT_AGENT_MODEL` (provider/id) | needs `FABRIKANT_AGENT_ENDPOINT`; session API, polling; containment via edit/bash permissions (relative to the workdir) |
| `claude_code` | CLI (`claude -p`, one-shot) | `step.model` / `FABRIKANT_AGENT_MODEL` (sonnet/opus) | CLI must be on the PATH where it runs (see below); prompt via **stdin**; JSON output with usage/cost; `endpoint` is ignored |
| `codex` | CLI (`codex exec --json`, one-shot) | `step.model` / `FABRIKANT_AGENT_MODEL` (optional) | CLI must be on the PATH where it runs (see below); prompt via **stdin**; `--sandbox` defaults to `workspace-write`, override with `step.sandbox` / `FABRIKANT_CODEX_SANDBOX` |
| `copilot` | CLI (`copilot`, one-shot) | `step.model` / `FABRIKANT_AGENT_MODEL` (optional) | CLI must be on the PATH where it runs (see below); prompt via **stdin**; `--allow-all-tools` by default, override with `step.tools` / `FABRIKANT_COPILOT_TOOLS`, hard limit with `step.available_tools`; auth via `COPILOT_GITHUB_TOKEN`/`GH_TOKEN`/`GITHUB_TOKEN` |

## opencode (P1)

Long-running HTTP server (`opencode serve`), persistent sessions, polling via `GET /session/{id}/message`.

**Models** are `provider/id` — the provider must exist in the opencode config (`~/.config/opencode/opencode.jsonc`)
of the serve process. Any OpenAI-compatible endpoint works, e.g. a local llama.cpp server (`llama/<model>`) or a
hosted inference provider (`<provider>/<model>`). API keys belong in a file outside the repo (e.g.
`~/.config/opencode/secrets/<provider>-token`), never in the spec.

**Sandbox CLI and memory gateway:** with `FABRIKANT_SANDBOX=1`, the generated opencode config (`OPENCODE_CONFIG_CONTENT`)
registers the memory gateway as the remote MCP server `fabrikant-memory` (`<FABRIKANT_MEMORY_GATEWAY_URL>/mcp`) while
reading is allowed (`memory_gateway.session()` yields a session id). Only the opaque session id goes into the
`X-Fabrikant-Memory-Session` header; the gateway credential and run token never enter the sandbox config. Without a
configured gateway, with `memory: false` or `access: {memory-read: forbidden}` no MCP entry is written. The prompt
names the read tools only in a session that has the entry. The sandbox uses the URL as it is configured, so it must be
reachable from the sandbox too: a loopback address points at the container itself, and the gateway's host must be on
the egress allowlist.

## claude_code

One-shot subprocess: each task = one `claude -p` (Claude Code CLI, headless print mode). `send_prompt` starts the
process and passes the prompt via **stdin** (no ARG_MAX issue with long prompts); the result is a final JSON on
stdout (`--output-format json`: `result`, `usage`, `total_cost_usd`, `subtype`, `is_error`). `poll` reports
`running` until the process ends, then `done`/`failed`.

- **Model:** `--model <alias|name>` (e.g. `sonnet`, `claude-sonnet-4-5`); an `anthropic/` prefix (opencode
  convention) is stripped.
- **Permissions:** default `--permission-mode acceptEdits` + `--allowedTools Bash` (the agent edits files and may
  use the shell). Real isolation (non-root/container/VM) is a deployment prerequisite, not a config option.
- **Tool restriction per step:** both keys take a list or a comma-separated string.
  - `tools` is the hard limit: only the named built-ins exist in the session (`--tools`). It does not cover MCP
    tools.
  - `allowed_tools` are pre-approval rules (`--allowedTools`) and switch to `--permission-mode dontAsk`: a call
    that would otherwise prompt is denied. This is not an allowlist. Calls that need no approval (file reads in
    the working directory, read-only Bash commands) still run, and so do calls approved by `permissions.allow`
    rules in the user `settings.json` of the machine running the agent. To really keep a tool out, leave it out
    of `tools`.
  - Either key also treats the working directory as untrusted, since restricted steps typically read content
    someone else wrote (a PR head): `--setting-sources user` (no project/local settings — their hooks, `env`
    block and `.mcp.json` servers would otherwise apply in a headless run), `--strict-mcp-config` (no MCP
    servers) and `--settings '{"disableAllHooks": true}'` (no project, local or user hooks; hooks from managed
    settings an administrator deployed still run, only a managed `disableAllHooks` turns those off).
  - Hosts with an enterprise `managed-mcp.json` (e.g. `/etc/claude-code/managed-mcp.json`) can't run restricted
    steps: Claude Code exits at startup when `--strict-mcp-config` is passed while that file is deployed. The
    step fails as a configuration error (`failure_kind: environment`) instead of running without the isolation;
    run such steps on a host without the file.
  - An empty value is rejected by validation; omit the key for the default.

  Example for a reviewer that may read the repo and write only its payload (`Write` exists but is not
  pre-approved, so it is denied unless a settings file allows it):

  ```yaml
  - type: agent
    backend: claude_code
    prompt_file: prompts/review.md
    tools: [Read, Grep, Glob, Edit, Write]
    allowed_tools: [Read, Grep, Glob, "Edit(/.fabrikant-session/review/review.json)"]
  ```
- **`endpoint` is ignored** (interface compatibility) — only `model` is needed.
- **Auth:** by default the CLI gets the server's Claude auth: `ANTHROPIC_API_KEY` / `CLAUDE_CODE_OAUTH_TOKEN`
  plus whatever `FABRIKANT_AGENT_ENV_EXTRA` adds (e.g. `CLAUDE_CODE_USE_BEDROCK` and AWS credentials for
  [Amazon Bedrock](#amazon-bedrock)). An agent connection with driver `claude_code` and a **secret** gives its
  steps their own credential instead, so one deployment can run e.g. Bedrock by default and a Claude
  subscription for selected loops (for the fix rounds of `pr_review` see
  [Connection of a fix round](#connection-of-a-fix-round)):
  - the connection states an explicit `auth_mode`; the kind is never derived from the secret's shape:
    `api_key` sends the secret as `ANTHROPIC_API_KEY` and requires the Anthropic API key prefix
    `sk-ant-api`; `subscription` sends it as `CLAUDE_CODE_OAUTH_TOKEN` (a `claude setup-token` OAuth token)
    and refuses a secret with that API key prefix. Without an `auth_mode` the secret is **not
    used**: the step runs on the server's Claude auth and a warning names the connection or step. From 0.6.0 this
    is an error (`environment`). The settings page already asks for the mode when a secret is saved. A step's own
    `auth_mode` applies only to a `password` set on the step itself (without it the password is not used either and
    the connection's secret applies, if that has a mode; a blank password counts as unset); when the secret comes
    from the connection, the connection's `auth_mode` decides. A connection update that changes the driver while keeping the stored secret is
    refused — enter a new secret or clear the old one;
  - for such a step the server-wide routing stays out of the CLI's env even when `FABRIKANT_AGENT_ENV_EXTRA`
    lists it: the other auth variable, every `ANTHROPIC_*` variable (base URL, auth token, model overrides),
    `CLAUDE_CODE_SUBAGENT_MODEL`, the provider switches `CLAUDE_CODE_USE_*` (Bedrock, Vertex, Foundry) and
    `AWS_BEARER_TOKEN_BEDROCK`. Other variables (e.g. `AWS_REGION` and AWS access keys listed in
    `FABRIKANT_AGENT_ENV_EXTRA`, such as `AWS_ACCESS_KEY_ID`/`AWS_SECRET_ACCESS_KEY`) are kept and remain
    readable by the agent process, but no longer select the route;
  - set the connection's `model` to an Anthropic API model name or alias (`sonnet`, `opus`), not a
    Bedrock/Vertex model id; billing is recorded as `api` for `api_key` or `subscription` for `subscription`;
  - the CLI talks to `api.anthropic.com`, which is on the built-in egress allowlist (Docker and Kubernetes).

  The secret travels like every agent credential (ADR 0050): in the process env of the sandbox client,
  never in the argv, the pod spec, the step intent or the run record, and it is masked in logs. Select the
  connection per step with `connection: <name>`; marking it as the default connection applies it to every
  `claude_code` step without its own `connection:`. Under `FABRIKANT_EXECUTION=dispatcher` the run Job
  resolves the connection from the store and needs `FABRIKANT_SECRET_KEY` in `dispatcher.runJobSecretKeys`.

  ```yaml
  - {type: agent, name: implement, backend: claude_code, connection: claude-subscription, prompt_file: prompts/develop.md}
  ```
- **Staleness:** byte-level (ADR 0081): no output byte for `stale_after` seconds (default 900 s) fails the
  session `retryable` and the agent step restarts it; `stale_after: 0` disables the check. The step timeout
  is the backstop. A long tool execution (or a slow first token) is silent while working, so the effective
  window for `claude_code` (and `opencode_cli`) is floored at 1800 s — set `stale_after` above the longest
  silent tool you expect (or `0` to disable) rather than below it, or the retry would repeat the same
  silent step from scratch.

### Amazon Bedrock

`claude_code` can run on Amazon Bedrock through Claude Code's own Bedrock support; fabrikant has no separate
Bedrock driver (ADR 0052 lists such drivers as out of scope). Set on the server:

- `CLAUDE_CODE_USE_BEDROCK=1`
- `AWS_REGION=<region>`
- `AWS_BEARER_TOKEN_BEDROCK=<key>` (a Secret; on Kubernetes put all three in the chart's `existingSecret`)

The agent env allowlist (ADR 0050) does not pass these variables to the CLI automatically. Add them to
`FABRIKANT_AGENT_ENV_EXTRA=CLAUDE_CODE_USE_BEDROCK,AWS_REGION,AWS_BEARER_TOKEN_BEDROCK` (on Kubernetes the chart
forwards the variables named there from `existingSecret` to the run-Job pods). In the sandbox, add
`bedrock-runtime.<region>.amazonaws.com` to the egress allowlist (`FABRIKANT_EGRESS_ALLOWLIST` on Docker,
`egressProxy.allowlist` on Kubernetes). Claude Code also tries the control-plane host
`bedrock.<region>.amazonaws.com`; the proxy refuses it and the session still works, so the control plane can stay
blocked.

A `claude_code` agent connection with its own **secret** overrides this route for its steps: the connection's
credential is sent to the Anthropic API and the Bedrock routing stays out of the step env (see the Auth bullet
under [claude_code](#claude_code)). AWS access keys listed in `FABRIKANT_AGENT_ENV_EXTRA` remain readable by the
agent process, but no longer select the route on such a step.

Pitfalls:

- **Model names:** specs use Anthropic model names (e.g. `claude-opus-5-5`), but on Bedrock Claude Code needs a
  Bedrock inference profile ID (e.g. `eu.anthropic.claude-opus-5-5`, `global.anthropic.…`). The same spec therefore
  cannot run on both without editing `model` / `FABRIKANT_AGENT_MODEL`.
- **Region prefixes:** `global.` profiles may route requests outside the region group; `eu.`/`us.` profiles keep
  them inside it — relevant when data residency matters.
- **Short-term keys:** short-term Bedrock API keys live at most 12 h (or until the session they were created from
  ends). The server reads the environment only at start, so renewing the key requires a restart, which ends running
  runs. Long-term keys or workload identity (issue #439) avoid that (see also #184).

## codex (OpenAI Codex CLI)

One-shot: `send_prompt` starts `codex exec --json -c approval_policy="never" --sandbox … [--model …]` in the workdir (the approval policy is fixed to `never` so unattended runs never wait for or reject an approval request), prompt via stdin (no
argument limits, no shell interpolation). `poll` waits for the exit — exit 0 = `done` (the last agent message of the
JSONL events as text), otherwise `failed` with the error event's message, else the `ERROR:` lines of stderr as the
failure text (deduplicated; codex prints banners, warnings and the prompt before them), else stderr. `cancel` kills the process group (killpg) — no orphans.

- **Sandbox:** default `workspace-write` (bubblewrap). In gateway/service contexts without bubblewrap:
  `FABRIKANT_CODEX_SANDBOX=danger-full-access` — containment then comes from the user/VM/container, not the
  sandbox.
  `pr_review` review rounds ignore that variable and run `--sandbox read-only`; on a host where the Codex
  sandbox can't start, the review's commands fail rather than run unconfined — set `sandbox` on the step to decide
  otherwise (see [read-only review rounds](#read-only-review-rounds-pr_review)).
- **Project configuration:** codex skips a repository's `.codex/config.toml`, including its MCP servers, unless the
  folder is trusted, and says so on stderr (checked with 0.179.0). In the agent container no folder is trusted, so
  that file has no effect there.
- **Tokens yes, cost no:** `codex exec --json` reports tokens per turn (incl. `cached_input_tokens`) but no USD
  cost — the step counts as `unpriced`.
- **Tool calls in the trace:** completed `command_execution`, `file_change`, `mcp_tool_call` and `web_search` items
  become the run trace's tool calls (command, changed paths, MCP arguments as `mcp__<server>__<tool>`, query),
  arguments capped like the other backends, a command's output only as its size.
- **Auth:** Codex CLI login (ChatGPT plan or `OPENAI_API_KEY` via `codex login`) — belongs in the deployment
  environment, not the spec. Of the environment, the CLI gets only `OPENAI_API_KEY`; with `FABRIKANT_SANDBOX=1`
  the container does not see the host's login either, so set `OPENAI_API_KEY` there. `CODEX_AUTH_JSON_B64` only
  marks the billing mode as `subscription`; it is never passed to the CLI or the container.

## copilot (GitHub Copilot CLI)

One-shot: `send_prompt` starts `copilot --output-format json --no-ask-user [--model …]` in the workdir, prompt via
**stdin** (`echo … | copilot` — no argument limits, no shell interpolation; `-p` would hit `MAX_ARG_STRLEN`).
`poll` waits for the exit — exit 0 = `done` (final answer extracted from the JSONL), otherwise `failed` (stderr).
`cancel` kills the process group (killpg) — no orphans.

- **Permissions:** default `--allow-all-tools` (the agent edits files + shell). Override with `step.tools` /
  `FABRIKANT_COPILOT_TOOLS` (e.g. `shell,write`) → `--allow-tool=<list>`. Real isolation (non-root/container/VM)
  is a deployment prerequisite, not a config option.
- **Hard tool limit:** `step.available_tools` (list or comma-separated tool names, e.g. `view,glob,grep`) →
  `--available-tools=<list>`: only those tools exist for the model. Such a restricted run never gets
  `--allow-all-tools`; approvals are `step.tools` (default `read`, never `FABRIKANT_COPILOT_TOOLS`) and
  `--disable-builtin-mcps` turns the built-in MCP servers (e.g. GitHub) off. In `-p` mode the CLI loads no
  repository hooks and no workspace MCP servers (`.mcp.json`, `.github/mcp.json`, `.copilot/mcp-config.json`) of an
  untrusted folder; the switches that would (`COPILOT_ALLOW_ALL`, `GITHUB_COPILOT_PROMPT_MODE_REPO_HOOKS`,
  `GITHUB_COPILOT_PROMPT_MODE_WORKSPACE_MCP`) are not on the agent env allowlist — don't add them with
  `FABRIKANT_AGENT_ENV_EXTRA`. MCP servers in the operator's `~/.copilot/mcp-config.json` and plugins are not
  turned off by the flags: keep that config empty on a host that reviews untrusted PRs.
- **Model:** `--model <name>` (e.g. `gpt-5.3-codex`, `claude-haiku-4.5`); optional — the CLI has a default model.
  An `anthropic/` prefix (opencode convention) is stripped.
- **Output:** `--output-format json` → JSONL (one JSON line per event). The schema isn't fully documented, so
  extraction is defensive: `result` field > last assistant text > raw stdout (fallback).
- **No token/cost data:** Copilot bills in premium requests/AI credits and the CLI reports no usage — the step
  summary shows 0 tokens (like codex).
- **Tool calls in the trace:** each `tool.execution_start` (tool name, arguments, timestamp) is paired with its
  `tool.execution_complete` (success → `completed`/`failed`, result size, shell exit code) by `toolCallId`.
  Free-text arguments (e.g. `apply_patch`'s patch) appear under `input`; arguments are capped like the other backends.
- **Auth:** `COPILOT_GITHUB_TOKEN` > `GH_TOKEN` > `GITHUB_TOKEN` (fine-grained PAT with "Copilot Requests") —
  belongs in the deployment environment, not the spec. `COPILOT_AUTO_UPDATE=false` is set per process.
- **Sandbox (`FABRIKANT_SANDBOX=1`):** the default egress allowlist does not contain the Copilot API. Add the hosts
  of your plan with `FABRIKANT_EGRESS_ALLOWLIST`, e.g. for an individual plan
  `api.githubcopilot.com,api.individual.githubcopilot.com` ([GitHub's allowlist](https://docs.github.com/en/copilot/reference/copilot-allowlist-reference)),
  and restart the proxy (`fabrikant egress start`). The sandbox image brings the CLI's package already unpacked;
  rebuild an image built before this fix. The token enters the container: use a fine-grained token with only "Copilot
  Requests", not the OAuth token of `copilot login` or `gh`, which can carry far broader access such as `repo`.
  A successful model reply from sandboxed `copilot` is not verified yet.
- **Staleness:** like codex — `stale_after` (default 900 s) is the backstop for hung processes.

## Read-only review rounds (`pr_review`)

A `pr_review` review round reads untrusted text (PR diff, issue, comments), so it never runs with the backend's
full tool set: every backend has a read-only default, and the step refuses to start on a backend without one
(`ConfigError` before any host call) unless the step restricts the tools itself with `tools` or `permissions`.
The fix rounds are separate step defs and keep the builder defaults.

| Backend | Read-only default of the review round | Spec opt-in that replaces it |
|---|---|---|
| `opencode` (serve and sandbox CLI) | `permissions`: `read` allowed; `bash`/`shell`, `edit`, `webfetch`, `websearch`, `codesearch`, `task`/`subagent`, `skill`, `execute`, `external_directory` denied | `permissions` |
| `claude_code` | `tools: Read,Grep,Glob` (`--tools`), plus the untrusted-workdir flags (no project settings, hooks or MCP servers) | `tools` |
| `copilot` | `available_tools: view,glob,grep` (`--available-tools`, approvals `read`, no `--allow-all-tools`, `--disable-builtin-mcps`) | `available_tools` or `tools` |
| `codex` | `sandbox: read-only` (`--sandbox read-only`: commands can't write, no network), whatever `FABRIKANT_CODEX_SANDBOX` says | `sandbox` |

Known limits: opencode tools from MCP servers configured in the `opencode serve` process are not named by the
deny rules (keep MCP servers out of a serve process that reviews untrusted PRs); codex still runs shell commands
(read-only, sandboxed) and loads the MCP servers of the operator's `~/.codex/config.toml`. A read-only reviewer can
still read files the CLI process can reach and put them into its review text — the per-run sandbox (ADR 0054)
is what keeps host secrets out of reach.

## Connection of a fix round

A `pr_review` fix round continues the builder's work, so it runs on the connection the last `agent` step used. The run
records only the connection's name; the fix round looks it up again. The first matching case applies:

| Case | The fix round uses |
|---|---|
| `fix_backend` names another backend than the builder's (without an `agent` step: than the reviewer's) | the default connection of that backend, or the server's own configuration |
| the last `agent` step ran on a connection | that connection |
| the last `agent` step ran without a connection, and the reviewer names one or uses another backend | the server's own configuration |
| otherwise, e.g. a loop without an `agent` step | the reviewer's connection or the values the `pr_review` step sets |

- If the builder's connection was deleted or has another driver by then, the round fails as `environment`. It never
  falls back to another account.
- An `agent` step that sets its own `endpoint`, `username` or `password` counts as running without a connection (for
  `claude_code` only `password` counts; it ignores the other two). Set the same values on the `pr_review` step.
- Without an `agent` step, `FABRIKANT_AGENT_BACKEND` selects the backend of the fix round before the reviewer's; if the
  two differ, the first case applies.

## Security layers for agent processes

Can be enabled individually; see the ADRs.

- **Agent env allowlist (ADR 0050):** agent subprocesses don't inherit `os.environ` — only the allowlist
  (`agentenv.py`, extendable via `FABRIKANT_AGENT_ENV_EXTRA`) plus variables passed explicitly per step. For the
  shared `opencode serve` process: `fabrikant agent-env` prints the scrubbed env (systemd `EnvironmentFile` /
  Docker `--env-file`).
- **Egress default-deny (ADR 0051):** agent containers attach to `fabrikant-sandbox` (no direct internet access);
  all egress goes through a Tinyproxy with a domain allowlist (`fabrikant egress start`; allowlist: builtins +
  optional `FABRIKANT_EGRESS_ALLOWLIST_FILE`/`FABRIKANT_EGRESS_ALLOWLIST`, validated; see
  `deploy/egress-allowlist.txt`). Denied requests in the proxy log are an injection signal. Known limit: the
  proxy only covers agents in `fabrikant-sandbox`. Without `FABRIKANT_SANDBOX=1`, the `opencode` backend uses a
  shared `opencode serve` process that runs unsandboxed on the host with full network access; with the sandbox
  on, `opencode` runs as a one-shot in the per-run container instead and is covered.
- **Per-run agent sandbox (ADR 0054, under revision):** with `FABRIKANT_SANDBOX=1`, every one-shot CLI agent run
  executes in a hardened Docker container (`--cap-drop ALL`, no-new-privileges, resource caps, read-only root fs,
  egress only via the ADR 0051 proxy). The worktree is not mounted: the state goes in as a git bundle —
  shallow (#148): the worktree state and the remote default branch (`origin/HEAD`, else `origin/main|master`) as
  a grafted history above one parentless boundary commit (the merge-base tree), so merge-base and three-dot
  diffs keep working in the container. The history below the merge-base (deleted files, old secrets) stays on the
  host; the commits above it travel with everything they add or delete. Without a visible merge-base (unrelated
  histories, a shallow clone) the default branch travels as one commit without history. On the branch the
  session starts on, use the ref as it is: that branch is rebuilt too, and a freshly fetched default branch shares no
  history with it. Only after checking out a branch fetched from the remote, fetch the default branch as well, with a
  forced refspec (`+main:refs/remotes/origin/main`), before diffing against it or merging it. The result
  comes back as a bundle; fabrikant checks it and applies the diff to the worktree. A step `workdir` that goes
  through a symlink leaving its git worktree is rejected, so repository content cannot redirect the exchange to
  another repository. The other host content is
  fabrikant's helper scripts (the packaged `{fabrikant_scripts}` and, in a checkout, `{fabrikant_home}/scripts`),
  mounted read-only at the same path. All mount sources
  are paths as fabrikant sees them, but the Docker daemon resolves them: run fabrikant on the daemon's host. From
  inside a container against the host daemon (not supported) the mounts would be empty. The image needs the agent CLI
  and git; template with claude-code, codex, copilot, opencode, gh, Python/uv:
  `docker build -t fabrikant/agent-sandbox:latest deploy/agent-sandbox` (versions via `--build-arg`, base images
  pinned by digest; fabrikant starts it with `--pull never`). A GitHub token only enters the container with
  `github_identity`; without it all token variables are empty (also for projects with `github_env_file`). When an
  agent step reaches its `timeout` — or a session goes silent past `stale_after` and the step does not restart it —
  only the agent and its process tree are stopped: the sandbox entrypoint still exports the agent's commits and
  uncommitted changes. The container or pod is stopped once the bundle is written (Kubernetes: copied out), and only
  then fabrikant checks and applies the result (best effort; stopping/copying is time-bounded, the host check and
  apply are not interrupted; a rejected or missing result is logged and discarded, and the step still fails as
  before). Cancelled runs and sessions restarted within the step still discard their sandbox changes. Where the
  exchange's time goes is measurable: `scripts/measure-sandbox-exchange.py` times
  every phase (bundle, transfer payload, clone, `docker run`, and with `--k8s` the pod create/start/upload) on a
  built or an existing repository (#148).
- **Sandbox runtime (ADR 0075):** agents and shell steps start through one port, `fabrikant.execution`. Without the
  sandbox the host adapter runs the command in the worktree as before; with it the configured isolated adapter does
  (`FABRIKANT_SANDBOX_RUNTIME`, default `docker`). A runtime other than `docker` with the sandbox off is an error
  (at server start and for every execution), never a silent fallback to the host. Every adapter passes the same contract suite
  (`tests/test_sandbox_runtime_contract.py`).
  The runtime also answers where an agent CLI has to exist: without the sandbox on the server's `PATH` (checked
  before the session starts); with it in the sandbox image only, never on the server. A CLI missing from the image
  fails the session with exit 127 as `environment`, naming the CLI and `FABRIKANT_SANDBOX_IMAGE`.
- **Kubernetes runtime (`FABRIKANT_SANDBOX_RUNTIME=kubernetes`, extra `fabrikant[k8s]`, ADR 0075 stage 1):** each
  execution runs in its own pod in `FABRIKANT_K8S_NAMESPACE`, with the same git exchange and result checks as Docker.
  The pod meets the `restricted` Pod Security Standard and has no ServiceAccount token. The server streams the bundle,
  stdin and helper files in over the Kubernetes API, runs the command over an exec stream whose stdout and stderr it
  forwards while the command runs, and copies the result bundle back (sizes bounded while reading). The environment
  travels over the exec stream into a memory-backed volume and is deleted before the command starts: no credential
  in the argv, the pod spec, a Secret or on a disk. A pod that does not start within `FABRIKANT_K8S_STARTUP_TIMEOUT`
  (or cannot start: image/config) fails the step (class `environment`) independently of the step timeout; an
  unreachable Kubernetes API, a vanished/evicted execution pod or a lost exec session fails it as `transient`
  (runtime unavailable) and the summary names the pod's termination reason and kubelet message (e.g. `Evicted` and
  the EmptyDir limit) when the pod status is readable. The diagnostics captured before the pod is deleted also name a
  positive cgroup v2 `memory.events` `oom_kill` count (`the kernel killed N processes in this container for memory`),
  covering an OOM kill of only the agent CLI while the hold-loop container keeps running; this read is best effort and
  bounded like the status read. When the command exits, processes it left in the pod are ended (as Docker's `--init` does). Orphaned
  pods of the installation (`FABRIKANT_K8S_INSTALLATION`, required and unique among the servers sharing the
  namespace) are removed at server start; a pod that no client claims ends by itself. At server start the
  runtime logs the API endpoint and namespace before its first API call, checks pod-list access with short
  connect/read timeouts (5 s), and exits non-zero naming the endpoint and likely causes (NetworkPolicy, missing
  service account token, RBAC) when the API is unreachable. With `FABRIKANT_K8S_API_REQUIRED=false`
  it logs that as a warning, skips removing orphaned pods and starts; steps that
  need the sandbox then fail. The execution environment
  never mixes with the variables the server's client process reads (cluster access, `FABRIKANT_K8S_*`): a step's
  `env:` cannot change them. Use a namespace of its own that holds no Secrets; the
  server's account needs `create`, `get`, `list`, `watch` and `delete` on `pods`, `create` on `pods/exec` and
  `get` on the steps chart's egress allowlist ConfigMap there.
  Limits: no per-pod process limit (the node's `podPidsLimit` applies); stdout and stderr together are capped at
  64 MiB. **Network isolation** is required by default (`FABRIKANT_K8S_NETWORK_ISOLATION=required`): install the
  step namespace chart [`deploy/helm/fabrikant-steps`](../deploy/helm/fabrikant-steps/README.md) (egress proxy,
  default-deny NetworkPolicies, the executor Role) and set `FABRIKANT_K8S_PROXY_URL` and `FABRIKANT_K8S_GATE_IMAGE`.
  Every pod then starts with an isolation gate that fails it, before any untrusted code runs, unless the Kubernetes
  API, cloud metadata, the internet and DNS are unreachable and the proxy is reachable. Only for clusters whose
  network plugin does not enforce NetworkPolicies: `FABRIKANT_K8S_NETWORK_ISOLATION=off` (the server warns at start).

## opencode setup and behavior

Host: `opencode serve --port 8945` + `fabrikant.env`: `FABRIKANT_AGENT_ENDPOINT`, `FABRIKANT_AGENT_MODEL` (format
`provider/model`); 2.x additionally `FABRIKANT_AGENT_PASSWORD`. With `FABRIKANT_SANDBOX=1`: no `serve` — one
`opencode run --standalone` per session inside the sandbox container, model as `<LLM connection>/<model>` (e.g.
`llama-cpp/Qwen3.8-27B-GGUF`); the provider config is derived from the connection (http endpoint, secret only if
set), whose host must be on the egress allowlist. Token usage is always recorded; `cost_usd` only
when the CLI reports a cost; a reported `cost: 0` (custom model, or a request the endpoint did not charge) is
priced from the connection's model entry, else unknown (see [design notes](#design-notes)).
Billing follows the connection (opencode Go endpoint `/inference/go` → `subscription`, secret → `api`);
a step's `billing:` wins. A connection with the built-in `opencode` driver (free models)
uses opencode's own provider instead (a bare model is `opencode/<model>`, `provider/model` stays as it is, as in the
chat); its billing is `subscription` when `FABRIKANT_LLM_<NAME>_SUBSCRIPTION` declares the opencode account
subscription (the sandbox container has no opencode login of its own), else `unknown`. The same connection also
serves chat and `llm` steps through
`opencode run` ([chat](chat.md#opencode-as-llm-provider)). Step `permissions` are restrictive: listed patterns apply, all
others of the same permission are `deny`. Legacy agent steps can instead use `cmd:` with any agent CLI (e.g.
`claude -p {prompt_file}`).

- Supports opencode serve **1.x and 2.x** (ADR 0005) — the server version is detected automatically
  (`/api/info` vs. `/api/health`). 2.x requires HTTP basic auth: `OPENCODE_SERVER_PASSWORD` on the server +
  `FABRIKANT_AGENT_PASSWORD` in `fabrikant.env` (same value).
- One session per step (workdir via `?directory=` (1.x) or `location` (2.x) → work happens in the step workdir,
  one serve process serves many projects).
- Prompt + polling of the message API (no SSE needed); done/failed detection via `finish` + substance check
  (completed tool or final text) — empty/wrong messages (e.g. LLM 500) → step `fail`, no 30-minute hang.
- Token/cost accounting per run (from the message API).
- Health gate before dispatch; timeout → `abort`/`interrupt`; an exception mid-run aborts the session (no
  orphaning).
- Robust against transient backend/transport errors (ADR 0012): if `poll()`/`transcript()` throws (e.g.
  `opencode serve` down/restart), the step keeps polling with backoff — **within the step timeout** — instead of
  killing the run. A persistent error until the timeout → `fail` with the backend cause.
- Restarts a session that ended only with prose instead of a result (`prose_failure`) or with a
  transient error, classified by its text (e.g. a truncated stream without `finish_reason`) or, when the text names
  no cause, by exit code 75 of a one-shot CLI (e.g. a lost sandbox pod) — up to `retries`
  (default 2). The worktree keeps the work, so the fresh session can continue; exhausted context is not
  restarted (a lost sandbox's text is never treated as context exhaustion). With a `github_identity`, a
  sandbox lost midway is classified from the loss itself, never from the agent's text or a backend text
  classification; its `transient` class is marked `retry_blocked`: the agent may already have pushed or
  replied, so neither the session restarts nor a run retry repeats that. Two cases differ (#1016): a sandbox
  that provably never started restarts within `retries` even with a `github_identity`, because no GitHub
  action could have happened. Only the Kubernetes runtime proves that today, out of band: its client records
  the proof in the exchange's private directory (never in sandbox output or stderr, which the command can
  forge) when the failure happened before the command launched. Uncertain status counts as started, and
  Docker's pre-start failure (exit 125) is ambiguous with the command's own exit code, so Docker never
  counts as proven never-started. A sandbox lost midway with a `github_identity` restarts only with the
  agent step's explicit `restart_on_lost_sandbox: true`, which also lifts `retry_blocked`. A restarted
  session that follows an attempt which may have acted on GitHub receives a prompt warning that the earlier
  session was interrupted and may already have pushed commits or posted comments, reviews or replies, and to
  check remote branches and existing comments and replies before repeating anything. The first prompt is
  unchanged.
  **Risk:** with `restart_on_lost_sandbox: true`, an agent that already commented, reviewed, replied or
  pushed before its sandbox was lost may repeat those actions despite the warning; enable it only where
  duplicate comments, reviews, replies or pushes can be tolerated or cleaned up.
- A lost execution sandbox (`ClusterExecLost`, exit 75) is reported first in the step summary with its
  known reason (e.g. `Evicted` and the kubelet message), followed by the agent's own stderr marked as
  agent output. The Kubernetes client waits a short bounded time for the kubelet's terminal pod status
  so that reason also reaches `execution_diagnostics`; when the pod is gone or stays running, the summary
  says the sandbox was lost for an unknown reason. Failures of the agent itself with a live sandbox are
  reported as before.
- Containment: file tools (`edit`) are confined to the session workdir (`external_directory` = ask → deny when
  headless); `bash "*"` is deliberately broad — real isolation (non-root user, container, VM) is a **deployment
  prerequisite**, not a config option. Override: `step.permissions`.
- Security: agent steps are T2+ — the conductor trusts only the deterministic step outcome, not agent prose;
  untrusted inputs (issue bodies) are data in the prompt.
