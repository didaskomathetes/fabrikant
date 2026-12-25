# ADR 0078: Decision requests — one mechanism for everything a human decides

**Status:** Accepted (2026-12-06; proposed 2026-12-04, revised 2026-12-05: from "typed change proposals" to decision
requests; revised 2026-12-06: the net patch decides, one bound push branch per run, the protected-branch resolver,
start variables are as trusted as whoever starts runs; amended 2026-12-07: stage 2 `human_input` and `step_run`;
the chat copilot's read-only tools; stage 3, `spec_change`; amended 2026-12-08: staleness is stored, not only shown,
and ends the waiting run; PR notices quote text inert, secret-shaped answers withheld (#359); amendment 2026-12-10 **under evaluation**: merging through the push identity, #421; amended 2026-12-10: SQL-only run store (#420); amended 2026-12-15 (#443):
the new kind `project_change`, for ADR 0090; amended 2026-12-17 by ADR 0099 (#605): a CLI-recorded decision's
resume wake is deferred to the server's periodic requeue, never run synchronously in the CLI process — a rejected
`step_run` gate still ends the run at once, in the CLI too, because ending runs no step; amended 2026-12-22:
notification links use `FABRIKANT_PUBLIC_URL`, not the API's `FABRIKANT_URL`; amended 2026-12-23 (PR #1000):
starting a CI run is a second effect capability, `CiRunner`; it runs in the approved step; amended 2026-12-25: a person
can delegate decisions and direct spec changes to an API token with explicit scopes)
**Relates to:** ADR 0010 (dynamic gates, identities), ADR 0017 (`approval_when`), ADR 0030 (roles, CSRF),
ADR 0034 (run store), ADR 0047 (spec sources), ADR 0054 (per-run sandbox), ADR 0057 (launcher), ADR 0059
(escalation), ADR 0064/0066 (spec proposals), ADR 0075 (Kubernetes), ADR 0076 (code-host ports), ADR 0079
(project memory), ADR 0080 (typed step results), ADR 0090 (agent-ready project setup)
**Amends:** ADR 0010, 0017, 0059, 0064, 0066 (see "Amendments"); under evaluation: ADR 0010's merge identity (amendment 2026-12-10)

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
    E --> E2["spec_change: write the spec<br/>(a PR merge is mirrored)"]
    E --> E3["memory_change: store entry"]
    E --> E4["step_run / human_input:<br/>wake the waiting run"]
    E4 -- "ci_run step" --> E5["start the CI run<br/>(CiRunner, own CI identity)"]
```

## Decision

1. **One record: the decision request.** Every question to a human is a `decision_request` in the run-store
   database: `id` (opaque, prefixed `dr_`), `kind`, `project` (optional — server-wide requests have none),
   `source` (`run:<id>`, `mcp:<session>`, `chat:<user>`, `spec`, `system`), `run_id` (optional), `subject`
   (the thing to decide on, see 3), `context` (reason, issue, PR, permissions — display only), `blocks` (2),
   `status`, `response`, `requested_by`, `decided_by`, `requested_at`, `decided_at`, `applied_at`, a decision
   note and the effect's result (e.g. the pushed SHA, 13).
   - **Status:** `pending → approved → applied | failed` for a kind with an external effect, `pending → applied |
     failed` for one with an internal effect, and `pending → rejected`; plus `stale` (the subject no longer
     applies) and `withdrawn` (the source cancelled it). For an external effect `approved` and `applied` are
     separate: `approved` is the durable record that the effect starts, an approved push can still fail to apply,
     and an approved request that cannot be re-applied after a restart, or whose outcome stays unknown past the
     reconciliation deadline, ends as `failed` (13). An internal effect commits with the response, so it has no
     `approved` state (13). Kinds may name a status for people (`human_input`: `applied` is "answered",
     `rejected` is "given up"); the stored status is the same. *(Amended 2026-12-07: an earlier draft had an
     `answered` status and `approved` for every kind.)*
   - **Immutable subject:** a request never changes after creation. A new state means a new request; the old one
     becomes `stale` and cannot be approved into an effect.
     *(Exception, 2026-12-15: ADR 0089, memory sealing, lets an applied `memory_change` `seal` replace the
     text fields that a kind declares `sealable_fields` (only `memory_change`) with sealed references; every other
     field and every other kind stays immutable.)*
   - **Database only:** no request, subject or decision lives in a file. Requests live in the SQL run store
     (SQLite locally, PostgreSQL on Kubernetes), the only run store backend.

2. **Kinds, registered like steps.** A kind module defines the subject schema and validation, the renderer for
   the review, the response type, the stale check, the effect and its class (internal, or external with an
   idempotency key and a reconciler, 13), and whether a request blocks its run by default:

   | kind | subject | response | effect | blocks (default) |
   |---|---|---|---|---|
   | `git_push` | patch, `base_sha`, branch, commit message | approve/reject | apply the patch on `base_sha`, commit and push as the push identity (4, 9) | yes |
   | `spec_change` | spec identity, source revision, `base_hash`, the complete new spec | approve/reject, or mirrored from the host (11) | write it or merge through a PR, depending on the spec's source (11) | no |
   | `memory_change` | the entry, old and new (ADR 0079) | approve/reject | insert/update/expire the entry | no |
   | `step_run` | step, reason, permissions, tier | approve/reject | the waiting run continues or ends | yes |
   | `human_input` | question, context, optional choices | an answer (choice or text) | the answer reaches the waiting run as a trusted value | yes |
   | `access_grant` | the URLs or access profile asked for, the item (ADR 0059 §5a, ADR 0060) | grant/reject per entry | the grant is recorded; later sessions may fetch or use it | no |

   - **Blocking is a property of the request.** `blocks` is stored on each request; the kind gives the default,
     and the source may choose the other mode where the kind allows it. A `git_push` from a `pr_review` fix
     round is non-blocking: the fix round fails without pushing, links the request, and the next round or run works
     from the decision. A non-blocking request has no waiting run to wake; its response reaches later work
     through the notes (5) and the effect.
   - **Access is its own kind, not `human_input`.** An ADR 0059 `access` request asks for a permission, never
     stops the work, times out as rejected, and is answered per URL or profile; its effect is a grant, not a
     value for one waiting run. A flag on `human_input` would give one kind two response types and two effects.
     New URLs of a later session do not extend an open request: they create a new one that replaces it (the old
     one becomes `stale`), so the subject stays immutable.

   New kinds (improvement suggestions, server settings) add a module, not a mechanism.

3. **The subject is the thing itself.** What a human sees and what is applied come from the same subject; the
   server renders the review from it and applies exactly it. A request never carries a display-only payload
   (a diff text next to a branch that is pushed separately). For `git_push` the subject is the patch: the change
   travels as text, through the API, and nothing outside it reaches the remote. Consequences:
   - **Complete or refused:** subjects are stored and shown whole. Over the size cap, a request is refused, never
     shown cut. Content that cannot be reviewed as text — binary changes, symlink or submodule changes on
     protected paths, a change that only `.gitattributes` makes non-textual — is refused.
   - **Newly introduced secret-shaped values** are refused, not redacted: redaction would hide part of what is
     approved, and approving would publish the secret. Only what the request adds counts: for `git_push` the
     added lines and the commit message, for `spec_change` the values added or changed against the spec at
     `base_hash`, for `memory_change` the new entry. Removing a secret, or leaving an existing one untouched, is
     never refused, so a hard-coded credential can be deleted through a request.
   - **Agent-written subjects stay data:** validated, rendered escaped, never interpreted.
   - **A `git_push` exists only where the policy asks for a decision:** its patch must touch a `decide` path of
     the protected-path policy (8); a patch without one is refused, so the push identity is used only where a
     human has to decide. A request names the run it pushes for, and its branch must be that run's bound branch
     (8); a request without a run, for another branch, for a protected branch or touching a `block` path is
     refused when it is validated, and again when it is applied. Rename and copy patches are refused; the
     touched paths are derived from the tree the patch produces on `base_sha`, not from the patch headers.
   - **Context beyond the diff:** a change can be harmless in its hunks and harmful through what it does not
     show (a constant used differently elsewhere in the file, a caller that relies on the old behaviour). The
     review of a `git_push` can therefore expand every file to its full content — the file at `base_sha` with
     the patch applied, changed lines highlighted — and show the untouched files of the same directory on
     request. The server derives this on demand from the base (the remote state, not the agent's worktree) and
     the subject, so the expanded view is exactly as trustworthy as the diff; it is not stored with the request
     and does not count against the size cap. A `spec_change` shows the complete new spec beside the diff.

4. **`git_push` applies the approved patch; the subject decides, not the history.**
   - `base_sha` is the push boundary: the remote-published commit the pending commits start from. For an
     existing branch it is the remote branch head; for a new branch it is the merge-base of the pending commits
     with the remote, not the current head of the base branch (which would fold reversals of commits that
     landed after the run branched into the patch). The server validates that `base_sha` is an object on the
     remote and an ancestor of the pending commits. The push is a fast-forward, never a force push; if the
     remote branch moved (or, for a new branch, now exists), the request is `stale`.
   - The effect applies the patch on `base_sha` (merged with the request's `merged` commits, if any) and creates
     one commit through the code host as the push
     identity, so it is signed. The commit carries the trailer `Fabrikant-Decision: <dr_id>` (the idempotency
     key, 13). Where the run's own commit is available (shared repository), the resulting tree must equal it,
     otherwise the effect fails.
   - The pushed SHA is stored with the request. After the push, the run's local branch is set to the pushed
     commit (on Kubernetes stage 3: see "Stages"); later runs check out the remote state.
   - Only the approved end state is published: intermediate agent commits never reach the remote. The agent's
     commit structure and authorship are not kept; the commit message can credit the builder
     (`Co-authored-by`), and develop branches are squash-merged anyway.
   - **The net patch decides.** Whether a push needs a decision is read from the net patch (the diff from the
     push base to the head), never from the per-commit history. If only the history touches a protected path
     (changed, then reverted), the push service squashes the pending commits into one commit — the head's tree
     on the push base, the squashed commits' subjects as its message — and pushes it as the builder: no request,
     no push identity, and the protected change never reaches the remote. A `block` path is judged on the net
     patch for the same reason: squashing removes it from the pushed history, so refusing on history would only
     refuse pushes that cannot publish it.
   - **Merged-in published commits are not the run's change.** When the run merged published commits into its
     branch (typically the base branch, to resolve conflicts), the net patch and the history are judged against
     the push base merged with those commits: only the run's own change — including its conflict resolution —
     counts. The request names those commits (`merged`); the reviewed patch is only the run's own change, and
     the effect (or a squash) creates a merge commit whose parents are the push base and the merged commits, so
     the remote branch never presents the base branch's changes as the run's own.

5. **Only humans decide, and only by a deterministic action** (exception since 2026-12-25: a decision delegated to a
   scoped API token, see "Amendment 2026-12-25"). Responding needs a human principal with the
   `operator` role (ADR 0030), through a UI control with a CSRF token or a CLI command. Agent actors — runs, MCP
   sessions, the chat copilot — can create and withdraw requests, never respond. A decision is never derived from
   an LLM-interpreted message: the chat shows a link to the request instead of accepting "approve" as text.
   - **Principals, not channels.** The rule is checked on the principal behind a call: a channel or credential
     that does not map to a human principal cannot respond, so a new one is closed by default. An
     authenticated user session is human. An API token (`FABRIKANT_TOKEN`) is a machine principal: it can
     create, withdraw and read requests, never respond. *(Since 2026-12-25 a per-user API token with a `decide` scope
     may respond within its limits; `FABRIKANT_TOKEN` still never does.)*
   - **The local operator is a convention.** The CLI and loopback calls with `auth: none` act as the local
     operator. This is a single-user convenience, not a boundary against agents with host shell access: on an
     unsandboxed local host such an agent can run the CLI and *is* the operator. The rule becomes a boundary
     once agent steps run sandboxed without host shell, database or token access (mandatory isolation,
     ADR 0075); a proven human principal for shared hosts is follow-up #341.

   **A rejection says why, and the reason steers the next attempt.** Rejecting needs a note (the UI shows a text
   box, the CLI takes `--note`); approving may carry one. The note is stored with the decision (audit) and goes
   back to the source as human-written input: a waiting run receives it as the response's reason and can hand it
   to its agent (e.g. "rejected: keep the job timeout at 60 min"); for a request that did not block, the next run
   on the same issue or branch gets the earlier decisions and notes in its context, and an MCP session reads them
   from the request. A note is trusted as human input but enters prompts as data, like any other context.

6. **Waiting is one engine primitive.** A blocking request pauses its run (status `needs_approval`, the run
   references the request id); the response wakes it — no polling, no failure-and-retry loop. A run waits on
   requests only, so the same primitive serves every blocking kind; a run is woken exactly once, when its request
   reaches a final status: `rejected`, `applied`, `failed`, `stale` (the subject no longer applies, at the response
   or when the effect runs) or `withdrawn` (the source cancelled it). A request that is still `approved` (its
   effect running or being reconciled, 13) does not wake the run. Waiting on other events (a check run that completes) can
   reuse it later and is not decided here.
    *(Amended 2026-12-17 by ADR 0099 (#605): decision 6 requires only that the response wakes the run — the
    run does not poll. It does not say the deciding process resumes the run synchronously. For a decision
    recorded by a CLI process (`fabrikant approve|reject`, `fabrikant requests ...`) the CLI uses a waker that
    ends a gate that was not approved at once (no step runs) and leaves a resume to the server's resume worker,
    reached from its periodic requeue (~2 min) or at server start. A decision made in the server still wakes at
    once, synchronously starting the worker.)*
   *(Amended 2026-12-08, #378: staleness is stored, never only shown. A pending request whose subject no longer
   applies becomes `stale` wherever that is noticed — when the request is read (its page, `requests show`), at a
   response, and in the server's light reconcile (about every two minutes, beside the `human_input` one; host
   lookups cached per poll) — as a compare-and-set from `pending` that stores the reason and the time, so an
   approval racing it either wins or is refused. A check that cannot be made (the host does not answer) is unknown,
   never stale. The waiting run then ends `rejected` with a log line naming the request and the reason, instead of
   resuming into its step, so the loop's next trigger redoes the work on the new state; an escalation run still
   resumes, to clean up its label (stage 2 `human_input`, 5). The list (12) carries the stored `stale_reason`.)*

7. **Policy is server configuration.** Which sources may create which kinds, limits per run or chat session
   (e.g. `memory_change: {max_pending_per_run: 3}`, so reviews are not trained into click-through), and whether
   the human who asked for a request may decide it (`self_approval`) live in the server's configuration, never
   in a spec: a spec from a target repository (ADR 0047) must not loosen its own review. For a request created by
   a run the requester is the human who started the run, if any. `self_approval: false` with a single operator
   would block every request; the server warns about it at start. Applying a change without a request
   (`direct`) is possible only for a human acting in the UI or CLI *(since 2026-12-25 also for an API token with
   `spec:write`, see "Amendment 2026-12-25")*.

8. **The push service's policy: one branch per run, protected branches, protected paths.** Every push fabrikant
   makes — the `git` step, the pr_review fixer, `python -m fabrikant.push`, the relay, and the effect of an
   approved `git_push` — is decided by one policy function of the push service, from server-owned inputs (the run
   record, the project spec):
   - **One bound push branch per run.** Each run has exactly one push target, bound by the engine at run start
     and stored on the run, immutable afterwards. It comes from trusted sources only: the loop's `git` branch
     template expanded with the run's start variables (trigger data, before any step ran), or the pull request's
     head for PR loops (from the trigger, or from the code host's answer in the `pr_review` step). Every push and
     every `git_push` request goes to that branch or is refused; a loop whose pushing steps name different branch
     templates fails validation. Start variables are only as trusted as whoever can start runs: a manual,
     API or MCP start passes `initial_vars`, so anyone allowed to start a run of the loop chooses its branch
     within what the template allows; protected branches still apply. Variables bound later (step, LLM and
     agent outputs) never choose the branch, also not when a paused run resumes.
   - **Protected branches** are never pushed: the project's `protected_branches` (names or globs) ∪ the
     repository's default branch (asked from the code host, cached) ∪ `main`/`master` ∪ branches the host's
     rulesets restrict (GitHub: readable with `metadata: read`; classic branch protection needs
     `administration: read` and is not read). One resolver serves every push path; a host that cannot be asked
     adds nothing, a host that fails to answer fails the check closed.
   - **Protected paths:** the project declares `protected_paths: [{paths: [<globs>], action: block | decide}]`,
     judged on the net patch (4): `block` refuses, `decide` turns the push into a `git_push` request (stage 1:
     the relay and `python -m fabrikant.push` refuse a `decide` push instead, see "Stages"), protected paths only
     in the history squash. A path is protected if it or a parent directory matches; globs that can never match
     a repository path fail validation. Exceptions need no hand-kept file: an approved `git_push` request is the
     exception.

   The guarantee has two strengths:
   - **Enforced by the code host** only for paths the step's credential cannot write at all (workflow files
     without the `workflows` permission). A step that bypasses the push service cannot change them.
   - **Cooperative for every other path, and for the bound branch,** until there is one push path. In stage 1
     the server-side paths (the `git` step, the fixer, the decision effect) apply the policy from server state;
     child-side paths (`python -m fabrikant.push`, the relay) receive its inputs through their environment and
     apply it cooperatively, and a step that holds a ref-write credential can push around it. It becomes a
     boundary when steps hold no ref-write credential and the push service alone writes refs, with this same
     policy function (follow-up #338).

9. **Credentials come from the code host; effect and runtime credentials are separate contracts.**
   - **`SignedPush` is a server-side effect capability** (ADR 0076). The push identity's token is minted on
     demand, narrowed to the repository and the permissions the effect needs, and never leaves the server
     process — never in a file, an environment variable, a run job, a sandboxed step or an agent. A host without
     the capability fails at spec load, not after a human has reviewed.
   - **Starting a CI run is a second effect capability** (`CiRunner`). Unlike `SignedPush`, it runs in the approved
     step, so its token is minted in the process that executes the run: the server, or the run job. It is narrowed to
     the repository and never reaches a file, an environment variable, a sandboxed step or an agent. It uses its own
     identity, never the push identity: whoever can change CI definitions must not also be able to run them or delete
     their logs. It always needs a human approval. The port is host-neutral; GitHub Actions is the first adapter, and a
     host without the capability fails at spec load.
   - **Runtime credentials** for git and API steps are minted by the run orchestrator through the code-host
     port and handed to a step only through ADR 0075's memory-only transport; the run orchestrator does not call
     the server for them. Until that exists, the `lane: system` token-refresh loop (#333) that writes the
     everyday tokens stays as an interim measure; `SignedPush` does not replace it.

10. **One approvals inbox.** The web UI has one top-level view of all pending requests of the instance, beside
    the project view. The list is a query over decision requests (filter by project, kind, status; sort by
    `requested_at`); each request opens as its own page (`#/requests/<id>`, the link used in notifications) with
    the rendering of its kind and the response controls. Past decisions stay reachable through the same list: a
    status filter (default: pending; approved, rejected, applied, failed, stale, withdrawn, all) with newest-first
    paging, and a decided request shows who decided when, the note and the outcome, without response controls.
    Project views show counts that link into the inbox. CLI
    and MCP list the same requests through the same API. Notification channels — the `needs human` label and
    comment of ADR 0059, chat, Slack — point to a request; they are not mechanisms of their own.

11. **Spec changes follow the spec's source; exactly one place decides.** The subject names the spec identity,
    the source revision and the `base_hash` of the spec it changes, so the stale check compares like with like.
    - **Target repository (ADR 0047):** the PR is opened and linked when the request is created. The PR merge
      on the code host is the decision; the request only mirrors it (merged → `applied`, closed → `rejected`,
      `decided_by` is the host login, the note links to the PR) and the inbox shows it without response
      controls. A fabrikant approval would decide a second time.
    - **`PROJECTS_DIR`:** the fabrikant response is the sole decision; approval writes the spec. This is offered
      only when the directory is durable (local, single host); on Kubernetes the server refuses the request at
      creation.
    - Specs managed in the database are a possible later source with their own decision.

12. **API.**

    ```
    POST /api/decision-requests          {kind, project?, subject, context?}  →  {id, status}
    GET  /api/decision-requests          ?status=&kind=&project=&run_id=      →  {items: [{id, kind, project, source,
                                         &order=&limit=&cursor=                       run_id, requested_at, status, stale,
                                                                                      summary, status_label}],
                                                                                      next_cursor}
    GET  /api/decision-requests/<id>                                          →  request + rendered review
    POST /api/decision-requests/<id>/respond   {response, note}               →  human principals only (5; exception: amendment 2026-12-25); note required to reject
                                               {action: give_up, note}        →  the explicit rejection (human_input)
    POST /api/decision-requests/<id>/withdraw                                 →  the source
    ```

    The list is keyset-paged: pending requests oldest first, decided ones newest first; `next_cursor` is `null`
    on the last page. In-process callers use the same store service; on Kubernetes the run orchestrator writes to the store
    directly (ADR 0075). The chat copilot answers questions with read-only tools and creates `spec_change` or
    `memory_change` requests on a human's request; it never responds to one.

13. **Effects survive a crash.** Every kind declares one of two effect classes:
    - **Internal effect:** a database change, or none beyond waking the run (`step_run`, `human_input`, `access_grant`,
      `memory_change`). The response, the effect and the transition to `applied` are ONE transaction
      (`pending → applied`), so a crash cannot leave a gap and no reconciler is needed. An internal request found
      `approved` (written before this rule) is simply completed at startup.
    - **External effect:** a change on the code host or in the filesystem (`git_push`, `spec_change`). The kind
      must declare an idempotency key derived from the request id and a reconciler; both are part of the kind
      contract. For `git_push` the key is the commit trailer `Fabrikant-Decision: <dr_id>`; for `spec_change`
      it is the linked PR on the host, or for a `PROJECTS_DIR` spec the file's hash compared with the expected
      result hash. An external kind without them is a registration error, not a runtime fallback.

    An external effect writes a **durable effect-attempt record** before it starts. **Startup reconciliation**
    asks the kind's reconciler, for every request still `approved`, whether the effect happened:
    - **Applied but unrecorded:** completed (`applied`, result stored).
    - **Not applied:** applied again under the same key. If it can no longer be applied (the subject no longer
      applies, the patch does not apply), the request ends as `failed` with the reason, for a human to check,
      not as `stale`: after a restart nobody saw the effect fail, so a human decides what comes next. Before it
      records `failed`, the reconciler is asked once more, because a concurrent effect may have landed meanwhile.
    - **Reconciler error** (e.g. the host is unreachable): the outcome is unknown, and the request stays
      `approved`. The server retries the reconciliation in the background with a growing backoff. Only after a
      deadline (about 24 h) does it record `failed` with the reason "outcome unknown", for a human to check.

    The live effect path works the same way: when an effect raises, the reconciler is asked whether the effect
    happened anyway before `failed` is recorded. A remote that moved before the effect makes the request `stale`.
    In every case the waiting run is woken exactly once, when the request reaches its final status (6). Nothing
    is re-applied blindly; a `git_push` is safe to repeat only because it is a fast-forward-only push against the
    remote head it observed. `failed` is a defensive last resort, not the path for a kind that lacks a
    reconciler.

## Mapping from today's mechanisms

| today | becomes |
|---|---|
| `approval: true`, `approval_when` (ADR 0017), dynamic gates (ADR 0010), `human_gate` step | `step_run` request |
| escalation, `needs human` (ADR 0059) | `human_input` request; label and comment become its notification |
| `access` escalation (ADR 0059 §5a, ADR 0060) | `access_grant` request, non-blocking |
| push gate (`approval_paths` on the `git` step, stage-1 work) | `protected_paths` policy creating `git_push` requests |
| spec proposals, JSON files and per-project modal (ADR 0064/0066) | `spec_change` requests in the database and the inbox |
| memory writes (ADR 0079) | `memory_change` requests |

## Stages

1. **`git_push`** with the store, the API, the inbox and the actor rule (5): the first kind, replacing the
   stage-1 push gate before it ships. The protected-path policy (8) and the code-host credential capability (9)
   come with it. Stage-1 exceptions, each with its follow-up:
   - protected paths other than those the code host enforces are a cooperative guard (8, #338);
   - the CLI and `auth: none` loopback act as the local operator (5, #341);
   - everyday tokens still come from the `lane: system` refresh loop (9, #333);
   - a `git_push` from a `pr_review` fix round is non-blocking (2); escalations, including `access`, stay on
     ADR 0059 until stage 2;
   - a waiting run receives the decision as flat `decision_*` run variables, aliases until ADR 0080's typed
     `StepResult.decision` (#340);
   - the server policy (7) is not implemented: there is no `self_approval` setting and no limit per source or
     kind (#343);
   - only pushes in the server process (`git` steps, the `pr_review` fixer) can become requests; the relay and
     `python -m fabrikant.push` refuse a push that touches a `decide` path instead (8, #338);
   - `SignedPush` (9) exists only for GitHub; on GitLab a `decide` rule fails validation (#344);
   - the size cap of a `git_push` subject (3) is a constant, not configurable (#345).
2. **`step_run`, `human_input` and `access_grant`**: run gates and escalations move onto requests; the approval
   record of a run is replaced by a reference to its request (one migration of open approvals). Delivered in
   parts: **`human_input`** first (see "Stage 2: `human_input`" below), then **`step_run`** (run gates:
   `approval: true`, `approval_when`, dynamic gates, `human_gate`, the tier gate; see "Stage 2: `step_run`"
   below). `access_grant` (ADR 0059 §5a) stays on its current mechanism until its own part.
3. **`spec_change`**: the JSON proposals move into the store — the spec-proposal part of the ADR 0075 stage-2
   state migration (#86) is done here.
4. **`memory_change`** with ADR 0079.

On Kubernetes stage 3 (one job per run, ADR 0075), the run job ends at a blocking request and stores its
workspace bundle; the request's subject does not depend on it, because the patch is in the subject. The effect
runs in a trusted host or effect worker against the remote base, never in the restored workspace, and the
request stores the resulting SHA. The stored bundle still holds the old intermediate commit, so before the next
step the resumed run reconciles the restored workspace: the branch ref and HEAD are set to the pushed SHA (a
detached HEAD, #334, stays detached at it), and the tree is verified against that commit. A mismatch
fails the run instead of continuing on a stale base (follow-up #339).

## Stage 2: `human_input` (amendment 2026-12-07)

An ADR 0059 escalation becomes a `human_input` request. This section settles what decisions 2, 5, 6 and 13 leave
to the kind.

1. **Who waits: the item's escalation run, not the run that asks.** The goal was "the run that asks waits, and
   resumes with the answer". Today's code makes that unworkable:
   - **The asker is a script inside a step.** A builder escalates by running `pr-status.py escalate` (or a
     reply draft with `escalate`) from its agent session; `stalled`/`exhausted` come from the host's
     `escalation-check` shell step. The engine does not see either until the step has ended, and the agent
     session goes on after the call.
   - **The asking run can span several items.** A reply loop can handle every open PR in one run. Pausing it on
     one PR's question would stop the work on all of them.
   - **The detecting run does not use the answer.** `stalled` and `exhausted` are detected by the review run;
     the answer is for the builder. Waking the reviewer would hand the answer to a run that has nothing left
     to do with it.
   - **A paused run keeps its claim.** A builder or reviewer run waiting for hours would block its loop's
     trigger key, and with it every other run of that loop.

   So the item waits. The *escalation run* is the waiting run, one per escalated item. It turns the item's
   latest escalation marker into a blocking `human_input` request (source `run:<escalation run>`) and waits on
   it with the stage-1 primitive (decision 6). The answer reaches the item's work in two ways:
   - **The waiting run** is woken once and gets the decided request (`decision_*` run variables). It does the
     follow-up: it removes the label, grants the fresh budget of ADR 0059 §5 and posts a notification.
   - **Later runs on the item** get the latest answered `human_input` request of that item through a trusted
     channel. A run on an item is one whose trigger names it (`pr_number` for a PR, `issue_number` for an
     issue), in the same project. The item is repository, type and number: its repository is the run's trigger's
     (the loop's `on_pr`/`on_issue` `repo`, else the project's `github`), so PR #7 of one repository never gets
     the answer about PR #7 of another. This is decision 5's path for answers that go to later work. The answer
     never travels through a PR comment.
   - **Limitation: runs over several items get no answer.** A run whose trigger names no single item — a reply
     loop that handles every open PR in one run, a cron sweep — gets no `human_input` answer at all, neither the
     variables nor the block: it cannot tell which item's answer applies to which part of its work. Such work sees
     the answer only once a run bound to the item (its trigger names it) picks the item up. A delivery for
     multi-item runs is not part of this stage; it depends on how those loops are split per item (#351) and is
     tracked with the other `human_input` follow-ups (#355). Notices and the inbox say "runs bound to this item"
     for this reason, not "the builder".

   The marker stays the asker's way to ask, because the asker is untrusted and has no store access. The request
   is the state. The `escalation` loop is where markers enter the store and where the run waits. Steps that can
   create a request themselves may still create `human_input` directly through the API or MCP (`blocks` per
   decision 2). Such a request never has a side effect on the code host: no label, no comment. Only a request the
   escalation step made carries the escalation marker in its `context`, which fabrikant sets and a creator cannot
   (a creator's `escalation` and `label` keys are dropped), and only such a request gets the label and notice
   handling of 5.
2. **The subject** is `{question, why, what, kind, item: {type: pr|issue, number, url, title}, repo, links,
   choices?}`:
   - `kind` is one of `blocked`, `stalled`, `exhausted`, `scope`. `access` is `access_grant` (decision 2).
   - `repo` must be one of the project's repositories (its `github`, its triggers' and its escalation steps'
     `repo`); a request about another repository is refused.
   - `question` is what the human answers; for an escalation it is derived from `kind`. `why` is the marker
     comment's text. `what` names the options. `links` are the marker comment and the item. `choices` is an
     optional list of up to 10 short answers that the inbox offers as buttons.
   - Validated, complete or refused (decision 3).
   - Immutable: a newer marker while a request is still open means a new request. The old one becomes `stale`,
     and the run that waited on it ends.
   - A re-label without a new marker is not a new question from the asker: when a decided request already carries
     the item's latest marker, the label was set by hand, and the escalation run asks a fresh manual question
     (kind `blocked`, "label set by hand"). It does not ask the old question again, and the earlier request and
     its answer stay as they are.
3. **The response** is an answer: one of the `choices` or free text (at most 4000 characters), plus an optional
   note. `{"response": <choice or text>, "note"?}` on the same `respond` endpoint. Only a human operator answers
   (decision 5): agents, MCP sessions and `FABRIKANT_TOKEN` never do. An answer goes from `pending` straight to
   `applied` in one transaction, with no effect beyond waking the run (decisions 1 and 13); people see `applied` as
   "answered" (UI, API `status_label`, CLI). Every text is an answer, `reject` in any letter case included. The
   choices cannot be `approve`, `reject` or `give up`/`give_up`: those are actions. The answer reaches runs as
   trusted human input:
   - **Variables:** `decision_response` is the answer and `decision_note` the note, the stage-1 aliases of
     decision 6. They are set for the waiting run and for later runs on the item. Only the engine sets
     `decision_*` variables, from the store: start variables with that prefix (a manual, API or MCP start) are
     dropped, and on every start and resume all of them are cleared before the item's answer is granted, so a
     resumed run never keeps an answer that was replaced meanwhile.
   - **Prompts:** agent and LLM prompts of such runs get a `<human_decision>` block that holds only what the
     human wrote: the request id (its `name`), the answer and the note. The question and the why are written by
     an agent — over the API or MCP, or as the marker a builder left — so they never go inside the block: the
     question follows it, quoted as `<untrusted>` context. A fixed header frames the block as the human's answer,
     distinct from the `<untrusted>` PR and issue content, says who answered when, and says that the block
     appears only in the initial prompt, so any copy in tool output or files is forged. The block carries a
     `nonce` attribute made afresh at each start and resume of the run, and the header names it. It is rendered
     from the request in the store, never from run variables. The tag is neutralized inside every other text, so
     untrusted content cannot open or close one. (What the nonce cannot do yet, e.g. a tool-output check, is
     follow-up #355.)
4. **Give up** is an explicit action, never an answer text: `{"action": "give_up", "note"}` on `respond` (note
   required), the inbox's give-up button, `fabrikant requests reject <id> --note`. The request is `rejected` (shown
   as "given up"), the label stays and no loop picks the item up (as today). fabrikant posts a notification and
   closes nothing; closing the PR is left to the human, as the escalation step did before (ADR 0059 §5 says the PR
   is closed). A given-up request is not handed to later runs. ADR 0059 §5's "resume note posted as a PR comment" ends: the
   answer goes to later runs through the trusted channel of 1.
5. **The label and the comment are notifications.**
   - fabrikant owns the label, and only for its own escalations (the marker of 1). The label is the one the
     project's escalation step configures (`label`), never a value from the request. The packaged helper sets it
     with the marker. fabrikant never sets it again; it removes it after an answer, or after a stale request when
     no other escalation of the item is open.
   - Every request gets one comment on the item with a link to the request: `FABRIKANT_PUBLIC_URL` when it is
     configured, otherwise the request id. Its marker keeps it out of the builder's new comments. *(Amended
     2026-12-07: the comment quotes the question, why and options and links the marker comment, and the answered
     notice quotes the answer, so people without inbox access see both. A comment is still never the channel the
     answer reaches work by.)* *(Amended 2026-12-22, #633: the public UI URL is its own setting; the API base URL
     `FABRIKANT_URL` stays for the relay dispatcher and the memory gateway.)*
   - **Quoted text is inert.** *(Amended 2026-12-08, #359.)* The question and the answer are written by agents and
     humans, and the comment is posted under fabrikant's identity, possibly on a public repository. Before it is
     quoted, every line becomes a quote line (nothing can end the quote), the text is truncated (3000 characters
     before neutralization, so the posted quote can be longer; with a note), and it is neutralized so that nothing in it acts on the code host:
     - no mention pings (`@name`, `@org/team`, also after any character but an ASCII letter or digit, and the
       `&commat;` / `&#64;` / `&#x40;` entities that render as `@`; e-mail addresses stay);
     - no cross-references or backlinks (`#123`, `org/repo#123`, `GH-123`, GitLab's `!123` merge requests and
       `&123` epics);
     - no links or images (`[text](url)`, `[text][ref]`, `![alt](src)` — an image is fetched by every reader);
     - no autolinks (`https://…`, `www.…`);
     - no HTML tags, comments or `<url>` autolinks: no forged marker, no `<!--` hiding text, no `<human_decision>`
       prompt tag (builders read PR comments; the same escaping as the prompt-tag neutralization).

     Neutralization changes how the text renders, not what people read (zero-width breaks and escapes); it is
     applied inside code spans too, since a missed one would ping or link. The mention lookbehind and the
     entity defusing live in the shared module `src/fabrikant/inert.py`, which PR review comments use too. Each
     surface applies its own list: PR review comments keep allowed mentions, `#123` references and bare links. The
     list above is the one of these notices and follows the code (`escalation._NEUTRALIZERS`, #391).
   - **A secret-shaped answer is never quoted.** *(Amended 2026-12-08, #359.)* A secret-shaped answer is refused
     when it is given, like a note (decision 3). The notice checks again with the same detector, as a second layer:
     an answer that slipped through (stored before the check, or by a path that skipped it) is not quoted; the
     notice says that an answer was given and points to the inbox, where access control applies. The comment may
     be public; the store is not. This second check covers the answer only: the quoted question is checked when the
     request is created (`human_input` subject validation) and not again when the notice is written.
   - **A human removes the label without answering: the request is withdrawn.** The human resolved the question
     outside fabrikant (ADR 0059 §5): the request becomes `withdrawn` ("resolved outside fabrikant", by whom if
     the host says so), the waiting escalation run ends, and no answer exists for later work. The label stays the
     gate that agents and scripts read, and it now says what the request says without fabrikant writing it: no
     label, no open question. Two places notice the removal: the server's light reconcile of open escalations
     (about every two minutes) and the item's escalation run when it checks the item. Both read the request's
     status again and withdraw with a compare-and-set from `pending`, so an answer that came first stays (and the
     run that answered removed the label itself); neither ever sets the label again. *(Amended 2026-12-07: an
     earlier draft set the label again, which raced with the answer's own label removal.)* An item that is closed
     meanwhile makes its request `stale`, which ends the waiting run.
   - **A PR or issue comment is never an answer.** After the request exists, the escalation run reads no
     comments, and nothing derives a response from text (decision 5).
6. **Migration** runs once and is idempotent:
   - **Open escalation runs** paused on a run approval (`reason: escalation`, no request) get a `human_input`
     request at server start, built from their approval (kind, reason and links from the latest marker, read
     when the run paused). The run then waits on that request; nothing is resumed.
   - **Labelled items without a waiting run** go through the normal path: the next escalation run creates the
     request from the latest marker.
   - Both are generic, for every project with the `escalation` loop.
   - A run that a human approves through the old run approval before the migration ran still resumes as
     before.
7. **Effect class: internal** (decision 13). The answer is stored with `applied` in one transaction, and the run
   is woken after it. Recovery has nothing to recover; an answer left `approved` by an earlier version is
   completed and its run woken once.
8. **Not part of this stage.** `access` (ADR 0059 §5a) becomes `access_grant`, and run gates become `step_run`,
   each in its own part.

## Stage 2: `step_run` (amendment 2026-12-07)

Run gates become `step_run` requests. This section settles what decisions 2, 5, 6 and 13 leave to the kind.

1. **Which gates.** Every pause of a run that is not already a request: `approval: true`, `approval_when`
   (ADR 0017), a dynamic gate — a step result `needs_approval` without a request of its own (ADR 0010;
   `human_gate` is one) — and the tier gate at the end of a T2+ loop, which the mapping table did not list but
   which is a run gate like the others. A step that waits on its own request (`git_push`, `human_input`) gets no
   second one. The engine makes the request when the run reaches the gate (source `run:<id>`, blocking) and the
   run waits on it with the primitive of decision 6. Only the engine creates `step_run` requests: the API and
   MCP refuse to (`403`), because a request that no run waits on decides nothing.
2. **The subject** is the gate as the engine saw it: `run_id`, `loop`, `step` and `step_index` (none for the tier
   gate), `gate` (`approval`, `approval_when`, `dynamic`, `human_gate`, `tier`), for `approval_when` the
   configured expression (`when`), the values that matched it (`values`) and the readable `condition`, `why`
   (the step's `approval_reason`), `what` (what the step will do; for `human_gate` its critical reasons),
   `permissions`, `tier`, `trigger`, `trigger_key` (ADR 0036) and the `issue`/`pr` links. The request carries
   `project` and `run_id`; the inbox links the run. Validated, complete or refused (decision 3, secret-shaped
   values included), immutable. `why` and a dynamic gate's `what` can be agent-made: shown escaped, as data.
   **The run's approval record becomes a reference** (Stages, 2): `{reason, step, decision_request}` — where the
   run waits and on what; everything that is decided lives in the subject only.
3. **The response** is approve (a note is optional) or reject (a note is required: `respond` refuses a rejection
   without one with `400`, for every caller). Internal effect (decision 13): `pending → applied` or
   `pending → rejected` in one transaction; `stale` if the run no longer waits on the request *(amended 2026-12-08,
   #378: or, for a run triggered by a PR or an issue, once the item was closed or merged after the request — unless
   the loop's `on_pr` trigger fires on closed PRs — or, for `reconcile: head`, once the PR's head moved off the head
   the run was triggered for; an item the host cannot be asked about counts as current)*. People see
   `applied` as "approved". The run is woken once:
   - **applied:** the run resumes at the gate and runs the step without a second gate; `approved_by` is the
     decider, and the `decision_*` variables carry the response and the note.
   - **rejected (or withdrawn):** the run ends `rejected` at once, without waiting for a run slot — as a run
     gate's rejection does today: `rejected_by` is the decider, the `decision_*` variables (with
     `decision_note`) are stored with the run, its workdir is removed and its retry chain is dismissed. A
     rejection is a human's no, not a failure, so nothing retries it; the code has no retry semantics for gates.
   - A crash between the response and the wake is caught at the next start: a run that waits on a decided request
     is woken then. Ending (`needs_approval → rejected`) and resuming (`needs_approval → running`) are both
     compare-and-set on the run, so it is woken exactly once.
4. **Where the note goes: the reason steers the next attempt.** The rejected run ends; the next attempt at the
   same work is a later run of the same project and loop on the same trigger key (ADR 0036:
   `issue:<repo>#<n>`, `pr:<repo>#<n>`, `cron:<schedule>`) — a retry, the trigger firing again, a new PR head.
   Such a run gets the newest `step_run` decision of its loop and key that was decided before it started, if
   that decision is a rejection, through the trusted channel of "Stage 2: `human_input`", 3: the `decision_*`
   variables and a `<human_decision>` block in agent and LLM prompts, rendered from the store with the run's
   nonce. The block holds what the human decided and wrote (the request id, "rejected", the note); a fixed header
   names the loop and the step whose gate was rejected. The cut-off at the run's start keeps the delivery stable
   across the run's own gate and resume; a later approval of the same loop and key ends it, because the work has
   moved past the objection. An approval's note reaches the resumed run the same way. A run whose trigger has no
   key (a manual start, an event without an item) gets no earlier rejection — the limitation of `human_input`,
   for the same reason: nothing says it is the same work. If a run gets both a `human_input` answer and a
   `step_run` decision, both blocks appear, and the `decision_*` variables hold the newer of the two.
5. **One decision path.** The inbox page of the request is the one place that decides: the step, the gate's
   reason, the permissions and links, and approve or reject with a note. The run view, the run history list, the
   run modal and the chat panel show that the run waits and link to that page; none of them offers its own
   approve or reject. The server enforces the note, not the UI.
6. **Chat.** The copilot never responds (decision 5). The chat commands `approve <run>` and `reject <run>` decide
   nothing: they answer with the link to the request the run waits on.
7. **The run-gate endpoints stay, as thin wrappers.** Scripts and the CLI use them; deprecating them would only
   move the mapping into every caller. `POST /api/approve` and `/api/reject` `{project, run_id, note}` map the
   run to the pending `step_run` request it waits on and call `respond` for the same principal: `/api/reject`
   without a `note` is `400`, `FABRIKANT_TOKEN` and other non-human principals get `403`, a run that waits on a
   request of another kind gets `409` with that request's link. A run whose request was decided while its wake
   was lost is woken again by `/api/approve`. The CLI follows: `fabrikant approve <run> [--note]`,
   `fabrikant reject <run> --note` (required). The opt-in MCP tools `approve_run`/`reject_run` are removed
   (decision 5, ADR 0064 amendment).
8. **Migration**, once at server start and idempotent, like "Stage 2: `human_input`", 6: a run paused on a run
   approval without a request (reason `step`, `gate`, `tier` or `criticality`), whose approval was not given yet,
   gets a `step_run` request built from its approval record and the loop in its spec, and its approval record is
   replaced by the reference of 2. Nothing is resumed. An approval already given (a resume is queued) is left to
   resume; escalations are migrated by "Stage 2: `human_input`".
9. **Who decides** stays as it is: a human principal with the `operator` role or above (ADR 0030) decides any run
   gate, whatever the loop's tier; viewers see them. There is no per-tier rule today, and none is added;
   `self_approval` (decision 7) stays follow-up #343.
10. **Not part of this stage:** `access_grant`.

## Chat copilot: read-only tools, always sandboxed (amendment 2026-12-07)

Decision 12 says the chat copilot answers with read-only tools and creates `spec_change` requests on a human's
request. Until now it had no tools: the server pasted every spec file (unmasked) and the log tails of recent failed
runs into its prompt, and a CLI provider ran on the host unless `FABRIKANT_SANDBOX=1`. This section settles the
tools, how each provider reaches them, and the sandbox. It comes before stage 3: a change request is only as
good as what the copilot could read first. Creating `spec_change` requests is added to the same registry with
stage 3 (the one write tool); until then the copilot only reads.

1. **One tool registry, read-only.** `fabrikant.copilot.tools` defines the copilot's tools once; both exposures
   (2, 3) are built from it, so they cannot drift apart:

   | tool | returns |
   |---|---|
   | `list_projects` | the projects, their description and loops, or the load error |
   | `get_spec` | one project's spec (expanded, or `raw: true` for the file as written) and its `_hash` |
   | `validate_spec` | the schema errors of a project's current spec, or — with a `patch` — of the spec that patch would produce (a dry run: nothing is written) |
   | `list_runs` | run records, newest first (project, status, limit ≤ 50) |
   | `get_run` | one run record: status, steps, timings, failure class |
   | `get_run_log` | the tail of a run's log (≤ 200 lines, ≤ 16 000 characters) |
   | `list_decision_requests` / `get_decision_request` | requests and one request with its rendered review |
   | `get_schedule` | the cron outlook: next times, last run, state of each scheduled loop, one-time overrides |

   Excluded, because they act or reveal: starting, pausing, cancelling or replaying runs; creating, withdrawing or
   responding to requests (an agent never responds, decision 5); the old run approvals; connections, providers
   and secrets; files other than spec files; alerts and notifications.
   - **Masking.** Every result passes through the agent redaction of ADR 0064 (`redact_for_agent`: values of
     secret-looking keys, secret patterns, and the values of known secrets — including the tokens of this
     section). It is best effort, as in ADR 0064.
   - **Size limits.** A result is capped at 24 000 characters of JSON. Logs are cut to their tail (the tool says
     so); any other result over the cap is refused with an error that asks for a narrower query, never shown
     cut (decision 3's rule for what a human decides does not apply to reading, but a cut JSON document misleads
     the model).
   - **Principal.** Every call acts as the chat agent `chat:<user>` (`Actor.agent`): it may read and — with
     stage 3 — create requests, never respond (decision 5).

2. **Tools only for logged-in users (ADR 0064 "Profiles").** An MCP endpoint over HTTP is a hosted profile, which
   ADR 0064 says must refuse to run without authentication, name the user in the audit and apply the ADR 0030
   roles. So: with `FABRIKANT_AUTH=none`, with the API token (`FABRIKANT_TOKEN`) and from `fabrikant chat` the copilot
   has no tools at all — no function calling, no MCP endpoint, no write tool; it answers from the summary of 6 and
   says that tools need a login. The server refuses to start when `FABRIKANT_CHAT_MCP_URL` or
   `FABRIKANT_CHAT_MCP_LISTEN` is set while authentication is off, and the listener answers 404 if it is turned off
   later. A tool scope exists only for a session user; it carries the user's name and role, and every call acts as
   `chat:<user>` (also the `source` of what it creates) and is logged with the user.
   - **RBAC in the registry.** Each tool names the least role (ADR 0030) that may call it: read tools `viewer`, the
     write tool of stage 3 `operator`. The registry checks it on every call — function calling and MCP alike — and
     lists only what the role may call. (The chat endpoint itself already needs `operator`.)

3. **CLI providers (`claude`, `copilot`, and later CLIs) reach the tools as an MCP server over HTTP,** with the
   official MCP SDK (ADR 0064's transport decision): its streamable-HTTP app in stateless JSON mode, called through a
   small ASGI bridge, so handshake, versions and errors stay the SDK's.
   - **A listener of its own.** The endpoint is not part of the HTTP API: it is served on a separate listener
     (`FABRIKANT_CHAT_MCP_LISTEN=host:port`) meant only for the chat containers' network, which serves only
     `POST /api/chat/mcp` and accepts only chat tokens. The main server never has to bind beyond loopback for it.
     Docker: bind it to the host side of the chat proxy's own bridge (`fabrikant-chat-egress`), not `docker0`, and set
     `FABRIKANT_CHAT_MCP_URL=http://host.docker.internal:<port>`. Kubernetes: the server chart's `chatMcp` opens a
     port, a Service and a NetworkPolicy that admits the port only from the step namespace's chat proxy.
   - **A token per chat request, bound to the user.** Minted only for a session user's chat request: 256 random bits,
     kept only as a hash in the server's memory, bound to the scope of 2 (user, role, tools), valid for the chat's
     timeout plus a margin, revoked when the request ends or is cancelled, capped at 64 tool calls. It authenticates
     only this listener; the listener accepts nothing else.
   - **Into the sandbox only in memory.** Docker: an environment variable of the `docker` client process, passed as
     `-e NAME` without a value (ADR 0054). Kubernetes: the memory-only environment file of ADR 0075 (only the key is
     in the client's argv, never in the pod spec, a Secret or the API). In the container a shell built-in writes the
     CLI's MCP configuration into the container's `HOME` (memory), mode 0600, and unsets the variable; the token is
     never in an argument vector, the exchange repository or a host file. The CLIs get no other tool: `claude` with
     no built-in tools, `--strict-mcp-config` and only `mcp__fabrikant` allowed; `copilot` without built-in MCPs and
     with `shell`, `write`, `read`, `url` and `memory` denied.
   - **Egress of its own.** A chat execution never uses the agents' network or proxy. Docker: an internal network
     of its own (`fabrikant-chat-sandbox`) behind a second proxy (`fabrikant-chat-egress-proxy`, started by
     `fabrikant egress start`). Kubernetes: chat pods carry the component `chat-sandbox`; the step chart's `chat`
     values add a chat proxy (its own Deployment and Service) and NetworkPolicies: chat pods reach only the chat
     proxy, the chat proxy accepts only chat pods and reaches DNS, the public internet on 80/443 and the server's
     chat listener port. Step pods cannot reach the chat proxy or the listener (their proxy has no route to private
     ranges and no allowlist entry for it). One proxy per profile rather than one proxy with per-client allowlists:
     tinyproxy has one filter per instance, and two policies are easier to read and to test than one with client
     rules. The chat allowlist is the chat CLIs' API hosts, the listener's host and
     `FABRIKANT_CHAT_EGRESS_ALLOWLIST`. A chat pod's isolation gate also proves the step proxy unreachable and the
     listener reachable through the chat proxy (it answers 401 without a token); `helm test` runs the same checks.
   - **One user cannot churn the runtime:** at most two chat CLI executions per user at a time.

4. **HTTP (OpenAI-compatible) providers get the same tools as function calling.** The server sends the
   registry's tools (name, description, the JSON schema the SDK derives) with each completion and executes the
   calls the model returns in-process, as the same principal, with the same masking and limits. The model only
   ever returns text or tool calls; nothing runs on its behalf except these tools. HTTP providers therefore need
   no sandbox. A provider without function calling answers from the summary of 6.
   - **Loop limits.** At most 8 rounds of tool calls and 8 calls per round; the whole chat request stays within the
     chat timeout (180 s), and the cancel button (`POST /api/chat/cancel`) is checked before every completion and
     every tool call. When the rounds are used up, one last completion without tools asks for the answer. The CLI
     providers run their own tool loop; the server bounds it with the same timeout and cancel (the container is
     killed) and with the token's call cap.

5. **Chat with a CLI provider always runs in the sandbox,** with or without tools: without `FABRIKANT_SANDBOX` and
   a runtime with a chat profile (Docker, or Kubernetes with the chat proxy) the chat refuses a CLI provider with a
   message naming what is missing, instead of running it on the host; with tools it also needs the listener and
   its URL. `llm` steps are not part of this: they keep their behaviour.

6. **The prompt gets a summary, not the data.** The injected context shrinks to a short summary — the projects,
   their loops and the latest status of each loop, the number of open decision requests — and the copilot reads
   specs, runs, logs and requests through the tools. Specs no longer reach the prompt unmasked.

7. **Prompt injection.** Specs, run logs and requests contain text that others wrote (issue text in logs, agent
   output, PR titles). A model that follows such text can at worst read more fabrikant data through these tools —
   masked, size-limited, the same data the user could read in the UI — and, with stage 3, create a `spec_change`
   request that a human reviews in the inbox. It cannot start, stop or decide anything, cannot read secrets or
   connections, and a sandboxed CLI cannot reach any host except its LLM API and the listener. The whole design is
   reviewed in the threat model ("Chat copilot"). What the model
   reads also goes to the LLM provider; that is the provider's trust, unchanged by this section. Stage 3 replaced the
   old proposal path (a fenced YAML spec in the answer and `apply <project>`) with `create_spec_change`.

## Stage 3: `spec_change` (amendment 2026-12-07)

Decision 11 says where a spec change is decided; this section settles the subject, the review, the effect, the
reconciler, the old proposals and how a rejection reaches the next suggestion.

1. **The subject** is `{spec: {project, source, path, repo}, source_revision, base_hash, base, content, result_hash,
   changes, reason}`: the spec's identity and source (`projects_dir` or `target_repo`; the path relative to the
   projects directory or the repository), the commit the target repository's checkout is at (empty for the projects
   directory, whose hash identifies the base), `base_hash` (sha256 of the file bytes the creator read), the base
   text, the complete new text, its hash (the expected result) and a value-free list of changes.
   - **Creators send a patch or the whole text.** `{base_hash, patch | content, reason?}`; the patch is the shape the
     spec editor uses (`loops` merged per loop, `remove_loops`, `description`, `max_parallel`). The kind renders the
     complete new spec from the file at `base_hash` (the round-trip merge keeps comments and order), validates
     exactly those bytes (the full spec validation) and stores them. Complete or refused (decision 3): a stale
     `base_hash`, an invalid spec, a renamed project, no change, more than 256 KiB.
   - **Masked values.** Agents read specs masked (ADR 0064): `***redacted***` for a secret key's value, `[REDACTED]`
     for a secret pattern inside a text. A patch value that is exactly what the creator read takes the spec's own
     value — from the same item only: the same key, the list element with the same `name`, or the one element that
     is equal once masked (never by position: reordered steps keep their own secrets). A mask anywhere else (in a
     changed text, in an element that moved, where the spec has no value) is refused with "re-enter it". A line the
     change adds or changes that still holds a mask is refused, for a patch and a complete text alike.
   - **Secrets (decision 3).** Refused: secret-shaped strings in the lines the change adds (comments included), and a
     literal value the change adds or changes under a secret-looking key. A reference (`${NAME}`) holds no secret;
     removing or keeping one is never refused.
   - **The source must be one fabrikant can change.** A spec from a `FABRIKANT_PROJECTS_PATH` folder or the bundled
     examples is refused. On Kubernetes (the server in a pod) a projects-directory spec is refused (decision 11).
2. **The review** shows the whole unified diff of the file and the complete new spec beside it (decision 3), rendered
   from the subject. Values of secret-looking keys are shown as a fingerprinted mask (ADR 0066), secret patterns
   redacted. *Deviation from "shown whole":* the masked values are only ones the change keeps or removes — an added
   or changed one is refused — so the mask never hides part of the change; it hides an existing secret from the
   page. A line whose text changed while its masked text stayed the same is marked "secret value changed". The subject itself is stored whole, secrets the spec already holds included (they are in the spec file
   anyway).
3. **Projects directory: the response decides, an external effect with a reconciler (decision 13).** Reject needs a
   note (decision 5). An approval records `approved`, then writes under the spec's write lock with a compare-and-set
   on the file hash: base → written atomically after validating the bytes (`.bak` kept); already the result hash →
   done without writing; anything else → `stale`. The idempotency key is the expected result hash; the reconciler
   compares the file's hash with it (equal → applied; otherwise the effect is applied again, which ends `failed`
   after a restart when the spec moved on).
4. **Target repository: the pull request decides (decision 11).** When the request is stored, fabrikant commits the
   complete spec to the branch `fabrikant/spec-change/<request id>` on the code host (started at the commit the spec
   was read from, `source_revision`; the commit carries `Fabrikant-Decision: <id>`) and opens a pull request against
   the default branch; its number and URL go into the request's server-set `context`. Starting at the read commit,
   not at the default branch's head, keeps a newer upstream change to the spec from being reverted by the pull
   request: the host merges three ways and shows a conflict. The branch, derived from the request id, is the
   idempotency key: a crash or a passing host failure (no answer, 5xx) between storing the request and opening the
   pull request leaves it pending, and the mirror finds the branch's pull request or opens it; a host that refuses
   for good ends the request `failed`, and a branch left without its pull request is deleted. The mirror (the
   server's light reconcile, about every two minutes) asks the host: merged → `applied` (decided by `host:<login>`,
   the note links the pull request, the result names the merge commit), closed → `rejected`; a request whose host
   calls fail is logged and backed off (doubling, at most an hour). A response in fabrikant is refused (409) and the
   inbox shows the request without response controls; a withdrawal closes the pull request with a comment.
   - *Open question:* the stale check is the local checkout at creation. A spec that moved on upstream shows up as a
     conflict on the host, not as `stale`. Comparing the host's file with `base_hash` needs a "read a file at a ref"
     port operation (ADR 0076), not built.
5. **A rejection steers the next suggestion.** The chat copilot's system prompt carries the latest decided
   `spec_change` requests of each project (applied or rejected, up to three) as `<human_decision>` blocks — the
   channel of stage 2: rendered from the store, holding only what the human decided and wrote (outcome, note, who,
   when), with a nonce made for the chat request and a fixed header; the agent-written reason follows as untrusted
   context. An MCP session reads the note from `get_decision_request` (decision 5).
6. **The old proposals end.** At server start, pending JSON proposals (ADR 0064) whose base still matches become
   pending `spec_change` requests (`context.migrated_from`); the others are closed as rejected by `migration` with the
   reason. Decided proposals stay as a read-only archive (their base is gone, so they cannot become complete
   requests). Removed without deprecated wrappers, because a second decision path is what decision 1 ends: the chat's
   `apply <project>` and its yaml proposals, `/api/spec-proposals*`, the proposal path of the inbox,
   `fabrikant proposals`, and the MCP tools `propose_spec_change`/`list_spec_proposals`. MCP clients create a
   `spec_change` with `create_decision_request`, still only with `--allow-spec-write` (retired by the amendment of
   2026-12-25); the chat copilot with its one
   write tool, `create_spec_change` ("Chat copilot", 1), only for a logged-in `operator` (or `admin`), as
   `chat:<user>` — the request's `source` and requester name the session user ("Chat copilot", 2).
7. **The conventions of `step_run` apply** ("Stage 2: `step_run`"): a rejection without a note is refused with 400
   (`NoteRequired`), a secret-shaped note is refused, the decision reaches prompts through the kind's
   `prompt_block` (the chat's `<human_decision>` blocks of 5), and a check that cannot be made keeps the decision
   closed — an unreadable spec file makes the request stale, never written. Unlike a `step_run`, a human may
   withdraw a `spec_change`: no run ends with it. Its status labels stay the plain statuses (`applied` = written or
   merged).
8. **Not part of this stage:** the server policy of decision 7 (limits per source, `self_approval`, #343) — the
   chat's requests are bounded by its token's call budget only; specs managed in the database (decision 11).

## Merging through the push identity (amendment 2026-12-10, under evaluation)

**Status: under evaluation** (#421). Nothing here is implemented or binding yet; until this amendment is accepted,
`pr_merge` merges with the builder identity (ADR 0010).

**Context.** `pr_merge` merges with the builder identity. GitHub has no separate merge permission: the merge APIs
(`PUT …/pulls/{n}/merge`, `PUT …/pulls/{n}/merge-async`) need `contents: write`, which the builder needs anyway to
push its branches. So the builder's token can merge whatever it can push, and that token can reach agent code
(`allow_agent_token`, ADR 0054) and push around the push policy (#338).

**Proposed decision.**
1. Merging a pull request, and adding it to a merge queue, is a **server-side effect of the push identity**
   (decision 9): the token is minted per merge, narrowed to the repository and `contents: write` +
   `metadata: read` (no `workflows`), and never leaves the server process.
2. `pr_merge` **requests** the merge instead of holding a credential, on the path of the `git_push` effect; under
   ADR 0075 stage 3 the run job asks the server for it. This is a second step towards #338.
3. The base branch can then be locked to the push identity: a ruleset with "Restrict updates" and the push app
   as the bypass actor. The builder can only push pull-request branches.
4. Without a configured push identity, `pr_merge` merges as the builder identity, as today (not breaking).

**To evaluate before acceptance** (on a test repository):
- whether "Restrict updates" with a bypass actor works together with a merge queue, where GitHub performs the
  final merge;
- which permissions enqueueing needs: GraphQL `enqueuePullRequest` documents none; `PUT …/merge-async`
  (`merge_action: default`: merge queue if the branch has one, direct merge otherwise) documents
  `contents: write` and works with installation tokens;
- whether the merge is a decision-request kind or an effect without a human decision. It follows an approved
  review, so no new human step is intended.

## `project_change`: registering and archiving projects (amendment 2026-12-15, ADR 0090)

**Status: accepted** together with ADR 0090 (#443). Not yet implemented.

It is one kind with operations (#483): `create | change | archive | unarchive`, later `purge` (#486). There is no
`delete`. Required roles, quorum and sources per operation come from the table of #483; `create` and `archive` need
an admin.

| kind | subject | response | effect | blocks (default) |
|---|---|---|---|---|
| `project_change` | `op`, project id and name, the registration (repository binding), `base_hash`, `base`, `reason` | approve/reject (`archive`: the choice of #494) | create or adopt the repository and register the project; change the registration; archive or unarchive | no |

1. **Subject.** `create` has no base and no project id yet: it names the project and its target (adopt a repository,
   or create one: code host, `owner/name`, visibility). Specs are not part of it; each is a `spec_change` of its own.
   `change` covers the registration (e.g. a local project published to a code host); renaming is not offered. Egress
   hosts are never part of the subject (`egress_change`, #484).
2. **Staleness.** A `create` is stale once the name is taken (archived names stay reserved) or, for a new repository,
   the repository exists; the other operations once the registration's hash differs from `base_hash`.
3. **Apply.** An external effect (decision 13), performed by the server with the setup credential (ADR 0090,
   decision 2); the creator never receives it. For a created repository the idempotency key is the marker
   `Fabrikant-Decision: <id>` on the initial commit fabrikant writes: an existing repository without it is not
   treated as created by this request (`failed`). Adopting needs no marker; its key is the registration itself.
   `archive` and `unarchive` follow #494 and never touch the repository.
4. **Renderer.** The registration before and after, what will be created or changed on the code host (repository,
   visibility, labels, protection, access), the setup connection used, the manual steps and the security summary
   (ADR 0090, decision 4).
5. **Creators.** UI, CLI, MCP (behind `--allow-spec-write`, retired by the amendment of 2026-12-25) and the chat
   copilot; a human decides (decision 5). The
   copilot's write tool `create_spec_change` is renamed or a second one added, and the implementation states the
   change of its permissions.

## Amendments

- **ADR 0010 / 0017:** dynamic gates and `approval_when` create `step_run` requests instead of their own approval
  state. ADR 0080 outputs may only add such a gate, never waive one, when they come from untrusted input.
- **ADR 0059:** an escalation is a `human_input` request; the issue label and comment are its notification. An
  `access` escalation (§5a) is an `access_grant` request; appending URLs to an open request becomes a new
  request that replaces it.
- **ADR 0064:** agents never approve — the opt-in MCP approval tool is removed (5). The chat copilot's tools are
  served over HTTP on a listener of its own, only to logged-in users, with a token per chat request bound to the
  user and the ADR 0030 roles ("Chat copilot", 2 and 3): the hosted profile, built for this one scope.
  Spec-write proposals (`propose_spec_change`, `fabrikant proposals`) are replaced by `spec_change` requests
  ("Stage 3"); `--allow-spec-write` now gates creating them (retired by the amendment of 2026-12-25).
- **ADR 0066:** the per-project proposal list and modal are replaced by the inbox (10); since stage 3 the JSON
  proposals and their endpoints are gone, a spec change is a `spec_change` request ("Stage 3").

## Not decided here

- **Replay and `access_grant`:** how ADR 0061 replay treats ADR 0060 fetches and access profiles and the
  `access_grant` requests of this ADR (proposed direction: reuse the recorded sources, never fetch or grant
  during a replay) is follow-up #346.

- **Spec snapshots** for replay: ADR 0075 stage 2 plans a per-run snapshot of the expanded spec and the files it
  references; `spec_change` uses the spec hash for its stale check and adopts that design when it lands.
- **A rule against secret literals in specs** would contradict ADR 0066's masking; it needs its own decision
  (warning first). Decision 3 does not decide it: a `spec_change` refuses only secret values it introduces, and
  a spec that already contains one can still be changed, including to remove it.

## Amendment 2026-12-25: delegated decisions through token scopes

An operator may want an agent to decide some requests, or to change specs, without a person in between. A command-line
flag is the wrong switch for that: whoever starts the process sets it, and that can be the agent itself. The delegation
becomes a property of a credential that a person creates.

1. **API tokens (ADR 0064, hosted profile) get scopes.** What a call may do is the intersection of the token's scopes and
   its user's current role (ADR 0030, and the role ADR 0086 declares for the operation), checked on every call.

   | Scope | Allows |
   |---|---|
   | `read` | the read tools |
   | `run` | start runs |
   | `request` | create decision requests and withdraw its own |
   | `spec:write` | change a spec directly, without a request, within point 6 |
   | `decide:<kind>` | approve and reject requests of this one kind, within point 3 |

   Scopes are an explicit list; there is no wildcard. Existing tokens keep what they can do today: `read`, `run`, `request`.
   The scopes are used through MCP tools at `/api/mcp`, one to respond to a request and one to write a spec; the REST
   routes do not accept API tokens. `FABRIKANT_MCP_READONLY` wins over every scope.
2. **Only a logged-in person creates tokens**, or a local admin with `fabrikant token create`. A token cannot create tokens
   or change scopes. `POST /api/tokens` accepts `FABRIKANT_TOKEN` today, for any user, which is a bug. A token with
   `spec:write` or a `decide` scope expires after at most 90 days; the general limit of 3650 days is too long for it.
3. **Only these kinds and operations can be delegated.** A new kind or operation is not delegable until this table says so.

   | Kind, operation | Delegable |
   |---|---|
   | `step_run` | yes, except the gate of a CI run, which always needs a human approval (decision 9) |
   | `spec_change` | yes, within point 6 |
   | `memory_change` `create`, `update`, `expire` | yes |
   | `memory_change` `seal`, `unseal`, `erase` | no |
   | `git_push` | no: its requests exist because a push touches protected paths |
   | `access_grant`, `egress_change` | no: an agent would open the web to agents |
   | `project_change` | no |
   | `human_input` | no: the run asks because it needs a human (ADR 0059) |

4. **No self-approval through a token.** A token cannot decide a request that was created by any token of the same user, nor
   a request of a run that any token of the same user started. A retry counts as started by whoever started the first run
   of its chain. Otherwise two tokens, or one agent with both rights, would be a review without a second look.
5. **A token's decision never passes as a human's word.** The record holds the token's id and name next to its user, and the
   inbox and the request page say "decided by token". A rejection needs a note, as for a person. Prompts keep the
   difference: the decision and its note are not rendered as a `<human_decision>` but in a block of their own that names
   the token, and the note is untrusted input. A memory approved by a token is handed to agents as unapproved, not as
   trusted (ADR 0095, decision 5), until a person approves it.
6. **`spec:write` needs more than the UI editor checks today.** The editor validates and compares an optional `base_hash`. A
   write through a token also requires the `base_hash`, refuses secret values it introduces (decision 3) and is audited.
   A write that adds or changes a host step (ADR 0085), a gate (`approval`, `approval_when`, a `human_gate` step) or
   `protected_paths` is not applied: it becomes a `spec_change` request that only a person decides. Any change to these
   fields counts, because whether a change loosens a gate cannot be decided reliably. The same limit applies to
   `decide:spec_change`.
7. **`FABRIKANT_TOKEN` gets none of this.** It is shared and names no person: it never decides, and it does not change
   specs directly either. Decision 7 already says so (`direct` only for a person); `PUT /api/projects/<name>/spec` accepts
   it today, which is a bug.
8. **The local profile (`fabrikant mcp`) never decides and never writes a spec.** It has no credential that could carry a
   scope. Its flag `--allow-spec-write` only allows *asking* for a spec change, which the hosted profile offers to every
   operator; the flag is retired like `--allow-approvals`, and asking needs no switch.

**Consequences.**

- (+) Delegation is deliberate, limited to a kind, expires, can be revoked at once and is visible in the audit trail.
- (−) An agent that decides reads text other agents wrote. A request can try to talk it into approving; the scope limits the
  damage, it does not prevent it.
- (−) `spec:write` is a strong right even without host steps and gates: a spec decides which prompts, models and sandboxed
  commands run, and when.
- (−) Scopes are a boundary only where the agent cannot act as the person. On a host where it has a shell it can run
  `fabrikant requests approve` itself or read the token (decision 5, "The local operator is a convention", #341).

## Consequences

- One record, one API, one inbox, one audit trail and one rule for who decides; new kinds and channels do not add
  mechanisms. Seven existing mechanisms migrate over three stages.
- What is approved is exactly what is applied, by construction rather than by pinning.
- Workflow and other protected changes become possible without giving the everyday identity the right to push
  them, at the cost of a second code-host identity per repository and a human decision per push. Until steps
  hold no ref-write credential, only paths the code host protects are enforced; the rest are guarded
  cooperatively.
- The human-only rule is a boundary only where agents run sandboxed; on an unsandboxed single-user host it is a
  convention.
- Every external effect needs an idempotency key and a reconciler, checked when the kind is registered; internal
  effects commit with their status transition.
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
