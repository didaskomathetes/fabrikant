# ADR index

Architecture Decision Records for fabrikant.

**Convention:** the next free number across `main` **and all open PRs**
(`python scripts/check-adr-numbers.py next`; to repair a collision: `… fix`), file name
`NNNN-short-title.md`, status header (`Proposed` / `Accepted` / `Under revision` / `Draft` /
`Rejected` / `Retired` — decision no longer applies; kept for the archive).
ADRs are changed only with explicit approval (AGENTS.md) — drafts run as a
stacked ADR PR (ADR 0011). Unique numbers and a complete index are checked in CI
(`tests/test_adr_index.py`), collisions block the merge (ADR 0032). Gaps are never
reassigned: 0007 was assigned on `main` (→ 0011), 0016 belonged to a self-deploy draft (closed
unmerged), 0033 to a refine-gate PR (withdrawn there in favour of a change to ADR 0017),
0029 to the run history PR (run search index; dropped, search works directly on the run records),
0070 to the rename to fabrikant (removed: not an architecture decision).

**Renumbering 2026-10-20:** parallel branches had assigned numbers twice.
The ADR merged first kept its number; the others were moved in merge order:
0013-review-verdict-marker → 0024, 0014-alert-dedup-fingerprint → 0025,
0018-alert-log-tail-redaction → 0026, 0023-on-webhook-trigger → 0027,
0023-worktree-per-run → 0028.

| # | Title | Status |
|---|-------|--------|
| [0001](0001-dogfooding-loops.md) | Fabrikant dogfooding — Fabrikant develops Fabrikant | Accepted; personal name replaced by GitHub handle 2026-11-26; references fixed 2026-12-02 |
| [0002](0002-sessionlog-sqlite.md) | Durable session log in SQLite (end schema) | Retired (2026-12-10): the JSON run store was removed in #420; SQL is the only backend (ADR 0034 governs; kept for the archive) |
| [0003](0003-review-step.md) | `review` step — cross-model cold critic | Accepted; references fixed 2026-12-02 |
| [0004](0004-branch-switching.md) | Branch switching at runtime (UI) | Accepted, UI part removed (2026-11-04); amended 2026-12-14: override state in the run store (`branch_overrides`, migration 0019); personal name replaced by GitHub handle 2026-11-26 |
| [0005](0005-opencode-dual-version.md) | opencode backend — dual support 1.x/2.x | Accepted |
| [0006](0006-issue-refine-loop.md) | Issue refine loop (replaces triage) | Accepted; personal name replaced by GitHub handle 2026-11-26 |
| [0008](0008-shell-untrusted-input-env.md) | Shell steps with untrusted input — `env:` instead of inline substitution | Accepted (amended 2026-11-03: trust default `extra_context`); references fixed 2026-12-02 |
| [0009](0009-run-id-response.md) | `run_id` before worker start + `resumed` flag in the API | Accepted (2026-12-02; implemented); references fixed 2026-12-02 |
| [0010](0010-dual-identity-pr-pipeline.md) | Dual-identity PR pipeline (builder ≠ reviewer, human only when critical) | Accepted; amendment 2026-10-27: concrete identities = config; amendment 2026-11-03: per-project identities, signed API commits; references fixed 2026-12-02; amended 2026-12-08: `pr_merge` enqueues into a merge queue (#399); under evaluation: merge through the push identity (ADR 0078 amendment 2026-12-10, #421) |
| [0011](0011-approval-request-protocol.md) | Approval request protocol (ADR PR stacked on the original PR) | Accepted; references fixed 2026-12-02 |
| [0012](0012-agent-transient-backend-errors.md) | Agent step resilient to transient backend errors | Accepted |
| [0013](0013-issue-closing-ac-verification.md) | Issue closing + verification of acceptance criteria | Accepted (stages 0–2; stage 3 optional); references fixed 2026-11-26; personal name replaced by GitHub handle 2026-11-26 |
| [0014](0014-on-issue-reconcile.md) | Reconcile mode for the `on_issue` trigger | Accepted; amendment 2026-10-28: auto-retry via ADR 0036; references fixed 2026-12-02 |
| [0015](0015-queued-approval.md) | Queue approvals while the project lock is held | Accepted; references fixed 2026-11-26 and 2026-12-02 |
| [0017](0017-refine-conditional-gate.md) | Refine loop — human gate only for `needs approval` / `close` | Accepted; references fixed 2026-11-26 and 2026-12-02; personal name replaced by GitHub handle 2026-11-26 |
| [0018](0018-issue-step.md) | Native `issue` step | Accepted; references fixed 2026-12-02 |
| [0019](0019-pause-resume-disable.md) | Pause/resume/disable per project and loop | Accepted (changed 2026-10-23); amended 2026-12-14: pause state and audit trail in the run store (`loop_states`/`loop_state_changes`, migration 0018); references fixed 2026-12-02 |
| [0020](0020-worktree-free-loops.md) | Worktree-free loops with their own lock and scratch workdir | Accepted; references fixed 2026-12-02 |
| [0021](0021-issue-priority-labels.md) | Issue prioritization via phase labels (`priority_labels`) | Accepted; references fixed 2026-11-26 and 2026-12-02 |
| [0022](0022-model-choice-is-config.md) | Model choice is configuration, not architecture | Accepted; personal name replaced by GitHub handle 2026-11-26 |
| [0023](0023-on-pr-reconcile-per-head.md) | `on_pr` reconcile per head SHA (`reconcile: head`) | Accepted; references fixed 2026-12-02 |
| [0024](0024-review-verdict-marker.md) | Review as a GitHub review with verdict marker, inline threads, reply lock | Accepted; references fixed 2026-12-02 |
| [0025](0025-alert-dedup-fingerprint.md) | Alert deduplication by fingerprint (instead of an issue per run) | Accepted; personal name replaced by GitHub handle 2026-11-26; references fixed 2026-12-02 |
| [0026](0026-alert-log-tail-redaction.md) | Redaction of the alert `log_tail` | Accepted; references fixed 2026-12-02 |
| [0027](0027-on-webhook-trigger.md) | `on_webhook` trigger (HMAC, tunnel CORS) | Accepted; references fixed 2026-11-26 and 2026-12-02 |
| [0028](0028-worktree-per-run.md) | Worktree per run instead of project lock (`max_parallel`, shared agent state) | Accepted (changed 2026-10-23; amended 2026-11-28: `exclusive_group`, corrections to match the implementation; amended 2026-12-08: loop-level `max_parallel`); references fixed 2026-12-02 |
| [0030](0030-auth-local-users-roles.md) | Authentication + authorization (local users, roles) | Accepted; references fixed 2026-11-26 and 2026-12-02 |
| [0031](0031-issue-duplicates-dependencies.md) | Duplicate/dependency detection in refine, missing prerequisites as an issue, blocker gate in develop (`skip_blocked`), backfill | Accepted; references fixed 2026-12-02 |
| [0032](0032-adr-number-check.md) | ADR numbers — assignment, collision check, renumbering | Accepted; references fixed 2026-12-02 |
| [0034](0034-run-domain-model-relational-store.md) | Typed run model + relational storage (SQLite / Postgres) | Accepted; references fixed 2026-12-02; decision 7 amended 2026-12-14 by ADR 0083 (accepted) |
| [0035](0035-failure-classification.md) | Failure classification of failed steps and runs (`FailureKind`) | Accepted; amendment `max_wait` capping (draft); references fixed 2026-11-26 and 2026-12-02 |
| [0036](0036-run-retry.md) | Run retry with backoff and shelving of exhausted jobs | Accepted (incl. amendment `max_wait`, trigger keys, claim); references fixed 2026-12-02 |
| [0037](0037-relay-tasks.md) | Relay tasks — long-running tasks as a chain of short agent sessions (issue = job, branch = state, blind audit) | Accepted (2026-12-02; implemented); references fixed 2026-12-02 |
| [0038](0038-run-live-stream-sse.md) | Live log (SSE) and agent transcript in the run modal | Accepted (2026-12-02; implemented); decision 1 amended 2026-12-14 by ADR 0083 (accepted: streaming reads through the run-log port) |
| [0039](0039-pr-review-convergence.md) | Converging PR review rounds (previous-round context, finding limit, suggestions) and fixes by the builder | Accepted (2026-12-02; implemented); references fixed 2026-12-02 |
| [0040](0040-on-slack-trigger.md) | `on_slack` trigger (polling, bot token, whitelist) | Accepted; references fixed 2026-12-02 |
| [0043](0043-reconcile-dedup-queue-and-paused.md) | Reconcile dedup — queued triggers and paused runs | Accepted (2026-12-02; implemented); references fixed 2026-12-02 |
| [0044](0044-acp-backend-observation.md) | ACP backend (OpenHands via SDK/ACP) — observe, do not adopt | Accepted (2026-11-13); references fixed 2026-11-26 |
| [0045](0045-incident-roundtrip.md) | Incident roundtrip (Sentry/CloudWatch → triage → hotfix PR) | Accepted (2026-11-13); references fixed 2026-11-26 and 2026-12-02 |
| [0046](0046-oidc-login.md) | OIDC login (generic client, optional extra `fabrikant[oidc]`) | Accepted (2026-11-13); references fixed 2026-12-02 |
| [0047](0047-spec-sources-vars-templates.md) | Spec sources (`FABRIKANT_PROJECTS_PATH`, target repo), spec-relative paths, `vars`, loop templates | Accepted, addendum 2026-11-03 (worktrees outside the checkout) proposed; addendum 2026-12-06 (host script rewrites stay trusted, worktree copies use `$PWD`); references fixed 2026-12-02 |
| [0049](0049-ui-i18n.md) | UI language — message catalogs de/en, locale formatting | Accepted; references fixed 2026-12-02 |
| [0050](0050-agent-env-allowlist.md) | Agent env allowlist — agent processes do not inherit `os.environ` | Accepted (2026-12-02; implemented); references fixed 2026-12-02 |
| [0051](0051-egress-default-deny-proxy.md) | Egress default-deny — agent internet access only through the allowlist proxy | Accepted; references fixed 2026-12-02; amended 2026-12-10: one allowlist value per installation (#426) |
| [0052](0052-named-connections.md) | Named connections — configuring LLM providers and agent backends in the UI | Accepted (2026-11-06); references fixed 2026-12-02; amendment 2026-12-09 (multi-model connections) |
| [0053](0053-sonar-pr-project-cleanup.md) | Cleaning up Sonar PR projects after merge/close (Python helper, fail-safe, advisory in the main scan) | Accepted (2026-11-13); references fixed 2026-12-02 |
| [0054](0054-per-run-agent-sandbox.md) | Per-run agent sandbox — one-shot CLI agents in a Docker container | Under revision (2026-11-06; amended 2026-11-25: shell steps in the sandbox; 2026-11-28: helpers and token exposure; 2026-11-28: github_identity warning, packaged helper scripts, repo-code checks sandboxed; 2026-12-02: `allow_agent_token` opt-in, breaking from 0.3.0; 2026-12-09: per-project sandbox overrides — image by operator-configured name (#163), resource caps; 2026-12-11: per-step `image:` on shell and agent steps, precedence step > project > installation default); references fixed 2026-12-02 |
| [0055](0055-ui-delegated-event-handlers.md) | UI without inline event handlers (data-* + delegation) | Accepted (2026-11-13) |
| [0056](0056-deployment-profile-adapter-registry.md) | Deployment profile (`homelab\|cloud`) with an adapter registry at the composition root | Accepted (2026-11-13); references fixed 2026-12-02; amended 2026-12-10: SQL-only run store (#420) |
| [0057](0057-run-launcher-ports-adapters.md) | Run launcher — port/adapter for the execution substrate (`FABRIKANT_LAUNCHER`) | Accepted (2026-11-18) |
| [0058](0058-webhook-replay-protection.md) | Webhook replay protection (opt-in `replay_protection`) | Accepted (2026-11-18); references fixed 2026-11-26 |
| [0059](0059-needs-human-escalation.md) | `needs human` — Escalation to a Human on Blockage, Stagnation, and Scope Drift | Accepted (2026-11-19); amendment 2026-11-16: escalation kind `access` (ADR 0060) |
| [0060](0060-research-fetcher-access-profiles.md) | Fetcher for open research (provenance check, cleaning/injection scan), access profiles per loop/run, one-off grants | Accepted (2026-11-19); amendment 2026-11-22: in-process detector (stage C), verdict never grants capability, redirect re-approval; references fixed 2026-12-02 |
| [0061](0061-replay-deterministic-reexecution.md) | Replay — deterministic re-execution of a finished run (`fabrikant replay`, `replay_of`, diff report) | Accepted (2026-11-21); references fixed 2026-11-26 and 2026-12-02 |
| [0062](0062-hosting-provider.md) | Hosting Provider — Port/Adapter for Code Hosting (GitHub, GitLab) | Accepted (2026-11-21) |
| [0063](0063-hosting-provider-registry.md) | Hosting Provider Registry — Extensible Adapters | Accepted (2026-11-21) |
| [0064](0064-mcp-server-stdio.md) | MCP server — fabrikant as a stdio endpoint for MCP-capable agents (runs, specs, approvals) | Accepted (2026-11-21); Amendment 2026-11-22: local profile, hardening, opt-in approvals; Amendment 2026-11-23: official MCP SDK, spec-write tools; re-landed 2026-11-25; references fixed 2026-12-02; Amendment 2026-12-07: chat copilot tools over HTTP, spec-write proposals replaced by `spec_change` requests (ADR 0078) |
| [0065](0065-golden-runs-eval-harness.md) | Golden Runs — pinned baseline + eval harness (`fabrikant eval`, opt-in CI gate) | Accepted (2026-11-21); references fixed 2026-11-26 and 2026-12-02 |
| [0066](0066-spec-proposal-review-ui.md) | Spec-Proposal Review in the Web UI — server-side diff, apply/reject with roles + CSRF | Accepted (2026-11-24); superseded in part 2026-12-07 by ADR 0078 stage 3 (`spec_change` requests) |
| [0067](0067-template-library.md) | Template library — curated, documented loop templates + `fabrikant template` CLI | Accepted (2026-11-24); references fixed 2026-12-02 |
| [0068](0068-golden-run-store-mark.md) | Golden Runs — run-store mark + `fabrikant eval --golden <run-id>` | Accepted (2026-11-24); references fixed 2026-12-02 |
| [0069](0069-distribution-and-plugin-contract.md) | Distribution and Plugin Contract — `pip install fabrikant`, Docker, step plugins | Accepted (2026-11-24); amended 2026-12-10: SQL-only run store (#420) |
| [0071](0071-agent-results-are-data.md) | Agent results are data; the engine performs side effects — `review-pr` via `pr_review`, `schema` for `agent` steps | Accepted (2026-11-30) |
| [0072](0072-generated-reference-docs.md) | Reference documentation is generated from the code | Accepted (2026-11-30; updated 2026-12-01: step and trigger keys and the HTTP API table are generated too, nothing left open) |
| [0074](0074-release-branches.md) | Release branches and backports | Proposed (2026-11-30) |
| [0075](0075-kubernetes-step-execution-and-run-orchestrator.md) | Kubernetes execution — steps in isolated pods, the run orchestrator as a job, a shared database (replaces the design proposed in PR #136) | Accepted (2026-12-01; open question 1 answered 2026-12-11: image mapping in `FABRIKANT_SANDBOX_IMAGE_<NAME>`, `image:` applies to agent steps too — ADR 0054 amendment) |
| [0076](0076-code-host-and-issue-host-ports.md) | Code host and issue host are two ports; features work on GitHub and GitLab or declare the gap | Accepted (2026-12-02); stage 1 results recorded 2026-12-04 (custom refs work; description edits leave an authored system note; gate open in #325) |
| [0077](0077-trigger-health-degraded.md) | Observable trigger health on credential rejection (401/403) | Accepted (2026-12-11; proposed 2026-12-03; implemented in #305 (issue #241); run-store migration pending #86) |
| [0078](0078-decision-requests.md) | Decision requests — one mechanism for everything a human decides (push, spec and memory changes, run gates, escalations): one database record with an immutable subject, kind modules, human-only decisions, one inbox, protected-path policy, one bound push branch per run, protected-branch resolver, code-host credentials | Accepted (2026-12-06; proposed 2026-12-04, revised 2026-12-05, 2026-12-06; amended 2026-12-07: stage 2 `human_input` and `step_run`; chat copilot read-only tools, always sandboxed; stage 3 `spec_change`; amended 2026-12-08: staleness is stored and ends the waiting run; PR notices quote text inert, secret-shaped answers withheld (#359)); amendment 2026-12-10 **under evaluation**: merging through the push identity (#421); amended 2026-12-10: SQL-only run store (#420); amended 2026-12-15 (#443): the new kind `project_change`, for ADR 0090 |
| [0079](0079-project-memory.md) | Project memory — approved entries in the run-store DB, configurable scopes with expiry, deterministic hybrid recall (scope filter, full text, optional in-process embeddings), injected at run start and recallable, pinned per run | Accepted (2026-12-06; proposed 2026-12-04); Amendment 2026-12-08: identifiers of the stored versions (`id` per version, `memory_id` per memory), stage 1; amended 2026-12-10: SQL-only run store (#420) |
| [0080](0080-typed-step-results-and-outputs.md) | Typed step results with declared outputs — one `StepResult` for every step, typed outputs under `steps.<name>.outputs.<key>` (no overwriting, trust per output) usable in templates and `approval_when`; replaces the `http`/`llm`/`pr` special variables | Accepted (2026-12-06; proposed 2026-12-04); amended 2026-12-10: SQL-only run store (#420) |
| [0081](0081-sandbox-run-observability.md) | Sandbox-run observability — partial-buffer flush on timeout/cancel into run log and record, byte-level liveness with retryable staleness for every one-shot backend (silent-tool floor for claude_code/opencode_cli), ADR 0035 timeout classification from byte evidence, pod status captured before discard (#427/#466; typed step-record fields deferred to #472, telemetry #284) | Accepted (2026-12-14) |
| [0082](0082-durable-run-checkpoint.md) | Durable run checkpoints — a run's worktree state (own commits + snapshot of the uncommitted changes) as a git bundle in a run-artifact store with interchangeable adapters (`directory`, `database`; `codehost` #495 and `s3` #492 later), chosen per installation; the run record names store and sha; the next run for the same issue recovers it (recorded sha only, protected paths, secret scan, rebase; the snapshot becomes uncommitted changes again) | Accepted (2026-12-13: hybrid run-artifact store, `directory` + `database` in 0.3.0; `codehost` in 0.4.0 (#495), `s3` later (#492)); proposed 2026-12-10; revised 2026-12-11: renumbered from 0081 |
| [0083](0083-run-log-port.md) | Run log port — append/read-from-offset/close with `file` (default, byte-identical) and `database` (chunk table in the run store, default on Kubernetes) adapters, chosen per installation; 64 MiB per-run cap (object storage later behind the same port); live streaming reads through the port; amends ADR 0034 decision 7 and ADR 0038 decision 1; incremental shell/CLI drain explicitly deferred to stage 1/3 (scope narrowing of #164 approved herewith) | Accepted (2026-12-14; stage 2 of epic #114 / ADR 0075) |
| [0084](0084-several-instances-one-database.md) | Several instances on one database — run slots, scheduler, worktrees (store claims with heartbeat leases instead of a leader; explicit scope of the #86 remaining-state step: pause/branch moved, retry chains, one-offs, users, agent state, Slack cursors as one-kind-at-a-time follow-ups, spec proposals already replaced by ADR 0078) | Proposed (2026-12-14; design for the follow-ups of issue #86 — implementation pending) |
| [0085](0085-specs-as-database-versions.md) | Specs are immutable versions in the database — a version bundles the spec with its prompts and scripts; the database is the only runtime source; exact hashes, lockfile, active-version pointer per project; registration record with an immutable project id; amends ADR 0047, 0061, 0065, 0066, 0067, 0078 | Accepted (2026-12-15, #537; open questions remain) |
| [0086](0086-decision-request-roles-and-operations.md) | Decision requests declare the required role, quorum, allowed sources and response type per kind and operation; one kind per subject with operations (`project_change`, `spec_change`, `memory_change`, `egress_change`); amends ADR 0078 | Accepted (2026-12-15, #538; open questions remain) |
| [0087](0087-egress-scopes-and-allowlist-grants.md) | Egress — proxy chosen by requirements (Squid for now), installation and project scopes keyed by the immutable project id, per-run proxy credentials, allowlist in the database with admin-approved additions (`egress_change`); amends ADR 0051 | Accepted (2026-12-15; 0.4.x; open questions remain) |
| [0089](0089-memory-sealing.md) | Memory sealing — `seal` (pseudonymisation, not erasure) and `unseal` (four eyes, CLI decryption with an offline key) as operations of `memory_change`, per-memory keys wrapped with HPKE, keyed hashes, one declared exception to ADR 0078's immutable subjects; complete erasure later (#428, #486) | Accepted (2026-12-15, #394) |
| [0090](0090-agent-ready-project-setup.md) | Agent-ready project setup — deterministic `detect` and `init` plan/apply driven by any agent, adopt or create the target repository, stack presets, a setup credential with limited blast radius, sandbox and egress safe by default, `project_change` (archive instead of delete) and `spec_change` requests, `bootstrap` loop, vendor-neutral setup guide | Accepted (2026-12-15, #443) |
