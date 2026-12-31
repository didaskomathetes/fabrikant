<sub>📚 [Docs](README.md) › [Agents](README.md#-agents)</sub>

# Project memory

Project memory (ADR 0079) holds what runs should know but that is neither in the repository nor in the issue: an
ad-hoc decision, a sprint goal, a convention a reviewer had to repeat, a gotcha a run found out the hard way. Every
entry is approved by a human before it is stored; nothing writes a memory directly.

**Stage 1 (this release):** storage, the `memory_change` decision request, the read API, the UI, and proposing from
agents (stdio MCP) and the chat copilot. Nothing deletes a memory yet ([below](#deleting)). Runs are **not** given memories yet: scope matching, expiry events,
full-text recall, injection at run start, the `recall` tool, embeddings and promotion to the repository follow in
the later stages of issue #380.

## What a memory is

| Field | Meaning |
|---|---|
| `memory_id` | `mem_…`, the memory across all its versions |
| `id`, `version` | `mv_…` and `1, 2, …`: one immutable row per version; `supersedes_id` names the previous version's row |
| `project` | the project, or none for a global memory |
| `kind` | `decision`, `goal`, `convention`, `fact` or `gotcha` |
| `title`, `body` | one line (≤ 200 characters) and the text runs will be given (≤ 4 000 characters) |
| `scopes` | scope bindings `{type, value}`; a project memory proposed without any is bound to `{type: project}` (before it is hashed); a global memory has none |
| `tags` | up to 20 short labels, stored sorted and unique |
| `valid_until` | optional date (`YYYY-MM-DD`) |
| `status` | `active`, `superseded` (an older version) or `expired` |
| `content_hash` | sha256 of the project and the content (text NFC-normalised, tags sorted): what a run will pin |
| `created_by`, `approved_by`, `request_id`, `source_run_id` | who asked, who approved, the request, the run it was learned in |

Scope types are validated against the defaults: `project` (no value), `loop`, `paths` (a glob), `epic` (an issue,
e.g. `#123`), `milestone` and `sprint`. In stage 1 a binding is stored as data only; matching it against a run, the
expiry rules and scope types from the configuration or a spec come with stage 2.

Memories live in the SQL run store (SQLite or PostgreSQL).

## Changing memory: `memory_change` requests

A change is a [decision request](runs.md#decision-requests-adr-proposal-0078) of kind `memory_change`. Its subject:

- `{op: create, memory: {kind, title, body, scopes?, tags?, valid_until?}, reason?}`;
- `{op: update, memory_id, base_version, base_hash, memory: {…the fields that change}, reason?}` — a new version;
  fields left out keep the current version's value;
- `{op: expire, memory_id, base_version, base_hash, reason?}`.

`base_version` and `base_hash` are the `version` and `content_hash` the creator read (`get_memory`): a request made on
an older version is refused, and one whose memory changed before the response becomes `stale`. A request about a
memory must name the memory's project (the tools fill it in). Refused as well: an unknown kind or scope type, text
over the limits, an update that changes nothing, a global memory with a `project` binding, **invisible and control
characters** (Unicode categories `Cc` — except line breaks and tabs in the body —, `Cf` such as bidi overrides,
zero-width characters and the U+E0000 tag characters, and `Co`; they could hide or reorder text in front of the
reviewer) in any text, tag, scope value or the reason, and **secret-shaped values** anywhere in the new entry or the reason
(tokens, keys, passwords in URLs; refused, never masked — a memory never holds credentials).

- **Review** (the approvals inbox): the entry as it would be stored, for an update the current version beside it, the
  changed fields and the diff of the text, the requester's reason, and **similar active memories of the same
  project** (a plain word match; full-text ranking is stage 2) — a near-duplicate should become an update.
- **Decision:** only a human operator responds; a rejection needs a note. Agents, MCP sessions, the chat copilot and
  the API token `FABRIKANT_TOKEN` never respond (ADR 0078, decision 5).
- **Effect:** internal. The response, the memory write and `applied` are one database transaction: a create inserts
  version 1, an update marks the current version `superseded` and inserts `version + 1`, an expiry marks the current
  version `expired`. The effect checks the base again under the row lock, so two updates of one version never both
  apply.

At most one version of a memory is `active`; the database enforces it with a partial unique index.

**For stage 3 (injection at run start):** an approved memory is human-approved but still text an agent proposed. The
block that injects memories into a prompt must use a delimiter the text cannot forge — a fence with a nonce made per
run (like the `<human_decision>` blocks of ADR 0078) or the entries as JSON — so that an entry can never close the
block and continue as instructions.

## Proposing

- **MCP** ([mcp.md](mcp.md)): `propose_memory` (`op`, `memory`, `project`, `memory_id`, `base_version`, `base_hash`,
  `reason`, `run_id`), not offered with `--read-only`; `list_memories` and `get_memory` read.
- **Chat** ([chat.md](chat.md)): `propose_memory` for a logged-in `operator` (or `admin`), as `chat:<user>/<session id>`; a viewer
  reads with `list_memories` and `get_memory`.
- **HTTP:** `POST /api/decision-requests` with `kind: memory_change`.

## Reading

Every signed-in user reads every memory (ADR 0079, decision 7):

- **UI:** **Memory** in the header — the list (`#/memory`, filtered by project, status and kind) and a memory's page
  (`#/memory/<mem_id>`) with every version and the open requests about it.
- **API:** `GET /api/memories?project=&status=&kind=&limit=&cursor=` (the current version of each memory, newest
  first, without the body; `status` `active` (default), `expired` or `all`) and `GET /api/memories/<id>` (`memory`,
  `history` newest first, `open_requests`).
- **CLI:** `fabrikant memory list [--project] [--status] [--kind]`, `fabrikant memory show <id>`.

## Deleting

Stage 1 has no delete: `expire` (a `memory_change` request a human approves) is the only way to take a memory out of
use, so the history of every memory stays complete. Deleting a memory — e.g. one that holds personal data — follows
in a step of its own, with its own amendment to ADR 0079.


## Memory gateway preview on Kubernetes

The memory gateway is an egress-side service next to the proxy (ADR 0095 §9). The server side and the gateway
service are implemented; the preview is off by default in both Helm charts. The sandbox presents only an opaque
session id and never sees the gateway credential or a run token.

Enable it for a Kubernetes installation:

1. Create the gateway credential as a Secret in the server release namespace and in the step namespace (the chart
   never renders a value; both pods read it through `secretKeyRef`):
   `kubectl -n fabrikant create secret generic fabrikant-gateway --from-literal=FABRIKANT_MEMORY_GATEWAY_TOKEN=<long-random-token>`
   and the same Secret in the step namespace (or reference an existing Secret with `tokenSecret`).
2. Upgrade the steps chart with the gateway on and the server Service URL:
   `helm upgrade steps deploy/helm/fabrikant-steps -n fabrikant-steps --reuse-values --set memoryGateway.enabled=true --set memoryGateway.serverUrl=http://fabrikant.fabrikant.svc:8321 --set memoryGateway.tokenSecret=fabrikant-gateway`
3. Upgrade the server chart with the gateway on and the matching Secret reference:
   `helm upgrade fabrikant deploy/helm/fabrikant -n fabrikant --reuse-values --set memoryGateway.enabled=true --set memoryGateway.tokenSecret=fabrikant-gateway`
   (with the Kubernetes sandbox runtime on, the engine reaches the gateway at the default Service URL of a
   `steps` release; override it with `memoryGateway.url`).
4. Create/approve a memory in the UI or with the API so there is something readable.
5. Run a manual check: start a run with an `opencode` agent step (the backend that registers the gateway as an MCP
   server). Ask the agent to call `memory_list` and read the approved memory with `memory_get`; confirm the run log
   records the read in the run's memory refs. In a sandboxed shell step, confirm `FABRIKANT_MEMORY_GATEWAY_TOKEN`
   is absent from the environment, mounted files and session files (`env | grep FABRIKANT_MEMORY` prints nothing).

Disable it again with `memoryGateway.enabled=false` in both charts — switch the server chart off first, then the
steps chart, so the engine stops using the gateway before its Service disappears; without the value the rendered
manifests stay as before.
