# Chat, LLM providers and connections

The chat interface (UI, `fabrikant chat "..."`, `POST /api/chat`) builds, changes and debugs loops — via commands
or via the LLM copilot.

**Commands:** `help`, `list`, `show <project>`, `run <project> <loop> [note]` (German alias `lauf`; start a run),
`runs [project]`, `log <run_id>`, `approve <run_id>`, `reject <run_id>`, `pause|resume|disable <project> [loop]`,
`alert test [project]`, `apply <project>`

`approve`/`reject` decide nothing (ADR 0078 decision 5): they answer with the link to the page where the run's gate
(or any other decision request, `approve dr_…`) is decided, approve or reject with a note.

## LLM copilot

Everything that isn't a command goes to the **active** LLM provider (OpenAI-compatible). Providers are
configured in `fabrikant.env` and switched in the UI (select at the top right, `POST /api/llm`):

- **Named providers** (any number, e.g. Ollama + local llama.cpp): `FABRIKANT_LLM_PROVIDERS=ollama,llama-cpp` +
  `FABRIKANT_LLM_OLLAMA_URL`/`_MODEL`/`_KEY` and `FABRIKANT_LLM_LLAMA_CPP_URL`/`_MODEL`/`_KEY` (hyphens in the
  name → underscores in the env prefix).
- **CLI providers** (`_CLI` instead of `_URL`, auth = the CLI's login, no key): `FABRIKANT_LLM_CLAUDE_CLI=claude`
  / `FABRIKANT_LLM_COPILOT_CLI=copilot` / `FABRIKANT_LLM_<NAME>_CLI=opencode` + `_MODEL`. Runs without tools and
  without repo instructions (plain text answer); `temperature`/`max_tokens` are ignored. With the sandbox on, see
  [below](#cli-providers-and-the-sandbox). For `opencode`, see [opencode as LLM provider](#opencode-as-llm-provider).
- **Legacy** (one endpoint, becomes provider `default`): `FABRIKANT_LLM_URL`, `FABRIKANT_LLM_MODEL`, optionally
  `FABRIKANT_LLM_KEY`.

The active provider is persisted in `state/active_llm` (survives restarts); the default is the first configured
provider. `llm` steps can pin a provider via `provider:` and override the model via `model:`. The LLM sees the
current specs + the latest failed runs; if it proposes a spec change, it is validated and waits for
`apply <project>` (nothing is written without consent). Thinking output (`reasoning_content`/`reasoning` or
`<think>…</think>` in the answer) is kept out of the visible answer and out of the proposal. An open yaml fence at
the end (truncated answer) is still recovered if the YAML parses completely; the chat then shows a truncation note.
While an LLM call is running, the chat shows animated
dots + a **cancel** button (`POST /api/chat/cancel`); the request ends immediately; an HTTP call finishes in the
background, a CLI is killed. The model dropdown sits in the chat's title bar. It lists the LLM providers above
plus LLM connections from Settings, not agent connections (the chat cannot call them); with none it links admins
to Settings. The built-in `opencode` connection is listed but never active by fallback: while no provider is active,
the dropdown starts with "choose a model".

### CLI providers and the sandbox

With `FABRIKANT_SANDBOX=1` every CLI call runs in the agent container (ADR 0054), in an empty throwaway repository
that is removed afterwards. The container does not see the host's CLI login, so set the credential in
`fabrikant.env`: `ANTHROPIC_API_KEY` or `CLAUDE_CODE_OAUTH_TOKEN` for `claude`, `COPILOT_GITHUB_TOKEN` for `copilot`. The
sandbox image and the egress proxy must be set up as for agent steps
([security layers](backends.md#security-layers-for-agent-processes)).

`copilot` also needs the API hosts of your plan on the egress allowlist ([copilot](backends.md#copilot-github-copilot-cli)).
So far a signed-in `copilot` has been run in the sandbox only up to the service's quota error: a successful model
reply there is not verified yet. Use a fine-grained token with only "Copilot Requests" as `COPILOT_GITHUB_TOKEN`.

### opencode as LLM provider

`opencode run` serves chat and `llm` steps in two ways: a UI connection with the built-in `opencode` driver (no
endpoint, a model such as `deepseek-v4.1-flash-free`: opencode's free models need no login), or an env provider
`FABRIKANT_LLM_<NAME>_CLI=opencode` + `FABRIKANT_LLM_<NAME>_MODEL`. A bare model name is a model of opencode's
built-in provider (`opencode/<model>`); `provider/model` selects another provider of the opencode login. The same
built-in connection keeps working as the model of a sandboxed `opencode` agent step.

Each call is `opencode run --standalone --format json --model <provider/model> --agent fabrikant-chat`, the user
prompt on stdin. The config comes in `OPENCODE_CONFIG_CONTENT`: an own agent whose system prompt (read from a
temporary file via `{file:…}`; an empty system prompt becomes a one-line default) replaces opencode's coding
prompt, and permission rules that deny every action on every resource. opencode has no "no tools" flag, but with
that rule last it offers the model no tools at all, and Code Mode and subagents are off with them. Should a model
still emit a tool call, opencode blocks it before execution and returns the denial to the model as the tool's
output; the run goes on and ends with exit 0. opencode still adds its own system parts: today's date, an `<env>`
block (working directory, workspace root, platform, opencode's temp directory), a short block naming the model
and a one-line worktree hint. Project config and `AGENTS.md` discovery, the Claude Code import, the model catalog
download, updates, sharing and the session title (a second model request) are switched off. On the host every
call runs in a fresh empty temporary directory with an empty `OPENCODE_CONFIG_DIR`, so neither a project nor your
global opencode config (global `AGENTS.md`, plugins, MCP servers, custom providers) is loaded. What remains:
opencode stores the session (prompt and answer) in its database in its data directory (`~/.local/share/opencode`)
and uses the login stored there for non-free providers. Errors come from opencode's `error` event (rate limits →
`transient`; the free-usage limit, `Free usage limit reached`, lasts hours → `environment`); a missing `opencode`
binary is `environment`; an answer without text is an error.

The built-in connection is listed in the model dropdown and can be selected, but it never becomes the active
chat/`llm` provider on its own: not as the only LLM connection, and not through its default flag (which picks the
connection of agent steps). It is active only when chosen in the dropdown (`POST /api/llm`, kept in
`state/active_llm`) or pinned by an `llm` step's `provider:`.

With the sandbox on, the call runs in the agent container like the other CLIs. The image in
`deploy/agent-sandbox/` contains opencode; the built-in provider reaches `opencode.ai`, which is not on the default
egress allowlist: add it via `FABRIKANT_EGRESS_ALLOWLIST` (other providers: their API hosts).

## Connections (ADR 0052)

LLM providers and agent backends can be maintained as **named connections** in the UI (gear icon at the top
right, writing only as `admin`). Env configuration (`FABRIKANT_LLM_*`, `FABRIKANT_AGENT_*`) keeps applying and
appears read-only (`env`); a UI connection with the same name overrides it.

- An agent step selects via `connection: <name>`; without it, the connection marked as default applies (if its
  backend matches the step). Precedence: step fields > `connection:` > default > env.
- Secrets (API key, server password) are stored Fernet-encrypted in the `connections` table of the state DB
  (`FABRIKANT_DB_URL`) and are never returned via the API. Key: `FABRIKANT_SECRET_KEY`, otherwise
  `state/secret.key` (0600, generated automatically). Without the key, stored secrets are unusable — back up the
  key separately from the DB.
- Connections are **host state**: on Kubernetes (`FABRIKANT_SANDBOX_RUNTIME=kubernetes`, or
  `sandbox.kubernetes.enabled` in the Helm chart) a sandboxed step runs in a worker pod that does not have the
  server's state database, so UI-defined connections do not reach it. Configure a complete env provider instead
  (`FABRIKANT_LLM_PROVIDERS`, `FABRIKANT_LLM_<NAME>_URL`, `FABRIKANT_LLM_<NAME>_MODEL`): an `llm` step selects it
  with `provider: <env-provider>` (optionally `model: <model>`); a sandboxed `opencode` agent step references
  `<env-provider>/<model>`. Other agent steps can use `FABRIKANT_AGENT_*` (`connection: env`). The
  unknown-connection error says this. Stage 3 resolves connections in the run orchestrator, which has the
  database, and hands only the values a step needs to the execution explicitly; execution pods still get no
  database access (ADR 0075).

```yaml
steps:
  - {type: agent, name: changes, connection: my-opencode, prompt_file: prompts/develop.md}
```
