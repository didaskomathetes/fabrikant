# ADR 0111: Chat sessions — stored in the database, one isolated pod per live session, started by the dispatcher

- Status: Proposed (2026-12-30)
- Date: 2026-12-30
- Issues: #739 (this ADR), #94 (epic), #740, #741, #742
- Amends: ADR 0078 ("Chat copilot"), ADR 0102 (the dispatcher also starts chat pods)

## Context

- **No conversation.** The chat sends one message at a time. The model never sees earlier turns, and a reload or a
  server restart loses everything (#94).
- **No chat in dispatcher mode.** A CLI provider (`claude`, `copilot`, `opencode`) runs in a sandbox pod that the server
  creates and drives over `pods/exec`. In dispatcher mode (ADR 0102) the server has no Kubernetes access, so such a chat
  cannot answer. Giving the access back (#1192) would let the server create, delete and exec into every pod of the step
  namespace, including the pods of running agents.
- **One pod per message.** Every message pays for a pod start, and nothing of the CLI's state survives it.

## Decision

### 1. Session and turns

- A **session** belongs to one user and one project scope. An OIDC user is known by issuer and `sub`, not by the name,
  which the identity provider can change or give to someone else. A session has a title, a provider and model of its
  own, and a state.
- A **turn** is one user message and its answer: `queued` → `running` → `done`, `failed` or `cancelled`. A session runs
  one turn at a time.
- A `queued` turn was never handed out, so it can go to a new pod. It is never stale: a pod may need longer to start
  than a running turn may stay silent. A `running` turn whose pod is lost becomes `failed` and is never retried
  automatically: it may already have created a decision request, and a retry would create it twice. The user can send
  the message again.
- Sessions and turns are rows in the run store (ADR 0034). Text is stored masked, with the redaction answers use today.
  Nothing chat-relevant lives only in process memory: running state and cancel requests are columns, so a server
  restart or a second replica loses nothing.

| Session state | Meaning |
|---|---|
| `starting` | A turn is queued and a pod is requested |
| `live` | The session's pod is up |
| `ended` | No pod. `end_reason`: `idle`, `user`, `max_age` or `error` |

### 2. One pod per live session, in the step namespace

- The server only writes to the database. **The dispatcher** claims a `starting` session with the compare-and-set and
  lease it uses for runs, and creates the chat pod in the step namespace.
- A pod serves exactly one session and is never reused or shared between users or sessions. There is no warm pool.
- It keeps every hardening of today's chat pod: non-root, read-only root file system, no capabilities, seccomp
  `RuntimeDefault`, no service account token, resource limits, the isolation gate, the component `chat-sandbox`, and
  the chat egress proxy as its only way out (ADR 0078). The CLI still gets no built-in tools.

### 3. The pod fetches its work; nobody execs into it

A small runner in the pod asks the server's chat listener for the next turn (long poll through the chat proxy), runs the
CLI and posts the answer. The listener gets these paths next to the MCP endpoint.

The dispatcher therefore needs `create`, `get`, `list`, `watch` and `delete` on pods in the step namespace, and **not**
`pods/exec`. It gets a Role of its own; the executor Role stays with the run Jobs. Kubernetes cannot limit a Role to
chat pods, so the dispatcher could also delete step pods; its code only touches pods with the component `chat-sandbox`,
which a test checks. This gives a taken-over dispatcher little new: it already creates the run Jobs, whose account may
create, delete and exec into step pods.

**The long poll is the heartbeat.** While a turn runs, the runner keeps polling for a cancel. Each poll updates
`last_seen` in the session row. When it is older than 60 s, the dispatcher deletes the pod and the session ends with
`error`, so a hung runner does not stay `live` until the maximum age. The runner enforces the chat timeout of a turn;
the server also fails a turn that is over it and has the pod deleted, in case the runner itself hangs. For turns of a
pod, `last_seen` replaces the heartbeat that the server thread of a request writes today.

No runner can poll while the server is down. The server therefore writes its own start time and a heartbeat to the
database, and the dispatcher deletes a silent pod only when the server has been up for longer than the 60 s.

### 4. Credentials

- The pod spec carries a **one-time start code**: 256 random bits, bound to the session, valid until first use and for
  at most the pod's startup timeout. The dispatcher generates it when it claims the session and stores only its hash in
  the session row. Whoever may read pods in the step namespace can read the code until it is used.
- The runner exchanges it for the **session token** and the credential of the session's LLM provider, both kept in
  memory only. The pod gets no other credential. A second use of the code is refused and ends the session, so a stolen
  code does not go unnoticed. This also happens when the server's answer to the first use is lost: the session ends with
  `error`, and the next message starts a new pod. A key made by the runner would avoid that, but is not worth the extra
  protocol.
- The LLM credential is the one the server uses for the session's provider. The runner can fetch it again with its
  session token, and the server renews it as it does for its own calls. A credential that expires during the session is
  replaced, and one that was removed or revoked is no longer handed out.
- The session token replaces the token per request: bound to user, role and session, stored as a hash, revoked when the
  session ends. A local user's role is checked on every call, so a removed user loses access at once. The role of an
  OIDC user is fixed at the login, so their session token ends with that login at the latest; a removal at the identity
  provider takes effect then. The cap of 64 tool calls stays, per turn.
- No Secret is created in the step namespace. It holds none by default (#140); with the optional memory gateway it holds
  that gateway's token, which an account that may create pods there can mount. The dispatcher's new Role includes that.
- The listener now also carries an LLM credential, so it must use TLS on Kubernetes. TLS exists since #365 but is
  optional: with chat pods, chart and server refuse a listener without it.

### 5. End of a pod

| Trigger | Setting (default) | Who acts |
|---|---|---|
| Idle: no turn queued or running | `FABRIKANT_CHAT_IDLE_TIMEOUT` (300 s) | The runner reports the end and exits |
| Maximum age | `FABRIKANT_CHAT_MAX_AGE` (4 h) | `activeDeadlineSeconds` of the pod |
| The user ends or deletes the session | – | The server records it, the dispatcher deletes the pod |
| Crash or eviction | – | The dispatcher sees it and records `error` |
| Hung runner: no poll for 60 s | – | The dispatcher deletes the pod and records `error` |

- A running turn is never idle; it has the chat timeout (180 s).
- Ending on idle and queueing a new turn are decided in one database transaction, so a message sent in the last second
  either reaches the pod or starts a new one. It is never lost.
- The dispatcher also removes chat pods whose session is not `starting` or `live`, including after its own restart.
- **The chat page** reads the session's state from the server. When a session ends, it says so and why; the conversation
  stays visible.

### 6. Going on with an ended session

An ended session stays in the list and can be read. A new message in it starts a **new pod**, and the conversation
continues. fabrikant always replays the history itself; no CLI's own session resume is used. That works the same for
every provider, survives the pod, and only masked text returns to the model.

The replay is bounded by a token budget per session (`FABRIKANT_CHAT_CONTEXT_TOKENS`). The database always keeps every
turn; only the model's view shrinks, and the page marks where it begins. The first version sends the newest finished
turns that fit, at most 100, without commands and tool calls; the newest one is cut rather than dropped. How older turns
are compacted instead of dropped is open (question 1).

### 7. Session selector

The chat panel gets a dropdown with the user's own sessions, newest first: title, project, state. Next to it are
**New**, **End** and **Delete**. Each session has its own model picker. A session links to the decision requests it
created, and a request links back.

### 8. Limits

- Live sessions per user: 2, as today's CLI limit. Per installation: `FABRIKANT_CHAT_MAX_LIVE` (10), the part of #366
  that covers pods. Over the limit the message is refused with a reason and not queued.
- An open session holds a pod's resource request until it ends. The idle timeout bounds that cost.

### 9. Tools, access, retention, audit

- **What the chat reaches:** everything its user may read through the server's API, as tools on the chat listener.
  The pod is isolated from the network, not from fabrikant: each tool runs in the server with the user's role. The CLI
  gets no direct HTTP access to the API, because the tools mask, limit and record every result.
- **Tools, first version:** today's registry (ADR 0078), extended until it covers the API's read routes: also the start
  overview, step events and transcripts, retry chains, KPIs and costs, model statistics and the flow. The two writes
  only create decision requests. A test compares the registry with the API routes, so a new read route gets a tool or is
  listed as left out on purpose, as connections, LLM providers, tokens and alerts are. The tool gateway (#724) is not a
  prerequisite: the pod knows one MCP address and one token, so moving to the gateway changes what answers there, not
  the pod or the session.
- **Tools, target:** a session reaches the instance through the tool gateway with the user's role; the registry becomes
  a provider of that gateway. A write call becomes a decision request whose subject is exactly that call,
  and the gateway executes it after a human approves. `chat:<user>` never decides. Tools that reveal connections,
  providers or secrets are never offered.
- **Projects:** the session's project is the default of every tool, not a limit for reading: a chat may compare
  projects, as its user can in the UI. A write names its project, and a write outside the session's project says so in
  the request, so the human who decides sees it. Injected text in a log can therefore make the model read other
  projects, but only what the user may read, and the answer goes to that user and the session's LLM provider. Roles per
  project come with #367; the tools then follow them.
- **Configurable scopes, later:** a deployment can set which tools a chat gets and which projects they reach, per role
  and per project. A setting only narrows what the user's role allows, never widens it, and no setting lets a chat
  decide a request. Without a setting the rules above apply. The first version has no such setting, but it already
  checks every call in one place in the server against the session's scope (tools and projects), so the setting only
  fills that scope.
- **Stored tool output:** the recorded call (later the gateway's), masked and cut to size, not the full raw output.
- **Access:** only the owner lists, reads, continues and deletes a session. Sharing is not part of this ADR.
- **Retention:** configurable per deployment, with an admin purge (#742).
- **Audit:** the session id is in the audit actor and in the requests a session creates.

### 10. Other set-ups

- **HTTP providers** need no pod. The server answers as today, in process; sessions, history and selector are the same.
- **`FABRIKANT_EXECUTION=inprocess`:** the server has the runtime access and starts the session's pod or container
  itself. Everything else is the same, on Kubernetes and Docker. Its cleanup at server start spares the pods of live
  sessions.
- **`FABRIKANT_AUTH=none`:** the listener serves only the paths of the runner, guarded by start code and session token,
  and no tools, as today.
- **`fabrikant chat`** stays one-shot and without tools.

## Consequences

- The server needs no Kubernetes access in dispatcher mode, with the chat on.
- The first message of a session waits for the pod to start; later ones do not. The page shows the start.
- With a CLI provider the chat works in dispatcher mode only while the dispatcher runs. A session that nobody claims
  within the startup timeout ends with `error` and says so.
- A server restart does not end live sessions: the runner reconnects, and the dispatcher waits for it (section 3).
- New code: three tables (sessions, turns, tool calls), listener paths, the runner, a chat launcher in the dispatcher, a
  Role, the missing read tools, the selector.

## Alternatives

- **The server creates the pods (#1192).** Smallest change, but it undoes the separation of ADR 0102.
- **A run Job that creates the chat pod.** No new rights for the dispatcher, but two pods per session, and the Job pod
  holds all run credentials for as long as the chat is open.
- **The dispatcher drives the pod over `pods/exec`.** Reuses today's client, but gives a long-running service exec into
  every step pod and routes every message through it.
- **A namespace of its own for chat pods.** A mistake in the dispatcher could then not delete the pods of running
  agents, and chats would have their own quota. But it is one more namespace to install, with its own proxy and
  NetworkPolicies, and no barrier against a taken-over dispatcher (section 3). It can be added later without changing
  the design.
- **Tools limited to the session's project.** Contains injected text better, but the chat could not answer questions
  across projects, and it would be stricter than the UI for the same user.
- **Direct access to the HTTP API from the pod.** Every route at once, but without masking, size limits and the record
  of tool calls, and with a credential that also opens the write routes.
- **A Secret per session.** Simpler than the start code, but puts credentials into the step namespace and needs rights
  on Secrets there.
- **One pod for several sessions.** Cheaper, but users would share a file system and processes.

## Open questions

1. **Compaction of long conversations.** Dropping old turns loses early decisions; a summary costs an extra model call
   and can be wrong or carry injected text from a tool result into every later turn. To settle: when it runs, which
   model writes it, what must survive word for word (the user's messages, links to decision requests), and how the page
   shows it. The summary would be stored next to the turns and never replace them.
2. **Defaults** for maximum age, live sessions and token budget (8000 for now). To be set after measuring the pod start
   and memory use.
3. **Form of the configurable scopes** (section 9): single tools or named groups, and where they are set (deployment,
   project spec, or both). To be settled together with the roles per project (#367) and the tool gateway (#724).

Decided with the maintainer on 2026-12-30: an ended session continues in a new pod (section 6).
