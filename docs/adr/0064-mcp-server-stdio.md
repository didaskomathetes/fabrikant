# ADR 0064: MCP Server — fabrikant as a stdio Endpoint for MCP-Capable Agents

**Status:** Accepted (2026-11-21); re-landed on main 2026-11-25.
Amendment 2026-11-22: scope clarified as the *local* profile; hardening and opt-in approvals added;
hosted profile deferred to a future ADR.
Amendment 2026-11-23: the transport is the official MCP Python SDK instead of hand-rolled JSON-RPC
(reverses the original "zero extra dependencies" decision); spec-write tools added (opt-in); references fixed 2026-12-02.
Amendment 2026-12-07 (ADR 0078, "Chat copilot"): the hosted profile below is partly built, for the chat copilot
only — its tool set over HTTP (`POST /api/chat/mcp`, the SDK's streamable-HTTP app) on a listener of its own, only
with authentication, a token per chat request bound to the logged-in user, and the ADR 0030 roles.
Amendment 2026-12-07 (ADR 0078, "Stage 3: `spec_change`"): the spec-write proposals
(`propose_spec_change`, `list_spec_proposals`, `fabrikant proposals`, the JSON store) are replaced by `spec_change`
decision requests; `--allow-spec-write` gates creating them with `create_decision_request`.
Amendment 2026-12-16 (#589): the general hosted profile — `/api/mcp` on the main server (`FABRIKANT_MCP_HTTP=1`,
refused without authentication), per-user API tokens (hashed, optional expiry, revocable), audit actor
`mcp:<user>`, ADR 0030 roles per call with operators also allowed `spec_change` requests (see *Profiles*).
Amendment 2026-12-25 (ADR 0078, "Amendment 2026-12-25"): API tokens get scopes; a person can let a token decide some
requests or write specs directly. `--allow-spec-write` is retired: asking for a spec change needs no switch.
**Betrifft:** ADR 0034 (run store), ADR 0030 (auth/roles), ADR 0061 (replay)

## Context

The roadmap item "Spec as a standard" wants fabrikant's runs, specs and approvals to be
reachable from *any* MCP-capable agent (Claude Desktop, opencode, a coding agent, a
custom orchestrator). Today those capabilities are only reachable through the HTTP
API + web UI (ADR 0030) or the `fabrikant` CLI. An external agent would have to speak
raw HTTP, handle sessions/CSRF, and parse HTML-free JSON — none of which is what an
agent harness expects.

The Model Context Protocol (MCP) is the de-facto stdio/JSON-RPC convention for
exposing tools to agents. Giving fabrikant a first-class MCP server means an agent can
list projects, read a spec, inspect runs, and approve/reject a pending run using the
same primitives the UI uses — no HTTP, no auth handshake, no scraping.

## Overview

The MCP server is a thin adapter over the existing fabrikant primitives, in two profiles:
the local stdio server (`fabrikant mcp`, audited as actor `mcp`) and the hosted endpoint
(`POST /api/mcp`, per-user API tokens, ADR 0030 roles per call, audited as actor `mcp:<user>`).
A spec change is always a `spec_change` decision request created by asking a human, never a write.

*Note:* diagram updated 2026-12-17 to the amendments of 2026-12-07 and 2026-12-16.

**Local stdio profile**

```mermaid
sequenceDiagram
    autonumber
    participant C as MCP client (agent)
    participant M as fabrikant mcp (stdio server)
    participant P as fabrikant primitives (specs, runs, decisions)
    participant D as decision requests
    participant H as Human (UI / `fabrikant requests`)

    C->>M: tools/list, tools/call (stdio, long-lived process)
    M->>P: thin adapter (audited, actor `mcp`)
    P-->>M: result
    M-->>C: result / `isError`
    C->>M: create_decision_request (spec_change, behind `--allow-spec-write`)
    M->>D: validate, store request
    M-->>C: request id
    H->>D: approve / reject in UI or `fabrikant requests`
    H->>P: approval applies via regular `save_spec` (atomic, `.bak`)
```

**Hosted profile**

```mermaid
sequenceDiagram
    autonumber
    participant C as MCP client
    participant S as fabrikant server (POST /api/mcp)
    participant T as token check (api_tokens, user store role)
    participant R as RBAC gate (ADR 0030 roles)
    participant P as fabrikant primitives
    participant H as Human (UI / `fabrikant requests`)

    C->>S: POST /api/mcp with Bearer `fbk_` API token
    S->>T: refuse Origin header (403), authenticate token (401 if unknown, revoked, expired, outdated)
    T-->>S: user and current role
    S->>R: tools/list filtered, every tools/call checked (403 outside role)
    R->>P: permitted call, audited as actor `mcp:<user>`
    P-->>R: result
    R-->>C: masked result / `isError`
    C->>R: create_decision_request (spec_change allowed for operator)
    R->>P: decision request, never decided by a client
    P-->>C: request id
    H->>P: approve / reject in UI or `fabrikant requests`
```

Tokens for the hosted profile are managed with `fabrikant token` (local admin) or `/api/tokens`
(own tokens; an admin anyone's).

## Decision

### Transport: the official MCP Python SDK over stdio

*Amendment 2026-11-23.* The first version hand-rolled MCP (protocol `2025-03-26`, newline-delimited
JSON-RPC over stdio) to keep fabrikant free of extra dependencies. That is reversed: the server is built
on the **official `mcp` Python SDK** (a normal, core dependency; the exact version range is pinned in
`pyproject.toml`). Reasons:

- **Agents must connect reliably.** A hand-rolled server has to track every protocol revision itself and
  was never tested against a real client; the SDK is what clients are tested against.
- **Features we would otherwise hand-roll:** tool annotations (`readOnlyHint`, `destructiveHint`, ...)
  that clients use to decide what to auto-approve, typed tool arguments, output schemas and structured
  results, protocol version negotiation, and the HTTP transports and OAuth integration needed by the
  hosted profile.
- The cost is a heavier dependency tree (Pydantic, Starlette, uvicorn, httpx, ...). Accepted: MCP is a
  headline feature of fabrikant, and the dependency is the official, maintained one.

The transport for the local profile is stdio.

- Entry points: `fabrikant mcp` (CLI subcommand) and the `fabrikant-mcp` console script.
- The process is **long-lived**: the MCP client starts it and keeps the pipe open,
  exchanging messages. Run/approval actions spawn worker threads inside this process
  exactly like the HTTP server does, so the process must stay alive while a triggered
  run executes. If the client kills it, the next fabrikant server start reaps the
  orphaned runs (`reap_orphaned_runs`).

### Profiles

This server is the **local profile**: stdio, no authentication, the OS user is the identity.
A **hosted profile** needs a different transport (streamable HTTP), per-client
authentication, an identity in the audit actor instead of the constant `mcp`, and RBAC
reusing the ADR 0030 roles (`viewer` read tools, `operator` start/approve/reject, `admin`
the rest). It must refuse to start without authentication, as `auth.check_bind` does for the
HTTP server. The hosted profile is out of scope here. The official MCP SDK, now also used for the local profile,
is the basis for it (it provides both transports and an OAuth 2.1 resource-server integration).
See `docs/threat-model.md`.

*Amendment 2026-12-07 (ADR 0078, "Chat copilot"):* a first, narrow hosted profile exists — the chat copilot's
tools. It follows the rules above: it refuses to run without authentication (the server does not start with
`FABRIKANT_CHAT_MCP_URL`/`FABRIKANT_CHAT_MCP_LISTEN` and `FABRIKANT_AUTH=none`), the audit actor is `chat:<user>`,
and the tools follow the ADR 0030 roles (read tools `viewer`, writes `operator`), checked on every call. Its
credential is not a client login but a token per chat request, minted for a logged-in user's session and valid only
on the endpoint's own listener. A general hosted profile (any MCP client, its own login) is still open.

*Amendment 2026-12-16 (#589, "Hosted profile"):* the general hosted profile exists. Any MCP client reaches the
tools of this server over the SDK's streamable-HTTP app in stateless JSON mode, at `/api/mcp`:

- **Placement:** a path of the main HTTP server, not a listener of its own. A client reaches it where users reach
  the UI — the same bind address, reverse proxy and TLS termination — so a server installation needs no second
  port or ingress. (The chat endpoint keeps its own listener because sandbox containers must not reach the API;
  the alternative "a `/mcp` route" rejected below was about the *local* profile and its unauthenticated stdio
  trust.) The route checks its own bearer credential instead of the session gate; the webhook tunnel host never
  reaches it. Opt-in with `FABRIKANT_MCP_HTTP=1`; with `FABRIKANT_AUTH=none` the server refuses to start, as
  `auth.check_bind` does. A request with an `Origin` header is `403` (the transport's DNS-rebinding rule): MCP
  clients send none, and a comparison with `Host` would not stop a rebinding page.
- **Credential:** per-user API tokens (deferred "for later" in ADR 0030), table `api_tokens` in the store: a
  `fbk_` prefix plus 256 random bits, shown once, stored only as its SHA-256 (a high-entropy secret needs no slow
  KDF); optional expiry in days; revocation is a timestamp. Every request is authenticated (stateless), so a
  revoked or expired token — or one of a deleted user — gets `401` on the client's next call. A token belongs to
  a user of the local user store; the role is read from there on every call. Managed with
  `fabrikant token create|list|revoke` (a local admin) and `/api/tokens` (own tokens; an admin anyone's; an OIDC
  session only as admin, since its name is not tied to the local account). A token is bound to the account's salted
  password hash (column `user_stamp`): a new password or a re-created user makes it `outdated`. The
  shared `FABRIKANT_TOKEN` is not accepted: it names no user. OAuth 2.1 via the SDK stays a later step.
- **RBAC on every call:** `viewer` the read tools; `operator` also `start_run`, decision requests — **including
  `spec_change`**, which the local profile keeps behind `--allow-spec-write` — and memory proposals; `admin`
  everything (no tool is admin-only). This changes "operator start/approve/reject, admin the rest" above:
  approving is gone (ADR 0078), and asking a human for a spec change is an operator's act as in the chat
  (ADR 0078 "Chat copilot"), since a human still decides it *(since 2026-12-25 also a token with
  `decide:spec_change`, within limits)*. A `tools/call` outside the role is `403` before the
  tool runs, `tools/list` names only permitted tools, and the writing tools check the role again themselves.
  `FABRIKANT_MCP_READONLY` limits every caller to the read tools.
- **Audit and masking:** the actor is `mcp:<user>` (run `started_by`, request `requested_by`); results are masked
  exactly as in the local profile, and a leaked `fbk_` token is masked in text. The stdio local profile is
  unchanged (`mcp` / `mcp:<pid>`).

### Protocol handling

Handshake, version negotiation, `ping`, `tools/list`, `tools/call`, error mapping and malformed
input are handled by the SDK. A tool that raises a domain error returns an **`isError: true`** result
so the agent sees the message in-band. Tool visibility depends on flags (see *Tools*): 10 tools by
default, +2 with `--allow-approvals`, +2 with `--allow-spec-write`.

### Tools (runs, specs, approvals)

Each handler wraps an existing fabrikant primitive — no new business logic, only a
thin adapter. Actions are audited with actor `mcp`.

| Tool | Wraps | Category |
|---|---|---|
| `list_projects` | `specs.load_projects` | specs |
| `get_spec` | `load_projects` + `spec_hash` | specs |
| `get_raw_spec` | `specs.load_spec_raw` + `spec_hash` | specs |
| `validate_spec` | `specschema.validate_spec` (the spec JSON schema, on the *expanded* spec) | specs |
| `list_runs` | `runs.list_runs` (+ status/limit filter) | runs |
| `get_run` | `runs.get_run` | runs |
| `get_run_log` | `runs.get_run_log` (+ `lines` tail) | runs |
| `start_run` | `engine.start_priority_run` (trigger `mcp`) | runs |
| `queue_status` | `engine.pool_status` + `runs.load_records` | runs |
| `list_approvals` | `runs.pending_approvals` | approvals |
| `approve_run` | `chat._chat_resume(…, approve=True)` | approvals |
| `reject_run` | `chat._chat_resume(…, approve=False)` | approvals |
| `propose_spec_change` | `specs.save_spec(…, dry_run=True)` + persistent proposal store (`spec_proposals.py`); patch (`loops`, `remove_loops`, `description`, `max_parallel`) + required `base_hash` | spec-write |
| `list_spec_proposals` | proposal store | spec-write |

**Approvals are opt-in.** `approve_run` and `reject_run` are offered (and callable) only with
`--allow-approvals` or `FABRIKANT_MCP_ALLOW_APPROVALS=1`. Approval is the human gate, and locally
the caller is a model that may be prompt-injected; it must not reach the gate by default.
`--read-only` (or `FABRIKANT_MCP_READONLY=1`) additionally hides `start_run` and wins over
`--allow-approvals`. Hidden tools are refused at call time, not merely unlisted.

**Spec writes are opt-in and approval-gated.** An operator agent that can start and approve runs but
cannot create or edit the loops they run is only half an operator, so spec-write tools exist
(`propose_spec_change`, `list_spec_proposals`). They are offered and callable only
with `--allow-spec-write` or `FABRIKANT_MCP_ALLOW_SPEC_WRITE=1`; `--read-only` wins. A spec controls what
runs, including tiers, shell steps and sandbox/egress settings, so a prompt-injected agent with write
access is a larger risk than one that can only start runs. Therefore:

- the **default is propose-and-approve**: `propose_spec_change` takes a patch of an existing spec plus
  the `base_hash` from `get_spec`, runs the full schema validation and the stale-hash check without
  writing (`save_spec` dry run), and stores a proposal. The chat's proposal store is in-memory in the
  HTTP server process and not reachable from a separate `fabrikant mcp` process, so proposals live in a
  small persistent store (`<STATE_DIR>/spec-proposals`, one JSON file per proposal). A **human applies
  or rejects it with `fabrikant proposals list|show|apply|reject`**; nothing is written before that.
  Apply uses the regular `save_spec`: atomic write, previous file kept as `<spec>.bak`, comments
  preserved. The record keeps `proposed_by=mcp` and `decided_by=cli:<user>`;
- there is **no direct write**: an agent can never change a spec without a human decision *(exception since
  2026-12-25: an API token with the scope `spec:write`, ADR 0078)*. A
  one-call propose-and-apply tool was considered and dropped (see *Alternatives considered*);
- the tools edit **existing** specs only: creating a new project spec and deleting one are out of scope
  (a loop can be removed through `remove_loops` in a patch); applying proposals from the web UI is a
  follow-up;
- writes are confined to the projects directory, and secrets are never echoed back in results.

Every tool carries MCP **tool annotations** (`readOnlyHint`, `destructiveHint`, `idempotentHint`,
`openWorldHint=false`) so clients can prompt for the dangerous ones and auto-approve the read tools.

`approve_run`/`reject_run` reuse the **same atomic, audited resume path** the HTTP
`/api/approve` and `/api/reject` routes use (`_chat_resume`), so MCP approvals are
indistinguishable from UI approvals in the run record (except `actor=mcp`).

### Hardening

- **stdout is reserved for protocol messages.** The real stdout is kept for replies and
  `sys.stdout` points at stderr, so `print()` calls in the engine cannot corrupt the stream.
- **Failures are contained.** A failing request or tool yields a protocol error or an
  `isError` result; it never ends the long-lived process.
- **Conformance is the SDK's job**, and fabrikant proves it with a contract test: the SDK's own client
  spawns `fabrikant mcp` over stdio, lists tools (annotations present; opt-in tools hidden by default)
  and calls a read tool. This runs in CI.
- **Lifecycle:** orphaned runs are reaped at startup (like the HTTP server); on stdin EOF,
  in-flight run workers are drained for up to 10 minutes.
- **Inputs and outputs:** `limit`/`lines` are validated, `get_run_log` returns a bounded
  tail (flagged `truncated`), secret-looking keys (token, password, api key, ...) are redacted
  and the spec `_path` is dropped in `get_spec`. Token counts and limits (`max_tokens`,
  `token_budget`, ...) are not treated as secrets. Approve/reject failures are
  tool errors, not success-shaped results.
- **Masked values cannot be written back.** Agents only ever see masked secrets, so a proposal
  that contains the mask (`***redacted***`) is refused when proposed and again when applied;
  agents send only the fields they change.
- **Decisions are serialised.** Apply and reject run under one cross-process lock (CLI, web UI,
  MCP), so a proposal is decided exactly once.
- **Proposals are stored unencrypted** as JSON under `<state>/spec-proposals` (the patch may
  contain secret values the agent supplied); protect the state directory like the specs.

### Tool results

The SDK builds each `tools/call` result from the handler's return value: a text content block for
humans and, where the return type allows it, `structuredContent` for machines, so agents can parse either.

## Consequences

- Module `fabrikant/mcp_server.py` (rewritten on the SDK; the hand-rolled version is
  replaced); CLI subcommand `mcp` and console script `fabrikant-mcp` (existing, unchanged
  in name).
- New core dependency: the official `mcp` SDK (see *Transport*); no change to the spec format, the engine, or the store.
- Agents can drive fabrikant end-to-end (read specs → start a run → approve it) without
  HTTP.
- The MCP endpoint is **unauthenticated by design in the local profile** (stdio, local
  trust boundary, same as the CLI). Residual risk: a prompt-injected agent that has the
  server configured could start runs; approvals and spec writes are therefore opt-in (and spec writes
  are approval-gated by default). Remote exposure
  requires the hosted profile (see *Profiles*), not this server as it stands.

## Alternatives considered

- **Hand-rolled JSON-RPC over stdio (the original decision):** zero extra dependencies and about
  600 lines, but it tracks protocol revisions by hand, has no tool annotations or output schemas, and
  was never verified against a real client. **Rejected on 2026-11-23** in favour of the official SDK;
  reliable connection of coding agents outweighs the lean dependency tree.
- **Expose MCP over the existing HTTP server (a `/mcp` route):** couples the agent
  transport to the web server's lifecycle and auth; stdio is the MCP-native,
  process-local fit for a local factory. Rejected.
- **A direct spec-write tool (propose and apply in one call, behind a second opt-in):** dropped on
  2026-11-23. Propose-and-approve gives coding agents what they need to change specs with the human
  gate intact; a no-gate write path is the one place a prompt-injected agent could rewrite what runs.
- **A read-only MCP server (no `start_run`/`approve_run`, no spec writes):** safer, but defeats the
  point — an agent that can only watch the factory is not an operator. Write tools are
  included and audited like the UI's; read-only is available as a flag, and the
  approval and spec-write tools are opt-in (see *Tools*).
