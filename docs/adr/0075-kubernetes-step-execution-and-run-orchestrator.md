# ADR 0075: Kubernetes execution — steps in isolated pods, the run orchestrator as a job, a shared database

**Status:** Accepted (2026-12-01). Proposed 2026-11-30 and revised the same day with the maintainer's decisions
on isolation, step images, run log, run Job dispatch, shell steps and database deployment; accepted as a whole on
2026-12-01. The follow-up amendments listed below still need their own approval.
Open question 1 (image mapping, `image:` on agent steps) answered 2026-12-11 (ADR 0054 amendment).
Clarified 2026-12-24: taking over the work of an agent step that timed out (ADR 0082, #1077).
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

### 1. Two trust levels, four roles

| Role | Runs | Holds | Never |
|---|---|---|---|
| **Server** | web UI, API, scheduler (triggers, reconcile, retry), approvals | database credentials; OIDC and webhook secrets | executes steps (from stage 3); needs the Kubernetes API (from stage 3) |
| **Dispatcher** (trusted, in the cluster, stage 3) | claims queued runs from the database, creates, watches and deletes run Jobs | database credentials; the right to create and delete Jobs in the orchestrator namespace | executes steps; accepts connections from outside |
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

**Shell steps and harness logic.** Every `shell` step written in a spec runs as an execution, including
steps that only call APIs. fabrikant's own harness logic is not such a step: the generated relay loops
(ADR 0037) invoke `python -m fabrikant.relay …` as shell steps today and need the run store, the
server API, the hosting token and local harness files. This logic becomes a step type that runs in the
orchestrator. Any repository command it runs (checks, a task's verify command) is an execution through
the sandbox runtime port, never a subprocess of the orchestrator. The relay dispatcher enqueues runs in
the store instead of calling the server API. This has to be in place before isolation can be made
mandatory.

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

**Isolation is a deployment policy.** On Kubernetes every execution runs in its own pod; isolation is
always on and there is no host to fall back to. Locally the host path stays available, because running
on a laptop without Docker is a requirement: `sandboxed:` stays a per-step opt-in (ADR 0054), and a
deployment setting, off by default, makes isolation mandatory. With mandatory isolation fabrikant
refuses to run a step rather than falling back to the host. `worktree: false` steps then need an
execution with an empty workspace (today `sandboxed:` is rejected there).

**Optional per-step image.** Steps need different tools (#65). A step may set `image: <name>`, a name
the operator configured (an allowlist mapping names to references pinned by digest), never a reference:
specs can come from a target repository (ADR 0047), and an image reference from there would be code
execution with the cluster's pull credentials. Without `image:` the project's `sandbox.image` applies,
and without that the installation default (`FABRIKANT_SANDBOX_IMAGE`); see ADR 0054, addition 2026-12-11.

**Services.** Checks that need a database, a cache or the project's own server (#80) get them as
sidecar containers of the execution's pod (locally: containers on the run's network), under the same
hardening: no privileged containers, host namespaces, devices or container runtime socket, non-root, no
added capabilities. Images come from the operator allowlist; the declaration comes from the commit
under test, not from the agent. Docker-in-Docker, `docker compose` and Testcontainers are not
supported on this path. The port carries one container today; the design of services needs its own ADR
or an amendment.

### 3. Ports

Only ports with a second implementation or a concrete need are listed. Each port has one contract test
suite in `tests/` that every adapter must pass; adapters for Kubernetes run it against a real cluster
(`kind`/`k3d`) in CI.

| Port | Today | Contract | Local adapter(s) | Kubernetes adapter | Stage |
|---|---|---|---|---|---|
| **Sandbox runtime** (`execution.port.SandboxRuntime`) | missing: the Docker calls are hard-wired in `sandbox.py` and `backends/_oneshot.py` | Run this command on this workspace with this environment and these step options (decision 12): return the argv of a **client process** that behaves like `docker run -i`: stdin is the command's stdin, stdout/stderr and exit code are the command's, and the command's changes are applied to the workspace (isolated adapters: through the ADR 0054 exchange); stdout and stderr are forwarded while the command runs, and output produced before a timeout or `stop` is kept; `stop(session)` is idempotent and leaves nothing running; stopping only the agent, so that the sandbox still finishes and hands over its result, is a separate operation (agent timeout, ADR 0082); `sweep()` removes orphans of the installation; `diagnose()` says why the runtime cannot work. Secret values never appear in the argv. | host (works directly in the worktree); Docker (today's code) | a client that creates one hardened pod, streams the input in, waits for the command and copies stdout, stderr and the result bundle back | 1 |
| **Agent backend** (`backends.port`, exists) | bent: the sandbox decision sits inside `OneShotCliBackend` | unchanged; one-shot backends ask the runtime registry instead of calling Docker | as today | as today | 1 |
| **Run store** (`runstore.RunStore`, ADR 0034, exists) | JSON and SQL backends; PostgreSQL works but is unsupported (#85) | transitions with preconditions; one source of truth | SQLite | PostgreSQL (in or next to the cluster) | 2 |
| **State in the store** (no new port) | files under `state/`: pause states, branch overrides, retry chains, one-off schedules, users, agent state, Slack cursors, spec proposals (#86) | the same `RunStore` database, one table group per kind, transitions with preconditions | SQLite | PostgreSQL | 2 |
| **Run queue** (part of the store) | trigger runs live only as in-memory closures until they start (#70) | `queued` records are the queue; claiming is a transition; on PostgreSQL `FOR UPDATE SKIP LOCKED` | SQLite (one process) | PostgreSQL | 2 |
| **Run log** (missing) | a file per run beside the store (ADR 0034 decision 7) | append chunks as they arrive, read from an offset, close; readable by the server while the orchestrator writes | file | database table (ADR 0034 amendment) | 2 |
| **Run launcher** (`launcher.port`, ADR 0057, exists) | zero-argument closures that cannot leave the process | stage 3 adds a serializable run request and `start`/`wait`/`cancel`/`adopt`; booking stays in the core, after the outcome | in-process | one Job per run, created by the dispatcher | 3 |
| **Run artifacts** (missing) | the paused worktree stays on the server's disk | store and fetch a run's workspace bundle and agent state across a pause | directory | `bytea` chunks in PostgreSQL; object storage only when sizes require it | 3 |
| **Hosting provider** (ADR 0062/0063, exists) | unchanged | unchanged | GitHub/GitLab | same | — |

**Output and run log.** Transport and storage are separate. The runtime adapter streams the command's
output to the orchestrator; the orchestrator redacts it and appends it to the run log, which is stored in
the database from stage 2 (live view, metrics, golden runs). An execution never writes to the database.
Object storage for large raw transcripts can be added later behind the same port. Today the output of
shell steps and one-shot CLI agents is collected when the process ends; streaming it is new behaviour
for every runtime.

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
| Command exceeds its timeout | caller, as with Docker | shell step: `stop()` deletes the pod, exchange discarded; agent step: its changes are taken over first (ADR 0082) |
| Missing or rejected result bundle | orchestrator (ADR 0054 checks) | step fails, `environment`, whatever the exit code; after an agent timeout the step stays a timeout (ADR 0082) |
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
- Isolation gate and egress for step pods (chart parts of #126/#136); per-step image allowlist; shallow exchange bundles (#148).
- Acceptance: the bundled `develop` loop runs with its sandboxed steps on Docker and on Kubernetes with a
  stub agent; local mode without Docker is unchanged; no Kubernetes import outside `k8s/`.

- Output is forwarded while the command runs and survives a timeout (contract suite).
- Repository commands run by harness logic go through the runtime port; the relay harness becomes an
  orchestrator step type before the mandatory-isolation setting is offered.

- Preconditions for the first merge: the `kind` job, the `develop` run with a stub agent in the three
  modes and the import boundary test (decision 12).
- The port covers host execution as well (decision 12, point 3).

**Stage 2: state in the database.** #86 (state into the store), #85 (PostgreSQL supported), #70
(durable queue), run log port, lease-based reaper (#51), a spec snapshot per run (the expanded spec and
the files it references, ADR 0047), and an ADR for several processes on one database.
Acceptance: two server processes on one PostgreSQL database neither lose nor double-run a trigger; a
restart loses no queued run; local SQLite mode unchanged.

**Stage 3: the orchestrator as a run job.** Serializable run request, dispatcher, launcher `start`/`wait`/`cancel`/
`adopt`, run artifacts for pause and resume, run cancel, isolation required on Kubernetes.
Acceptance: all bundled templates, including approval and `human_gate`, run on Kubernetes with the server
outside the cluster; killing the server does not stop a run; killing a run job books it `interrupted`.

### 9. What is reused from PR #126 and PR #136

The Helm chart (#126), the egress proxy configuration, the NetworkPolicies, the isolation gate, the
hardened pod manifests and the settings model. Not reused: result replication (publisher, importer,
delivery, worker), the relay and `agentctl`, `RunHooks`, the per-run refusal list and the env switch in
`sandbox.py`. Those existed only because the engine ran in an untrusted pod.

### 10. Database deployment

- The Helm chart deploys PostgreSQL by default (`postgresql.enabled: true`): a single instance from the
  official `postgres` image with a generated password; password and volume survive upgrade and uninstall.
  It has no high availability and no automated backups.
- With `postgresql.enabled: false` the installation uses an external database, given as a connection URL
  (`FABRIKANT_DB_URL`, SQLAlchemy form) from a Secret, with TLS and certificate verification. ODBC is not
  used.
- Support is guaranteed for PostgreSQL in the versions tested in CI, self-hosted or managed. Databases
  that are only wire-compatible are without guarantee.
- Step pods cannot reach the database (NetworkPolicy).
- Local installations keep SQLite and need no database server.
- The PostgreSQL driver becomes an optional extra and part of the server image (#85). Moving the run
  records of an existing installation uses the existing database migration command; file state moves with
  #86.

### 11. Compatibility

Local installations see no change in behaviour: SQLite, host steps and the Docker sandbox stay, and
mandatory isolation is off by default. `image:` is a new optional key; a spec that uses it does not load
on an older version.

On Kubernetes (not released yet), and locally with mandatory isolation, these stop working as written:

- shell steps that rely on the host's logins or environment (they need `env:` or `github_identity`);
- shell steps that use a container runtime or services on the host's localhost;
- shell steps that rely on tools installed on the host (they need an image);
- relay loops, until the harness is an orchestrator step type.

For new code: no new feature may rely on files or processes of the server host, on in-process callbacks
between server and run, or on host tools or credentials in a step. Stage 3 depends on the durable queue
(#70).

### 12. Keeping local and Kubernetes working

One engine, one validation of untrusted results and one store implementation serve both. Contracts
alone do not keep them working; these are part of the decision:

1. **Kubernetes in CI.** A `kind` job with a policy-enforcing network plugin runs the Kubernetes
   contract and integration tests. It must fail, not skip, when the cluster is missing. Making it a
   required check is a repository setting the maintainer changes.
2. **End to end in three modes.** The bundled `develop` loop runs with a stub agent on the host, with
   the Docker sandbox and on Kubernetes. Contract tests do not catch differences in tools, network or
   credentials.
3. **The host is an adapter too.** Running without isolation goes through the same port, so the engine
   has one path. The port is therefore defined as "run this command on this workspace": the host
   adapter works directly in the worktree, without an exchange; the isolated adapters do the ADR 0054
   exchange with the shared code. Host behaviour does not change. The contract suite checks what all
   adapters share; the documented differences of isolation (what the exchange does not carry or
   rejects) stay adapter specific.
4. **The run request is serialized locally too.** The in-process launcher passes the request through
   its serialized form, so what stage 3 needs is exercised by every local run.
5. **The import boundary is a test.** It fails when the core imports an adapter package or the
   Kubernetes library.

Points 1, 2 (for the stage 1 scope) and 5 are preconditions for the first merge of stage 1 code.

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
  connects out to it, so the database needs TLS and its own access control. Thanks to the dispatcher the
  server needs no access to the Kubernetes API then.
- (−) The orchestrator holds the right to create pods in the step namespace. That namespace must hold no
  Secrets, and an admission policy should restrict the pods it may create (#140).

## Follow-up amendments (need maintainer approval)

ADR 0057 (non-blocking launcher port, stage 3), ADR 0034 (run log in the store, multi-process, stage 2),
ADR 0035/0036 (cancelled outcome), ADR 0054 (runtime port, image allowlist, isolation policy).

## Amendment proposed (2026-12-17, #141) — run-artifacts kinds and typed errors (#655)

Amendment proposed (2026-12-17, #141), pending the maintainer's decision: the run-artifacts port of ADR 0082
(`fabrikant.runartifacts`) is extended with the two pause artifact kinds (workspace bundle and agent state),
`exists`, and a typed `ArtifactNotFound` for a missing `get`. The existing `directory` and `database`
adapters serve all kinds, selected by the ADR 0082 settings (`FABRIKANT_CHECKPOINT_STORE`,
`FABRIKANT_CHECKPOINT_DIR`; per installation, never a spec's); artifacts stay capped at 64 MiB
(`ArtifactTooLarge`), and the directory adapter writes atomically so concurrent writers to the same run
cannot expose a partial artifact.

Pause/resume wiring (#141.3) uses the same port, pending the maintainer's decision: at a gate pause the engine
stores the worktree (a git bundle of the commits origin lacks plus a gzipped tar of the worktree files without
`.git`) as a `workspace-bundle` and the agent state as an `agent-state` artifact; a resume with `resume_id` in a
fresh process restores both before continuing after the gate. Storing and restoring are best effort: a failure is
logged and the run continues (on resume, from the existing worktree if there is one).

Cleanup (#141.4) uses the same port, pending the maintainer's decision: rejecting or canceling a paused run deletes
its workspace bundle and agent state (and its step artifacts/checkpoint) and clears the pause fields on the run
record. A periodic scheduler sweep deletes leftover pause and step artifacts of terminal runs (and checkpoints of
non-failed terminal runs; a failed run keeps its checkpoint for the retry, ADR 0082).

## Decided by the maintainer (2026-11-30)

1. Isolation: per-step opt-in locally, can be made mandatory per deployment, always on on Kubernetes.
2. Step image: optional, chosen by operator-defined name.
3. Run log: streamed from the execution, stored in the database.
4. Run Jobs are created by a dispatcher in the cluster; the server needs only the database.
5. Spec shell steps run as executions, API-only ones included; fabrikant's harness logic runs in the
   orchestrator.
6. PostgreSQL is deployed by the chart by default or given externally; guaranteed only for PostgreSQL.

## Open questions

1. ~~Where the image name-to-reference mapping lives (environment, Helm values, connections), and whether
   `image:` applies to agent steps as well as shell steps.~~ Answered 2026-12-11: the mapping lives in the
   deployment's environment, one `FABRIKANT_SANDBOX_IMAGE_<NAME>` per name; `image:` applies to agent steps
   as well (backend-specific images), with precedence step > project > installation default — see ADR 0054,
   amendment 2026-12-09 and its 2026-12-11 addition. The environment mapping is interim: an explicit stack
   table in the installation config replaces it (#479).
2. Declaration format of services (#80).
3. Name and schema of the orchestrator step type for relay.
4. Size limits of the run log in the database, and when object storage is needed.
5. Which PostgreSQL versions are tested and therefore guaranteed.
