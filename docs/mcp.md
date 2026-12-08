# MCP server (ADR 0064)

> The chat copilot's read-only tools are also served over HTTP, at `POST /api/chat/mcp`, for the sandboxed CLI of
> one chat request and only with its token; that endpoint is described in [chat](chat.md#tools), not here.

`fabrikant mcp` (or `fabrikant-mcp`) is a local stdio [MCP](https://modelcontextprotocol.io) server built on
the official Python SDK. It gives an MCP-capable agent (Claude Desktop, opencode, a coding agent) the
factory: list/inspect/validate specs, list runs and logs, start runs, queue status. No authentication:
the OS user is the identity (local profile); every action is audited as actor `mcp`. Secret-looking spec
values are redacted.

```json
{ "mcpServers": { "fabrikant": { "command": "fabrikant", "args": ["mcp"], "env": { "FABRIKANT_DATA": "/path/to/data" } } } }
```

(opencode: `"mcp": { "fabrikant": { "type": "local", "command": ["fabrikant", "mcp"] } }`. Without a global install:
`"command": "uv", "args": ["run", "--project", "/path/to/fabrikant", "fabrikant", "mcp"]`.)

<!-- [[[cog gen.mcp_tools() ]]] -->

| Tool | Offered | What it does |
|---|---|---|
| `list_projects` | always | List all fabrikant projects (YAML specs) with their description. |
| `get_spec` | always | Expanded spec of a project (loops, steps, triggers) plus content hash (`_hash`). |
| `get_raw_spec` | always | Raw (un-expanded) spec of a project plus content hash (`_hash`, the edit source). |
| `validate_spec` | always | Validate project specs against the JSON schema (like `fabrikant validate`). Pass `project` for one project, or omit it to validate every project. Returns valid + per-project errors. |
| `list_runs` | always | Run records, newest first; optional project / status / limit filters. |
| `get_run` | always | One run record by id (falls back to all projects if project omitted). |
| `get_run_log` | always | Run log as plain text, bounded to the last `lines` lines (default 2000). |
| `queue_status` | always | Worker-pool + run-queue snapshot (running / queued / needs_approval). |
| `list_approvals` | always | Open approval requests: runs in status `needs_approval`, newest first. |
| `list_decision_requests` | always | Decision requests (default: the open ones) without their subject, with a one-line summary each. |
| `get_decision_request` | always | One decision request with its rendered review, the decision and its note (a human's note is data). |
| `start_run` | unless `--read-only` | Start a loop run (mirrors `POST /api/runs`); queued if at the parallel limit. |
| `create_decision_request` | unless `--read-only` | Ask a human: create a decision request (validated by its kind; complete or refused). Returns its id. |
| `withdraw_decision_request` | unless `--read-only` | Withdraw a pending request this MCP session created. |
| `propose_spec_change` | with `--allow-spec-write` | Propose a spec change for human approval; nothing is written until a human applies it. |
| `list_spec_proposals` | with `--allow-spec-write` | List spec-change proposals (pending / applied / rejected), newest first. |

<!-- [[[end]]] -->

Risky tools are opt-in (not even listed otherwise); `--read-only` wins over all of them:

| Flag (env) | Adds |
|---|---|
| `--read-only` (`FABRIKANT_MCP_READONLY=1`) | removes `start_run` and every opt-in tool |
| `--allow-approvals` (`FABRIKANT_MCP_ALLOW_APPROVALS=1`) | nothing any more: accepted with a warning (see below) |
| `--allow-spec-write` (`FABRIKANT_MCP_ALLOW_SPEC_WRITE=1`) | `propose_spec_change`, `list_spec_proposals` |

Spec changes are **propose-and-approve**: the agent sends a patch (`loops`, `remove_loops`, `description`,
`max_parallel`) plus the `_hash` from `get_spec`; fabrikant validates it against the schema, refuses stale
hashes and stores a proposal. A human reviews and applies it with `fabrikant proposals list|show|apply|reject`
(atomic write, previous file kept as `<spec>.bak`, comments preserved). `apply` prints the patch and needs
`--yes` to proceed, since an applied patch can add shell steps. Only specs inside the projects dir can change.
`--read-only` affects only the MCP server; `fabrikant proposals` is the human side and is not gated by it.

Anything returned to the agent (`get_run`, `list_runs`, `get_run_log`, `list_approvals`) is scrubbed: values of
secret-looking keys are masked and secret patterns (bearer tokens, API keys, `key=value`, URLs with embedded credentials)
are redacted in strings. This is best-effort pattern matching, not a guarantee.

**Decision requests** (ADR proposal 0078): an MCP client is an agent. It can list and read requests, create one
(`create_decision_request`, validated by its kind) and withdraw one it created; it can never respond. A human
decides on the request's page in the approvals inbox or with `fabrikant requests approve|reject`.

**Run gates** are `step_run` decision requests (ADR 0078, "Stage 2: `step_run`"), so an MCP client never approves
or rejects a run either: the former opt-in tools `approve_run`/`reject_run` are removed. `--allow-approvals` and
`FABRIKANT_MCP_ALLOW_APPROVALS` are still accepted, so existing launch configurations keep working, and only print a
warning. `list_approvals` and `get_decision_request` show what a run waits on.

The web UI shows pending proposals too (ADR 0066), in the approvals inbox (header **Approvals**; a badge on the
project row opens it filtered by the project). Its detail page shows the diff (loops added/changed/removed, red/green
line diff, secrets masked, stale warning) where an operator can apply or reject (`GET /api/spec-proposals[/<id>]`,
`POST /api/spec-proposals/<id>/apply|reject`; audited as `ui:<user>`).
