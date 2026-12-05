# ADR 0078: Decision requests — one mechanism for everything a human decides

**Status:** Proposed (2026-12-04, revised 2026-12-05: from "typed change proposals" to decision requests)
**Relates to:** ADR 0010 (dynamic gates, identities), ADR 0017 (`approval_when`), ADR 0030 (roles, CSRF),
ADR 0034 (run store), ADR 0047 (spec sources), ADR 0054 (per-run sandbox), ADR 0057 (launcher), ADR 0059
(escalation), ADR 0064/0066 (spec proposals), ADR 0075 (Kubernetes), ADR 0076 (code-host ports), ADR 0079
(project memory), ADR 0080 (typed step results)
**Amends:** ADR 0010, 0017, 0059, 0064, 0066 (see "Amendments")

## Context

fabrikant asks a human in seven different ways today, each grown on its own: a step with `approval: true`, an
`approval_when` condition (ADR 0017), a dynamic gate set by a step (ADR 0010), a `human_gate` step, an
escalation that labels the issue `needs human` (ADR 0059), spec proposals stored as JSON files and reviewed in a
per-project modal (ADR 0064/0066), and — new — a push gate for protected paths. Memory writes (ADR 0079) would
be the eighth. Each has its own state, its own UI, its own audit (or none), its own rule for who may decide.

Building the push gate made the cost visible:

- The diff and the pinned commit lived as columns on the run's approval record. A run has one such record, so a
  later gate overwrote what a human had approved, and any step could fill those columns and show a fake diff.
- The request was "approve run X", while the push used the run's branch: display and effect came from two
  sources, which then needed sha pinning to be bound together again.
- Who may decide was a per-channel flag (chat and MCP may not), with permissive defaults for every new channel.
- The pending items had to be gathered from several stores to show one inbox.
- On Kubernetes (ADR 0075) the server's disk is ephemeral: a decision record, a proposal or an approved spec
  written to a file is lost with the pod.

What all of them have in common: something has to wait for a human, the human needs to see exactly what they
decide on, and the decision has to be recorded and applied exactly as seen.

## Overview

```mermaid
flowchart LR
    R["run step"] -- "create" --> DR["decision request<br/>(id, kind, subject, status)"]
    M["MCP agent"] -- "create" --> DR
    C["chat copilot<br/>(on a human's request)"] -- "create" --> DR
    S["fabrikant itself<br/>(protected-path policy, gates)"] -- "create" --> DR
    DR --> V["kind module:<br/>validate · render · stale check"]
    V --> I["approvals inbox<br/>(one page, all projects)"]
    I -- "respond (human only)" --> E["kind module:<br/>effect"]
    E --> E1["git_push: apply patch, push"]
    E --> E2["spec_change: write / open PR"]
    E --> E3["memory_change: store entry"]
    E --> E4["step_run / human_input:<br/>wake the waiting run"]
```

## Decision

1. **One record: the decision request.** Every question to a human is a `decision_request` in the run-store
   database: `id` (opaque, prefixed `dr_`), `kind`, `project` (optional — server-wide requests have none),
   `source` (`run:<id>`, `mcp:<session>`, `chat:<user>`, `spec`, `system`), `run_id` (optional), `subject`
   (the thing to decide on, see 3), `context` (reason, issue, PR, permissions — display only), `status`,
   `response`, `requested_by`, `decided_by`, `requested_at`, `decided_at`, `applied_at` and a decision note.
   - **Status:** `pending → approved | rejected | answered → applied | failed`, plus `stale` (the subject no
     longer applies) and `withdrawn` (the source cancelled it). `approved` and `applied` are separate: an
     approved push can still fail to apply.
   - **Immutable subject:** a request never changes after creation. A new state means a new request; the old one
     becomes `stale` and cannot be approved into an effect.
   - **Database only:** no request, subject or decision lives in a file. Requests need the SQL run store
     (SQLite locally, PostgreSQL on Kubernetes); the JSON store does not support them.

2. **Kinds, registered like steps.** A kind module defines the subject schema and validation, the renderer for
   the review, the response type, the stale check, the effect, and whether the request blocks its run:

   | kind | subject | response | effect | blocks |
   |---|---|---|---|---|
   | `git_push` | patch, `base_sha`, branch, commit message | approve/reject | apply the patch on `base_sha`, commit and push as the push identity (4, 9) | yes |
   | `spec_change` | the complete new spec | approve/reject | write it or open a PR, depending on the spec's source (11) | no |
   | `memory_change` | the entry, old and new (ADR 0079) | approve/reject | insert/update/expire the entry | no |
   | `step_run` | step, reason, permissions, tier | approve/reject | the waiting run continues or ends | yes |
   | `human_input` | question, context, optional choices | an answer (choice or text) | the answer reaches the waiting run as a trusted value | yes |

   New kinds (improvement suggestions, server settings) add a module, not a mechanism.

3. **The subject is the thing itself.** What a human sees and what is applied come from the same subject; the
   server renders the review from it and applies exactly it. A request never carries a display-only payload
   (a diff text next to a branch that is pushed separately). For `git_push` the subject is the patch: the change
   travels as text, through the API, and nothing outside it reaches the remote. Consequences:
   - **Complete or refused:** subjects are stored and shown whole. Over the size cap, a request is refused, never
     shown cut. Content that cannot be reviewed as text — binary changes, symlink or submodule changes on
     protected paths, a change that only `.gitattributes` makes non-textual — is refused.
   - **Secret-shaped values** in a `git_push`, `spec_change` or `memory_change` subject are refused, not
     redacted: redaction would hide part of what is approved, and approving would publish the secret.
   - **Agent-written subjects stay data:** validated, rendered escaped, never interpreted.
   - **Context beyond the diff:** a change can be harmless in its hunks and harmful through what it does not
     show (a constant used differently elsewhere in the file, a caller that relies on the old behaviour). The
     review of a `git_push` can therefore expand every file to its full content — the file at `base_sha` with
     the patch applied, changed lines highlighted — and show the untouched files of the same directory on
     request. The server derives this on demand from the base (the remote state, not the agent's worktree) and
     the subject, so the expanded view is exactly as trustworthy as the diff; it is not stored with the request
     and does not count against the size cap. A `spec_change` shows the complete new spec beside the diff.

4. **`git_push` applies the approved patch; history stays intact.**
   - `base_sha` is the current head of the remote branch (or of the base branch for a new branch). The push is a
     fast-forward, never a force push; if the remote moved, the request is `stale`.
   - The effect applies the patch on `base_sha` and creates one commit through the code host as the push
     identity, so it is signed. Where the run's own commit is available (shared repository), the resulting tree
     must equal it, otherwise the effect fails.
   - After the push, the run's local branch is reset to the pushed commit; later runs check out the remote state.
   - Only the approved end state is published: intermediate agent commits never reach the remote. The agent's
     commit structure and authorship are not kept; the commit message can credit the builder
     (`Co-authored-by`), and develop branches are squash-merged anyway.

5. **Only humans decide, and only by a deterministic action.** Responding needs a human actor with the
   `operator` role (ADR 0030), through a UI control with a CSRF token or a CLI command. Agent actors — runs, MCP
   sessions, the chat copilot — can create and withdraw requests, never respond. A decision is never derived from
   an LLM-interpreted message: the chat shows a link to the request instead of accepting "approve" as text. The
   rule is checked on the actor, not on the channel, so a new channel is closed by default.

   **A rejection says why, and the reason steers the next attempt.** Rejecting needs a note (the UI shows a text
   box, the CLI takes `--note`); approving may carry one. The note is stored with the decision (audit) and goes
   back to the source as human-written input: a waiting run receives it as the response's reason and can hand it
   to its agent (e.g. "rejected: keep the job timeout at 60 min"); for a request that did not block, the next run
   on the same issue or branch gets the earlier decisions and notes in its context, and an MCP session reads them
   from the request. A note is trusted as human input but enters prompts as data, like any other context.

6. **Waiting is one engine primitive.** A blocking request pauses its run (status `needs_approval`, the run
   references the request id); the response wakes it — no polling, no failure-and-retry loop. A run waits on
   requests only, so the same primitive serves every blocking kind. Waiting on other events (a check run that
   completes) can reuse it later and is not decided here.

7. **Policy is server configuration.** Which sources may create which kinds, limits per run or chat session
   (e.g. `memory_change: {max_pending_per_run: 3}`, so reviews are not trained into click-through), and whether
   the human who asked for a request may decide it (`self_approval`) live in the server's configuration, never
   in a spec: a spec from a target repository (ADR 0047) must not loosen its own review. For a request created by
   a run the requester is the human who started the run, if any. `self_approval: false` with a single operator
   would block every request; the server warns about it at start. Applying a change without a request
   (`direct`) is possible only for a human acting in the UI or CLI.

8. **Protected paths are a project policy, enforced where every push passes.** The project declares
   `protected_paths: [{paths: [<globs>], action: block | decide}]`. Every push — from any step, the pr_review
   fixer, the relay — goes through one push service that checks it: `block` refuses, `decide` turns the push
   into a `git_push` request. A path is protected if it or a parent directory matches; globs that can never match
   a repository path fail validation. Exceptions need no hand-kept file: an approved `git_push` request is the
   exception. (Other code paths that bypass the push service remain covered by the code host: the everyday
   identity has no right to push workflow files.)

9. **Credentials come from the code host.** The push identity's token is minted on demand by a code-host
   capability (ADR 0076), narrowed to the repository and the permissions the effect needs, held in the server
   process only — never in a file, an environment variable, a sandboxed step or an agent. A host without the
   capability fails at spec load, not after a human has reviewed. The same capability later replaces the cron
   loop that writes the everyday tokens to files (which cannot work on Kubernetes).

10. **One approvals inbox.** The web UI has one top-level view of all pending requests of the instance, beside
    the project view. The list is a query over decision requests (filter by project, kind, status; sort by
    `requested_at`); each request opens as its own page (`#/requests/<id>`, the link used in notifications) with
    the rendering of its kind and the response controls. Past decisions stay reachable through the same list: a
    status filter (default: pending; approved, rejected, applied, failed, stale, withdrawn, all) with newest-first
    paging, and a decided request shows who decided when, the note and the outcome, without response controls.
    Project views show counts that link into the inbox. CLI
    and MCP list the same requests through the same API. Notification channels — the `needs human` label and
    comment of ADR 0059, chat, Slack — point to a request; they are not mechanisms of their own.

11. **Spec changes follow the spec's source.** A spec in a target repository is changed by a pull request
    there; the PR review on the code host is the decision, and the request mirrors it (merged → applied, closed →
    rejected, `decided_by` is the host login) and links to it. A spec under `PROJECTS_DIR` is written only when
    that directory is durable (local, single host); on Kubernetes the server refuses the file write. Specs
    managed in the database are a possible later source with their own decision.

12. **API.**

    ```
    POST /api/decision-requests          {kind, project?, subject, context?}  →  {id, status}
    GET  /api/decision-requests          ?status=&kind=&project=              →  [{id, kind, project, source, run_id,
                                                                                    requested_at, status, stale, summary}]
    GET  /api/decision-requests/<id>                                          →  request + rendered review
    POST /api/decision-requests/<id>/respond   {response, note}               →  human actors only (5); note required to reject
    POST /api/decision-requests/<id>/withdraw                                 →  the source
    ```

    In-process callers use the same store service; on Kubernetes the run orchestrator writes to the store
    directly (ADR 0075). The chat copilot answers questions with read-only tools and creates `spec_change` or
    `memory_change` requests on a human's request; it never responds to one.

## Mapping from today's mechanisms

| today | becomes |
|---|---|
| `approval: true`, `approval_when` (ADR 0017), dynamic gates (ADR 0010), `human_gate` step | `step_run` request |
| escalation, `needs human` (ADR 0059) | `human_input` request; label and comment become its notification |
| push gate (`approval_paths` on the `git` step, stage-1 work) | `protected_paths` policy creating `git_push` requests |
| spec proposals, JSON files and per-project modal (ADR 0064/0066) | `spec_change` requests in the database and the inbox |
| memory writes (ADR 0079) | `memory_change` requests |

## Stages

1. **`git_push`** with the store, the API, the inbox and the actor rule (5): the first kind, replacing the
   stage-1 push gate before it ships. The protected-path policy (8) and the code-host credential capability (9)
   come with it.
2. **`step_run` and `human_input`**: run gates and escalations move onto requests; the approval record of a run
   is replaced by a reference to its request (one migration of open approvals).
3. **`spec_change`**: the JSON proposals move into the store — the spec-proposal part of the ADR 0075 stage-2
   state migration (#86) is done here.
4. **`memory_change`** with ADR 0079.

On Kubernetes stage 3 (one job per run, ADR 0075), the run job ends at a blocking request and stores its
workspace bundle; the request's subject does not depend on it, because the patch is in the subject.

## Amendments

- **ADR 0010 / 0017:** dynamic gates and `approval_when` create `step_run` requests instead of their own approval
  state. ADR 0080 outputs may only add such a gate, never waive one, when they come from untrusted input.
- **ADR 0059:** an escalation is a `human_input` request; the issue label and comment are its notification.
- **ADR 0064:** agents never approve — the opt-in MCP approval tool is removed (5).
- **ADR 0066:** the per-project proposal list and modal are replaced by the inbox (10).

## Not decided here

- **Spec snapshots** for replay: ADR 0075 stage 2 plans a per-run snapshot of the expanded spec and the files it
  references; `spec_change` uses the spec hash for its stale check and adopts that design when it lands.
- **A rule against secret literals in specs** would contradict ADR 0066's masking; it needs its own decision
  (warning first).

## Consequences

- One record, one API, one inbox, one audit trail and one rule for who decides; new kinds and channels do not add
  mechanisms. Seven existing mechanisms migrate over three stages.
- What is approved is exactly what is applied, by construction rather than by pinning.
- Workflow and other protected changes become possible without giving the everyday identity the right to push
  them, at the cost of a second code-host identity per repository and a human decision per push.
- `git_push` loses the agent's commit structure and authorship on the pushed branch; only the approved end state
  is published.
- Decision requests need the SQL run store.
- Chat decisions by text end: the chat links to the inbox.

## Alternatives considered

- **Diff and pins on the run's approval record** (the stage-1 push gate): overwritten by later gates, no audit,
  fillable by any step, display and effect from different sources.
- **Push the run's commits after approval, pinned by sha:** safe when built carefully, but display and effect
  still come from two places and need the pinning to agree; intermediate commits are published.
- **Names:** `proposal` (does not fit `step_run` or `human_input`), `agent_request` (not every request comes from
  an agent: spec gates are configured by humans), `human_decision_request` (precise, but "human" is the rule of
  decision 5, not a property worth repeating in every identifier).
- **Give the everyday identity the right to push workflow files and rely on merge review:** the CI credentials
  are exposed on push, before any review.
