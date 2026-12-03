# fabrikant Helm chart

Deploys the fabrikant server (HTTP API, web UI, scheduler and in-process runs) as one pod with a persistent volume, and optionally the
[Kubernetes runner](#runner).

> **Warning: without `runner.enabled`, runs execute inside the server pod, without the Docker sandbox** (ADR 0054). Agent and shell
> steps then share the pod's filesystem and user with the server, so they can reach the user store, the database, the
> secret key and the credentials you give the pod, and their network access is not restricted. Only run specs,
> repositories and issue content you trust. Do not set `FABRIKANT_SANDBOX`: there is no Docker.

## What you get

- One replica with the `Recreate` strategy: fabrikant is a single process per installation. An upgrade or restart
  ends running runs (they are marked as failed) and all login sessions.
- A volume mounted at `/data`, which is both `FABRIKANT_HOME` and `HOME`: users, run store, keys, specs,
  registered repositories, worktrees, and the git/CLI configuration.
- A PostgreSQL database for the run store, see [Database](#database).
- A pod that passes the `restricted` Pod Security Standard: uid/gid 10001, read-only root filesystem (writable:
  `/data` and `/tmp`), no capabilities, `RuntimeDefault` seccomp, no service account token.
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

## Values

| Value | Default | Meaning |
|---|---|---|
| `image.repository` / `tag` / `digest` | GHCR / appVersion / none | Image; a digest wins over the tag |
| `image.pullPolicy`, `imagePullSecrets` | `IfNotPresent`, none | How the image is pulled |
| `auth.mode` | `local` | `local`, or `oidc` (needs an image with the `oidc` extra and the `FABRIKANT_OIDC_*` variables) |
| `auth.cookieSecure` | `true` | `Secure` flag of the session cookie |
| `existingSecret` | none | Secret whose keys become environment variables |
| `env` | `{}` | Further environment variables; values are strings (`--set-string`) |
| `containerPort` | `8321` | Port inside the pod |
| `service.type` / `port` / `annotations` | `ClusterIP` / `8321` / none | Service |
| `ingress.enabled` / `className` / `host` / `annotations` | off | Ingress; `host` is required when enabled |
| `ingress.tls.enabled` / `secretName` | off / none | `tls` section; without a secret, the controller's default certificate |
| `persistence.size` / `storageClass` / `accessMode` | `10Gi` / cluster default / `ReadWriteOnce` | The data volume |
| `persistence.existingClaim` | none | Use an existing claim |
| `persistence.keep` | `true` | Keep the claim on `helm uninstall` |
| `persistence.mountPath` | `/data` | `FABRIKANT_HOME` and `HOME` |
| `tmp.sizeLimit` | `1Gi` | Size of `/tmp` |
| `resources` | 100m / 256Mi, limit 2Gi | Includes whatever your runs need |
| `runAsUser` / `runAsGroup` | `10001` | Must match the image |
| `podAnnotations`, `podLabels`, `nodeSelector`, `tolerations`, `affinity`, `terminationGracePeriodSeconds` | | Scheduling and metadata |

Every value with type, default and description: [Helm values](../../../docs/helm-values.md) (generated).

Readiness and liveness use `/api/health`, which needs no login. Do not put the ingress host into
`FABRIKANT_WEBHOOK_ORIGIN`: that host would then serve the webhook and alert routes only.

## Projects and loops

The image contains Python, `git`, `gh`, `bash` and CA certificates. It does **not** contain agent CLIs (`claude`,
`opencode`, `codex`, `copilot`), Node.js, `uv`, `make`, `ssh` or a PostgreSQL driver. Images built from the
repository's `Dockerfile` contain the extras `k8s` (Kubernetes runner) and `postgres` (run store database); older
images lack the PostgreSQL driver and need `image.*` set to such a build. Shell-only loops run as is.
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

## Runner

With `runner.enabled=true` every run is a Kubernetes Job and agents and `sandboxed: true` steps run in pods of their
own ([how it works and what it cannot do yet](../../../docs/kubernetes.md), ADR 0073). It is experimental.

Requirements:

- Tested with k3s 1.37 only; Kubernetes 1.27 or newer is expected to work (not verified).
- A network plugin that **enforces** NetworkPolicies, including egress and `ipBlock`. Without it, run pods fail their
  isolation check and no run starts.
- A namespace for the runner (recommended: not the release namespace), labelled
  `pod-security.kubernetes.io/enforce=restricted`.
- A sandbox image with `sh`, `git`, coreutils, `tar` and the agent CLIs ([`deploy/agent-sandbox/`](../../agent-sandbox/Dockerfile)),
  and a server/run image with the `k8s` extra (the repository's `Dockerfile`) in a registry the cluster can pull from.
  Pin both by digest.

```bash
kubectl create namespace fabrikant-runs
kubectl label namespace fabrikant-runs pod-security.kubernetes.io/enforce=restricted
kubectl -n fabrikant-runs create secret generic fabrikant-run-env --from-env-file=<your-env-file>
helm upgrade --install fabrikant deploy/helm/fabrikant -n fabrikant --wait \
  --set runner.enabled=true --set runner.namespace=fabrikant-runs --set runner.existingSecret=fabrikant-run-env \
  --set runner.sandboxImage.repository=<registry>/agent-sandbox --set runner.sandboxImage.digest=sha256:<digest>
```

Then prove that blocked traffic really is blocked (repeat after every install or network change):

```bash
helm -n fabrikant test fabrikant
kubectl -n fabrikant-runs logs fabrikant-netcheck
```

| Value | Default | Meaning |
|---|---|---|
| `server.enabled` | `true` | `false`: runner objects only, for a server outside the cluster |
| `runner.namespace` | release namespace | Namespace of run, sandbox and proxy pods (must exist) |
| `runner.image` / `sandboxImage` | `image` / required | Images of run and sandbox pods |
| `runner.existingSecret`, `runner.env` | none | Environment of the run pods |
| `runner.workers` | `4` | Concurrent trigger runs of the server |
| `runner.resources`, `dataSizeLimit` | see `values.yaml` | Requests, limits and volume sizes |
| `runner.startupTimeoutSeconds` / `runTimeoutSeconds` / `resultRetentionSeconds` | 300 / 3600 / 3600 | Time to start, to run, and to be fetched |
| `runner.runtimeClassName`, `nodeSelector`, `tolerations` | none | Placement, e.g. a sandboxing runtime |
| `runner.serviceAccount.annotations`, `launcher.serviceAccount.annotations` | none | E.g. workload identity |
| `runner.egressProxy.allowlist` / `image` / `port` / `resources` | none / pinned tinyproxy | Egress proxy |
| `runner.networkPolicy.enabled` | `true` | Policies and the pods' isolation check |
| `runner.networkPolicy.blockedCidrs`, `dns`, `proxyExtraEgress`, `runExtraEgress` | private ranges, kube-dns, none | Adjust to your cluster |

### Server outside the cluster

Install with `--set server.enabled=false` and the same `runner.*` values. Then, on the machine of the server
(`pip install 'fabrikant[k8s]'`):

```bash
kubectl -n fabrikant get configmap fabrikant-runner -o jsonpath='{.data.runner\.json}' > runner.json
kubectl -n fabrikant create token fabrikant-launcher   # put it into a kubeconfig of its own
FABRIKANT_LAUNCHER=k8s FABRIKANT_K8S_CONFIG=$PWD/runner.json KUBECONFIG=<that kubeconfig> fabrikant serve
```

The account may only manage Jobs and pods in the runner namespace. Its token expires: issue it for a suitable
`--duration` and renew it.

## Data

`helm uninstall` keeps the claim (`persistence.keep`); delete it with `kubectl delete pvc` to discard the data. For a
consistent backup of the run store, stop the server first (`kubectl scale deploy/fabrikant --replicas=0`) and
snapshot the volume.

## Database

By default the chart runs **one PostgreSQL instance** from the official image (`postgresql.enabled: true`). Its
password is generated on install and stored in the Secret `<release>-postgresql` (keys `password` and `url`); upgrades
read it back, and the Secret and the volume `data-<release>-postgresql-0` survive `helm uninstall`, so a reinstall
under the same release name finds its data. Delete both yourself to drop the database. There is **no high
availability and no automated backup**: back it up with `pg_dump` (`kubectl exec <release>-postgresql-0 -- pg_dump
-U fabrikant fabrikant`). Runner pods cannot reach it: the runner namespace allows them nothing but the egress proxy.

With `postgresql.enabled: false` the server uses an **external PostgreSQL** (self-hosted or managed; databases that
are only wire-compatible are not supported): put its SQLAlchemy URL
(`postgresql+psycopg://host:5432/fabrikant`, with user and password in the URL) into a Secret and set
`database.existingSecret`. The server always verifies the certificate and the host name (`PGSSLMODE=verify-full`),
against `database.tls.caSecret` or the system's CAs. Do not weaken it with `sslmode` in the URL.

The chart does not move run records of an installation that used SQLite on the volume before (#85); state files
under `/data/state` stay on the volume until #86.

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
