# Chat, LLM providers and connections

The chat interface (UI, `fabrikant chat "..."`, `POST /api/chat`) builds, changes and debugs loops — via commands
or via the LLM copilot.

**Commands:** `help`, `list`, `show <project>`, `run <project> <loop> [note]` (German alias `lauf`; start a run),
`runs [project]`, `log <run_id>`, `approve <run_id>`, `reject <run_id>`, `pause|resume|disable <project> [loop]`,
`alert test [project]`

`approve`/`reject` decide nothing (ADR 0078 decision 5): they answer with the link to the page where the run's gate
(or any other decision request, `approve dr_…`) is decided, approve or reject with a note.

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
reads everything else through its [tools](#tools). It changes a spec only by asking a human: `create_spec_change`
makes a `spec_change` decision request ([below](#spec-changes)); nothing is written until a human decides. Thinking
output (`reasoning_content`/`reasoning` or `<think>…</think>` in the answer) is kept out of the visible answer.
While an LLM call is running, the chat shows animated
dots + a **cancel** button (`POST /api/chat/cancel`); the request ends immediately; an HTTP call finishes in the
background, a CLI is killed. The model dropdown sits in the chat's title bar. It lists the LLM providers above
plus LLM connections from Settings, not agent connections and not the built-in `opencode` provider (the chat cannot
call either); with none it links admins to Settings.

### Tools

**Only for logged-in users** (ADR 0064 "Profiles"): the copilot gets tools only for a chat request of a session user
(`FABRIKANT_AUTH=local` or `oidc`, [auth](auth.md)). With `FABRIKANT_AUTH=none`, with the API token
(`FABRIKANT_TOKEN`) and from `fabrikant chat` it has none — no function calling, no MCP endpoint — and answers from
the summary, with a note that tools need a login. Tools follow the user's role: read tools need `viewer`; the chat
endpoint itself needs `operator`.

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
| `create_spec_change` | the one write (`operator` and up): a `spec_change` request (project, the spec's `_hash`, a patch, a reason) |

Nothing in the set starts, pauses, cancels or decides anything, or reaches connections, providers or secrets.
Results are masked like everything fabrikant hands to an agent (secret-looking keys, secret patterns, known secret
values; best effort) and capped at 24 000 characters: a log is cut to its tail, any other result over the cap is
refused with a hint to narrow the query. Every call acts as the chat agent `chat:<user>` of the logged-in user (logged
with the user and role), which can never respond to a decision request. The registry checks the user's role on every
call, for function calling and MCP alike.

- **HTTP providers** get the tools as OpenAI function calling; the server runs the calls in-process. Limits: 8
  rounds of calls, 8 calls per round, the whole request within the chat timeout (180 s), the cancel button checked
  before every completion and every call; after the last round one more completion without tools gives the answer.
  A provider that refuses the `tools` parameter (HTTP 400/404/422/501) is asked again without tools and answers
  from the summary.
- **CLI providers** reach the tools as an MCP server over HTTP, `POST /api/chat/mcp` on a listener of its own, with a
  token minted for the one chat request of the logged-in user (see below). The CLI runs its own tool loop; the server
  bounds it with the same timeout and cancel (the container is killed), with 64 tool calls per token and with two
  chat CLI executions per user at a time.

### Spec changes

`create_spec_change` takes the project, the `_hash` from `get_spec`, a patch (`loops` merged per loop,
`remove_loops`, `description`, `max_parallel`) and a reason. fabrikant renders the complete new spec, validates it,
refuses a stale hash and secret values the change introduces (a masked value sent back keeps the spec's own), and
stores a `spec_change` request (ADR 0078, stage 3) as the chat agent `chat:<user>` of the logged-in user (its
`source` and requester); a `viewer` cannot call it. The copilot answers with the
request's link. A human decides in the approvals inbox, where the review shows the whole diff and the complete new
spec; a spec in the projects directory is written on approval, a spec in a target repository gets a pull request
whose merge or close decides. A rejection needs a note, and the copilot's next prompt carries the latest decisions
on each project's spec changes as trusted `<human_decision>` blocks, so the note steers its next suggestion. The
old `apply <project>` command and the yaml proposals in answers are gone.

### CLI providers and the sandbox

In the chat a CLI provider always runs in the sandbox (ADR 0054), in an empty throwaway repository that is removed
afterwards — with or without tools. Without the sandbox it is refused with a message, never run on the host. It
needs `FABRIKANT_SANDBOX=1` and a runtime with a chat egress profile; for tools also the MCP listener.

**The MCP listener.** `FABRIKANT_CHAT_MCP_LISTEN=host:port` starts a listener of its own that serves only
`POST /api/chat/mcp` and accepts only chat tokens; `FABRIKANT_CHAT_MCP_URL` is its URL as the chat containers reach
it. Both need authentication: with `FABRIKANT_AUTH=none` the server refuses to start while either is set. The main
server (`FABRIKANT_HOST`) stays where it is, loopback included: never expose it for the chat.

- **Docker:** bind the listener to an address the chat proxy reaches, e.g. the `docker0` gateway
  (`FABRIKANT_CHAT_MCP_LISTEN=172.17.0.1:8766`, `FABRIKANT_CHAT_MCP_URL=http://host.docker.internal:8766`; the chat
  proxy resolves `host.docker.internal` to the host). `fabrikant egress start` starts the chat proxy beside the
  agents' proxy once `FABRIKANT_CHAT_MCP_URL` is set. Chat containers run on their own internal network
  (`fabrikant-chat-sandbox`) behind their own proxy, whose allowlist is only the chat CLIs' API hosts
  (`api.anthropic.com`, `api.githubcopilot.com`, `api.individual.githubcopilot.com`), the listener's host and
  `FABRIKANT_CHAT_EGRESS_ALLOWLIST` (e.g. your Copilot plan's host). Nothing of the agents' allowlist applies; the
  agents' proxy has no entry for the listener.
- **Kubernetes:** set `chatMcp.enabled` in the server chart (a port, a Service `<release>-chat-mcp` and a
  NetworkPolicy that admits that port only from the step namespace's chat proxy; it sets the listener, its URL and
  `FABRIKANT_K8S_CHAT_PROXY_URL`) and `chat.enabled` with `chat.mcpUrl` in the step chart (the chat proxy and the
  chat NetworkPolicies, [helm values](helm-values.md)). Chat pods carry the component `chat-sandbox` and reach only
  the chat proxy; step pods cannot reach the chat proxy or the listener. A chat pod's isolation gate also proves the
  step proxy unreachable and the listener reachable through the chat proxy; `helm test` checks both profiles.

The token: 256 random bits, minted only for a logged-in user's chat request and carrying their name and role, valid
for this request only (its timeout plus 30 s, revoked when it ends or is cancelled), only on the listener. It reaches
the container only in memory — Docker: an environment variable of the `docker` client (`-e NAME`, no value in the
arguments); Kubernetes: the memory-only environment file of the pod (only its name is in the client's arguments) —
and in the container a shell built-in writes the CLI's MCP configuration into `HOME` (memory, mode 0600) and unsets
the variable before the CLI starts. `claude` gets `--strict-mcp-config --allowedTools mcp__fabrikant` and no
built-in tools; `copilot` gets `--additional-mcp-config`, `--allow-tool fabrikant` and denies `shell`, `write`,
`read`, `url` and `memory`.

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
