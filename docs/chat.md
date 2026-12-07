# Chat, LLM providers and connections

The chat interface (UI, `fabrikant chat "..."`, `POST /api/chat`) builds, changes and debugs loops — via commands
or via the LLM copilot.

**Commands:** `help`, `list`, `show <project>`, `run <project> <loop> [note]` (German alias `lauf`; start a run),
`runs [project]`, `log <run_id>`, `approve <run_id>`, `reject <run_id>`, `pause|resume|disable <project> [loop]`,
`alert test [project]`, `apply <project>`

## LLM copilot

Everything that isn't a command goes to the **active** LLM provider (OpenAI-compatible). Providers are
configured in `fabrikant.env` and switched in the UI (select at the top right, `POST /api/llm`):

- **Named providers** (any number, e.g. Ollama + local llama.cpp): `FABRIKANT_LLM_PROVIDERS=ollama,llama-cpp` +
  `FABRIKANT_LLM_OLLAMA_URL`/`_MODEL`/`_KEY` and `FABRIKANT_LLM_LLAMA_CPP_URL`/`_MODEL`/`_KEY` (hyphens in the
  name → underscores in the env prefix).
- **CLI providers** (`_CLI` instead of `_URL`): `FABRIKANT_LLM_CLAUDE_CLI=claude` /
  `FABRIKANT_LLM_COPILOT_CLI=copilot` + `_MODEL`. In the chat they run **only in the sandbox**, with the copilot's
  tools and no other tool ([below](#cli-providers-and-the-sandbox)); `temperature`/`max_tokens` are ignored. `llm`
  steps keep running them as before (tool-less, in the sandbox only with `FABRIKANT_SANDBOX=1`).
- **Legacy** (one endpoint, becomes provider `default`): `FABRIKANT_LLM_URL`, `FABRIKANT_LLM_MODEL`, optionally
  `FABRIKANT_LLM_KEY`.

The active provider is persisted in `state/active_llm` (survives restarts); the default is the first configured
provider. `llm` steps can pin a provider via `provider:` and override the model via `model:`. The prompt holds a
short summary (projects, their loops with the latest run status, the number of open decision requests); the copilot
reads everything else through its [tools](#tools). If it proposes a spec change (a complete spec in a yaml block),
it is validated and waits for `apply <project>` (admin; nothing is written without consent); a proposal that
contains a masked secret value (`***redacted***`) is refused, since applying it would overwrite the secret. Thinking output (`reasoning_content`/`reasoning` or
`<think>…</think>` in the answer) is kept out of the visible answer and out of the proposal. An open yaml fence at
the end (truncated answer) is still recovered if the YAML parses completely; the chat then shows a truncation note.
While an LLM call is running, the chat shows animated
dots + a **cancel** button (`POST /api/chat/cancel`); the request ends immediately; an HTTP call finishes in the
background, a CLI is killed. The model dropdown sits in the chat's title bar.

### Tools

The copilot reads fabrikant through one read-only tool set (ADR 0078, "Chat copilot"):

| Tool | Returns |
|---|---|
| `list_projects` | projects, description, loops (or the load error) |
| `get_spec` | a project's spec, expanded or (`raw: true`) as written, with its `_hash` |
| `validate_spec` | schema errors of the current spec, or of the spec a `patch` would produce (dry run, nothing written) |
| `list_runs` | runs, newest first, one line each (`project`, `status`, `limit` ≤ 50) |
| `get_run` | one run record: status, steps, timings, failure class |
| `get_run_log` | the tail of a run's log (≤ 200 lines, ≤ 16 000 characters) |
| `list_decision_requests`, `get_decision_request` | decision requests, one with its rendered review |
| `get_schedule` | the cron outlook: next times, last run, state, one-time overrides |

Nothing in the set starts, pauses, cancels or decides anything, or reaches connections, providers or secrets.
Results are masked like everything fabrikant hands to an agent (secret-looking keys, secret patterns, known secret
values; best effort) and capped at 24 000 characters: a log is cut to its tail, any other result over the cap is
refused with a hint to narrow the query. Every call acts as the chat agent `chat:<user>` (`chat:local` without a
login), which can never respond to a decision request.

- **HTTP providers** get the tools as OpenAI function calling; the server runs the calls in-process. Limits: 8
  rounds of calls, 8 calls per round, the whole request within the chat timeout (180 s), the cancel button checked
  before every completion and every call; after the last round one more completion without tools gives the answer.
  A provider that refuses the `tools` parameter (HTTP 400/404/422/501) is asked again without tools and answers
  from the summary.
- **CLI providers** reach the tools as an MCP server over HTTP, `POST /api/chat/mcp`, with a token minted for the
  one chat request (see below). The CLI runs its own tool loop; the server bounds it with the same timeout and
  cancel (the container is killed) and with 64 tool calls per token.

### CLI providers and the sandbox

In the chat a CLI provider always runs in the agent container (ADR 0054), in an empty throwaway repository that is
removed afterwards. Without the sandbox it is refused with a message, never run on the host. It needs:

- `FABRIKANT_SANDBOX=1` with the `docker` runtime (the Kubernetes runtime has no chat egress profile yet and is
  refused; use an HTTP provider there);
- `FABRIKANT_CHAT_MCP_URL`: the server's base URL as the container reaches it, e.g.
  `http://host.docker.internal:8765` (the server must listen on an address the chat proxy reaches);
- the chat egress proxy: `fabrikant egress start` starts it beside the agents' proxy once `FABRIKANT_CHAT_MCP_URL`
  is set. Chat containers run on their own internal network (`fabrikant-chat-sandbox`) behind their own proxy, whose
  allowlist is only the chat CLIs' API hosts (`api.anthropic.com`, `api.githubcopilot.com`,
  `api.individual.githubcopilot.com`), the host of `FABRIKANT_CHAT_MCP_URL` and `FABRIKANT_CHAT_EGRESS_ALLOWLIST`
  (e.g. your Copilot plan's host). Nothing of the agents' allowlist applies.

The token: 256 random bits, valid for this chat request only (its timeout plus 30 s, revoked when it ends or is
cancelled), only for this path and these tools. It reaches the container as an environment variable of the `docker`
client (`-e NAME`, no value in the arguments); in the container a shell built-in writes the CLI's MCP configuration
into `HOME` (a tmpfs, mode 0600) and unsets the variable before the CLI starts. `claude` gets
`--strict-mcp-config --allowedTools mcp__fabrikant` and no built-in tools; `copilot` gets
`--additional-mcp-config`, `--allow-tool fabrikant` and denies `shell` and `write`.

The container does not see the host's CLI login, so set the credential in `fabrikant.env`: `ANTHROPIC_API_KEY` or
`CLAUDE_CODE_OAUTH_TOKEN` for `claude`, `COPILOT_GITHUB_TOKEN` for `copilot`. The sandbox image must be set up as for
agent steps ([security layers](backends.md#security-layers-for-agent-processes)).

So far a signed-in `copilot` has been run in the sandbox only up to the service's quota error: a successful model
reply there, and its use of the MCP tools, are not verified yet. Use a fine-grained token with only "Copilot Requests" as `COPILOT_GITHUB_TOKEN`.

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
