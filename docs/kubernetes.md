# Kubernetes runner (experimental)

With `FABRIKANT_LAUNCHER=k8s` every run executes as a Kubernetes Job instead of inside the server
([ADR 0073](adr/0073-remote-run-execution-kubernetes.md), status Proposed). Install the cluster side with the
[Helm chart](../deploy/helm/fabrikant/README.md#runner); the server may run in the cluster or outside it.

## How a run executes

1. The server writes the run record (`running`), creates a Job and, once its pod runs, copies in the input: the
   expanded spec reduced to the loop, the files it references (`prompt_file`, `scripts/...` next to the spec) and a git
   bundle of `origin`'s default branch, `repo.branch` (where the run starts) and the branches that `git` (`branch`) and
   `pr` (`base`) steps name.
2. The run pod executes the loop with the ordinary engine. Agents and `sandboxed: true` steps run in a further pod
   each, which the server creates on the run pod's request.
3. While the run executes, the server polls the pod and imports record, log, session log and files. Secrets are masked
   before they leave the pod.
4. After the completion marker the server writes the final record, books retry chain and alerts, and deletes the Job.

All connections go from the server to the Kubernetes API.

**Network.** Run and sandbox pods reach only the egress proxy (domain allowlist as in the Docker sandbox) and use no
DNS. An init container holds each of them until that is actually in force; on a cluster that does not enforce
NetworkPolicies no run starts (`network isolation check failed`).

**Code results.** If the run changed the repository, `runs/<project>/<id>.bundle` holds the commits and uncommitted
changes, and the server repository gets the ref `refs/fabrikant/runs/<id>`:
`git log refs/fabrikant/runs/<id>`. No branch or worktree of that repository is touched. A bundle that would contain a
secret is not delivered (the run log says so). `git: push` and `pr` steps push from the pod to the repository's
`origin` URL; that needs credentials in `runner.existingSecret`, an HTTPS URL and the host on the proxy allowlist. For
`github.com`, git takes `GITHUB_TOKEN` from the secret through `gh`; other hosts get no credential helper.

## Operating

- Cancel: `POST /api/run/<id>/cancel` or `fabrikant runs cancel <id>` (the CLI needs the same launcher settings).
  What the run produced so far is kept; the run ends as `error` and is not retried.
- Server restart: Jobs keep running; at start the server finds them and supervises them again. If the cluster cannot be
  asked at start, no `running` record is touched.
- A run that cannot start (image, quota, scheduling) fails after `startupTimeoutSeconds` with the pod's reason; a run
  pod that dies is `interrupted` and retried according to the spec.
- Settings: the JSON/YAML file in `FABRIKANT_K8S_CONFIG` (keys: the camelCase fields of
  `fabrikant.k8s.settings.RunnerSettings`).
- `fabrikant run`, `replay`, `eval` and `approve` on the command line still execute locally.

## Not supported yet

Refused before dispatch, with a message in the run:

- `state`, `alert_route` and `escalation` steps, relay specs
- named and default agent connections stored on the server
- branch names in `git` and `pr` steps with variables that only exist while the run executes

## Approval gates (ADR 0073 §6)

Supported since the pause/resume chain is implemented (#302): the pod runs the `human_gate` step. When it
classifies the PR as critical, the run parks: the pod delivers a `needs_approval` record together with its
worktree as a git bundle and ends — nothing waits in the cluster. A human approves (UI, `/api/approve`,
`fabrikant approve`), and the server dispatches a resume job whose input carries the parked run's record, log
and worktree bundle; the pod continues the run from the bundle (steps before the gate are not repeated).
Loops with `approval`, `approval_when` or tier-gated approval park the same way.

Limitations of a remote resume: agent steps that a resume would run again start without their session
history (agent state in the input is a follow-up — the `develop` loop's gate sits after all agent steps, so
gate-resume is enough for it); the resumed pod's session-log events are not merged into the original
session (they appear in the run log file only). A run that delivered no worktree bundle (nothing changed,
or the bundle was withheld — it contained something that looks like a secret) resumes from the branch base.

The pod has no other branches: a shell command that refers to a further `origin/<branch>` does not find it.

Other differences from local execution:

- The run starts from the pushed `origin/<branch>`; shared agent state (`.fabrikant-session`) of earlier runs is not
  carried over, and a spec without `repo:` starts in an **empty** directory.
- `github_env_file` and absolute paths of the server's machine do not exist in the pod; credentials come from
  `runner.existingSecret`. Loops that use `gh` or hosting steps are untested on the runner.
- Step plugins and tools a shell step needs must be part of the run image.
- Denied proxy requests are in the proxy pod's log only; they raise no fabrikant alert.

## Security limits

- Shell steps without `sandboxed: true` (and `verify` checks) run in the run pod, next to its credentials. Mark every
  step that executes repository code with `sandboxed: true`.
- Sandboxed agents get the agent environment of ADR 0050, including model API keys; those values pass through the
  server's memory and the exec channel. While a sandboxed command runs, they are also written to the `emptyDir`
  volumes of both pods, which live on the node's disk.
- The server's account can create pods in the runner namespace and exec into them, hence read every Secret there. Give
  the runner its own namespace.
- Allowlisted hosts are a possible way out for data, as in the Docker sandbox (ADR 0051). The allowlist applies to run
  and sandbox pods alike.
- Pods that no NetworkPolicy of the chart selects (anything else in the runner namespace) are not covered by these
  guarantees.
- Kubernetes has no per-pod process limit: configure the kubelet's `podPidsLimit`.
- A run pod that executes hostile code controls its own results (log, record, step status). It cannot change other runs.
