# fabrikant Helm chart

Deploys the fabrikant server (HTTP API, web UI, scheduler) as one pod with a persistent volume.

> **Warning: without the Kubernetes sandbox runtime, runs execute inside the server pod** (ADR 0054). Agent and shell
> steps then share the pod's filesystem and user with the server, so they can reach the user store, the database, the
> secret key and the credentials you give the pod, and their network access is not restricted. Only run specs,
> repositories and issue content you trust. Do not set `FABRIKANT_SANDBOX` yourself: there is no Docker. With
> `sandbox.kubernetes.enabled` (below), agents and `sandboxed: true` shell steps run in isolated pods; other shell
> steps and checks still run in the server pod (stage 1 of the Kubernetes execution ADR (0075)).

## Memory budget and concurrent runs

The default server container has a **2 Gi memory limit** (`resources.limits.memory`, request 256 Mi). Budget
it for **at most 3 concurrent runs** (the advised concurrency): heavy `develop`/reply runs with agent steps
dominate the server process's memory (run logs, session-log events, orchestration; without the Kubernetes
sandbox runtime, agent and shell steps execute inside this pod too). Shell-only scans are lighter but not
free — each concurrent run still adds its worker, run log and events to the same process.

Observed failure (#788): 7 concurrent runs (3 heavy develop/reply runs + 4 shell-only report scans started
seconds earlier) exceeded the 2 Gi limit; the container was OOMKilled (exit 137) within ~15 s and every
in-flight run was reaped as `error`/`interrupted` on restart. Keep concurrent runs at or below 3 on the 2 Gi
profile.

The chart sets no concurrency cap of its own: `env` leaves `FABRIKANT_WORKERS` at its default 4 (trigger
worker pool) and `FABRIKANT_SYSTEM_WORKERS` at its default 2 (a separate system-lane pool), and `max_parallel`
(default 3) is per project (a loop's `max_parallel` can only lower it). A system-lane deployment or several
projects can therefore exceed 3 concurrent runs. To hold at most 3 concurrent runs on the 2 Gi profile, cap
the controls together so their total stays within 3 across all projects and lanes — e.g.
`env: {FABRIKANT_WORKERS: "2", FABRIKANT_SYSTEM_WORKERS: "1"}` for the two trigger lanes and a project
`max_parallel` (which manual/API/chat runs and approved resumes also occupy) that keeps the sum over all
projects within 3. For more, raise `resources.limits.memory` (and the request) or move execution to the
Kubernetes sandbox runtime with the dispatcher (see above), so agents run in their own pods.

Interrupted runs keep their last completed step in the run record's error; the re-feed workflow is in
[docs/runs.md](../../../docs/runs.md#interrupted-runs-and-re-feeding).

## What you get

- One replica with the `Recreate` strategy: fabrikant is a single process per installation. An upgrade or restart
  ends running runs (they are marked as failed) and all login sessions.
- A volume mounted at `/data`, which is both `FABRIKANT_HOME` and `HOME`: users, keys, specs, registered
  repositories, worktrees, and the git/CLI configuration.
- Packaged helper scripts from the running image (`fabrikant/scripts/`): `scripts/...` references that name a
  shipped helper use the image's copy, so `helm upgrade` updates them; deployment-owned spec-directory scripts
  with other names stay authoritative, and stale same-named copies get a drift warning in `fabrikant validate`
  ([packaged helper scripts](../../../docs/operations.md#packaged-helper-scripts-adr-0107)).
- A PostgreSQL database for the run store (Kubernetes execution ADR (0075), decision 10), see
  [Database](#database).
- A pod that passes the `restricted` Pod Security Standard: uid/gid 10001, read-only root filesystem (writable:
  `/data` and `/tmp`), no capabilities, `RuntimeDefault` seccomp, no service account token (unless the Kubernetes
  sandbox runtime is on).
- Kubernetes 1.30 or later.
- Login required (`FABRIKANT_AUTH=local`) and a `Secure` session cookie. Serve it through TLS; browsers drop that
  cookie on plain HTTP (except on `localhost`).

## Install

The default image is `ghcr.io/didaskomathetes/fabrikant:<appVersion>`; set `image.repository`, `image.tag` or
`image.digest` for your own build of the repository's `Dockerfile`.

```bash
kubectl create namespace fabrikant
kubectl label namespace fabrikant pod-security.kubernetes.io/enforce=restricted
helm upgrade --install fabrikant deploy/helm/fabrikant -n fabrikant --wait \
  --set ingress.enabled=true --set ingress.host=fabrikant.example.com \
  --set ingress.tls.enabled=true --set ingress.tls.secretName=fabrikant-tls
```

Without an ingress: `kubectl -n fabrikant port-forward svc/fabrikant 8321:8321`, then <http://localhost:8321/>.
The object names are `fabrikant` for a release called `fabrikant`, otherwise `<release>-fabrikant`.

### First admin user

No password is part of the chart. Create the user in the running pod; the password (at least 8 characters) is read
from stdin:

```bash
(umask 077 && openssl rand -base64 24 > admin-password)
kubectl -n fabrikant exec -i deploy/fabrikant -- fabrikant user add admin admin --password-stdin < admin-password
```

Change it later with `fabrikant user passwd admin --password-stdin` ([auth](../../../docs/auth.md)).

### Secrets

Create a Secret yourself and name it in `existingSecret`; every key becomes an environment variable of the server,
for example `FABRIKANT_TOKEN` (API token with admin rights), `FABRIKANT_SECRET_KEY`, `GITHUB_TOKEN` or the API key of
an agent backend ([variables](../../../docs/configuration.md#environment-variables)).

```bash
kubectl -n fabrikant create secret generic fabrikant-env --from-env-file=<your-env-file>
helm upgrade fabrikant deploy/helm/fabrikant -n fabrikant --reuse-values --set existingSecret=fabrikant-env
```

After changing the Secret, restart the pod: `kubectl -n fabrikant rollout restart deploy/fabrikant`.

### GitHub App keys and token files

GitHub Apps (ADR 0010) read `<NAME>_APP_ID`, `<NAME>_APP_KEY_FILE` (path to the PEM private key) and
`<NAME>_INSTALLATION_ID` from the server environment; a project's `github_env_file` is the path to a mounted
`KEY=VALUE` token file. Put the non-secret values in `existingSecret` and mount the files with `extraVolumes` and
`extraVolumeMounts`:

```bash
kubectl -n fabrikant create secret generic fabrikant-github-app \
  --from-file=app.pem=my-app.private-key.pem
```

```yaml
# values.yaml: BUILDER_APP_ID, BUILDER_INSTALLATION_ID and
# BUILDER_APP_KEY_FILE=/etc/fabrikant/github-app/app.pem come from `existingSecret`.
existingSecret: fabrikant-env
extraVolumes:
  - name: github-app
    secret:
      secretName: fabrikant-github-app
      items:
        - {key: app.pem, path: app.pem}
extraVolumeMounts:
  - name: github-app
    mountPath: /etc/fabrikant/github-app
    readOnly: true
```

The same `extraVolumes` and `extraVolumeMounts` are mounted into the dispatcher pod and passed to the run Job
pods (`FABRIKANT_K8S_RUN_JOB_EXTRA_VOLUMES` / `FABRIKANT_K8S_RUN_JOB_EXTRA_VOLUME_MOUNTS`), so host steps in a
dispatcher deployment can mint tokens with the same key files. Run Job pods do not inherit `existingSecret` as
environment variables: put the identity's environment keys (`<NAME>_APP_ID`, `<NAME>_APP_KEY_FILE`,
`<NAME>_INSTALLATION_ID` and the same for `push_identity`/`ci_identity`) into `dispatcher.runJobSecretKeys` so
they reach the run Job pods, while the key file itself comes from the mounted volume.

GitHub App installation tokens expire after an hour. Both the builder and reviewer apps need the scheduled
`token-refresh` loop (or `scripts/gh-token-refresh.py` from cron, with `--role reviewer` for the reviewer app),
which rewrites the token file and its `<KEY>_EXPIRES_AT` entries; the token file must therefore be writable and
shared by the server, dispatcher and run Job pods: keep it on the data volume (e.g.
`/data/.config/fabrikant/fabrikant.env`). Do not use an `emptyDir`: each pod gets its own. A token file
mounted from a Secret suits only long-lived tokens such as a PAT. Mount a project's `github_env_file` from a
Secret the same way only for such long-lived tokens, and point the spec at the mounted path.

The pod runs as uid 10001: make sure the mounted files are readable by that user (a Secret volume defaults to
mode `0644`). Do not put a Helm 4 post-renderer in front of the Deployment for this: `helm upgrade` without it
would silently drop the mount.

## Upgrading from 0.3.x (0.4.0)

0.4.0 adds the top-level `dispatcher` values section (off by default). Helm's
`--reuse-values` keeps only the release's stored values and ignores the new chart's defaults, so that
section is missing after upgrading from 0.3.x; the templates treat a missing section as off, but the
values defaults are absent too. Across chart versions, prefer
[`--reset-then-reuse-values`](https://helm.sh/docs/helm/helm_upgrade/#options) (Helm 3.14+), which merges
the stored values over the new chart's defaults, over `--reuse-values`:

```bash
helm upgrade fabrikant deploy/helm/fabrikant -n fabrikant --reset-then-reuse-values
```

## Values

Every value with type, default and description: [Helm values](../../../docs/helm-values.md) (generated).

Readiness and liveness use `/api/health`, which needs no login. Do not put the ingress host into
`FABRIKANT_WEBHOOK_ORIGIN`: that host would then serve the webhook and alert routes only.

## Projects and loops

The image contains Python, `git`, `gh`, `bash` and CA certificates. It does **not** contain agent CLIs (`claude`,
`opencode`, `codex`, `copilot`), Node.js, `uv`, `make` or `ssh`. Images built with the stage 1 changes of the
Kubernetes execution ADR (0075) contain the extras `k8s` and `postgres`; older images lack the PostgreSQL driver and
need `image.*` set to such a build. Shell-only loops run as is.
For anything else, build your own image on top and set `image.repository`:

```dockerfile
FROM ghcr.io/didaskomathetes/fabrikant:<version>
USER root
RUN apt-get update && apt-get install -y --no-install-recommends make && rm -rf /var/lib/apt/lists/*
USER 10001
```

A project is a repository inside the volume with a `.fabrikant/fabrikant.yaml`. Loops with a `repo:` section fetch
from the remote `origin`. For GitHub over HTTPS, put `GITHUB_TOKEN` into the Secret, then once:

```bash
kubectl -n fabrikant exec -it deploy/fabrikant -- bash
gh auth setup-git                                   # git uses the token through gh
git config --global user.name "fabrikant"           # loops that commit need an identity
git config --global user.email "fabrikant@example.com"
git clone https://github.com/<owner>/<repo> /data/repos/<repo>
fabrikant project add /data/repos/<repo>
```

## Data

`helm uninstall` keeps the claim (`persistence.keep`); delete it with `kubectl delete pvc` to discard the data.

## Database

By default the chart runs **one PostgreSQL instance** from the official image (`postgresql.enabled: true`). Its
password is generated on install and stored in the Secret `<release>-postgresql` (keys `password` and `url`); upgrades
read it back, and the Secret and the volume `data-<release>-postgresql-0` survive `helm uninstall`, so a reinstall
under the same release name finds its data. Delete both yourself to drop the database. There is **no high
availability and no automated backup**: back it up with `pg_dump` (`kubectl exec <release>-postgresql-0 -- pg_dump
-U fabrikant fabrikant`). Execution pods cannot reach it: the step namespace allows them nothing but the egress proxy.

With `postgresql.enabled: false` the server uses an **external PostgreSQL** (self-hosted or managed; databases that
are only wire-compatible are not supported): put its SQLAlchemy URL
(`postgresql+psycopg://host:5432/fabrikant`, with user and password in the URL) into a Secret and set `database.existingSecret`. The server
always verifies the certificate and the host name (`PGSSLMODE=verify-full`), against `database.tls.caSecret` or the
system's CAs. Do not weaken it with `sslmode` in the URL.

The chart does not move run records of an installation that used SQLite on the volume before (#85); state files
under `/data/state` stay on the volume until #86.

## NetworkPolicy for the server

The server pod runs the scheduler, the API and every **unsandboxed** shell step and check. With
`networkPolicy.enabled: true` the chart renders a `NetworkPolicy` for the server pod only (the dispatcher keeps its
own ingress-deny policy and step pods are isolated by `deploy/helm/fabrikant-steps`):

- **Ingress** on `containerPort` only from pods in the release namespace and, when `vpcCidr` is set, from the VPC.
- **Egress** to pods in the release namespace (the database), cluster DNS (`networkPolicy.dns`), the VPC and the
  Kubernetes API server addresses on `allowedPorts` (default `443`), `extraAllowedCidrs` on `allowedPorts`, and
  `0.0.0.0/0` on `allowedPorts` except `blockedCidrs` (RFC 1918, link-local / cloud metadata `169.254.0.0/16`,
  CGNAT and other special-purpose ranges). That blocks the instance metadata service and private networks unless
  you explicitly allow a CIDR.

### Kubernetes API and the pre-DNAT ClusterIP pitfall

`networkPolicy.apiServerAddresses` lists the control-plane addresses (the API server's ENIs or their VPC prefix,
e.g. `10.0.0.0/16`) and, on AWS VPC CNI with `enableNetworkPolicy`, the **`kubernetes` Service ClusterIP**
(e.g. `172.20.0.1/32`). VPC CNI's eBPF policy agent matches egress rules against the **pre-DNAT** destination:
allowing only the API server's ENIs is not enough, because the server connects to the `kubernetes` Service
ClusterIP and the rule is evaluated before kube-proxy translates it. Without the ClusterIP rule startup hangs
(#565, with empty logs and a restarting pod).

When `apiServerAddresses` is empty, the chart tries to discover both values from the cluster at install/upgrade
time via Helm's `lookup` (the `kubernetes` Service's `clusterIP` in the `default` namespace and its Endpoints
addresses). `helm template` and `--dry-run` have no cluster access, so set `apiServerAddresses` explicitly there
and whenever the API endpoint is not visible to Helm. A typical EKS setup:

```yaml
networkPolicy:
  enabled: true
  vpcCidr: 10.0.0.0/16                  # the VPC; allows the API server ENIs and VPC ingress
  apiServerAddresses:
    - 172.20.0.1/32                     # kubernetes Service ClusterIP (pre-DNAT guard)
  extraAllowedCidrs: []
  allowedPorts: [443]
```

`helm upgrade` re-renders the policy; re-run it (or pass the ClusterIP explicitly) if the cluster's Service
ClusterIP changes. The policy needs a network plugin that enforces NetworkPolicies (e.g. VPC CNI with
`enableNetworkPolicy=true`, Calico or Cilium). With `chatMcp.enabled` its separate additive NetworkPolicy still
admits the chat proxy on the chat MCP port.

## Kubernetes sandbox runtime

With `sandbox.kubernetes.enabled` the server creates one pod per agent session and per `sandboxed: true` shell step in
a separate **step namespace** (stage 1 of the Kubernetes execution ADR (0075)): restricted Pod Security
Standard, no ServiceAccount token, the workspace through the checked git exchange, credentials only in a memory-backed
volume, network only through the egress proxy, and an isolation gate that fails the pod before any untrusted code runs
if the NetworkPolicies are not in force. Prepare the step namespace with the chart `deploy/helm/fabrikant-steps` and
bind the account that creates the pods there — this server, or, with `dispatcher.enabled`, the run Job's
ServiceAccount (the notes print the values):

```bash
kubectl create namespace fabrikant-steps
kubectl label namespace fabrikant-steps pod-security.kubernetes.io/enforce=restricted
helm install steps deploy/helm/fabrikant-steps -n fabrikant-steps \
  --set 'executor.serviceAccounts[0].name=fabrikant' --set 'executor.serviceAccounts[0].namespace=fabrikant'
helm upgrade fabrikant deploy/helm/fabrikant -n fabrikant --reuse-values \
  --set sandbox.kubernetes.enabled=true --set sandbox.kubernetes.namespace=fabrikant-steps \
  --set sandbox.kubernetes.image=<agent sandbox image>@sha256:<digest>
```

The server's account may then create, watch, exec into and delete pods in the step namespace, nothing else. Needs a
network plugin that enforces NetworkPolicies and an image with the `k8s` extra.

**Chat CLI providers** (ADR 0078 "Chat copilot", [chat](../../../docs/chat.md#cli-providers-and-the-sandbox)) run in
chat pods with a profile of their own. `chatMcp.enabled` opens the chat MCP listener (a port, the Service
`<release>-chat-mcp`, a NetworkPolicy that admits the port only from the step namespace's chat proxy; it needs
`auth.mode` local or oidc) and points the server at the chat proxy; enable the matching profile in the step chart:

```bash
helm upgrade steps deploy/helm/fabrikant-steps -n fabrikant-steps --reuse-values \
  --set chat.enabled=true --set chat.mcpUrl=http://fabrikant-chat-mcp.fabrikant.svc:8766
helm upgrade fabrikant deploy/helm/fabrikant -n fabrikant --reuse-values --set chatMcp.enabled=true
helm test steps -n fabrikant-steps   # both profiles: the step pods' and the chat pods' isolation
```

**TLS for the chat listener.** Without it the chat token crosses the pod network in clear text. Put a certificate for
`<release>-chat-mcp.<namespace>.svc` into a Secret with the keys `tls.crt`, `tls.key` and `ca.crt`; a cert-manager
`Certificate` of a private CA issuer writes exactly that. Then set it in both charts:

```bash
kubectl -n fabrikant get secret chat-mcp-tls -o jsonpath='{.data.ca\.crt}' | base64 -d > chat-mcp-ca.crt   # public
helm upgrade steps deploy/helm/fabrikant-steps -n fabrikant-steps --reuse-values \
  --set chat.mcpUrl=https://fabrikant-chat-mcp.fabrikant.svc:8766 --set-file chat.mcpCa=chat-mcp-ca.crt
helm upgrade fabrikant deploy/helm/fabrikant -n fabrikant --reuse-values --set chatMcp.tls.secretName=chat-mcp-tls
```

The chat pods verify the certificate and the host name; the chat proxy only forwards the tunnel. A renewed certificate
is picked up without a restart. A new CA needs a restart of the server and the new `chat.mcpCa`.

Connections created in the web UI (ADR 0052) live in the server's state database; a step pod/worker without that
database does not see them. Configure a complete env provider instead (`FABRIKANT_LLM_PROVIDERS`,
`FABRIKANT_LLM_<NAME>_URL`, `FABRIKANT_LLM_<NAME>_MODEL`): an `llm` step selects it with `provider: <env-provider>`
(optionally `model: <model>`); a sandboxed `opencode` agent step references `<env-provider>/<model>`. Other agent
steps can use `FABRIKANT_AGENT_*` (`connection: env`). Stage 3 will resolve connections in the run orchestrator,
which has the database, and hand only the values a step needs to the execution explicitly; execution pods still get
no database access (ADR 0075).

## Dispatcher (enqueue-only server)

With `dispatcher.enabled` the chart deploys the standalone dispatcher (`fabrikant dispatch`, ADR 0102): a
Deployment of its own that claims queued run records from the store and starts them. The server then only
enqueues runs (`FABRIKANT_EXECUTION=dispatcher`) and mounts no Kubernetes API token. The Kubernetes sandbox
runtime settings (`sandbox.kubernetes.*`) go to the dispatcher instead, so the runs it executes stay
sandboxed. The dispatcher has its own ServiceAccount (`dispatcher.serviceAccount.*`), **no Service and no
container ports**, and a NetworkPolicy that denies all ingress — nothing connects to it. Its RBAC (#653) is a
namespace Role in the run namespace — create, get, watch and delete the run Jobs, read pods, nothing else:
no ClusterRole and no Secrets (the run Job pods carry the database URL as a pod `secretKeyRef`). With the
Kubernetes sandbox runtime the dispatcher starts the runs as run Jobs (`FABRIKANT_LAUNCHER=k8s-job`): the run
Jobs are created in the release namespace (where the Role lives) and run the chart's own image — override it
with `env.FABRIKANT_K8S_RUN_JOB_IMAGE` if you keep the orchestrator elsewhere, and name the pull Secrets of
a private registry with `env.FABRIKANT_K8S_RUN_JOB_IMAGE_PULL_SECRETS` (the run Job pods do not inherit the
chart's `imagePullSecrets`). Their pods run under their own
ServiceAccount (`dispatcher.runJobServiceAccount.*`), mount the chart's data volume at
`persistence.mountPath` as their `FABRIKANT_HOME`, and create the execution pods in the step namespace —
bind them there with the fabrikant-steps chart's `executor.serviceAccounts`. With an external database they
verify its certificate like the dispatcher does (the CA Secret is mounted into the run Job pods as well).

The data volume is ReadWriteOnce, so the server, dispatcher and run Job pods must land on one node. The chart
makes that happen: the dispatcher has a required pod affinity to the server pod (the chart sets
`FABRIKANT_K8S_RUN_JOB_AFFINITY` to the server's pod labels, so every run Job pod also requires the server's
node), and the server has preferred pod affinities to the release's running run Job pods (labelled
`fabrikant.dev/component: run-orchestrator` and `fabrikant.dev/installation: <sandbox.kubernetes.installation>`)
and to the dispatcher pod, so a restarted server (`Recreate`, node drain) returns to the node where they still
hold the claim instead of hanging in Multi-Attach. On multi-node clusters the run Jobs therefore share the
server's node, while the execution pods in the step namespace still spread across nodes. A user-set `affinity`
value is kept: the chart appends its terms to the user's terms. Fallbacks are a one-node cluster, or
ReadWriteMany storage at the operator's own choice (not supported by the chart).

Multi-node check: on a kind cluster with two workers, deploy the chart with `dispatcher.enabled` and the
Kubernetes sandbox runtime, start a run, and compare the `nodeName` of the server, dispatcher and run Job pods
(`kubectl get pods -o wide -l fabrikant.dev/component=run-orchestrator` for the run Job): the server, dispatcher
and run Job must be on one node, while the execution pod in the step namespace may be on either worker.

The run Job pods resolve the runs' LLM connections from the store, and the connection secrets are
Fernet-encrypted with `FABRIKANT_SECRET_KEY` — without that key the runs cannot decrypt them. Host steps
(merge, push) likewise resolve the GitHub tokens from the env file `FABRIKANT_ENV_FILE` names, and the
reviewer identity comes from `FABRIKANT_REVIEWER_LOGIN`. The chart names `existingSecret` to the dispatcher, which forwards the variables named by
`FABRIKANT_AGENT_ENV_EXTRA` (and the list itself) to the run Job pods as `secretKeyRef`s automatically.
List further fixed keys of `existingSecret` the run Job pods
should also carry in `dispatcher.runJobSecretKeys` (e.g. `["FABRIKANT_SECRET_KEY", "FABRIKANT_ENV_FILE",
"FABRIKANT_REVIEWER_LOGIN"]`); each becomes a pod `secretKeyRef` under its own name, never a Secret value or
an RBAC Secret rule. On GitLab, name the general `FABRIKANT_GITLAB_TOKEN` and both role tokens
`FABRIKANT_GITLAB_BUILDER_TOKEN` and `FABRIKANT_GITLAB_REVIEWER_TOKEN` as needed: the run Job pods do not
inherit the server's environment, so with only `FABRIKANT_GITLAB_TOKEN` listed both roles silently fall back to
it (while `fabrikant validate` on the server sees both role tokens and does not warn). For a self-hosted GitLab, set
`gitlab_host` or `gitlab_base_url` in the spec: `FABRIKANT_GITLAB_HOST` does not reach the run Job pods unless
listed here too, and without a host in the spec they use gitlab.com and send the token there. Do not route these keys
through `FABRIKANT_AGENT_ENV_EXTRA`: role tokens are cleared, but on a GitHub project the general
`FABRIKANT_GITLAB_TOKEN` still reaches `agent` steps through that list: every one on the host, and in the sandbox
those with `github_identity`. The default is empty, so the run Job pods carry only the database URL. The keys must be valid env names
and `FABRIKANT_DB_URL` is reserved for the database reference (the schema rejects both).

Commits that host steps make (`ship`, review and gate fix rounds) use the identity in `GIT_AUTHOR_NAME`,
`GIT_AUTHOR_EMAIL`, `GIT_COMMITTER_NAME` and `GIT_COMMITTER_EMAIL` if the run Job pods carry them (add the keys
to `existingSecret` and `dispatcher.runJobSecretKeys`), else the checkout's `user.name` / `user.email`, else
fabrikant's own local identity (`fabrikant <fabrikant@localhost>`).

Trust note: the run Job pods are the runs' own orchestrators. Listing `FABRIKANT_SECRET_KEY` lets them
decrypt every connection secret in the store — the same master key the dispatcher and server carry, and
what the agent steps need to resolve their run's connection. A deployment that cannot give the runs the
master key cannot run agent steps in dispatcher mode. The listed keys must exist in `existingSecret` —
Helm cannot check the Secret's contents, and a missing key leaves the run Job pod in
`CreateContainerConfigError`.

## Local k3d cluster

[`values-k3d.yaml`](values-k3d.yaml) assumes a cluster with the registry `k3d-fabrikant-registry.localhost:5111`
(published on `localhost:5111`), Traefik with a default TLS certificate for `fabrikant.localhost`, and the context
`k3d-fabrikant`. From the repository root, after creating the namespace as above:

```bash
docker build -t localhost:5111/fabrikant:dev . && docker push localhost:5111/fabrikant:dev
helm --kube-context k3d-fabrikant upgrade --install fabrikant deploy/helm/fabrikant -n fabrikant \
  -f deploy/helm/fabrikant/values-k3d.yaml --wait
```

A new push under the same tag changes nothing in the release; restart the pod with
`kubectl --context k3d-fabrikant -n fabrikant rollout restart deploy/fabrikant`.

### Run Job end-to-end scenario

The CI `kubernetes` job's run Job scenarios (`tests/test_k8s_run_job_cluster.py`) can also be run locally on a
k3d cluster from this section. The server and dispatcher run in the release namespace, the dispatcher starts
each run as a run Job there, and the execution pods stay in the step namespace. Build and push both the
fabrikant image and the stand-in sandbox image:

```bash
registry=k3d-fabrikant-registry.localhost:5111
docker build -t localhost:5111/fabrikant:dev .
docker build -t localhost:5111/fabrikant-sandbox-stub:dev tests/sandbox_stub
docker push localhost:5111/fabrikant:dev && docker push localhost:5111/fabrikant-sandbox-stub:dev
for ns in fabrikant-test fabrikant-test-open fabrikant; do
  kubectl --context k3d-fabrikant create namespace "$ns"
  kubectl --context k3d-fabrikant label namespace "$ns" pod-security.kubernetes.io/enforce=restricted
done
helm --kube-context k3d-fabrikant install steps deploy/helm/fabrikant-steps -n fabrikant-test --wait \
  --set installation=test --set "image.repository=$registry/fabrikant" --set image.tag=dev \
  --set 'executor.serviceAccounts[0].name=fabrikant-run-job' \
  --set 'executor.serviceAccounts[0].namespace=fabrikant'
helm --kube-context k3d-fabrikant test steps -n fabrikant-test --logs
kubectl --context k3d-fabrikant -n fabrikant create secret generic fabrikant-e2e-env \
  --from-literal=FABRIKANT_TOKEN=e2e-token
helm --kube-context k3d-fabrikant upgrade --install fabrikant deploy/helm/fabrikant -n fabrikant --wait \
  --set "image.repository=$registry/fabrikant" --set image.tag=dev \
  --set existingSecret=fabrikant-e2e-env --set dispatcher.enabled=true \
  --set sandbox.kubernetes.enabled=true --set sandbox.kubernetes.namespace=fabrikant-test \
  --set sandbox.kubernetes.installation=test \
  --set sandbox.kubernetes.image="$registry/fabrikant-sandbox-stub:dev" \
  --set sandbox.kubernetes.gateImage="$registry/fabrikant:dev" \
  --set service.type=NodePort --set service.nodePort=30821
# The tests reach the server on a node port mapped to the host (not through kubectl port-forward, which a
# server Pod restart cuts). Map it when creating the cluster (k3d cluster create ... -p
# "127.0.0.1:30821:30821@loadbalancer"), or add it to an existing one. `cluster edit` is experimental in k3d and
# untested here; check with curl http://127.0.0.1:30821/api/health before running the tests:
k3d cluster edit fabrikant --port-add "127.0.0.1:30821:30821@loadbalancer"
FABRIKANT_TEST_K8S_NAMESPACE=fabrikant-test FABRIKANT_TEST_K8S_OPEN_NAMESPACE=fabrikant-test-open \
  FABRIKANT_TEST_K8S_IMAGE="$registry/fabrikant-sandbox-stub:dev" \
  FABRIKANT_TEST_K8S_GATE_IMAGE="$registry/fabrikant:dev" \
  FABRIKANT_TEST_K8S_PROXY_URL=http://steps-fabrikant-steps-egress-proxy.fabrikant-test.svc:8888 \
  FABRIKANT_TEST_K8S_CONTEXT=k3d-fabrikant \
  FABRIKANT_TEST_K8S_APP_NAMESPACE=fabrikant FABRIKANT_TEST_K8S_APP_RELEASE=fabrikant \
  FABRIKANT_TEST_K8S_APP_URL=http://127.0.0.1:30821 \
  FABRIKANT_TEST_K8S_APP_TOKEN=e2e-token uv run pytest tests/test_k8s_run_job_cluster.py
```

The tests write projects into the server's data volume and start them through `POST /api/runs`: a gate-free
`develop` run waits for the terminal `pass` run record while observing its run Job in the cluster, deleting a
running run's Job books the record as `interrupted`, canceling a running run books it `canceled` (with the
run Job and its pods removed), and the harness deletes the server Pod mid-run (the dispatcher continues the
run Job and the run ends `pass`; #858). The static approval (`approval: true`) and `human_gate` gate scenarios
pause at the gate and resume in a new run Job after a local operator approves through the API. The
`human_gate` test deploys a temporary fake GitLab Service in the release namespace, writes a test token to
`/data/.config/gitlab/token` and creates its own operator through the server pod's `fabrikant` CLI. Keep the
`FABRIKANT_TEST_K8S_REQUIRED` behaviour in mind: without it a missing cluster or setting skips the tests
instead of failing.
