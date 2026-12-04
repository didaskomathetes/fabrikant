# ADR 0078: Typed change proposals — one review path for spec, protected-push and memory changes

**Status:** Proposed (2026-12-04)
**Relates to:** ADR 0064 (MCP server, spec proposals), ADR 0066 (spec-proposal review UI), ADR 0010 (dynamic
gates, identities), ADR 0030 (roles, CSRF), ADR 0054 (per-run sandbox), ADR 0079 (project memory)

## Context

Several changes that an agent (or the chat copilot) can prepare must not take effect before a human has seen
them:

- **Spec changes.** MCP agents store spec proposals (ADR 0064) that a human reviews in the web UI (ADR 0066).
  The web chat keeps its own proposals in the memory of the server process (`chat._pending_specs`), outside that
  store: no review page, no audit, no stale check, lost on restart. Proposals can change only specs under
  `PROJECTS_DIR`, not a spec that lives in a target repository (`.fabrikant/fabrikant.yaml`, ADR 0047).
- **Pushes to protected paths.** A run that changes `.github/workflows/**` hands an attacker the repository's CI
  credentials the moment the branch is pushed, because GitHub runs the branch's workflow for `pull_request`
  events from the same repository; a workflow that assumes a cloud role through OIDC hands that role over too,
  unless the environment restricts which branches may deploy. The sandbox and the egress allowlist
  (ADR 0051/0054) protect the host and the agent's runtime, not GitHub's runners, and an approval before
  *merge* comes too late. The builder app therefore has no `workflows` permission, so these changes cannot be
  pushed at all today (an API commit fails with 403).
- **Memory changes** (ADR 0079). Approved memories become trusted prompt context for later runs, so a write that
  nobody reviewed makes a prompt injection permanent.
- **Improvement suggestions** (a later milestone): fabrikant proposes spec changes to optimise its own loops.

Each of these needs the same thing: a diff a human can read, a decision with role checks and an audit entry,
and a stale check. Building it three times would give three inboxes and three security reviews.

## Overview

```mermaid
flowchart LR
    S1["agent run"] --> P["proposal<br/>(kind, payload, base hash, source)"]
    S2["MCP agent"] --> P
    S3["chat copilot<br/>(on a human's request)"] --> P
    P --> D["server-side diff<br/>renderer per kind"]
    D --> R{"human review<br/>(UI / CLI / MCP)"}
    R -- "approve" --> A["apply strategy per kind"]
    R -- "reject" --> X["rejected (audited)"]
    A --> A1["spec: write file<br/>or PR to target repo"]
    A --> A2["push: resume the paused run,<br/>push with the protected identity"]
    A --> A3["memory: insert/update<br/>memory entry"]
```

## Decision

1. **One proposal store, typed by `kind`.** Proposals are first-class records in the run-store database
   (SQLite locally, PostgreSQL on Kubernetes, ADR 0034/0075) and readable through the API, CLI and MCP; no
   proposal lives in a file. The ADR 0064 store (today JSON files under `state/spec-proposals`, which a pod
   would lose on restart) moves there and gains a `kind` column: `spec`, `push`,
   `memory`. Every proposal records `kind`, `project`, `payload`, `base_hash` (state it was made against),
   `source` (`run:<id>`, `mcp`, `chat:<user>`, `ui:<user>`), `requested_by`, `status`
   (`pending | applied | rejected | stale`), `decided_by`, timestamps and a decision note. Existing spec proposals
   are migrated.

2. **A diff renderer and an apply strategy per kind**, registered like steps (one module per kind):

   | kind | diff | stale when | apply |
   |---|---|---|---|
   | `spec` | dry-run result vs. spec on disk (ADR 0066) | spec hash changed | spec under `PROJECTS_DIR`: write after approval (as today); spec in a target repo: open a PR there right away — the PR review **is** the decision (the proposal follows the PR: merged → applied, closed → rejected), so there is no second approval |
   | `push` | unified diff of the commit(s), protected paths first, capped with a stated cut | branch head moved | resume the paused run; its `git` step pushes with the protected identity |
   | `memory` | old vs. new entry (title, body, scopes, expiry) | entry changed since | insert/update/expire the memory (ADR 0079) |

   **Where an approved `spec` change goes depends on where the spec comes from, never on the server's disk
   alone.** A spec in a target repository (ADR 0047) is changed by the PR above. A spec under `PROJECTS_DIR` is
   written there only when that directory is durable (a local or single-host install); on Kubernetes the
   directory is an image or volume detail and a write would vanish with the pod, so there the server refuses the
   file apply and the project's spec has to come from a repository (PR path). Specs managed in the database
   itself, with the approved snapshot (decision 8) as the active spec, are a possible later source and need
   their own decision.

3. **Blocking vs. non-blocking.** `spec` and `memory` proposals are asynchronous: the proposing run, MCP session or
   chat continues. A `push` proposal **blocks**: the run pauses as `needs_approval` (reason `gate`, ADR 0010)
   and references the proposal; approving or rejecting the proposal resumes or ends the run. The decision is made
   in the approvals inbox (decision 9) like every other pending item, not in a second place.

4. **Protected-path push gate.** The `git` step gets `approval_paths` (globs). If a commit to push touches one of
   them, the step creates a `push` proposal and pauses before pushing. After approval the resumed step pushes
   with `push_identity` (a separate GitHub App with `contents` + `workflows` on the target repository only), so
   the commit is signed and the everyday builder identity never gets `workflows`. The token of that identity is
   host-only: it is never passed to a sandboxed step or an agent. Without `push_identity` the gate still pauses,
   and approval is refused with "no identity configured".

5. **A policy matrix decides who may do what**, per kind and per source:

   ```yaml
   proposals:
     policy:
       spec:   {agent: propose, mcp: propose, chat: propose, ui: propose, self_approval: true}
       memory: {agent: propose, mcp: propose, chat: propose, ui: propose, self_approval: true}
       push:   {agent: propose, self_approval: false}
   ```

   `propose` creates a pending proposal; a missing entry forbids it. `direct` (apply without review, later) is
   allowed **only for the `ui` source** (a human acting in the UI or CLI): agents, MCP sessions and the chat always
   propose (ADR 0064: an agent proposes, a human applies); validation refuses `direct` for them.
   `limits` cap the review load per source — e.g. `memory: {max_pending_per_run: 3}` — and proposals of one run
   or chat session are shown together in one review, so humans are not trained to click through a stream of
   small requests (approval fatigue would undo the protection this ADR is about).
   `self_approval` says whether the human who asked for a proposal (chat, UI) may approve it. Today the single
   operator may; with RBAC the matrix maps sources and decisions onto roles, and four-eyes becomes
   `self_approval: false`. Approval always needs the `operator` role (ADR 0030) and a CSRF token in the UI.

   The code-host parts work on GitHub and GitLab (ADR 0076): the target-repo spec PR is a merge request on
   GitLab. The protected-path gate is host-neutral; `push_identity` is GitHub-specific in stage 1 (a GitHub App
   signs its API commits) — on GitLab the gate pauses and the push needs a configured project access token,
   a declared gap until a signing equivalent is decided.

6. **The chat becomes a proposal frontend.** The chat copilot answers questions with read-only tools (the
   functions of `fabrikant mcp --read-only` plus KPI tools: costs, success rates, failure classes, loop health),
   with the existing secret redaction. On a human's request it creates `spec` or `memory` proposals through the
   store and shows their link and status; it never applies anything itself. `apply <project>` and
   `chat._pending_specs` are replaced by this path. Tools need an API provider with function calling; CLI
   providers keep the plain-text chat until they can be given the MCP server.

7. **Agent output stays data.** Payloads written by agents (a spec patch, a memory text, a diff) are untrusted:
   they are validated, secret-scanned (a proposal containing a secret-shaped value is refused) and rendered
   escaped. A proposal is effective only after a human decision on the rendered diff.

8. **Content-addressed spec snapshots.** Runs record only a `spec_hash` today, so replay (ADR 0061) and golden
   runs (ADR 0065) can report a changed spec but cannot show or restore the spec a run used. A table
   `spec_snapshots` (`hash`, `project`, `content`, `created_at`) stores every spec content
   once per hash: written at run start (deduplicated) and for each proposal (its base and its result). Runs
   keep their `spec_hash`; proposals reference `base_hash` and `result_hash`. The diff of a `spec` proposal, the
   spec history of a project, "what changed between these two runs" and replay with the exact spec all read
   from the same table. This needs a rule that specs already follow by convention and validation now enforces:
   **a spec holds no secret values**, only references (`${ENV_NAME}`, connection names); a secret-shaped literal
   makes validation fail. Snapshots can then be stored unmasked, and replay uses the exact spec.

9. **One global approvals inbox.** Every pending decision appears on one page of the web UI, independent of the
   project view: run gates (`approval: true`, `approval_when`, dynamic gates), `push` proposals, `spec` and `memory`
   proposals, and later requests that belong to no project (server-wide settings, improvement suggestions across
   projects). Each item has a `kind`, an optional `project`, its source, age and stale state; the list filters by
   project and kind. An item opens as its own page with deep link (for notifications), the full-width diff of
   its kind, the context (issue, PR, reason, permissions) and approve/reject under the role and CSRF rules of
   decision 5. The project view keeps its pending badges as filtered links into the inbox. CLI and MCP list and
   decide the same items. Until the store of decision 1 exists, the inbox reads run approvals (a stage-1 push gate
   keeps its pinned commit and diff on the run's approval record) and the ADR 0064 proposals side by side.

## Consequences

- One review page (the global inbox), one audit trail and one stale check for all agent-prepared changes and run
  gates; improvement suggestions, memory writes and project-less requests reuse it instead of growing their own.
- Workflow and infrastructure changes become possible for loops without giving the everyday identity CI write
  access, at the cost of a second GitHub App per target repository and a human decision before every such push.
- The proposal store moves into the database: a migration for existing JSON proposals, and the store follows the
  run store's backends. Spec snapshots add one row per distinct spec version, which makes spec history, run-to-run
  spec diffs and exact replay possible.
- Chat answers become tool-driven: better answers on runs and KPIs, but only with API providers; deployments that
  use CLI providers for the chat (claude, copilot) keep the plain-text chat until those CLIs can be given the
  fabrikant MCP server.
- Specs with secret literals stop validating; such specs have to move the value into the environment or a
  connection first.
- A blocked `push` proposal holds its run (and its worktree) until someone decides; stale proposals are visible
  and cannot be applied.

## Alternatives considered

- **Diff only inside the run approval** (a `diff` field on the approval record): simplest for pushes, but spec and
  memory proposals have no run to pause, so they would still need their own review path.
- **Give the builder app `workflows` and rely on merge approval:** the credentials are exposed on push, before
  any review.
- **A separate personal access token for workflow pushes:** commits created through the API with a PAT are not
  signed, and the exposure on push is the same; it does not replace the gate.
