# ADR 0079: Project memory — approved facts and decisions that runs recall

**Status:** Accepted (2026-12-06; proposed 2026-12-04; amended 2026-12-08: the identifiers of decision 1, stage 1; amended 2026-12-10: SQL-only run store (#420))
**Relates to:** ADR 0078 (decision requests), ADR 0034 (run store), ADR 0061/0065 (replay, golden evals),
ADR 0064 (MCP server), ADR 0028 (agent state)

## Context

Agents start every run from the repository and the issue. Knowledge that is not (yet) in either is lost between
runs: ad-hoc decisions ("we aim for milestone release X and do architecture change Y anyway — take it into
account when building the API"), sprint goals, conventions a reviewer had to repeat, gotchas a run found out the
hard way. Humans hold this in their heads or in chat; the next run repeats the mistake.

`agent_state` (ADR 0028) is not this: it is key-value bookkeeping ("already processed") for loops, not text a
model reads. Repository docs (AGENTS.md, ADRs) are the right home for stable knowledge, but they need a PR and
fit badly for short-lived goals.

Memory is also an attack surface: text that is injected into every matching prompt as trusted context makes a
prompt injection permanent if it can be written without review.

## Overview

```mermaid
flowchart LR
    W1["agent / MCP / chat"] -- "memory_change request (ADR 0078)" --> H{"human review<br/>(diff)"}
    H -- "approve" --> M[("memories<br/>(run-store DB)")]
    M --> F["scope filter<br/>(deterministic)"]
    F --> K["full-text rank"]
    F --> V["vector rank<br/>(optional)"]
    K --> RRF["fusion + token budget"]
    V --> RRF
    RRF --> I["inject at run start<br/>(project memory block)"]
    RRF --> Q["recall(query)<br/>(MCP / chat tool)"]
    I --> REF["run_memory_refs<br/>(id + version per run)"]
```

## Decision

1. **Memories live in the run-store database** (SQLite and PostgreSQL, ADR 0034), table `memories`: `id`,
   `project` (or global), `kind` (`decision`, `goal`, `convention`, `fact`, `gotcha`, extensible), `title`,
   `body` (text), `scopes` (see 2), `tags`, `status` (`active | superseded | expired`), `valid_until`,
   `supersedes_id`, `version`, `content_hash`, `created_by`, `approved_by`, `request_id`, `source_run_id`,
   timestamps. **Every version is its own immutable row:** a change inserts a new row with `version + 1` and
   `supersedes_id` pointing to the previous one, which becomes `superseded`; nothing is edited in place. The
   system never deletes entries, it only expires or supersedes them, so audit and replay keep working. An admin
   can **hard-delete** an entry (e.g. it holds personal data that must go): all its versions go, and
   `run_memory_refs` keep id, version and content hash, so a replay reports the entry as deleted.

   *Amended 2026-12-08 (stage 1, #380): the identifiers.* Each version row has its own `id` (`mv_…`), which
   `supersedes_id` names; the memory across its versions is `memory_id` (`mem_…`), and that is the "id" a run
   reference, the API and the UI use. An expiry also records `expired_at`, `expired_by` and the request
   (`expire_request_id`); scopes and tags are child rows of a version. Nothing of the decision changes.
   *Stage 1 builds no hard delete:* `expire` is the only way out of use; deleting is designed again in an amendment
   of its own.

   *(Proposed, not accepted: that design is ADR 0089, memory sealing — `seal` first, complete erasure later. If it
   is accepted, it replaces the hard delete above.)*

2. **Scopes are configurable.** A scope is a named type built from a fixed, extensible set of match rules in the
   code (`project`, `loop`, `paths` (globs against the issue's or diff's files), `label`, `issue_parent` (epic),
   `milestone`) plus expiry rules (`expires_on: issue_closed | milestone_closed`, `expires_after: 14d`).
   `issue_parent` and `milestone` read the issue host through its port (ADR 0076): GitHub sub-issues and
   milestones, GitLab epics (where the tier has them) and milestones; a host without the concept reports the
   scope as unsupported at validation instead of silently never matching.
   fabrikant ships defaults; the global configuration or a project's spec adds or overrides scope types:

   ```yaml
   memory:
     scopes:
       project:   {}
       loop:      {match: loop}
       paths:     {match: paths}
       epic:      {match: issue_parent, expires_on: issue_closed}
       milestone: {match: milestone, expires_on: milestone_closed}
       sprint:    {expires_after: 14d}
   ```

   A memory carries one or more scope bindings (e.g. `epic: #123` and `paths: src/eval/**`). Configuration
   cannot add match logic, only combine the rules, so selection stays deterministic and testable. An expiry
   event sets the memory to `expired`.

3. **Writing goes through decision requests only** (ADR 0078, kind `memory_change`): agents, MCP sessions and the chat (on a
   human's request) propose; a human approves after seeing the diff. The review shows similar existing entries
   (same scope, full-text match), so a near-duplicate becomes an update instead of a second entry, and the
   The ADR 0078 limits (decision 7) keep agents from flooding the review. Which sources may propose, and whether a
   human may write directly, is part of the ADR 0078 policy (decision 7, server configuration), so RBAC can tighten it later. Proposals are
   secret-scanned; a memory never contains credentials.

4. **Recall is hybrid, deterministic first:**
   1. hard filter: project, `active`, not expired, scope bindings matching the run (loop, labels, parent issue,
      milestone, paths of the issue or diff);
   2. full-text rank (SQLite FTS5, PostgreSQL `tsvector`);
   3. vector rank, **optional**: an embedding table (`memory_id`, `model`, `dim`, vector) is part of the schema
      from the start, pgvector on PostgreSQL, a brute-force cosine fallback on SQLite (enough for a few thousand
      entries). Embeddings come from an `Embedder` interface, the same pattern as the injection detector
      (ADR 0060, stage C): a small local text-embedding model runs **in the server process**, shipped as an
      optional extra (`fabrikant[memory-embeddings]`, CPU, pinned model revision and a configurable model
      cache, no network call per query); a remote provider via a named connection can be added behind the same
      interface. Without the extra, recall uses full text only; a configured but missing extra fails loudly at
      start. A changed model re-embeds without touching the memories. With the Kubernetes runtime (ADR 0075) the
      model is loaded only by the long-running server, where memory vectors are computed when a request is
      applied. Run orchestrator jobs recall with full text and do not call the server (ADR 0075 removes
      orchestrator-to-server calls); vector recall for them needs the model in the job or an embedding
      connection and is decided when needed;
   4. reciprocal rank fusion, then a token budget.

   v1 ships 1, 2 and 4, plus 3 when the extra is installed. Ranking is deterministic per backend (FTS5 and
   `tsvector` score differently); replay does not depend on it, because a run pins the entries it got (6).

5. **Both push and pull.** At run start the engine injects the recalled memories into agent prompts as a marked
   block ("Project memory, approved by …"), separate from untrusted issue text. **Precedence:** the repository's
   own guidance (AGENTS.md/CLAUDE.md, ADRs) and the spec win over memory; the block says so, and a memory that
   contradicts them is a candidate for promotion (8), not an override. **The block is never read back from
   anything a step can write.** The carry directory is two-way (a sandbox's changes come back through it), so
   memory is not taken from it: the engine rebuilds the block from the database on every use, verifies each
   entry's hash against the pinned `run_memory_refs` hash (6), and delivers it to the sandbox through a
   read-only, one-way input channel (like the step's other inputs, ADR 0054/0075). A mismatch or a missing entry
   fails the step closed; the block is never injected partly. During a run or a chat, `recall(query)`
   is offered as an MCP and chat tool. A runtime query *from inside the sandbox* needs a host channel through
   the egress proxy and is decided separately.

6. **Runs record what they were given:** `run_memory_refs` stores memory id, version and content hash per run. Replay
   (ADR 0061) and golden evals (ADR 0065) pin that set, so a replay sees the same memory, and "why did the agent
   build it this way" stays answerable.

7. **Visibility:** every memory is readable by every signed-in user (ADR 0030 has no per-project access yet).
   Restricting reading by role or project is a later RBAC decision; it needs no schema change, because every
   memory carries its project and scopes.

8. **Promotion to the repository.** Memory is for knowledge that does not belong in the repo yet. A memory that
   has stayed stable can be promoted: fabrikant proposes a PR that moves it into AGENTS.md or an ADR, and the
   memory is superseded once that PR is merged.

## Consequences

- Runs get project context that is neither in the repo nor in the issue, with a human decision on every entry and
  a record of which entries each run used.
- Time-bound goals expire with their epic, milestone or deadline instead of steering agents months later.
- Two more tables and a migration per run-store backend; FTS needs SQLite's FTS5 (standard in CPython builds) or
  PostgreSQL full-text search.
- Prompt size grows by the memory block; the token budget caps it.
- Memory can contradict the repository; precedence keeps the repo authoritative, and promotion moves lasting
  knowledge there instead of letting the two drift.
- Vector search is opt-in: the `memory-embeddings` extra adds a model download (once, cached) and CPU work in the
  server process at write time and per recall query; without it nothing changes.

## Alternatives considered

- **Memories as files in the repository** (a `MEMORY.md`): every write is a PR and every short-lived goal stays in
  history; no scoping, expiry or recall per run.
- **Free writes by agents with later cleanup:** fast, but a poisoned memory reaches every matching run before a
  human sees it.
- **Vector search only:** non-deterministic and hard to explain why an entry was or was not injected; scope
  filters and full text come first.
