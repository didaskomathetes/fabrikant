<sub>📚 [Docs](README.md) › [Use it](README.md#-use-it)</sub>

# Runs

A run is a record in the run store (status, steps, variables, approvals, and the resolved base sandbox image
reference `sandbox_image` when the sandbox ran; per-step `image:` overrides are stored in `sandbox.step_images`)
plus a human-readable live log
`runs/<project>/<id>.log`. Step output is capped at 200,000 characters. Status: `queued`, `running`, `needs_approval`, `pass`,
`fail`, `error`, `rejected`, `canceled` (`pass`, `fail`, `error`, `rejected`, `canceled` are terminal). The raw `.log` is served via
`GET /api/run/<id>/log` and shown on demand in the run panel via the log button (toggle between the formatted
record view and the raw log). The run panel also has a **Trace** tab: a chronological step timeline from the
session log (`GET /api/run/<id>/events`) showing each step's status, duration and usage (tokens/cost), with agent
events (prompt / tool call / message) as drill-down items and the run's artifacts listed at the end.

**Single node:** on start, `fabrikant serve` sets every `running` record to `error` (restart recovery,
`needs_approval` stays; the error names the reason and the last completed/in-flight step, see
[Interrupted runs](#interrupted-runs-and-re-feeding)). Two server processes sharing a `runs/` directory are
therefore not supported.

Agent steps write their **conversation** to the log: the prompt (input, truncated), the assistant texts and tool
calls (live, per completed message) as well as the final text (output). This makes it traceable after a run what
the agent was given, what it did and what it answered.

`POST /api/runs` returns `run_id` **before** the worker starts — the UI (`web/history.js`) then polls via
`GET /api/run/<id>` (avoids the start race in which the new run wasn't yet visible in the history).
`POST /api/approve`/`/api/reject` (a thin wrapper over the run's [`step_run` request](#run-gates-step_run-requests))
returns `resumed` (bool): `true` only if the run is being resumed (e.g. after an approval gate); `false` if it was
rejected, or is already running or finished. Integrators should read
`resumed` defensively (`if (r && r.resumed)`) — older clients without the field stay compatible (additive API
change).

Every decision of the instance is listed on one page of the web UI, **Approvals** in the header (with the count of
open items over all projects; `#/requests`, filterable by project, kind and status; each item has its own page,
`#/requests/<id>`): decision requests (ADR proposal 0078, ids `dr_…`, e.g. `git_push`, `step_run`, `spec_change`, `memory_change`) and runs waiting at a
run gate without a request of their own (`run:<id>`). A run that
waits on a decision request is listed as that request. The badges on a project row open the inbox filtered by that
project; the run modal and the history row of a waiting run link its entry — they have no approve or reject of
their own.

The status filter (default **open**) also shows past decisions of decision requests — approved, rejected, applied,
failed, stale, withdrawn or all —, newest first with who decided when, the note and the result, paged with "load
more". The list comes from `GET /api/approvals` (`?status=` with `next_cursor` for past decisions); run gates use the
endpoints above, decision requests `POST /api/decision-requests/<id>/respond`.

### Decision requests (ADR proposal 0078)

A decision request is the one record of something a human decides: kind, subject (the thing itself, immutable),
status (`pending` → `approved` → `applied` | `failed` for an external effect such as `git_push`, `pending` →
`applied` | `failed` in one transaction for an internal one such as `human_input`, `pending` → `rejected`, plus `stale`
and `withdrawn`; a kind may name a status for people, e.g. `human_input` shows "answered" and "given up"), who asked and who
decided, when, the response and a note. Requests live in the run-store database. The kinds are `git_push` ([protected paths](steps.md#protected-paths-and-git_push-requests)), `human_input`
([escalations](#escalations-human_input-requests)), `step_run` ([run gates](#run-gates-step_run-requests)) and
`spec_change` ([spec changes](#spec-changes-spec_change-requests)) and `memory_change` ([project memory](memory.md)).

- **Who responds:** only a human with the `operator` role — a logged-in user on the request's page (CSRF-protected)
  or the local operator with `fabrikant requests approve|reject <id> [--note …]` (the CLI calls the store directly,
  not the HTTP API). Runs, MCP sessions and the chat copilot create and withdraw requests, never respond. The API
  token `FABRIKANT_TOKEN` is a machine credential: it creates, reads and withdraws its own requests, and `respond`
  answers it with `403` — a shared token proves no human presence. With `FABRIKANT_AUTH=none` the UI and the CLI
  count as the local operator by convention: a local single-user convenience, **not** a boundary against an agent
  that has shell access on the same host (it could run the CLI itself; issue #341). Use `local` or `oidc` auth
  where agents run on the server host; the run's own approve path (`fabrikant approve`, `POST /api/approve`) decides
  a run gate through its `step_run` request and refuses a run that waits on a request of another kind (`409`, with the
  link). Chat never decides by text: `approve dr_…` or `reject <run>` gets a link. MCP has no approve or reject tool.
- **Note:** a rejection needs one (it says why; `400` without, for every caller), an approval may carry one. It is stored with the decision and
  reaches a waiting run as the run variable `decision_note` (with `decision_status`, `decision_response` and
  `decision_result`), so a later step or a prompt (`{decision_note}`) can act on it; it is human input, entered as
  data. These flat `decision_*` names are stage-1 aliases scheduled for removal once typed step results land
  (ADR proposal 0080; issue #340).
- **Waiting:** whether a run waits is stored on the request (`blocks`; the kind gives the default — `git_push`
  blocks, but the `pr_review` fixer makes non-blocking ones). A run that made a blocking request pauses
  (`needs_approval`, `approval.decision_request`) until the response; the response wakes it (also after a server
  restart). If the wake-up did not resume the run (its loop was paused or disabled meanwhile, or the worker thread
  failed to start — logged), approving the run resumes it into the decision once the request has its outcome; a crash
  between a response and the wake is caught at the next server start, which wakes the run once.
- **After a crash:** an approval runs the effect at once. An effect inside the database (or none) commits in the
  same transaction as `applied`, so no crash can split them. An external effect (`git_push`) is recorded as started
  with the approval itself (`effect_started_at` and the process that runs it). If the effect raises — e.g. the host
  accepted a push but the answer was lost — the reconciler is asked before `failed` or `stale` is recorded. At the
  next server start every request still `approved` is reconciled in the background (HTTP serves at once): a request
  whose effect another live process may still be running (a CLI approval during the start) is left alone for up to
  10 minutes, unless that process is provably gone; then, for `git_push`, the remote branch is searched for the
  commit with the request's `Fabrikant-Decision: <id>` trailer (then `applied` with that commit), otherwise the
  patch is pushed again (safe: the push is fast-forward only against the head the request saw), and if it no longer
  applies the request is `failed` with the reason. If the remote cannot be asked, the request stays `approved` and
  is retried with exponential backoff (5 s doubling up to 5 min); only 24 hours after the approval is it `failed`
  ("outcome unknown"), for a human. The waiting run is then woken once.
- **API:** `GET /api/decision-requests` (`status`, `kind`, `project`, `run_id`, `order`, `limit`, `cursor`),
  `POST /api/decision-requests` `{kind, subject, project?, context?}`, `GET …/<id>` (with the rendered review),
  `GET …/<id>/file?path=`, `POST …/<id>/respond` `{response: approve|reject, note}` (`human_input`: `{response:
  <choice or text>, note}`, or `{action: give_up, note}` to give up), `POST …/<id>/withdraw`. List items and the
  detail carry `status_label`, the kind's name of the status. CLI `fabrikant requests list|show|approve|reject|answer`;
  MCP tools in [mcp.md](mcp.md).

### Spec changes: `spec_change` requests

A change to a project spec is a `spec_change` request (ADR 0078, "Stage 3: `spec_change`"), asked by the chat
copilot (`create_spec_change`), an MCP client (`create_decision_request`, with `--allow-spec-write`) or the API. The
creator sends `{base_hash, patch | content, reason?}`; fabrikant renders the complete new spec from the file at that
hash, validates exactly those bytes and stores the spec's identity and source, the source revision, `base_hash`, the
base text, the complete new text and its hash. Refused: a stale `base_hash`, an invalid spec, a renamed project, more
than 256 KiB, a masked value (`***redacted***`, `[REDACTED]`) that is not exactly what was read at the same item of
the spec (the same key, the step with the same `name` or the one equal once masked; a changed text or a moved step
must re-enter it), and secret values the change adds or changes (a token, a
key, a literal under a secret-looking key, also in comments; `${NAME}` references, kept and removed secrets are fine).

- **Review:** the whole diff of the file and the complete new spec beside it; values of secret-looking keys the spec
  keeps or removes are shown as a fingerprinted mask.
- **Projects directory:** the response decides; reject needs a note. Approval writes the file with a compare-and-set on
  its hash (base → written, `.bak` kept; already the result → done; anything else → `stale`). It is an external
  effect: after a crash, startup reconciliation compares the file's hash with the expected result hash, records an
  earlier write, writes again from the base, or fails a request whose spec moved on. Refused when the server runs in
  a Kubernetes pod (`KUBERNETES_SERVICE_HOST`): its disk is not durable.
- **Target repository** (`.fabrikant/fabrikant.yaml`, ADR 0047; the project needs `github: owner/name`): on creation
  fabrikant commits the complete spec to `fabrikant/spec-change/<request id>` on the code host, started at the commit
  the spec was read from (so a newer upstream change is a conflict on the host, never reverted), and opens a pull
  request against the default branch (the request id is in the commit, the branch is the idempotency key). The merge
  decides: the server's reconcile (about every two minutes) records a merge as `applied` (decided by `host:<login>`,
  the note links the pull request) and a close as `rejected`; fabrikant refuses a response, and the inbox shows the
  pull request without response controls. A crash or a passing host failure before the pull request was opened is
  completed by that reconcile (failures are logged and backed off); a host that refuses for good fails the request,
  and a branch left without its pull request is deleted. Withdrawing the request closes the pull request with a
  comment. The stale check is the local checkout at creation; the host's diff is what the human merges.
- **Later suggestions:** the chat copilot's prompt carries the latest decided `spec_change` requests of each project
  as trusted `<human_decision>` blocks (outcome and note; the agent's reason follows as untrusted context).
- **Migration:** at server start, pending JSON proposals of `fabrikant mcp` (`state/spec-proposals`) become pending
  requests (`context.migrated_from`); ones that no longer apply are closed as rejected with the reason; decided ones
  stay as a read-only archive in `state/spec-proposals/decided`.

### Escalations: `human_input` requests

An escalation to a human (ADR 0059) is a `human_input` request (ADR 0078, "Stage 2: `human_input`"). The request is
the state; the `needs human` label and a comment on the item are its notification.

- **Asking:** the builder or the host's `escalation-check` leaves a `fabrikant-escalate` marker comment and the
  label (`pr-status.py escalate`); the asker is untrusted and has no store access. The item's `escalation` run (the
  [`escalation` template](templates.md#escalation)) turns the latest marker into the request — question, why, what,
  kind (`blocked`, `stalled`, `exhausted`, `scope`), the item, links — posts one comment with the request link
  (`FABRIKANT_PUBLIC_URL` when set, otherwise the request id) and waits on it. The comment quotes the question, why and
  the options (`what`, numbered `choices`) under "Question" and links the marker comment, so people without inbox
  access see what is asked. Quoted text is cut at 3000 characters (the rest is in the inbox) and made inert:
  `@mentions` do not ping, `#123`/`org/repo#123`/`GH-123` make no backlink, URLs are not autolinked, no link or image
  renders, and HTML tags and comments (a forged marker, a `<human_decision>` tag) are escaped. One waiting run per item; a newer marker
  replaces an older open request (`stale`). A label set again by hand after the latest marker was decided asks a
  fresh manual question ("label set by hand"), not the old one. Only such a request (fabrikant marks it in its `context`; a creator
  cannot) gets the label and the comments: a `human_input` request made over the API or MCP never touches the code
  host, and its `repo` must be one of the project's repositories (`github`, trigger or escalation step `repo`). The
  label is the one the project's first escalation step for the repository in spec order configures (several escalation
  loops must share the same `human_label`). The run that asks does not wait: it is a script inside a step, may work
  on several items, and is often not the one that uses the answer (the reviewer detects a stall, the builder acts). A
  `pr_review` step with `escalate_on_fix_failure: true` (default off; also the opt-in parameter of the `develop` and
  `hotfix` templates, default `false`) asks on the host side when a fix round's
  `fix_checks` fail with a red `outcome` check (nothing committed or pushed): it posts one `fabrikant-escalate
  kind=exhausted` marker comment naming the check, its summary and the round's findings, and sets the project's
  escalation label (no duplicate when the PR is already labelled). The run still ends `outcome`; environment or
  transient check failures, and failed marker/label writes, do not change that failure. The escalation run turns the
  marker into the `human_input` request as usual.
- **Answering:** on the request's page — a choice (button) or a free-text answer, plus an optional note — or
  `fabrikant requests answer <id> --response TEXT [--note …]`. Only a human operator answers; agents, MCP sessions
  and `FABRIKANT_TOKEN` never do. A PR or issue comment is never an answer. Every text is an answer (`reject` too);
  the choices cannot be `approve`, `reject` or `give up`. Giving up is an explicit action with a note (the give-up
  button, `{"action": "give_up"}`, `fabrikant requests reject <id> --note`): the request is "given up", the label
  stays and no loop picks the item up; fabrikant closes nothing. An answer is `applied` ("answered") in the
  transaction that stores it.
- **The answer reaches the work as trusted input:** the escalation run resumes with `decision_response` and
  `decision_note`, removes the label, grants a fresh round budget and posts a notice that quotes the answer (not the note),
  neutralized and cut like the question — on a public repository that comment is public, so an answer that looks
  like a secret is not quoted ("answer given, see the fabrikant inbox"), and the inbox and
  `fabrikant requests answer` say that the answer is posted. The answered and given-up notices name the request
  (linked when `FABRIKANT_PUBLIC_URL` is set) but not how to answer it; the answer reaches runs from the store, never from that comment. Every
  later run on the item — its trigger names it with `pr_number` or `issue_number`, in the trigger's repository (the
  loop's `on_pr`/`on_issue` `repo`, else the project's `github`) — gets the item's latest answer:
  the same `decision_*` variables (only the engine sets them: start variables named `decision_*` are dropped, and
  a resumed run gets them afresh from the store), and in agent and LLM prompts a `<human_decision>` block under a
  fixed header that frames it as the human's answer, apart from the `<untrusted>` PR and issue text. The block
  holds only what the human wrote (the request id, the answer, the note) and a per-run `nonce`; the header says it
  appears only in the initial prompt, so a copy in tool output or files is forged. The question, written by an
  agent, follows the block as `<untrusted>` context. The block is rendered from the request in the store; the tag
  is neutralized everywhere else in the prompt. A newer open, given-up, withdrawn or
  stale request about the item means no answer is handed on. A run that works on several items at once (no item
  variable, e.g. a reply loop over every open PR) gets none; it sees the answer only through a run bound to the
  item (ADR 0078 stage 2, limitation; #351, #355).
- **The label:** fabrikant removes it after an answer and never sets it again. If a human removes it without
  answering, the question was resolved outside fabrikant: the request becomes `withdrawn`, the waiting run ends and
  later runs get no answer. The server's reconcile (about every two minutes) and the item's escalation run notice
  it; both re-read the request first, so an answer that came first stays. An item closed meanwhile makes the
  request `stale`, which ends the waiting run.
- **Migration:** at server start, an escalation run paused on a run approval from before (`reason: escalation`, no
  request) gets a request built from its approval and waits on it; a run already approved resumes as before.
  Labelled items without a waiting run get their request from the next escalation run.

### Run gates: `step_run` requests

A run gate is a `step_run` request (ADR 0078, "Stage 2: `step_run`"): `approval: true`, `approval_when` (ADR 0017),
a gate a step sets at runtime (`needs_approval` without a request of its own, ADR 0010; `human_gate` is one) and the
tier gate of a T2+ loop. The engine makes the request when the run reaches the gate and the run waits on it; the
API and MCP cannot create one.

- **What is decided** is the request's subject: the run, loop, step and its position, why the run waits (`gate`:
  `approval`, `approval_when` with the configured expression and the values that matched it, `dynamic`, `human_gate`
  (critical reasons, or that the loop always asks), `tier`), the step's `approval_reason` and permissions, the tier,
  the trigger and the run's issue/PR. The run's approval record holds only a reference:
  `{reason, step, decision_request}`; the run view shows the request's summary and links it.
- **Deciding:** on the request's page in the inbox (approve, or reject with a note), `fabrikant approve <run>
  [--note …]` / `fabrikant reject <run> --note …`, `fabrikant requests approve|reject <id>`, or `POST /api/approve`
  / `/api/reject` `{project, run_id, note}`. Only a human operator decides; `FABRIKANT_TOKEN`, agents, MCP and the
  chat never do (`403`; with `FABRIKANT_AUTH=none` every caller without a token is an operator, see
  [auth](auth.md)). A rejection without a note is refused everywhere (`400`); a note that looks like a secret is
  refused (it reaches agents). An operator cannot withdraw a `step_run` request: rejecting it says why. People see
  `applied` as "approved". The `fabrikant approve|reject` CLI only records an approval and returns (ADR 0099) —
  the server's resume worker executes the run, so exiting the CLI cannot orphan a long gated step; `--wait`
  `[--timeout SECONDS]` follows the run until it finishes. A rejection ends a `step_run` gate at once (also in
  the CLI: ending it runs no step). `fabrikant requests approve|reject|answer` likewise runs only the request's
  own effect and ends a rejected `step_run` gate in place, deferring resumes to the server.
- **Decided while the run pauses:** a response that arrives after the engine made the request but before the pause
  is written is kept; once the pause is on disk the engine re-reads the request and wakes the run (also for
  `git_push` and `human_input`). If a wake is dropped (the loop was disabled, the resume worker did not start), the
  run view and the request's page offer **Resume** to operators (`POST /api/approve`), and enabling or unpausing the
  loop or project (API, chat, an expired `until`) wakes such runs; `fabrikant resume|pause` lists them. A request
  that cannot be read keeps the gate closed; a pause that cannot be written withdraws its request.
- **Approved:** the run resumes at the gate and runs the step; `approved_by` is the decider, `decision_*` carry the
  response and the note, and an approval's note reaches the resumed run's agent and LLM prompts as a
  `<human_decision>` block.
- **Rejected:** a rejection ends the run `rejected` at once (no run slot needed) — in the server (inbox, API)
  and in the CLI (`fabrikant reject`, `fabrikant requests reject`): ending a rejected gate is bookkeeping only,
  it runs no step. `rejected_by` is the decider, the decision is stored with the run (`decision_note` says why),
  its workdir is removed and its retry chain dismissed.
- **The reason steers the next attempt:** a later run of the same project and loop on the same trigger key (ADR 0036:
  `issue:<repo>#<n>`, `pr:<repo>#<n>`, `cron:<schedule>`) gets the newest gate decision of that loop and key from
  before it started, if it was a rejection: the `decision_*` variables (unless the item's `human_input` answer is
  newer) and, in agent and LLM prompts, a `<human_decision>` block (request id, "rejected", the note) under a fixed
  header naming the loop and step, with the run's `nonce`. A later approval of that loop and key ends the delivery.
  A run without a trigger key (a manual start) gets none.
- **Migration:** at server start, a run paused at a run gate from before (`reason` `step`, `gate`, `tier` or
  `criticality`, no request) gets a `step_run` request built from its approval and loop, and its approval record is
  replaced by the reference; a run already approved resumes as before.

## Cancelling a run (ADR 0098)

`fabrikant cancel <run> [--project <name>] [--note …]` (or `POST /api/runs/<id>/cancel`) records a cancel request
on the run; the running server acts on it. Between steps and during every in-process wait of a step (agent and
shell executions, `pr_merge`'s mergeability/required-checks waits and host-error backoffs, `pr_review`'s head-sync
wait) the orchestrator checks the request at least once per poll interval (`POLL_INTERVAL_S`), stops the execution
through the launcher, and books the run `canceled` with the step record marking `canceled` at the point it stopped.
A canceled run is terminal, has no failure class, raises no alert and is never retried. Queued and paused (`needs_approval`)
runs become `canceled` directly; a paused run's pending decision request is marked stale and its worktree released.

**During a merge:** a cancel request recorded while `pr_merge` waits for required checks or mergeability — including
after `update-branch` moved the head — stops the wait at once. The step never calls the merge (or enqueue) API after
the request is recorded: cancel wins over a pending merge. A merge that already completed before the request is not
undone (cancel is not a revert); the run still ends `canceled` when the orchestrator sees the request.

## Interrupted runs and re-feeding

When a server process dies (restart, OOM kill) or the watchdog reaps a run (expired run lease or
`FABRIKANT_STALE_HOURS`), the run ends `error` with `failure_kind: interrupted` — never a normal failure —
and its record says why (restart, expired lease, stale) plus its step progress from the session log: the
last completed step and, if the process died mid-step, the step in flight (e.g. `aborted: fabrikant serve
restarted — last completed step: develop; interrupted during step: test`). Runs paused at a gate
(`needs_approval`) are untouched.

- **Where to look:** the server log warns `orphaned run <id> → error (restart)` at start; the UI history
  lists the run with the `interrupted` failure-class badge (filter `failure_kind: interrupted`);
  `fabrikant runs show <run_id>` prints the run's status, steps and session-log counts, while
  `fabrikant runs export <run_id>` dumps the full record + session log (step outputs, events, artifacts)
  as JSON; the same events are in the UI **Trace** tab; the raw log is `runs/<project>/<id>.log`.
- **Re-feed:** with a retry policy that includes `interrupted` (`retry.on`, ADR 0036) the chain retries
  automatically after its backoff (or use **retry now** in the UI's Shelved list). Otherwise start a fresh
  run of the same project and loop with the same trigger variables (`fabrikant run <project> <loop> --var
  issue_number=… --var issue_title=…`, or the UI/API), or `fabrikant replay <run-id>` to replay the finished
  run with its pinned inputs (steps run for real; side effects repeat). Interrupted runs do not resume
  mid-step automatically — the last completed step in the error tells an operator where to pick up, and
  `fabrikant runs export <run-id>` (or the UI **Trace** tab) provides the preceding step outputs and events.

## Failure classes (ADR 0035)

Failed runs (`fail`/`error`) and steps carry `failure_kind`; the UI shows it as a badge (loop list, history, run
modal), the history filters by it.

| Class | Meaning | Examples |
|---|---|---|
| `interrupted` | aborted from outside | server restart (reaper), dead-man's switch |
| `transient` | external dependency briefly gone | exit 75 (`EX_TEMPFAIL`), network error, HTTP 429/5xx (except 501/505), `git fetch` without network, agent backend unreachable, hanging session |
| `environment` | environment/configuration broken — needs a human | exit 126/127/78 (`EX_CONFIG`), missing file, invalid step configuration, project/loop unknown, HTTP 403, token missing |
| `auth` | authentication/credentials rejected — needs a human | expired/revoked OAuth token, invalid API key, HTTP 401 or another agent authentication failure |
| `outcome` | genuine negative result | tests red (`failure_kind: outcome` on the step), review `changes_requested`, merge rejected, agent context window exhausted |
| `unknown` | not classified (default, also legacy data) | everything else |

Classification happens at the source (`src/fabrikant/failures.py`): steps report the class in the result or raise
typed errors; text patterns exist only as a fallback for foreign CLI output (agent CLIs, `git`). With
`transient`, a run can carry `retry_after` (UTC), e.g. from `Retry-After`. The class doesn't change the flow
behavior; auto-retry builds on it (ADR 0036). Failed runs and steps can also carry `retry_blocked: true`: the
failure class is known and stays meaningful (e.g. `transient`), but automatic retries are explicitly withheld —
for example a sandbox lost midway for an agent with `github_identity`, which may already have pushed or replied.
Retry chains, backfill and the relay treat `retry_blocked` like a non-retryable failure.

## Failure summary and log excerpt

A failed shell step's summary (`exit <code>: <reason>`) names the last line of its output (stdout and stderr) that
carries a failure marker: a pytest `FAILED`/`ERROR` line or `N failed` summary, a traceback, `Fatal Python error`,
an `error:` line (uv, ruff, compilers) or a `red:` verdict of `scripts/ci-matrix-pytest.py`. Without a marker
it stays the last output line. The run log shows a failure-aware excerpt of the step output: a window around each
failure marker plus the last lines, at most 120 lines, with the left-out lines stated (`… (N lines)` and a
closing `[excerpt: …; full output in the run record]`). The run record keeps the full output; if a failed shell
step's output exceeds the record cap (200,000 characters), the record keeps the windows around failure markers
(chosen before the cut, at most half the cap), its start and its end, with the number of omitted characters at
each gap, so neither a crash in the middle nor the verdict at the end is lost.

## Verdict (business result)

The run status says whether the machinery ran; a step can still report a negative *result* — e.g. `relay-audit`:
`audit-publish` runs green and publishes `fail`. A shell step reports this with a dedicated output line
`::fabrikant-verdict::<word>` (a–z, `_`, `-`, max. 20 characters). The line disappears from output and summary
and lands as `verdict` in the step record; the run's verdict is that of the last step that reported one. The UI
shows it as a badge next to the status (list, history, run detail, step): `pass`/`done` green, `fail`/`blocked`
red, otherwise neutral. Flow, retry and alerts stay untouched. Relay reports `pass`/`fail` (audit) or the
handoff status (`active`/`blocked`/`done`, session).

A shell step with `done_marker: true` can also end the run early and successfully with a line
`::fabrikant-done::` (stdout, exit 0 only), e.g. a gate that finds no new work: the remaining steps are recorded as
skipped. The key is an explicit opt-in: without it the line is ordinary output (kept, no effect), so the output of
tests, linters or echoed PR text cannot skip later gates — set it only on trusted gate steps. Lines
`::fabrikant-warning::<text>` (stdout or stderr, also on failure) report problems that don't fail the step: they
appear as ⚠ in the run log and as `WARNING: <text>` at the end of the step output. Honoured marker lines are
removed from output and summary.

A shell step that creates issues reports each with a line `::fabrikant-issue::<url or #N>` (stdout only —
unlike warning markers, issue markers on stderr are not honoured): the reference (normalized to `#N`, or
`owner/repo#N` when the marker carries the repository, so issues from different repositories stay distinct)
joins the run's `created_issues` variable — one per line, deduplicated (a bare `#N` and `owner/repo#N` for
the same number are one issue) — which the **tier gate** lists (at most 20, any further ones marked
"… (+N more)"), so a tier-gate sign-off shows what the run produced (step gates keep their step-intent text
and do not list it). One marker line carries one issue (only its first reference counts). The builtin `issue` step
registers its created issues the same way (`repo#N`); like the warning marker, the line is always honoured
and also counted when the step fails afterwards (the issue exists before the failure). Because it is always
honoured and its output feeds the tier-gate sign-off text, only trusted output may carry it: a whole marker
line in echoed foreign text (an issue body, LLM output printed by a script) would register a fake issue
there — the same trust caveat as `done_marker` above ("only set this on trusted output"), not an opt-in key.

## Run retry (ADR 0036)

Failed runs are optionally repeated automatically — one **retry chain** with backoff per
`(project, loop, trigger)`. Enabled via a `retry:` block at project or loop level; a loop replaces the project
block completely (`max: 0` turns it off). Bundled templates also carry a default retry policy for their loops,
used with `template_retry: true` (see [template library](templates.md#default-retry-policy)); loops without one have retry off unless their spec
sets a `retry:` block:

```yaml
retry:
  max: 3                      # additional attempts after the first run
  backoff: [5m, 30m, 2h]      # wait before attempt 1..n (the last one keeps applying)
  on: [interrupted, transient]  # only these classes are retried
  max_wait: 24h               # upper bound for a reported `retry_after`
```

Short network blips (DNS, dropped connections) usually never reach the run retry: GitHub/GitLab API calls
and `git fetch`/`push`/`pull` retry themselves first, with growing waits (5 s, 15 s, 30 s, 60 s; about 2 minutes
in total). Only a network error that outlasts these waits fails the step as
`transient`. API writes are replayed only when that is safe (`fabrikant.netretry`): GET/HEAD/PUT/DELETE and
PATCH (fabrikant's PATCHes set absolute values) always, and so are POSTs without a repeatable side effect
(GitHub git blobs/trees, which are content-addressed, and GraphQL queries). Any other POST (new issue, comment,
GraphQL mutation) is replayed only if it never reached the server (name resolution failed, connection refused). A
timeout or reset may follow a committed POST, so it fails the step instead of creating a duplicate.

Only classes in `on` (always a subset of `interrupted`/`transient`) trigger a retry;
`unknown`/`outcome`/`environment`/`auth` end the chain. Every attempt passes all gates again (approval, blockers) and
fetches fresh trigger variables from GitHub; it also re-checks the trigger's label conditions (if they no longer
hold, the chain is `dismissed`) and, with `skip_blocked: true`, waits without consuming budget while the issue has
unresolved blockers. If the chain exhausts the budget, the job is listed in the UI under
**Shelved** (class, last error, attempt count) with the actions **retry now** (run with the full budget; without
a free slot it waits with priority like other manual runs) and **discard**. A running cron tick is skipped as long
as the chain is `pending`; `reconcile` still counts every run as done. A closed issue or a merged/closed PR ends
the chain (`dismissed`) — unless the `on_pr` trigger itself fires on closed PRs (`states: [.., closed]`); a
restart during an attempt consumes it (`interrupted`). As long as the chain is `pending`, there is no
`run_failed`; the final failure arrives as `run_exhausted` — also with `events: [run_failed]`.

**One-off inventory reconciliation** (`fabrikant retry-backfill`, idempotent): creates a chain for triggers whose
*entire* runs failed (inventory from before `retry` was introduced) — if the class of the last run is in `on` of
the loop's policy → `pending` (due after the backoff and `max_wait`-capped
`retry_after` of the last run, and staggered per loop: the n-th pending chain is
due at least n × 60 s after the backfill starts), every other class → `exhausted` (lands in the "Shelved" list for review). The
old runs don't count against the budget — the first attempt is attempt 1 with the full budget. Whether the
trigger still exists (issue closed, PR merged) is not checked by the reconciliation: the attempt queries GitHub on
the first tick and then files the chain as `dismissed`. Existing chains and groups with non-failed runs stay
untouched.

## Run store (ADR 0034)

Runs are read and written only via the run store (`fabrikant.runstore.STORE`). The only backend is the
relational one since 0.3.0 ([#62](https://github.com/didaskomathetes/fabrikant/issues/62)):

- relational schema (SQLAlchemy Core + Alembic) under `FABRIKANT_DB_URL`, default
  `sqlite:///$FABRIKANT_HOME/state/fabrikant.db` (WAL, `busy_timeout`, foreign keys). Tables for runs, steps,
  usage, review results (with findings and acceptance criteria), verify checks, approvals, run variables and the session log (`run_events`,
  `run_artifacts`, `run_checkpoints` — written by the session-log sink of the observability pipeline, redacted
  once at emit, ADR 0091; the run record's evidence goes through the same redaction as a `run.record` event,
  and `/api/run/{id}` and `/api/runs` mask secret-looking keys of `vars`/`queued_vars`, which the store keeps for the run
  to read back; `queued_vars` holds the trigger variables while a run is queued, and once started the run keeps them as
  `vars` — run meta falls back to `queued_vars` while no started variables exist); the DB enforces status, required
  fields and foreign keys. The schema
  migrates to `head` automatically on first access (`src/fabrikant/migrations`). Run search is an indexed
  `SELECT`. Run logs go through the run log port (ADR 0083): files (`runs/<project>/<id>.log`, or under
  `FABRIKANT_RUN_LOG_DIR`) by default, and with `FABRIKANT_RUN_LOG_STORE=database` (the default on
  Kubernetes) as coalesced 64 KiB `BLOB`/`bytea` chunks with byte offsets in `run_log_heads`/
  `run_log_chunks` (capped at 64 MiB per run); live streaming reads through the same port. Shell steps
  and one-shot CLI agents append their stdout/stderr while the command runs (ADR 0075/0083), redacted
  safely across chunk boundaries, and flush partial output on timeout or cancel (ADR 0081, #532). With the
  `database` store, a run that has no database log yet falls back to its legacy file at the `file` store
  location (`runs/<project>/<id>.log`, or under `FABRIKANT_RUN_LOG_DIR`), and the first append seeds the
  database with the legacy bytes (up to the 64 MiB cap) before the new bytes, exactly once even under racing
  appends; once a database log exists it is authoritative and the file is ignored. The fallback only applies
  where the file is reachable from the process (no extra volume is mounted) (#533).
- durable run checkpoints (ADR 0082): loops that can produce changes (a pushing step, or an agent step in a loop with
  a push target — a git branch or `on_pr`) leave a checkpoint; a fresh run for the same target (`issue_number`, or the
  PR head branch — `pr_head_branch`/`pr_head_ref` — for PR-branch loops) recovers it. The run record names a
  checkpoint's store and sha (`checkpoint_store`, `checkpoint_sha`); with
  `FABRIKANT_CHECKPOINT_STORE=database` (the default on Kubernetes) the bundle itself lies in `run_artifact_chunks`
  (1 MiB `BLOB`/`bytea` chunks), with `directory` (the default elsewhere) next to the run log as
  `runs/<project>/<id>.checkpoint`.

The former JSON backend (`runs/<project>/<id>.json` plus the session log file `sessionlog.db`) was deprecated in
0.2.0 and removed in 0.3.0. A leftover `FABRIKANT_RUN_STORE` or `FABRIKANT_SESSIONLOG` is rejected at startup
with a migration hint. Existing run JSON and `sessionlog.db` are taken over by `fabrikant migrate-runs`
(`--sessionlog PATH` for a session log file outside `$FABRIKANT_HOME`; first `--dry-run`: writes
nothing and lists every record that can't be mapped or that differs, with run ID and reason; idempotent). After a
real import, the imported run JSON is moved to `state/runs-archive/` (never deleted; layout like `runs/`) —
broken or differing records stay in `runs/`. Sessions without a run record (e.g. test leftovers) are counted, not
imported.

In the SQL store, runs are no longer readable via `cat`/`jq`: `fabrikant runs show <run_id>` shows a single run
(fields, steps, session log counts), `fabrikant runs export <run_id>` prints record + session log as JSON.

## Session log (SQL, ADR 0034)

The session log is an append-only event store inside the run store (see above): the session is the run, with
`run_events`, `run_artifacts` and `run_checkpoints` tables. Event kinds:
`run_start`/`step_start`/`step_done`/`tool_call`/`step_finish`/`message`/`cost`/`approval`/`run_end`.

The run record stays the single source of truth for the engine — the log is a durable, queryable projection (raw
data: tokens + cost from the agent, no price table). Agent steps additionally land tool-call events per newly
seen tool — with the call's arguments (capped), result size and start time — and one `step_finish` event per
model call with its context tokens (the summed prompt tokens double-count the cache; the step summary shows the
number of model calls next to the tokens). Log errors never fail a run (best effort): the first failure of a run
is logged as a warning naming the error kind (without its text, which quotes event content) and the entry is
dropped. The former local fallback file `sessionlog.db` and `FABRIKANT_SESSIONLOG` were removed in 0.3.0 (#62);
history from before arrives via `fabrikant migrate-runs`. Transcript and session log export read the store.
