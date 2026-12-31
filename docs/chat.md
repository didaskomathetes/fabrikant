<sub>📚 [Docs](README.md) › [Use it](README.md#-use-it)</sub>

# Chat, LLM providers and connections

The chat interface (UI, `fabrikant chat "..."`, `POST /api/chat`) builds, changes and debugs loops — via commands
or via the LLM copilot.

In the web UI, the chat panel opens at the bottom of the page. Drag its top edge to resize it: the height is
clamped to at least 180 px and at most 80% of the viewport, the scrollable columns keep enough bottom padding
to stay clear of the panel, and the chosen height is stored in the browser's `localStorage` (key
`fabrikant.chatHeight`) and restored on reload.

**Commands:** `help`, `list`, `show <project>`, `run <project> <loop> [note]` (German alias `lauf`; start a run),
`runs [project]`, `log <run_id>`, `approve <run_id>`, `reject <run_id>`, `pause|resume|disable <project> [loop]`,
`alert test [project]`

`approve`/`reject` decide nothing (ADR 0078 decision 5): they answer with the link to the page where the run's gate
(or any other decision request, `approve dr_…`) is decided, approve or reject with a note.

## Sessions

A chat in the web UI or through `POST /api/chat` belongs to a stored **session** (#740) of one user and one project
scope (the project selected with its first message, or none). `POST /api/chat` without `session` starts one and returns
its id; with `session` it continues it, so the copilot knows what "yes" answers. Sessions and turns live in the run
store's database and survive a restart. `fabrikant chat` stays one-shot: no session, nothing stored.

- **Whose:** only the owner lists, opens, continues, cancels or deletes a session; anyone else, an `admin` included,
  gets `404`. Local users, OIDC users and the API token have separate sessions even under the same name.
  An OIDC user is known by issuer and `sub`, not by the name: a renamed user keeps the sessions, and a new user with an
  old name does not get them. With `FABRIKANT_AUTH=none` all sessions belong to the one local operator.
- **API:** `GET /api/chat/sessions` lists them, `GET /api/chat/sessions/<id>` returns one with its turns,
  `DELETE /api/chat/sessions/<id>` deletes one ([api.md](api.md)). The web page continues one session per selected
  project until it is reloaded; it has no session list yet (#741).
- **Stored:** the message, the answer and each tool call (arguments up to 2 000 characters, result up to 4 000), masked
  first and cut afterwards. Masking is the best-effort redaction of everything fabrikant hands to an agent.
- **What the model sees again:** the newest answered turns that fit `FABRIKANT_CHAT_CONTEXT_TOKENS` (default 8000; `0` =
  none). The count is an estimate (3 bytes per token) and covers the earlier turns only. Older turns stay stored but are
  not sent; a newest turn over the budget is cut, not dropped. Commands, failed or cancelled turns and tool calls are
  not sent again: the copilot reads anew what it needs. HTTP providers get the turns as messages, CLI providers as a
  transcript in the prompt; no CLI's own session resume is used.
- **One turn at a time:** a message to a session that is still answering gets `409`. That a turn runs, and that it was
  cancelled, is stored, so any server process can cancel it. A turn whose server process died reads as failed after 30
  seconds and no longer blocks its session.

## LLM copilot

Everything that isn't a command goes to the **active** LLM provider (OpenAI-compatible). Providers are
configured in `fabrikant.env` and switched in the UI (select at the top right, `POST /api/llm`):

- **Named providers** (any number, e.g. Ollama + local llama.cpp): `FABRIKANT_LLM_PROVIDERS=ollama,llama-cpp` +
  `FABRIKANT_LLM_OLLAMA_URL`/`_MODEL`/`_KEY` and `FABRIKANT_LLM_LLAMA_CPP_URL`/`_MODEL`/`_KEY` (hyphens in the
  name → underscores in the env prefix).
- **CLI providers** (`_CLI` instead of `_URL`, auth = the CLI's login, no key): `FABRIKANT_LLM_CLAUDE_CLI=claude`
  / `FABRIKANT_LLM_COPILOT_CLI=copilot` / `FABRIKANT_LLM_<NAME>_CLI=opencode` + `_MODEL`. In the chat they run
  **only in the sandbox**, with the copilot's tools and no other tool ([below](#cli-providers-and-the-sandbox));
  `temperature`/`max_tokens` are ignored. `llm` steps keep running them as before (tool-less, without repo
  instructions, in the sandbox only with `FABRIKANT_SANDBOX=1`). For `opencode`, see
  [opencode as LLM provider](#opencode-as-llm-provider).
- **Legacy** (one endpoint, becomes provider `default`): `FABRIKANT_LLM_URL`, `FABRIKANT_LLM_MODEL`, optionally
  `FABRIKANT_LLM_KEY`.

The active provider is persisted in the store (`active_llm` table; survives restarts and is shared by all
instances on the database — another instance's choice applies within a few seconds; a legacy `state/active_llm`
file is imported once and renamed aside; since the multi-model amendment of
ADR 0052 the persisted choice also carries the model); the default is the first configured
provider. `llm` steps can pin a provider via `provider:` and override the model via `model:`. The prompt holds a
short summary (projects, their loops with the latest run status, the number of open decision requests); the copilot
reads everything else through its [tools](#tools). It changes a spec only by asking a human: `create_spec_change`
makes a `spec_change` decision request ([below](#spec-changes)); nothing is written until a human decides. The same
holds for [project memory](memory.md): `propose_memory` makes a `memory_change` request. Thinking
output (`reasoning_content`/`reasoning` or `<think>…</think>` in the answer) is kept out of the visible answer.
While an LLM call is running, the chat shows animated
dots + a **cancel** button (`POST /api/chat/cancel`, only for the user's own request); the request ends immediately; an
HTTP call finishes in the background and its answer is dropped, a CLI is killed. The model dropdown sits in the chat's title bar. It lists the LLM providers above
plus LLM connections from Settings, not agent connections (the chat cannot call them); with none it links admins
to Settings. The built-in `opencode` connection is listed but never active by fallback: while no provider is active,
the dropdown starts with "choose a model". A provider whose connection carries a `models` list (ADR 0052
amendment) gets a second picker next to it: picking a provider and model sets both as the one persisted active
choice (`POST /api/llm` with `provider` and `model`). The picked model applies to the chat only: an `llm` step
without `provider:` follows the active provider but runs its default model (or the step's `model:`).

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
| `list_decision_requests`, `get_decision_request` | decision requests, one with its rendered review (a `spec_change` without the spec texts `base`/`content`: its review has the diff and the new spec, masked line by line) |
| `get_schedule` | the cron outlook: next times, last run, state, one-time overrides |
| `list_memories`, `get_memory` | project memories (ADR 0079), one with every version and its `content_hash` |
| `create_spec_change` | a write (`operator` and up): a `spec_change` request (project, the spec's `_hash`, a patch, a reason) |
| `propose_memory` | a write (`operator` and up): a `memory_change` request to create, update or expire a memory ([memory](memory.md)) |

The two writes only ask: a human decides each request in the approvals inbox. Nothing in the set starts, pauses,
cancels or decides anything, or reaches connections, providers or secrets.
Results are masked like everything fabrikant hands to an agent (secret-looking keys, secret patterns, known secret
values; best effort) and capped at 24 000 characters: a log is cut to its tail, any other result over the cap is
refused with a hint to narrow the query. Every call acts as the chat agent `chat:<user>/<session id>` of the logged-in user (logged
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
  chat CLI executions per user at a time. `claude` and `copilot` get the tools; `opencode` does not
  ([below](#opencode-in-the-chat-no-tools)).

### Spec changes

`create_spec_change` takes the project, the `_hash` from `get_spec`, a patch (`loops` merged per loop,
`remove_loops`, `description`, `max_parallel`) and a reason. fabrikant renders the complete new spec, validates it,
refuses a stale hash and secret values the change introduces (a masked value sent back keeps the spec's own), and
stores a `spec_change` request (ADR 0078, stage 3) as the chat agent `chat:<user>/<session id>` of the logged-in user (its
`source` and requester), with the session id in its context (`chat_session`, which no API client can set); a `viewer` cannot call it. The copilot answers with the
request's link. A human decides in the approvals inbox, where the review shows the whole diff and the complete new
spec; a spec in the projects directory is written on approval, a spec in a target repository gets a pull request
whose merge or close decides. A rejection needs a note, and the copilot's next prompt carries the latest decisions
on each project's spec changes as trusted `<human_decision>` blocks, so the note steers its next suggestion. The
old `apply <project>` command and the yaml proposals in answers are gone.

### CLI providers and the sandbox

In the chat a CLI provider always runs in the sandbox (ADR 0054), in an empty throwaway repository that is removed
afterwards — with or without tools. Without the sandbox it is refused with a message, never run on the host. It
needs `FABRIKANT_SANDBOX=1` and a runtime with a chat egress profile; for tools also the MCP listener.
On Docker `fabrikant egress start` creates the chat network and proxy only when `FABRIKANT_CHAT_MCP_URL` is set
(which needs authentication), so without that profile a CLI provider is refused with a message naming the setup:
turn authentication on (`FABRIKANT_AUTH=local` or `oidc`), set `FABRIKANT_CHAT_MCP_LISTEN` and
`FABRIKANT_CHAT_MCP_URL`, then run `fabrikant egress start` and restart the server. A chat network of your own
(`FABRIKANT_CHAT_SANDBOX_NETWORK`, with `FABRIKANT_CHAT_EGRESS_PROXY_URL`) needs none of this for a chat without tools.

**The MCP listener.** `FABRIKANT_CHAT_MCP_LISTEN=host:port` starts a listener of its own that serves only
`POST /api/chat/mcp` and accepts only chat tokens; `FABRIKANT_CHAT_MCP_URL` is its URL as the chat containers reach
it. Both need authentication: with `FABRIKANT_AUTH=none` the server refuses to start while either is set. The main
server (`FABRIKANT_HOST`) stays where it is, loopback included: never expose it for the chat.

- **Docker:** the chat proxy has a bridge of its own to the outside, `fabrikant-chat-egress`
  (`FABRIKANT_CHAT_EGRESS_SUBNET`, default `172.30.0.0/16`); no other container is on it, and the proxy resolves
  `host.docker.internal` to the host side of that bridge, its first address. Bind the listener there and nowhere
  else: `FABRIKANT_CHAT_MCP_LISTEN=172.30.0.1:8766`, `FABRIKANT_CHAT_MCP_URL=http://host.docker.internal:8766`. Run
  `fabrikant egress start` (it starts the chat proxy beside the agents' proxy once `FABRIKANT_CHAT_MCP_URL` is set,
  and creates the bridge) before the server, which binds the listener at start. Do not bind it on `docker0`
  (`172.17.0.1`): every container on the default bridge reaches that address. This works where the bridge's
  gateway is an address of the host (Linux, rootful Docker or Podman). With rootless Docker or Podman, or Docker
  Desktop, the bridge lives in a namespace or VM of its own: there the listener needs an address the VM or
  namespace forwards to, which other containers may reach as well — the residual risk is that they reach the
  listener, which still requires a live chat token (minted per request, revoked when it ends).
  Chat containers run on their own internal network
  (`fabrikant-chat-sandbox`) behind their own proxy, whose allowlist is only the chat CLIs' API hosts
  (`api.anthropic.com`, `api.githubcopilot.com`, `api.individual.githubcopilot.com`, `opencode.ai`), the listener's host and
  `FABRIKANT_CHAT_EGRESS_ALLOWLIST` (e.g. your Copilot plan's host). Nothing of the agents' allowlist applies; the
  agents' proxy has no entry for the listener.
- **Kubernetes:** set `chatMcp.enabled` in the server chart (a port, a Service `<release>-chat-mcp` and a
  NetworkPolicy that admits that port only from the step namespace's chat proxy; it sets the listener, its URL and
  `FABRIKANT_K8S_CHAT_PROXY_URL`) and `chat.enabled` with `chat.mcpUrl` in the step chart (the chat proxy and the
  chat NetworkPolicies, [helm values](helm-values.md)). Chat pods carry the component `chat-sandbox` and reach only
  the chat proxy; step pods cannot reach the chat proxy or the listener. A chat pod's isolation gate also proves the
  step proxy unreachable and the listener reachable through the chat proxy; `helm test` checks both profiles.

**TLS.** `FABRIKANT_CHAT_MCP_TLS_CERT` and `FABRIKANT_CHAT_MCP_TLS_KEY` (PEM files) make the listener speak TLS;
`FABRIKANT_CHAT_MCP_URL` must then be `https://` with a host name of the certificate. The connection is encrypted from
the CLI to the server: the chat proxy forwards it as a tunnel and sees neither token nor content. For a private CA set
`FABRIKANT_CHAT_MCP_CA`: the server hands that certificate to the container, where the CLI is told to trust it besides
its own list (`NODE_EXTRA_CA_CERTS`; not checked with the Copilot CLI, which fails to connect if it ignores the
variable). A CA with an `http://` URL is refused at start. An `https://` URL without a certificate logs a warning: it
only works if something in front of the listener terminates TLS. The key must not have a passphrase. A renewed certificate is used from the next connection on, without a restart. On Kubernetes set
`chatMcp.tls.secretName` ([server chart](../deploy/helm/fabrikant/README.md)). Without a certificate the listener speaks
plain HTTP, and whoever can read the traffic between the proxy and the server can replay the token while it lives.

The token: 256 random bits, minted only for a logged-in user's chat request and carrying their name and role, valid
for this request only (its timeout plus 30 s, revoked when it ends or is cancelled), only on the listener. It reaches
the container only in memory — Docker: an environment variable of the `docker` client (`-e NAME`, no value in the
arguments); Kubernetes: the memory-only environment file of the pod (only its name is in the client's arguments) —
and in the container a shell built-in writes the CLI's MCP configuration into `HOME` (memory, mode 0600) and unsets
the variable before the CLI starts. `claude` gets `--strict-mcp-config --allowedTools mcp__fabrikant` and no
built-in tools; `copilot` gets `--additional-mcp-config` and the allowlist `--available-tools` with exactly the
user's tools (`mcp:fabrikant-<tool>`, so the model sees no built-in tool), plus `--allow-tool fabrikant` and deny
rules for `shell`, `write`, `read`, `url` and `memory` as a second layer. Without tools `copilot` gets
`--available-tools builtin:fabrikant-no-tools`, a name that matches no tool: an empty `--available-tools` offers no
tool in copilot 1.0.129, but all of them in 1.0.108. Both were checked against copilot 1.0.129 with a stand-in model
(`COPILOT_PROVIDER_BASE_URL`) that records the tools of each request: without tools the model is offered none, with
them exactly the user's tools. A call of an offered tool reaches the MCP server; a call of a built-in tool or of
another tool of that server is refused as unknown. A model reply through the real Copilot service is still to be
verified, and the check does not run in CI yet (#370).

#### opencode in the chat: no tools

`opencode` gets no tools in the chat, for every user (degraded, not refused): the reply says so, and no token is
minted. opencode 2.2.5 connects MCP servers in the background, and `opencode run` takes the tool list of its first
model request before the server is connected; the fabrikant tools appear from the second request at the earliest,
so a chat answer would almost never use them. Checked against opencode 2.2.5 with a stand-in model and MCP server:
a remote `mcp.servers.fabrikant` entry (`headers` with `{file:…}`, `oauth: false`, `codemode: false`) and the chat
agent's rules "deny `*`, then allow `fabrikant_<tool>`" do narrow the second request to exactly those tools (plus
opencode's `skill` tool, which deny-all does not remove either); the first request had none. The chat runs in the
chat sandbox like the other CLIs, every permission denied; the built-in provider's host `opencode.ai` is on the chat
allowlist (its model gets the chat's system prompt and summary, as any chat provider does).

The container does not see the host's CLI login, so set the credential in `fabrikant.env`: `ANTHROPIC_API_KEY` or
`CLAUDE_CODE_OAUTH_TOKEN` for `claude`, `COPILOT_GITHUB_TOKEN` for `copilot`. The sandbox image must be set up as for
agent steps ([security layers](backends.md#security-layers-for-agent-processes)).

So far a signed-in `copilot` has been run in the sandbox only up to the service's quota error: a successful model
reply there, and its use of the MCP tools, are not verified yet. Use a fine-grained token with only "Copilot Requests" as `COPILOT_GITHUB_TOKEN`.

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
the store's `active_llm` table) or pinned by an `llm` step's `provider:`.

With the sandbox on, the call runs in the agent container like the other CLIs. The image in
`deploy/agent-sandbox/` contains opencode; the built-in provider reaches `opencode.ai`, which is not on the default
egress allowlist: add it via `FABRIKANT_EGRESS_ALLOWLIST` (other providers: their API hosts).

## Connections (ADR 0052)

LLM providers and agent backends can be maintained as **named connections** in the UI (gear icon at the top
right, writing only as `admin`). Env configuration (`FABRIKANT_LLM_*`, `FABRIKANT_AGENT_*`) keeps applying and
appears read-only (`env`); a UI connection with the same name overrides it.

- An agent step selects via `connection: <name>`; without it, the connection marked as default applies (if its
  backend matches the step). Precedence: step fields > `connection:` > default > env.
- An LLM connection can carry a **model list** (`models`: model id plus optional per-model pricing, ADR 0052
  amendment; price keys `input`, `output`, `cache_read`, `cache_write` in USD per 1M tokens price sandboxed opencode
  runs the CLI reports no cost for, see backends.md): the `model` column stays the connection's default model, the chat model picker offers the list, and
  `model: <connection>/<model>` resolves in agent steps (an `llm` step pins `provider: <connection>` and overrides
  `model:`). A model outside the list passes through unchanged — the list drives the picker and pricing, not access
  control. A connection whose name collides with an opencode built-in provider id (`opencode`, `opencode-go`) is
  registered under a safe internal name in the opencode config (both names are logged).
- An agent connection's secret is the opencode server password, or for `claude_code` the CLI's own credential
  (replacing the server-wide Claude auth for its steps; see [backends.md](backends.md#claude_code)). A
  `claude_code` connection with a secret also needs an explicit **authentication mode** (`api_key` for an
  Anthropic API key, `subscription` for a `claude setup-token` OAuth token): the UI shows the selector only for
  that driver and does not save a secret without a mode or one that does not fit it. A connection whose secret has
  no mode, stored earlier or by an API client, runs on the server-wide Claude auth, with a warning in the log.
  The same holds for a step's own `password` without `auth_mode`.
  The mode is never derived from the secret's shape.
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
