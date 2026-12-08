# Project memory

Project memory (ADR 0079) holds what runs should know but that is neither in the repository nor in the issue: an
ad-hoc decision, a sprint goal, a convention a reviewer had to repeat, a gotcha a run found out the hard way. Every
entry is approved by a human before it is stored; nothing writes a memory directly.

**Stage 1 (this release):** storage, the `memory_change` decision request, the read API, the UI, and proposing from
agents (stdio MCP) and the chat copilot. Runs are **not** given memories yet: scope matching, expiry events,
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
| `scopes` | scope bindings `{type, value}`; empty = the whole project |
| `tags` | up to 20 short labels, stored sorted and unique |
| `valid_until` | optional date (`YYYY-MM-DD`) |
| `status` | `active`, `superseded` (an older version) or `expired` |
| `content_hash` | sha256 of the project and the content (text NFC-normalised, tags sorted): what a run will pin |
| `created_by`, `approved_by`, `request_id`, `source_run_id` | who asked, who approved, the request, the run it was learned in |

Scope types are validated against the defaults: `project` (no value), `loop`, `paths` (a glob), `epic` (an issue,
e.g. `#123`), `milestone` and `sprint`. In stage 1 a binding is stored as data only; matching it against a run, the
expiry rules and scope types from the configuration or a spec come with stage 2.

Memories need the SQL run store (SQLite or PostgreSQL). With `FABRIKANT_RUN_STORE=json` every memory call answers
"unsupported" (HTTP `501`).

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
- **Chat** ([chat.md](chat.md)): `propose_memory` for a logged-in `operator` (or `admin`), as `chat:<user>`; a viewer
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

## Hard delete

An admin can delete a memory for good, e.g. when it holds personal data: `DELETE /api/memories/<id>`, the delete
button on its page, or `fabrikant memory delete <id>` (the CLI acts as the local admin). Every version goes, with its
scopes and tags; a run's references (`run_memory_refs`: memory id, version, content hash) stay, so a later replay can
report the entry as deleted. Only a person with the `admin` role deletes — not an operator, not an agent and not the
API token. The versions are locked before they are deleted, so an update approved at the same moment either waits
and is deleted with them or finds the memory gone (`stale`). Pending requests about a deleted memory become `stale`. The `memory_change` requests that created its
versions keep their subjects (the request history is immutable).
