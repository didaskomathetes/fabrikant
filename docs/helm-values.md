# Helm values

Generated from the commented `values.yaml` and the `values.schema.json` of each chart by `scripts/docgen.py` (do not edit the tables; run
`uv run python scripts/docgen.py`). Install and operation: [fabrikant](../deploy/helm/fabrikant/README.md),
[fabrikant-steps](../deploy/helm/fabrikant-steps/README.md). Value constraints are in each chart's
`values.schema.json`, where present.

## fabrikant

<!-- [[[cog gen.helm_values_server() ]]] -->

| Value | Type | Default | Constraints | Description |
|---|---|---|---|---|
| *(root)* | object |  | type `"object"`; $schema `"https://json-schema.org/draft-07/schema#"` | — |
| `image` | object |  | type `"object"` | — |
| `auth` | object |  | type `"object"` | — |
| `postgresql` | object |  | type `"object"` | The run store's database (Kubernetes execution ADR (0075), decision 10). By default the chart deploys one PostgreSQL instance from the official image: a generated password, kept (with the volume) across upgrades and `helm uninstall`. No high availability, no automated backups. Needs an image with the `postgres` extra. |
| `database` | object |  | type `"object"` | With `postgresql.enabled: false`: an external PostgreSQL (self-hosted or managed; only PostgreSQL is supported). |
| `database.tls` | object |  | type `"object"` | — |
| `serviceAccount` | object |  | type `"object"` | The server's ServiceAccount. Its token is mounted only when the Kubernetes sandbox runtime is on. |
| `sandbox` | object |  | type `"object"` | Kubernetes sandbox runtime (stage 1 of the Kubernetes execution ADR (0075)): agents and `sandboxed: true` shell steps run in their own pods in a step namespace prepared with the chart deploy/helm/fabrikant-steps; bind this server's ServiceAccount there with its `executor.serviceAccounts`. Needs an image with the `k8s` extra. Unmarked shell steps still run in this pod. |
| `sandbox.kubernetes` | object |  | type `"object"` | — |
| `image.repository` | string | `"ghcr.io/didaskomathetes/fabrikant"` | type `"string"`; min length `1` | — |
| `image.tag` | string | `""` | type `"string"` | Empty: the chart's appVersion. |
| `image.digest` | string | `""` | type `"string"`; pattern `^(sha256:[a-f0-9]{64})?$` | `sha256:...`; wins over `tag`. |
| `image.pullPolicy` | string | `"IfNotPresent"` | one of `"Always"`, `"IfNotPresent"`, `"Never"` | — |
| `imagePullSecrets` | list | `[]` | — | — |
| `nameOverride` | string | `""` | — | — |
| `fullnameOverride` | string | `""` | — | — |
| `auth.mode` | string | `"local"` | one of `"local"`, `"oidc"` | FABRIKANT_AUTH. The server refuses to listen for other pods without a login mode. `oidc` needs an image with the `oidc` extra and the FABRIKANT_OIDC_* variables. |
| `auth.cookieSecure` | boolean | `true` | type `"boolean"` | FABRIKANT_COOKIE_SECURE=1: the browser sends the session cookie over HTTPS only. |
| `existingSecret` | string | `""` | type `"string"` | Name of a Secret in the release namespace; each key becomes an environment variable of the server (FABRIKANT_TOKEN, FABRIKANT_SECRET_KEY, GITHUB_TOKEN, ...). FABRIKANT_DB_URL comes from `postgresql` or `database` below and wins over a key of the same name here. |
| `postgresql.enabled` | boolean | `true` | type `"boolean"` | The run store's database (Kubernetes execution ADR (0075), decision 10). By default the chart deploys one PostgreSQL instance from the official image: a generated password, kept (with the volume) across upgrades and `helm uninstall`. No high availability, no automated backups. Needs an image with the `postgres` extra. |
| `postgresql.image` | string | `"postgres:17@sha256:2d2b8998d31037bf721cfdf764d76ba74171b4fab3431b7f72c27c56ddbdf9e3"` | type `"string"`; pattern `@sha256:[a-f0-9]{64}$` | Official image, multi-arch index pinned by digest. |
| `postgresql.database` | string | `"fabrikant"` | type `"string"`; pattern `^[a-z_][a-z0-9_]*$` | The run store's database (Kubernetes execution ADR (0075), decision 10). By default the chart deploys one PostgreSQL instance from the official image: a generated password, kept (with the volume) across upgrades and `helm uninstall`. No high availability, no automated backups. Needs an image with the `postgres` extra. |
| `postgresql.user` | string | `"fabrikant"` | type `"string"`; pattern `^[a-z_][a-z0-9_]*$` | The run store's database (Kubernetes execution ADR (0075), decision 10). By default the chart deploys one PostgreSQL instance from the official image: a generated password, kept (with the volume) across upgrades and `helm uninstall`. No high availability, no automated backups. Needs an image with the `postgres` extra. |
| `postgresql.persistence.size` | string | `"10Gi"` | — | The run store's database (Kubernetes execution ADR (0075), decision 10). By default the chart deploys one PostgreSQL instance from the official image: a generated password, kept (with the volume) across upgrades and `helm uninstall`. No high availability, no automated backups. Needs an image with the `postgres` extra. |
| `postgresql.persistence.storageClass` | string | `""` | — | Empty: the cluster's default storage class. |
| `postgresql.waitTimeoutSeconds` | integer | `300` | type `"integer"`; min `1` | The server waits this long (init container) for the database before its pod restarts. |
| `postgresql.runAsUser` | integer | `999` | type `"integer"`; min `1` | uid/gid of the image's `postgres` user. |
| `postgresql.runAsGroup` | integer | `999` | type `"integer"`; min `1` | The run store's database (Kubernetes execution ADR (0075), decision 10). By default the chart deploys one PostgreSQL instance from the official image: a generated password, kept (with the volume) across upgrades and `helm uninstall`. No high availability, no automated backups. Needs an image with the `postgres` extra. |
| `postgresql.resources.requests.cpu` | string | `"100m"` | — | The run store's database (Kubernetes execution ADR (0075), decision 10). By default the chart deploys one PostgreSQL instance from the official image: a generated password, kept (with the volume) across upgrades and `helm uninstall`. No high availability, no automated backups. Needs an image with the `postgres` extra. |
| `postgresql.resources.requests.memory` | string | `"256Mi"` | — | The run store's database (Kubernetes execution ADR (0075), decision 10). By default the chart deploys one PostgreSQL instance from the official image: a generated password, kept (with the volume) across upgrades and `helm uninstall`. No high availability, no automated backups. Needs an image with the `postgres` extra. |
| `postgresql.resources.limits.memory` | string | `"1Gi"` | — | The run store's database (Kubernetes execution ADR (0075), decision 10). By default the chart deploys one PostgreSQL instance from the official image: a generated password, kept (with the volume) across upgrades and `helm uninstall`. No high availability, no automated backups. Needs an image with the `postgres` extra. |
| `database.existingSecret` | string | `""` | type `"string"` | Secret in the release namespace with the SQLAlchemy URL, e.g. postgresql+psycopg://host:5432/fabrikant (user and password in the URL). |
| `database.urlKey` | string | `"url"` | type `"string"`; min length `1` | Key of that Secret that holds the URL. |
| `database.tls.caSecret` | string | `""` | type `"string"` | The server verifies the database's certificate and host name (PGSSLMODE=verify-full). Without a CA Secret the system's trusted CAs apply (managed databases); with one, its key `caKey`. |
| `database.tls.caKey` | string | `"ca.crt"` | type `"string"`; min length `1` | Key of the CA Secret that holds the CA certificate (PEM). |
| `serviceAccount.create` | boolean | `true` | type `"boolean"` | The server's ServiceAccount. Its token is mounted only when the Kubernetes sandbox runtime is on. |
| `serviceAccount.name` | string | `""` | type `"string"` | Empty: the release's full name. |
| `serviceAccount.annotations` | object | `{}` | type `"object"` | The server's ServiceAccount. Its token is mounted only when the Kubernetes sandbox runtime is on. |
| `sandbox.kubernetes.enabled` | boolean | `false` | type `"boolean"` | Kubernetes sandbox runtime (stage 1 of the Kubernetes execution ADR (0075)): agents and `sandboxed: true` shell steps run in their own pods in a step namespace prepared with the chart deploy/helm/fabrikant-steps; bind this server's ServiceAccount there with its `executor.serviceAccounts`. Needs an image with the `k8s` extra. Unmarked shell steps still run in this pod. |
| `sandbox.kubernetes.namespace` | string | `""` | type `"string"` | The step namespace (FABRIKANT_K8S_NAMESPACE). Required. |
| `sandbox.kubernetes.installation` | string | `"default"` | type `"string"`; pattern `^[A-Za-z0-9]([-A-Za-z0-9_.]{0,61}[A-Za-z0-9])?$` | `installation` of the fabrikant-steps release (FABRIKANT_K8S_INSTALLATION). |
| `sandbox.kubernetes.image` | string | `""` | type `"string"` | Image of the execution pods (FABRIKANT_SANDBOX_IMAGE), see deploy/agent-sandbox/. Pin it by digest. Required. |
| `sandbox.kubernetes.proxyUrl` | string | `""` | type `"string"`; pattern `^(http://[^/]+:[0-9]+)?$` | FABRIKANT_K8S_PROXY_URL. Empty: the proxy Service of a fabrikant-steps release named `steps`. |
| `sandbox.kubernetes.gateImage` | string | `""` | type `"string"` | Image with python3 for the isolation gate (FABRIKANT_K8S_GATE_IMAGE). Empty: this chart's image. |
| `sandbox.kubernetes.networkIsolation` | string | `"required"` | one of `"required"`, `"off"` | `required` (default) or `off` for clusters whose network plugin does not enforce NetworkPolicies. |
| `sandbox.kubernetes.startupTimeoutSeconds` | integer | `300` | type `"integer"`; min `1` | How long an execution pod may take to start (seconds) before the step fails. |
| `env` | object | `{}` | type `"object"`; additionalProperties `{"type": "string"}` | Further non-secret environment variables, e.g. FABRIKANT_WORKERS: "2". They win over `existingSecret`. |
| `containerPort` | integer | `8321` | type `"integer"`; min `1024`; max `65535` | Port the server listens on inside the pod (FABRIKANT_PORT). |
| `service.type` | string | `"ClusterIP"` | — | — |
| `service.port` | integer | `8321` | — | — |
| `service.annotations` | object | `{}` | — | — |
| `ingress.enabled` | boolean | `false` | — | — |
| `ingress.className` | string | `""` | — | Empty: the cluster's default ingress class. |
| `ingress.host` | string | `""` | — | Required when enabled. |
| `ingress.annotations` | object | `{}` | — | — |
| `ingress.tls.enabled` | boolean | `false` | — | Adds a `tls` section for `host`; without `secretName` the controller's default certificate applies. |
| `ingress.tls.secretName` | string | `""` | — | — |
| `persistence.mountPath` | string | `"/data"` | — | FABRIKANT_HOME and HOME of the server: users, run store (SQLite), session log, keys, specs, registered repositories and their worktrees. |
| `persistence.size` | string | `"10Gi"` | — | FABRIKANT_HOME and HOME of the server: users, run store (SQLite), session log, keys, specs, registered repositories and their worktrees. |
| `persistence.storageClass` | string | `""` | — | Empty: the cluster's default storage class. |
| `persistence.accessMode` | string | `"ReadWriteOnce"` | — | FABRIKANT_HOME and HOME of the server: users, run store (SQLite), session log, keys, specs, registered repositories and their worktrees. |
| `persistence.existingClaim` | string | `""` | — | Use this claim instead of creating one. |
| `persistence.keep` | boolean | `true` | — | Keep the created claim (and the data) on `helm uninstall`. |
| `tmp.sizeLimit` | string | `"1Gi"` | — | Writable /tmp; the root filesystem is read-only. |
| `runAsUser` | integer | `10001` | type `"integer"`; min `1` | uid/gid of the image's `fabrikant` user. |
| `runAsGroup` | integer | `10001` | type `"integer"`; min `1` | — |
| `resources.requests.cpu` | string | `"100m"` | — | Runs execute inside the server pod (with the Kubernetes sandbox runtime: all but agents and sandboxed steps): size the limits for your loops, not just for the server. |
| `resources.requests.memory` | string | `"256Mi"` | — | Runs execute inside the server pod (with the Kubernetes sandbox runtime: all but agents and sandboxed steps): size the limits for your loops, not just for the server. |
| `resources.requests.ephemeral-storage` | string | `"256Mi"` | — | Runs execute inside the server pod (with the Kubernetes sandbox runtime: all but agents and sandboxed steps): size the limits for your loops, not just for the server. |
| `resources.limits.memory` | string | `"2Gi"` | — | Runs execute inside the server pod (with the Kubernetes sandbox runtime: all but agents and sandboxed steps): size the limits for your loops, not just for the server. |
| `resources.limits.ephemeral-storage` | string | `"2Gi"` | — | Runs execute inside the server pod (with the Kubernetes sandbox runtime: all but agents and sandboxed steps): size the limits for your loops, not just for the server. |
| `terminationGracePeriodSeconds` | integer | `30` | — | — |
| `podAnnotations` | object | `{}` | — | — |
| `podLabels` | object | `{}` | — | — |
| `nodeSelector` | object | `{}` | — | — |
| `tolerations` | list | `[]` | — | — |
| `affinity` | object | `{}` | — | — |

<!-- [[[end]]] -->

## fabrikant-steps

<!-- [[[cog gen.helm_values_steps() ]]] -->

| Value | Type | Default | Constraints | Description |
|---|---|---|---|---|
| `installation` | string | `"default"` | — | FABRIKANT_K8S_INSTALLATION of the server: the label that tells its pods apart. |
| `image.repository` | string | `"ghcr.io/didaskomathetes/fabrikant"` | — | The fabrikant image: renders the proxy's filter rules (fabrikant.egress) and runs `helm test`. Pin it by digest. |
| `image.tag` | string | `""` | — | default: the chart's appVersion |
| `image.digest` | string | `""` | — | The fabrikant image: renders the proxy's filter rules (fabrikant.egress) and runs `helm test`. Pin it by digest. |
| `image.pullPolicy` | string | `"IfNotPresent"` | — | The fabrikant image: renders the proxy's filter rules (fabrikant.egress) and runs `helm test`. Pin it by digest. |
| `imagePullSecrets` | list | `[]` | — | — |
| `runAsUser` | integer | `10001` | — | User and group of the proxy and check pods (non-root). |
| `runAsGroup` | integer | `10001` | — | — |
| `egressProxy.image` | string | `"vimagick/tinyproxy@sha256:72b441b95ee1e641af948f68f09492f9f795ead72b73954414e339168c98ad8c"` | — | tinyproxy, the same pinned image as the Docker sandbox (fabrikant.egress.DEFAULT_IMAGE). |
| `egressProxy.port` | integer | `8888` | — | — |
| `egressProxy.allowlist` | list | `[]` | — | Domains in addition to the built-in allowlist (subdomains included). |
| `egressProxy.resources.requests.cpu` | string | `"10m"` | — | — |
| `egressProxy.resources.requests.memory` | string | `"32Mi"` | — | — |
| `egressProxy.resources.limits.memory` | string | `"256Mi"` | — | — |
| `networkPolicy.dns.namespaceSelector.kubernetes\.io/metadata\.name` | string | `"kube-system"` | — | Where the proxy resolves names (the cluster DNS). |
| `networkPolicy.dns.podSelector.k8s-app` | string | `"kube-dns"` | — | Where the proxy resolves names (the cluster DNS). |
| `networkPolicy.blockedCidrs` | list | `["0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16", "172.16.0.0/12", "192.168.0.0/16", "198.18.0.0/15", "224.0.0.0/4", "240.0.0.0/4"]` | — | The proxy may reach the internet on 80/443, except these ranges (private, link-local/metadata, benchmarking, multicast, reserved). |
| `networkPolicy.proxyExtraEgress` | list | `[]` | — | Further egress rules of the proxy (NetworkPolicyEgressRule), e.g. for a model server in your network. |
| `executor.serviceAccounts` | list | `[]` | — | The accounts that create execution pods here (the server's ServiceAccount), e.g. - {name: fabrikant, namespace: fabrikant} They get a Role limited to pods and pods/exec in this namespace. |

<!-- [[[end]]] -->
