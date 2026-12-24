<sub>📚 [Docs](README.md) › [Start here](README.md#-start-here)</sub>

# Roadmap

Living plan for fabrikant: principles, the P0→P3 phase structure and KPI definitions,
reconciled with what is actually shipped (ADRs + code) and what is in flight (PRs, issues).

Statuses as of 2026-12-17 (`main` at the 0.3.0 release plus what has merged since).

**Status legend**

- **shipped** — implemented; pointer to the ADR (or issue) that decided it
- **in-flight** — open PR/branch; pointer included
- **open** — tracked as an issue; pointer included
- **deferred** — deliberately not scheduled
- **dropped** — not coming; one-line reason

## Principles (from the draft, still valid)

1. **The conductor is code, not an LLM.** Deterministic orchestration; LLMs
   only as workers in defined roles.
2. **Session must survive.** Durable event log (ADR 0002, ADR 0034); harness
   and sandbox are cattle, not pets.
3. **Verification before review.** Checks run before a human is involved;
   humans sit only at irreversible/accountability gates.
4. **Cross-model review.** Builder ≠ Reviewer (ideally a different vendor);
   a defect survives only if both miss it (ADR 0010, ADR 0003).
5. **Trust is built into the system.** Layered verification, observability,
   audit trail — including trust boundaries for external inputs (ADR 0008,
   ADR 0050).
6. **Don't overbuild.** Phase by phase; each phase must pay for itself.
7. **External input is data, not instruction.** User-controlled text
   (issues, webhooks, scraped pages) is the primary prompt-injection surface
   of a workflow factory.

## Factory KPIs (draft §5, the definitions fabrikant aims to compute)

- **Cycle time:** intent → merged artifact
- **Defect escape rate:** what is found after merge
- **Cost per change:** tokens + review time + CI
- **Replayability rate:** a run is reproducible from its inputs (needs the
  spec hash in the run record — shipped; see Phase 0)
- **Judge veto rate / course-correction rate**
- **Scale KPIs (P2):** queue depth, 429 rate, reaped jobs, budget hits

Cost per change, cycle time, defect escape and judge veto are computed
from the run store since first win 1 (shipped). The
replayability rate rests on replay (ADR 0061). They are exported as `fabrikant_kpi_*` gauges at `/api/metrics`
([metrics](metrics.md)) and shown on the web UI dashboard. Of the scale KPIs only reaped runs are counted
(`fabrikant_reaped_runs_total`); queue depth, 429 rate and budget hits are still open (P2).

## Phase 0 — General purpose in the existing engine

**Status: shipped.**

| Draft item | Status | Pointer |
|---|---|---|
| Step types `http`, `llm`, `notify` | shipped | `src/fabrikant/steps/` |
| Step type `issue` (native issue ops) | shipped; GitHub and GitLab | ADR 0018, ADR 0076 |
| Variable store + `[a-zA-Z0-9_]+` substitution, `vars`, loop templates | shipped | ADR 0047 |
| Risk tier as spec data field + single mapping function | shipped | `tier` in specs, single mapping function |
| Untrusted-input rules (marking, read-only research agent, deterministic triage mapping) | shipped | ADR 0008, ADR 0050 |
| Stale-run check (~20 lines) | shipped | `FABRIKANT_STALE_HOURS` |
| Spec hash in the run record | shipped | `sessionlog.py` (`spec_hash`) |
| Token masking in logs | shipped | `secrets.py`, ADR 0026 (alert `log_tail`) |
| Triggers `manual`, `cron`, `on_file`, `on_issue`, `on_pr` | shipped | `scheduler.py`, ADR 0014, ADR 0023 |
| `on_webhook` explicitly *not* in P0 (unauthenticated server = footgun) | shipped later | ADR 0027 (HMAC + tunnel-CORS) |
| 2 example workflows as proof (research, admin) | shipped | dogfooding loops, ADR 0001 |
| `verify` / `file` steps (deferred from P0 to P1 in the draft) | `verify` shipped, `file` dropped | `steps/verify.py`; `file`: no use case appeared |

## Phase 1 — Agent backends + verification

**Status: shipped, mostly.**

| Draft item | Status | Pointer |
|---|---|---|
| SPIKE: `opencode serve` (resume, cost, health, workdir) | shipped (spike done) | ADR 0005 |
| `AgentBackend` interface freeze incl. `resume`/`health`/`budget` | **reconciled:** never frozen as a base class — the shipped interface is a structural protocol (`backends/port.py`, no base class) and shaped by what backends support | [backends.md](backends.md); per-session `resume` does not exist, recovery is run-level (ADR 0036) |
| `opencode` backend (primary, HTTP, session API) | shipped | ADR 0005 (dual 1.x/2.x) |
| One-shot CLI backends (`claude_code`, `codex`, `copilot`) | shipped (beyond the draft's single `cli` backend) | [backends.md](backends.md) |
| `review` step — cross-model cold critic | shipped | ADR 0003, `steps/review.py` |
| `verify` step (check-list semantics) | shipped | `steps/verify.py` |
| `file` step (only if P0 use cases need it) | dropped | no use case appeared |
| Session log in SQLite, defined as the end schema | shipped, superseded | ADR 0002 (retired) → ADR 0034 (typed run model + relational store) |
| No new agent-step spec keys in P0 | shipped | `backend`/`model`/`endpoint` in the agent step |
| Model routing: cost follows difficulty, critique on a different model | shipped | ADR 0022 (model choice is config), ADR 0003 |
| `continue_on_fail` for non-blocking steps (P1 follow-up of the "no `gate` flag" rule) | dropped | never needed; every step stops the run by default |
| `state` step (persistent state across runs) | shipped (beyond draft) | `steps/state.py` |

## Phase 2 — Control/worker separation + enterprise mechanics

**Status: in progress.** The draft's P2 is a 6–12-month scope; fabrikant took
its mechanics one by one, mostly on the homelab profile.

| Draft item | Status | Pointer |
|---|---|---|
| Worktree per run instead of project lock (`max_parallel`, shared agent state) | shipped | ADR 0028 |
| Worktree-free loops with own lock and scratch workdir | shipped (beyond draft) | ADR 0020 |
| Typified run model + relational storage (SQLite / Postgres) | shipped for SQLite and PostgreSQL (`postgres` extra); moving existing SQLite installations open | ADR 0034, issue #85 |
| Remaining state (pause, users, agent state) into the run store | partial: pause/loop states and branch overrides moved (PR #531, ADR 0084) | issue #86 |
| Queue semantics: priority, max-retry, DLQ | partial: retry with backoff + storage of exhausted jobs; full queue/DLQ open | ADR 0036 |
| Failure classification (`FailureKind`) | shipped | ADR 0035 |
| Concurrency coordination: reconcile dedup, queued triggers, paused runs | shipped | ADR 0043 |
| Reaper (heartbeats, max job duration) | partial: liveness leases (host file + run-store heartbeat), the restart reaper and the stale-run check (`FABRIKANT_STALE_HOURS`) shipped; a per-job reaper with `fabrikant_reaped_jobs_total` open | #329, ADR 0075 stage 2 |
| Budget service (cost caps, circuit breaker) | open | issue #75 |
| Admission control (per-repo/provider caps, 429-aware retry) | open | issue #268 |
| Idempotency (`safe_to_rerun`, idempotency keys) | open | issue #267 |
| Sandbox per run (Docker) — the draft's "real jump" | partial | ADR 0054 (in revision); Docker and Kubernetes runtimes shipped, also for `sandboxed: true` shell steps (ADR 0075); isolation policy: issue #139, closed with ADR 0075 stage 1 |
| `on_webhook` with auth | shipped early | ADR 0027; replay protection shipped (ADR 0058) |
| `on_slack` trigger (beyond draft) | shipped | ADR 0040 |
| Datadog alerts (beyond draft) | shipped (polling) | `on_alert` with `source: datadog`, ADR 0045; push webhook: issue #266 |
| Approval service: async with SLA + escalation | partial: decision requests (one inbox, human-only decisions for run gates, pushes, spec and memory changes, escalations) and needs-human escalation shipped; SLA and server-side decision policy open | ADR 0015, ADR 0059, ADR 0078; issues #269, #343 |
| Auth + roles, audit who started/approved what | shipped | ADR 0030; OIDC: ADR 0046 |
| Relay tasks — long-running work as a chain of short audited sessions | shipped (beyond draft) | ADR 0037, [relay.md](relay.md) |
| Alert dedup by fingerprint, `log_tail` redaction | shipped | ADR 0025, ADR 0026 |
| Egress default-deny: agent internet access only via allowlist proxy | shipped | ADR 0051; per-loop network profiles open (folded into ADR 0060 access profiles: issue #79); installation/project scopes and admin-approved allowlist additions accepted, open (ADR 0087, 0.4.x) |
| Deployment profiles (`homelab` \| `cloud`) with adapter registry | shipped | ADR 0056 |
| Named connections (LLM providers, agent backends in the UI) | shipped | ADR 0052 |
| Run launcher port/adapter (execution substrate, `FABRIKANT_LAUNCHER`) (beyond draft) | shipped | ADR 0057 |
| Hosting provider port/adapter (GitHub, GitLab) + extensible registry (beyond draft) | shipped; GitLab tested against GitLab CE in CI ([GitLab](configuration.md#gitlab)) | ADR 0062, ADR 0063, ADR 0076 |
| Research fetcher + access profiles per loop/run, one-time grants (beyond draft) | partial | ADR 0060; stages 1–2 shipped; stages 3 and 5 open: issue #79, stage 4 (service stacks): issue #80 |
| Threat model (beyond draft) | shipped (draft) | [threat-model.md](threat-model.md) |
| Usage: cached-token split + billing mode (beyond draft) | shipped | [backends.md](backends.md) |
| CI quality gates: coverage gate, Biome JS lint, `pip-audit` (beyond draft) | shipped; plus the `breaking-change` job on the public contract | [ci.md](ci.md), [CONTRIBUTING](../CONTRIBUTING.md#commit-messages-and-versioning) |
| Cancel a run (beyond draft) | shipped | ADR 0098, #627 |
| A bounded gate-fix round for lint/test failures in `develop` loops (beyond draft) | shipped | ADR 0097, #617 |
| `fabrikant approve`/`reject` records the decision; the server resumes the run (beyond draft) | shipped | ADR 0099, #612 |
| Durable run checkpoints: a failed or killed run's worktree state survives for the next run (beyond draft) | shipped: `directory` and `database` stores, including agent-push loops with a push target and PR-branch recovery; `codehost` and `s3` stores open | ADR 0082, #448; #495, #492; #590 |
| Run log port: run log in the database (default on Kubernetes) (beyond draft) | shipped | ADR 0083 |
| Sandbox-run observability: partial output on timeout, byte-level liveness, pod status (beyond draft) | shipped | ADR 0081, #466 |
| Trigger health: a polling trigger with a rejected credential shows as degraded (beyond draft) | shipped | ADR 0077, #305 |
| One observability pipeline: structured events, one emit API, sinks as adapters (beyond draft) | partial: stages 1–3 shipped (event model, emit API, run-log, session-log, run-record, Prometheus and alert-tail sinks); OpenTelemetry open | ADR 0091, #560, #587 |
| Profiling metrics at `/api/metrics` (per-step durations, agent sessions, tokens, tool calls, egress per host) (beyond draft) | shipped; egress bytes and resource metrics open | ADR 0088, [metrics.md](metrics.md), issue #284 |
| Several instances on one database (store claims with heartbeat leases instead of a leader) (beyond draft) | open (design proposed) | ADR 0084, issue #86, #487 |
| Specs as immutable versions in the database, with lockfile and active-version pointer (beyond draft) | open (accepted) | ADR 0085, #261 |
| Decision requests declare role, quorum, sources and response type per kind and operation (beyond draft) | open (accepted) | ADR 0086 |
| Typed step results with declared outputs (beyond draft) | open (accepted) | ADR 0080 |
| Step-scoped code-host tokens, no write token for agents (beyond draft) | in-flight (design) | proposed ADR in PR #599 |
| Review marker carries the posting run's id (beyond draft) | partial: agent steps get `FABRIKANT_RUN_ID` (#623); the ADR is proposed | ADR 0094 |

## Phase 3 — Cloud deployment + governance

**Status: mostly open, gated on approval.**

| Draft item | Status | Pointer |
|---|---|---|
| Cloud deployment profile (ECS/GKE, autoscale with hard cap, Vault, non-human identities, audit export) | partial: Helm chart, PostgreSQL, Kubernetes step execution, run log in the database and store leases shipped (ADR 0075 stages 1–2, ADR 0083); the run orchestrator as a job (a launcher other than `inprocess`) and the rest open | epic #114 |
| Multi-project / multi-team + cost dashboards | partial: the web UI dashboard (runs, success rate, shipped commits, approvals, cost, cycle time; per project or all) and the cost rollup (`/api/kpis/costs`) shipped; multi-team open (needs approval) | issue #270 |
| Incident round-trip (alert → triage → hotfix-PR) | shipped | ADR 0045 |
| ACP backend (OpenHands via SDK/ACP) | deferred — observe, not adopt | ADR 0044 |
| `hermes` backend for non-dev workflows | dropped | no demand; watch only (ADR 0044) |

## Beyond the draft: product surface

Features the draft did not plan, shipped or decided since. Engine mechanics are in the Phase 2 table.

| Item | Status | Pointer |
|---|---|---|
| MCP server: stdio, and hosted over streamable HTTP with personal API tokens | shipped | ADR 0064, [mcp.md](mcp.md), #589 |
| Replay: deterministic re-execution of a finished run | shipped | ADR 0061 |
| Golden runs and the eval harness (`fabrikant golden`, `fabrikant eval`) | shipped | ADR 0065, ADR 0068, [golden-evals.md](golden-evals.md) |
| Template library (`develop`, `review-pr`, `bugfix-hitm`, `hotfix`, `docs`, `dogfood`, `escalation`) and `fabrikant template` | shipped | ADR 0067, [templates.md](templates.md) |
| Distribution: `pip install fabrikant`, Docker image, step plugins (`fabrikant.sdk`) | shipped (0.3.0 on PyPI and GHCR) | ADR 0069, [plugins.md](plugins.md) |
| Release branches and backports | open (proposed; `backport/*` branches in use) | ADR 0074 |
| Agent results are data; the engine performs side effects (`pr_review`, `schema` for `agent` steps) | shipped | ADR 0071 |
| Generated reference docs (CLI, API, MCP, steps, triggers, templates, Helm values, spec reference) | shipped | ADR 0072 |
| Project memory: approved entries, scopes with expiry, recall, `memory_change` requests | shipped (stage 1) | ADR 0079, #382, [memory.md](memory.md) |
| Agents read project memory during a run and propose changes for after it | shipped (server side) | ADR 0095, #629 |
| Memory sealing (pseudonymisation, four-eyes unseal) | open (accepted) | ADR 0089 |
| Flow map: how issues and PRs travel between a project's loops | shipped | ADR 0092, #562, [flow-map.md](flow-map.md) |
| Agent-ready project setup (`detect`, `init` plan/apply, `project_change`, `bootstrap` loop) | open (accepted); `fabrikant project add` exists | ADR 0090 |

## In flight

Open pull requests that change behaviour (besides the ones in the tables above):

- Who started a run and through which channel, in the UI (#631)
- No session restart after a rejected result when the agent acts on GitHub (#598)
- A writable home for the bundled CLIs in the sandbox images, and an image smoke test (#637)

## Backlog highlights

Open items beyond the phase tables (numbers are issues in the
[issue tracker](https://github.com/didaskomathetes/fabrikant/issues)):

- **Sandbox hardening:** fail-closed without Docker, sandbox by
  default (the isolation policy, #139, closed with ADR 0075 stage 1); token/cost usage across all backends shipped
- **Spec & tooling:** provider abstraction / IssueTracker + CodeHost ports
  (ADR 0076; the CodeHost side shipped as the hosting provider port), IssueTracker port and Jira adapter (#81),
  deterministic loops with native issue/sonarqube steps, project and instance settings in the web UI (#127)
- **UI:** graph view follow-ups (#93),
  chat sessions (#94), project export/import (#95)
- **Language:** output language per project (#271), UI i18n follow-ups
  (#120), full migration (#87)
- **Self-optimization:** falsifiable improvement proposals (#272)
- **Engine:** loop dependencies (loop A must be green before loop B); direct spec editor in the UI beyond the
  graph view (the spec `PUT` API exists)
- **Refactors:** typed `AgentPollResult` and typed run model
  continuation (#92)
