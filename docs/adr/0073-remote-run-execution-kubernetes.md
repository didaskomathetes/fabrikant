# ADR 0073: Remote run execution — serializable run request, result delivery, Kubernetes runner

**Status:** Proposed (2026-11-29; amended 2026-11-30: branches in the run input; renumbered from 0072)
**Related:** issue #115 (epic #114), ADR 0057 (run launcher), ADR 0051 (egress), ADR 0054 (sandbox), ADR 0050 (agent env), ADR 0034 (run store), ADR 0036 (retry)

## Context

Runs execute inside the server process. ADR 0057 names Kubernetes as a later substrate, but its port passes
zero-argument callables, which cannot be sent anywhere. The server must be able to run in the cluster, in a container
elsewhere, or on a laptop behind NAT; run pods execute repository code and agents and must be treated as untrusted.

## Decision

### 1. The launcher port has two sides

`submit`/`submit_priority` stay: they take callables that never leave the server (claim a slot, supervise, release).
The run itself becomes data: `execute(RunRequest) -> record`, plus `cancel(run_id)` and `recover()`. The in-process
adapter implements `execute` with `run_loop` and stays the default. The scheduling policy (claim, dedup, priority,
retry, alerts) remains in the core; the server's worker threads block while a remote run executes, so
`FABRIKANT_WORKERS` and `max_parallel` cap the number of Jobs.

### 2. The server initiates every connection

Pods never call the server. The server creates one Job per run (`backoffLimit: 0`; retries are ADR 0036's) and then
polls through the Kubernetes API. Input (spec, referenced files, a git bundle of the default branch, the target branch
and the branches the loop names) and results travel over `pods/exec`.

Channels considered for results:

| Channel | Why not / why |
|---|---|
| Pod logs | Read-only RBAC, but no way to send input or sandbox requests, rotation silently loses data, binary results need encoding into the log. |
| ConfigMaps/Secrets written by the pod | Needs a ServiceAccount token in the pod. |
| Shared volume | The server may be outside the cluster. |
| Pod calls the server | Does not work behind NAT; gives untrusted pods a route to the server. |
| Object storage | Needs a cloud or an extra service; comes as further adapters (#116, #117). |
| **`pods/exec`, pulled by the server** | Chosen: works with any cluster, carries input, results and sandbox requests, needs nothing in the pod. Cost: `pods/exec` is a strong permission (see below), and a pod must stay until its results are fetched. |

### 3. Result delivery port

`ResultSink.publish/complete` (producer) and `ResultSource.fetch(after)` (consumer): numbered immutable parts (record
snapshot, log text at an offset, session-log entries, file chunks) and a completion marker written last.
`DirectoryDelivery` is the local-directory adapter and the layout of the pod's outbox. The pod scrubs secrets before
publishing. The import is idempotent and stateless: a restarted server fetches from the start again.

The server treats results as untrusted: identity and audit fields stay its own, only known record fields are taken
over, file names are restricted to the run's, and the total size is bounded.

Code results are a git bundle `refs/fabrikant/runs/<run-id>`, stored next to the run and fetched into the server
repository under that ref. A bundle cannot be redacted, so it is withheld if the commits contain a secret. Run records
never go onto a branch. Loops that push keep doing so from the pod (needs credentials and an allowlisted host).

### 4. Sandboxed commands run in separate pods, brokered by the server

The run pod executes the engine and holds the credentials; agents and `sandboxed: true` steps run in a separate pod.
Since the run pod has no ServiceAccount token, it cannot create pods: instead of `docker run`, the sandbox starts a
small local client whose request the server picks up while polling. The server creates the pod, copies the request
in, streams output back and returns the result bundle, which the run pod checks exactly as in Docker mode.

### 5. Isolation

- Run, sandbox, proxy and check pods meet the `restricted` Pod Security Standard; no ServiceAccount token; optional
  `runtimeClassName`; requests and limits; a startup timeout separate from the run timeout.
- Default-deny NetworkPolicies. Run and sandbox pods reach only the egress proxy (tinyproxy, configuration from the
  same Python rendering as the Docker sandbox); they use no DNS. The proxy may not reach private or link-local ranges.
- Kubernetes applies policies asynchronously and silently ignores them without an enforcing network plugin. An init
  container therefore holds every run and sandbox pod until the Kubernetes API is unreachable and the proxy reachable,
  and fails the pod otherwise.
- The server's account is limited to Jobs, pods, `pods/exec`, pod logs and the proxy Service in the runner namespace.

### 6. Approval gates and resume

Not implemented. Loops with `approval`, `approval_when`, tier 2 or higher, `human_gate` or `escalation` are refused
before dispatch with a message; `state` and `alert_route` steps and stored connections likewise.

Intended design: the pod ends at the gate and delivers the record (`needs_approval`) with a bundle of the worktree;
on approval the server dispatches a new Job whose input contains record, bundle and agent state, and the pod runs
`run_loop(resume_id=...)`. Nothing waits in the cluster during a pause. This needs agent state and session log to be
part of the input and is left to a follow-up.

## Consequences

- (+) The default (in-process, Docker sandbox) is unchanged; further substrates and storage adapters plug in.
- (+) Works behind NAT and from outside the cluster; no component listens for pods.
- (−) `pods/exec` and pod creation let the server's credentials read any Secret and run code in the runner namespace:
  use a namespace of its own.
- (−) Results of a run are lost if the server cannot fetch them within the retention time.
- (−) One extra pod start per sandboxed command; repository bundle and inputs are copied for every run.
- (−) Shell steps without `sandboxed: true` run in the run pod, next to its credentials (as on the host, ADR 0054).
