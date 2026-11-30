# ADR 0075: Kubernetes execution — steps in isolated pods, the run orchestrator as a job, a shared database

**Status:** Proposed (2026-11-30)
**Replaces:** the design proposed in PR #136 ("Remote run execution", numbered 0073 there; not on `main`).
**Affects:** ADR 0034 (run store), ADR 0035/0036 (failure classes, retry), ADR 0047 (spec sources),
ADR 0050 (agent env), ADR 0051 (egress), ADR 0054 (sandbox exchange), ADR 0056 (deployment profile),
ADR 0057 (run launcher). None of them is edited here; the amendments they need are listed under
"Follow-up amendments".
**Issues:** epic #114. Stage 1: #162, #115, #138, #140, #148, #163, #139. Stage 2: #86, #85, #70, #164,
#153, #51. Stage 3: #165, #141, #166.

## Context

Runs execute in the server process. Agents and shell steps marked `sandboxed: true` can run in a Docker
container (ADR 0054); everything else (unmarked shell steps, `verify` checks) runs on the host, next to
the server's credentials and database. There is one installation per host (ADR 0034 leaves multiple
instances open; `runs.reap_orphaned_runs` assumes that a `running` record at start is dead, see #51).

PR #136 moved the **whole engine** into one untrusted pod per run. Because that pod could not hold
database credentials or create pods, it needed a hand-written replication protocol for record, log,
session log and files, a relay through which the server creates sandbox pods for the run pod, an
environment switch inside `sandbox.py`, special cases in 15 core modules, and a refusal list that
excludes 5 of the 6 bundled loop templates (approval, `human_gate`, `escalation`, `state`, connections).
The review of #126/#136 (2026-11-30) traced almost all of this back to one cut in the wrong place.

The maintainer's direction after that review: the database stands alone; the server only serves the UI
and schedules; steps and loops run in jobs, so that shell and other steps can have different
dependencies and are better isolated.

Two requirements apply to every stage:

- **Local and Kubernetes are both first-class.** A single process on a laptop, without Docker or
  Kubernetes, keeps working, and so does the Docker sandbox. Every change is verified in local mode
  (with and without the Docker sandbox) and on Kubernetes before it is merged.
- **Components are swapped at a port, not by `if substrate == …`** (ADR 0056, ADR 0057). The core never
  imports an adapter and never branches on a substrate environment variable; a registry resolves an
  adapter by name at the composition root.

## Decision

### 1. Two trust levels, three roles

| Role | Runs | Holds | Never |
|---|---|---|---|
| **Server** | web UI, API, scheduler (triggers, reconcile, retry), approvals | database credentials; OIDC and webhook secrets; in stage 3 the right to create and delete run Jobs | executes steps (from stage 3) |
| **Run orchestrator** (trusted) | `run_loop` of one run: step dispatch, git and API steps, booking | database credentials; the project's hosting identity; LLM keys of `llm` steps; the right to create, watch and delete pods in the step namespace | executes repository code or agent output |
| **Step execution** (untrusted) | one shell command or one agent session, in its own container/pod | only what the step hands over explicitly: the agent CLI's own auth (ADR 0050), the step's `env:`, a `github_identity` token if the spec sets one | database access, a ServiceAccount token, the Kubernetes API, any route but the egress proxy (ADR 0051) |

The cut is between orchestrator and step execution, not between server and engine: the engine stays
whole and keeps all its features (approval, `state`, connections, alerts) because it has the database.

**Which steps need an execution.** The unit is an *execution*, not a step: one process that runs
untrusted code against the workspace. `shell`, `agent` and `review` are one execution each; `verify`
dispatches its checks; `pr_review` runs agent sessions and its `fix_checks` as executions and posts the
review itself (ADR 0071); CLI LLM calls (`llm_cli`) are executions with an empty workspace. `git`, `pr`,
`pr_merge`, `issue`, `notify`, `report`, `http`, `llm`, `state`, `human_gate`, `alert_route` and
`escalation` run in the orchestrator: they call APIs or fabrikant's own git with data, not repository
code. Third-party step plugins (ADR 0069) are operator-installed Python and run in the orchestrator too.

### 2. Execution and workspace

The workspace between steps stays the **checked git exchange of ADR 0054**: the orchestrator owns the
worktree, an execution receives a bundle of its state and returns a result bundle, which the
orchestrator validates (`fsckObjects`, descent from the base, no `.git` paths, no symlinks or gitlinks,
size caps) and applies as a diff it computed itself. The runtime adapters only transport the bundle;
they never validate, and nothing else in the code validates untrusted bundles differently.

A shared read-write volume per run was considered and rejected for now: it would let the execution
write `.git` of the worktree (the attack ADR 0054 was revised for) unless `.git` is kept elsewhere, it
needs a `ReadWriteMany` storage class that many clusters lack, and it couples every step of a run to
one node. The price of the exchange is transfer time per execution (#148: 134 MB bundles, 77 s for three
trivial steps under #136). It is reduced by sending less (a bundle of the base commit plus the refs the
step needs instead of full history) and, from stage 3, by orchestrator and step pod being in the same
cluster.

**Isolation becomes a deployment policy.** On Kubernetes every execution runs in its own pod; there is
no host to fall back to. Locally the host path without isolation stays available, because running on a
laptop without Docker is a requirement. The spec key `sandboxed:` keeps its meaning (ADR 0054) until
the maintainer decides the policy (open question 1).

**Per-step image.** Steps need different tools (#65). A step may name an image only by a name the
operator configured (an allowlist mapping names to references pinned by digest), never by a reference:
specs can come from a target repository (ADR 0047), and an image reference from there would be code
execution with the cluster's pull credentials. The spec schema change needs a decision (open question 2).

### 3. Ports

Only ports with a second implementation or a concrete need are listed. Each port has one contract test
suite in `tests/` that every adapter must pass; adapters for Kubernetes run it against a real cluster
(`kind`/`k3d`) in CI.

| Port | Today | Contract | Local adapter(s) | Kubernetes adapter | Stage |
|---|---|---|---|---|---|
| **Sandbox runtime** (`execution.port.SandboxRuntime`) | missing: the Docker calls are hard-wired in `sandbox.py` and `backends/_oneshot.py` | Given an exchange, the command, the environment and the step options, return the argv of a **client process** that behaves like `docker run -i`: stdin is the command's stdin, stdout/stderr and exit code are the command's, the result bundle is in the exchange's out directory when the process ends; `stop(session)` is idempotent and leaves nothing running; `sweep()` removes orphans of the installation; `diagnose()` says why the runtime cannot work. Secret values never appear in the argv. | Docker (today's code); a host-process test adapter for the contract suite | a client that creates one hardened pod, streams the input in, waits for the command and copies stdout, stderr and the result bundle back | 1 |
| **Agent backend** (`backends.port`, exists) | bent: the sandbox decision sits inside `OneShotCliBackend` | unchanged; one-shot backends ask the runtime registry instead of calling Docker | as today | as today | 1 |
| **Run store** (`runstore.RunStore`, ADR 0034, exists) | JSON and SQL backends; PostgreSQL works but is unsupported (#85) | transitions with preconditions; one source of truth | SQLite | PostgreSQL (in or next to the cluster) | 2 |
| **State in the store** (no new port) | files under `state/`: pause states, branch overrides, retry chains, one-off schedules, users, agent state, Slack cursors, spec proposals (#86) | the same `RunStore` database, one table group per kind, transitions with preconditions | SQLite | PostgreSQL | 2 |
| **Run queue** (part of the store) | trigger runs live only as in-memory closures until they start (#70) | `queued` records are the queue; claiming is a transition; on PostgreSQL `FOR UPDATE SKIP LOCKED` | SQLite (one process) | PostgreSQL | 2 |
| **Run log** (missing) | a file per run beside the store (ADR 0034 decision 7) | append lines, read from an offset, close; readable by the server while the orchestrator writes | file | database table (ADR 0034 amendment) | 2 |
| **Run launcher** (`launcher.port`, ADR 0057, exists) | zero-argument closures that cannot leave the process | stage 3 adds a serializable run request and `start`/`wait`/`cancel`/`adopt`; booking stays in the core, after the outcome | in-process | one Job per run | 3 |
| **Run artifacts** (missing) | the paused worktree stays on the server's disk | store and fetch a run's workspace bundle and agent state across a pause | directory | PostgreSQL large objects; object storage only when sizes require it | 3 |
| **Hosting provider** (ADR 0062/0063, exists) | unchanged | unchanged | GitHub/GitLab | same | — |

Not ports: the egress allowlist (ADR 0051) is rendered once and deployed per substrate (Docker network
and proxy container; NetworkPolicy and proxy pod); credentials stay explicit step inputs (ADR 0050) until
a secret manager is actually introduced (epic #114, phase 3).

### 4. Credentials in transit

- Docker: `-e KEY` without value; docker reads the value from the client's environment (unchanged).
- Kubernetes: the client writes the environment over the exec stream into a memory-backed `emptyDir`
  that the command reads and deletes before it starts. No Secret object, no file on the node disk
  (#138), no value in the pod spec or the argv.
- The orchestrator job (stage 3) gets the database URL and the hosting identity from Secrets in its own
  namespace; step pods run in a namespace without Secrets, so that the right to create pods there does not
  read them (#140).

### 5. Approval, resume, cancel, restart

- **Approval and resume.** Stages 1 and 2: unchanged, the worktree stays on the server. Stage 3: the run
  job ends at the gate after storing the workspace bundle and agent state as run artifacts; nothing
  waits in the cluster. Approval starts a new run job with `resume_id`, which restores them. #67
  (resume by index) must be fixed first.
- **Cancel.** A run cancel request is a store transition. The orchestrator checks it between steps and
  while it waits for an execution, stops the execution (runtime `stop`), and books the run as cancelled.
  A cancelled outcome needs its own failure class or status (amendment to ADR 0035/0036); it is not
  `unknown`.
- **Server restart.** Stage 1: as today; the start sweep removes orphaned containers *and* pods of the
  installation. Stage 3: runs keep going; the reaper uses the orchestrator's lease (heartbeat in the
  store) instead of "running at start means dead" (#51).
- **Orchestrator failure.** Run Jobs use `backoffLimit: 0`. A dead orchestrator lets its lease expire;
  the reaper books the run as `interrupted`, and ADR 0036 decides about a retry. Step pods carry an
  owner reference to the orchestrator's pod and are garbage-collected with it.

### 6. Failure modes

| Failure | Detected by | Result |
|---|---|---|
| Step pod not scheduled or image missing | client: startup timeout, separate from the step timeout | step fails, `environment` |
| Network isolation not in force | the isolation gate (init container, from #136) | pod fails before any untrusted code runs; step fails, `environment` |
| Command exceeds its timeout | caller, as with Docker | `stop()` deletes the pod; exchange discarded |
| Missing or rejected result bundle | orchestrator (ADR 0054 checks) | step fails, `environment`, whatever the exit code |
| Oversized output from the pod | client, while reading, before it holds the data | step fails, `environment` |
| Kubernetes API unreachable | client | step fails, `transient` |
| Database unreachable (stage 2/3) | store | run aborted, as `RunStoreError` today |

### 7. Package structure and dependency direction

```
fabrikant/
  execution/        port.py (SandboxRuntime), registry.py (name -> lazy factory), docker.py
  sandbox.py        ADR 0054 exchange and validators, Docker rendering (split when it helps review)
  k8s/              optional extra `fabrikant[k8s]`: settings, manifests, client, sandbox runtime, exec client;
                    stage 3: run launcher
  launcher/         ADR 0057 port, in-process adapter; stage 3: run request
```

`k8s` imports `execution.port`, `sandbox` (exchange constants), `egress` and `config`; nothing in the core
imports `k8s`. The registry is the only place that names adapters, and it imports them lazily.
`FABRIKANT_SANDBOX_RUNTIME` selects the adapter like `FABRIKANT_LAUNCHER` (ADR 0057) and is read only by
the registry.

### 8. Stages

Each stage is useful alone and ends with both worlds verified.

**Stage 1: execution port, Kubernetes runtime; the orchestrator stays in the server.**

- `SandboxRuntime` port, registry, Docker adapter (#162); `sandbox.run_shell` and the one-shot backends
  use it. No behaviour change; the existing tests stay as they are.
- Kubernetes runtime adapter that passes the contract suite on `k3d` and in a `kind` CI job.
- Isolation gate and egress for step pods (chart parts of #126/#136); per-step image allowlist (after
  open question 2); shallow exchange bundles (#148).
- Acceptance: the bundled `develop` loop runs with its sandboxed steps on Docker and on Kubernetes with a
  stub agent; local mode without Docker is unchanged; no Kubernetes import outside `k8s/`.

**Stage 2: state in the database.** #86 (state into the store), #85 (PostgreSQL supported), #70
(durable queue), run log port, lease-based reaper (#51), a spec snapshot per run (the expanded spec and
the files it references, ADR 0047), and an ADR for several processes on one database.
Acceptance: two server processes on one PostgreSQL database neither lose nor double-run a trigger; a
restart loses no queued run; local SQLite mode unchanged.

**Stage 3: the orchestrator as a run job.** Serializable run request, launcher `start`/`wait`/`cancel`/
`adopt`, run artifacts for pause and resume, run cancel, isolation required on Kubernetes.
Acceptance: all bundled templates, including approval and `human_gate`, run on Kubernetes with the server
outside the cluster; killing the server does not stop a run; killing a run job books it `interrupted`.

### 9. What is reused from PR #126 and PR #136

The Helm chart (#126), the egress proxy configuration, the NetworkPolicies, the isolation gate, the
hardened pod manifests and the settings model. Not reused: result replication (publisher, importer,
delivery, worker), the relay and `agentctl`, `RunHooks`, the per-run refusal list and the env switch in
`sandbox.py`. Those existed only because the engine ran in an untrusted pod.

## Alternatives (rejected)

- **The design of PR #136**: the engine in an untrusted run pod, results pulled by the server over
  `pods/exec`, sandbox pods brokered by the server. Rejected for the reasons in the context: it duplicates
  the store, the session log and the booking, needs a refusal list, and still runs unmarked shell steps
  next to credentials. Its "pods never call the server" premise is kept in a different form: no pod
  calls the server; the orchestrator talks to the database.
- **Engine in the server, only executions in the cluster, permanently** (the review's recommendation).
  It is stage 1 of this ADR. As the end state it keeps the server as a single process with all
  credentials and does not scale runs beyond one machine.
- **A shared volume per run** instead of the exchange: see decision 2.
- **A long-lived worker deployment** instead of a Job per run: cheaper starts, but runs share a process
  with each other's credentials and state, and a stuck run blocks a worker. Can be added later as a
  second launcher adapter if pod start time matters.
- **Exec-based polling of a pod for results**: no surveyed project uses it as a result protocol (review,
  section 4); here the orchestrator writes to the database instead.

## Consequences

- (+) All loops keep their features on Kubernetes, because the engine always has the database.
- (+) Repository code and agent output never run next to the database or the hosting credentials on
  Kubernetes; each execution can use the image with its tools.
- (+) The local single-process mode and the Docker sandbox stay; the same contract tests run against
  every adapter.
- (−) One pod start per execution; the exchange copies the workspace for every execution.
- (−) Stage 3 needs PostgreSQL reachable from the cluster and from the server; a server behind NAT
  connects out to it, so the database needs TLS and its own access control.
- (−) The orchestrator holds the right to create pods in the step namespace. That namespace must hold no
  Secrets, and an admission policy should restrict the pods it may create (#140).

## Follow-up amendments (need maintainer approval)

ADR 0057 (non-blocking launcher port, stage 3), ADR 0034 (run log in the store, multi-process, stage 2),
ADR 0035/0036 (cancelled outcome), ADR 0054 (runtime port, image allowlist, isolation policy).

## Open questions

1. **Isolation policy.** Should `sandboxed:` stay a per-step opt-in locally, with a deployment setting
   that makes isolation mandatory (always on Kubernetes)? Or should isolation become the default
   everywhere, with an explicit `sandboxed: false` for host-only steps?
2. **Per-step image.** Spec key name and form (`image: python`), where the name-to-reference mapping
   lives (environment, Helm values, connections), and whether a step without `image:` uses the project's
   or the installation's default.
3. **Run log in the database** (stage 2): accepted size, or log files in object storage?
4. **Who creates run Jobs** (stage 3): the server (needs the Kubernetes API from wherever it runs), or a
   small dispatcher in the cluster that reads the queue (the server then needs only the database)?
5. **Shell steps that only call APIs** (for example `gh api` with `github_identity`): run them as
   executions like every shell step, or add a way to mark them as orchestrator steps? The first is
   simpler and safer; the second saves a pod start per call.
