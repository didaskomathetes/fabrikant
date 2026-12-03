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
| `server` | object |  | type `"object"` | — |
| `auth` | object |  | type `"object"` | — |
| `postgresql` | object |  | type `"object"` | The run store's database. By default the chart deploys one PostgreSQL instance from the official image: a generated password, kept (with the volume) across upgrades and `helm uninstall`. No high availability, no automated backups. Needs an image with the `postgres` extra. |
| `postgresql.persistence` | object |  | — | — |
| `postgresql.resources` | object |  | — | Requests and limits of the database pod. |
| `postgresql.resources.requests` | object |  | — | — |
| `postgresql.resources.limits` | object |  | — | — |
| `database` | object |  | type `"object"` | With `postgresql.enabled: false`: an external PostgreSQL (self-hosted or managed; only PostgreSQL is supported). |
| `database.tls` | object |  | type `"object"` | — |
| `serviceAccount` | object |  | type `"object"` | The server's ServiceAccount. It needs no token: the runner's launcher account (below) is a separate one. |
| `service` | object |  | — | — |
| `ingress` | object |  | — | — |
| `ingress.tls` | object |  | — | — |
| `persistence` | object |  | — | FABRIKANT_HOME and HOME of the server: users, run store (SQLite), session log, keys, specs, registered repositories and their worktrees. |
| `tmp` | object |  | — | Writable /tmp; the root filesystem is read-only. |
| `resources` | object |  | — | Without `runner.enabled`, runs execute inside the server pod: size the limits for your loops, not just for the server. |
| `resources.requests` | object |  | — | — |
| `resources.limits` | object |  | — | — |
| `runner` | object |  | type `"object"` | Kubernetes runner: one Job per run, sandboxed commands in separate pods (ADR 0073). |
| `runner.image` | object |  | type `"object"` | Image of the run pods; empty fields fall back to `image`. |
| `runner.sandboxImage` | object |  | type `"object"` | Image of the sandbox pods (agents and `sandboxed: true` steps), see deploy/agent-sandbox/. Pin it by digest. Required when the runner is enabled. |
| `runner.serviceAccount` | object |  | — | — |
| `runner.launcher` | object |  | — | — |
| `runner.launcher.serviceAccount` | object |  | — | — |
| `runner.resources` | object |  | — | — |
| `runner.resources.worker` | object |  | — | — |
| `runner.resources.worker.requests` | object |  | — | — |
| `runner.resources.worker.limits` | object |  | — | — |
| `runner.resources.sandbox` | object |  | — | — |
| `runner.resources.sandbox.requests` | object |  | — | — |
| `runner.resources.sandbox.limits` | object |  | — | — |
| `runner.egressProxy` | object |  | type `"object"` | — |
| `runner.egressProxy.resources` | object |  | — | — |
| `runner.egressProxy.resources.requests` | object |  | — | — |
| `runner.egressProxy.resources.limits` | object |  | — | — |
| `runner.networkPolicy` | object |  | — | — |
| `runner.networkPolicy.dns` | object |  | — | — |
| `runner.networkPolicy.dns.namespaceSelector` | object |  | — | — |
| `runner.networkPolicy.dns.podSelector` | object |  | — | — |
| `image.repository` | string | `"ghcr.io/didaskomathetes/fabrikant"` | type `"string"`; min length `1` | — |
| `image.tag` | string | `""` | type `"string"` | Empty: the chart's appVersion. |
| `image.digest` | string | `""` | type `"string"`; pattern `^(sha256:[a-f0-9]{64})?$` | `sha256:...`; wins over `tag`. |
| `image.pullPolicy` | string | `"IfNotPresent"` | one of `"Always"`, `"IfNotPresent"`, `"Never"` | Kubernetes image pull policy of the server container. |
| `imagePullSecrets` | list | `[]` | — | Secrets (`- name: ...`) for pulling the image from a private registry. |
| `nameOverride` | string | `""` | — | Replaces the chart name in resource names. |
| `fullnameOverride` | string | `""` | — | Replaces the full resource name prefix (default: release name and chart name). |
| `server.enabled` | boolean | `true` | type `"boolean"` | false: only the runner objects, for a server that runs outside the cluster (see README.md, "Runner"). |
| `auth.mode` | string | `"local"` | one of `"local"`, `"oidc"` | FABRIKANT_AUTH. The server refuses to listen for other pods without a login mode. `oidc` needs an image with the `oidc` extra and the FABRIKANT_OIDC_* variables. |
| `auth.cookieSecure` | boolean | `true` | type `"boolean"` | FABRIKANT_COOKIE_SECURE=1: the browser sends the session cookie over HTTPS only. |
| `existingSecret` | string | `""` | type `"string"` | Name of a Secret in the release namespace; each key becomes an environment variable of the server (FABRIKANT_TOKEN, FABRIKANT_SECRET_KEY, GITHUB_TOKEN, ...). FABRIKANT_DB_URL comes from `postgresql` or `database` below and wins over a key of the same name here. |
| `postgresql.enabled` | boolean | `true` | type `"boolean"` | Deploy the bundled PostgreSQL; `false` needs `database.existingSecret`. |
| `postgresql.image` | string | `"postgres:17@sha256:2d2b8998d31037bf721cfdf764d76ba74171b4fab3431b7f72c27c56ddbdf9e3"` | type `"string"`; pattern `@sha256:[a-f0-9]{64}$` | Official image, multi-arch index pinned by digest. |
| `postgresql.database` | string | `"fabrikant"` | type `"string"`; pattern `^[a-z_][a-z0-9_]*$` | Name of the database the chart creates. |
| `postgresql.user` | string | `"fabrikant"` | type `"string"`; pattern `^[a-z_][a-z0-9_]*$` | Owner of that database. |
| `postgresql.persistence.size` | string | `"10Gi"` | — | Size of the database volume (kept on uninstall). |
| `postgresql.persistence.storageClass` | string | `""` | — | Empty: the cluster's default storage class. |
| `postgresql.waitTimeoutSeconds` | integer | `300` | type `"integer"`; min `1` | The server waits this long (init container) for the database before its pod restarts. |
| `postgresql.runAsUser` | integer | `999` | type `"integer"`; min `1` | uid/gid of the image's `postgres` user. |
| `postgresql.runAsGroup` | integer | `999` | type `"integer"`; min `1` | gid of the image's `postgres` group. |
| `postgresql.resources.requests.cpu` | string | `"100m"` | — | Requests and limits of the database pod. |
| `postgresql.resources.requests.memory` | string | `"256Mi"` | — | Requests and limits of the database pod. |
| `postgresql.resources.limits.memory` | string | `"1Gi"` | — | Requests and limits of the database pod. |
| `database.existingSecret` | string | `""` | type `"string"` | Secret in the release namespace with the SQLAlchemy URL, e.g. postgresql+psycopg://host:5432/fabrikant (user and password in the URL). |
| `database.urlKey` | string | `"url"` | type `"string"`; min length `1` | Key of that Secret that holds the URL. |
| `database.tls.caSecret` | string | `""` | type `"string"` | The server verifies the database's certificate and host name (PGSSLMODE=verify-full). Without a CA Secret the system's trusted CAs apply (managed databases); with one, its key `caKey`. |
| `database.tls.caKey` | string | `"ca.crt"` | type `"string"`; min length `1` | Key of the CA Secret that holds the CA certificate (PEM). |
| `serviceAccount.create` | boolean | `true` | type `"boolean"` | Create the ServiceAccount; `false` uses an existing one named by `name`. |
| `serviceAccount.name` | string | `""` | type `"string"` | Empty: the release's full name. |
| `serviceAccount.annotations` | object | `{}` | type `"object"` | Annotations of the ServiceAccount (e.g. a cloud IAM role). |
| `env` | object | `{}` | type `"object"`; additionalProperties `{"type": "string"}` | Further non-secret environment variables, e.g. FABRIKANT_WORKERS: "2". They win over `existingSecret`. |
| `containerPort` | integer | `8321` | type `"integer"`; min `1024`; max `65535` | Port the server listens on inside the pod (FABRIKANT_PORT). |
| `service.type` | string | `"ClusterIP"` | — | Kubernetes Service type. |
| `service.port` | integer | `8321` | — | Port of the Service. |
| `service.annotations` | object | `{}` | — | Annotations of the Service. |
| `ingress.enabled` | boolean | `false` | — | Create an Ingress. |
| `ingress.className` | string | `""` | — | Empty: the cluster's default ingress class. |
| `ingress.host` | string | `""` | — | Required when enabled. |
| `ingress.annotations` | object | `{}` | — | Annotations of the Ingress. |
| `ingress.tls.enabled` | boolean | `false` | — | Adds a `tls` section for `host`; without `secretName` the controller's default certificate applies. |
| `ingress.tls.secretName` | string | `""` | — | TLS Secret of the Ingress; empty: the controller's default certificate. |
| `persistence.mountPath` | string | `"/data"` | — | Mount path of the data volume (FABRIKANT_HOME and HOME). |
| `persistence.size` | string | `"10Gi"` | — | Size of the data volume. |
| `persistence.storageClass` | string | `""` | — | Empty: the cluster's default storage class. |
| `persistence.accessMode` | string | `"ReadWriteOnce"` | — | Access mode of the data volume. |
| `persistence.existingClaim` | string | `""` | — | Use this claim instead of creating one. |
| `persistence.keep` | boolean | `true` | — | Keep the created claim (and the data) on `helm uninstall`. |
| `tmp.sizeLimit` | string | `"1Gi"` | — | Writable /tmp; the root filesystem is read-only. |
| `runAsUser` | integer | `10001` | type `"integer"`; min `1` | uid/gid of the image's `fabrikant` user. |
| `runAsGroup` | integer | `10001` | type `"integer"`; min `1` | gid of the image's `fabrikant` group. |
| `resources.requests.cpu` | string | `"100m"` | — | Without `runner.enabled`, runs execute inside the server pod: size the limits for your loops, not just for the server. |
| `resources.requests.memory` | string | `"256Mi"` | — | Without `runner.enabled`, runs execute inside the server pod: size the limits for your loops, not just for the server. |
| `resources.requests.ephemeral-storage` | string | `"256Mi"` | — | Without `runner.enabled`, runs execute inside the server pod: size the limits for your loops, not just for the server. |
| `resources.limits.memory` | string | `"2Gi"` | — | Without `runner.enabled`, runs execute inside the server pod: size the limits for your loops, not just for the server. |
| `resources.limits.ephemeral-storage` | string | `"2Gi"` | — | Without `runner.enabled`, runs execute inside the server pod: size the limits for your loops, not just for the server. |
| `terminationGracePeriodSeconds` | integer | `30` | — | Seconds the pod gets to shut down. |
| `podAnnotations` | object | `{}` | — | Extra annotations of the server pod. |
| `podLabels` | object | `{}` | — | Extra labels of the server pod. |
| `nodeSelector` | object | `{}` | — | Node selector of the server pod. |
| `tolerations` | list | `[]` | — | Tolerations of the server pod. |
| `affinity` | object | `{}` | — | Affinity of the server pod. |
| `runner.enabled` | boolean | `false` | type `"boolean"` | Kubernetes runner: one Job per run, sandboxed commands in separate pods (ADR 0073). |
| `runner.namespace` | string | `""` | type `"string"` | Namespace of run, sandbox and proxy pods; it must exist. Empty: the release namespace. A dedicated namespace is recommended: whoever may create pods in it can read its Secrets. |
| `runner.image.repository` | string | `""` | — | Image of the run pods; empty fields fall back to `image`. |
| `runner.image.tag` | string | `""` | — | Image of the run pods; empty fields fall back to `image`. |
| `runner.image.digest` | string | `""` | type `"string"`; pattern `^(sha256:[a-f0-9]{64})?$` | Image of the run pods; empty fields fall back to `image`. |
| `runner.sandboxImage.repository` | string | `""` | — | Image of the sandbox pods (agents and `sandboxed: true` steps), see deploy/agent-sandbox/. Pin it by digest. Required when the runner is enabled. |
| `runner.sandboxImage.tag` | string | `""` | — | Image of the sandbox pods (agents and `sandboxed: true` steps), see deploy/agent-sandbox/. Pin it by digest. Required when the runner is enabled. |
| `runner.sandboxImage.digest` | string | `""` | type `"string"`; pattern `^(sha256:[a-f0-9]{64})?$` | Image of the sandbox pods (agents and `sandboxed: true` steps), see deploy/agent-sandbox/. Pin it by digest. Required when the runner is enabled. |
| `runner.existingSecret` | string | `""` | — | Secret in the runner namespace whose keys become environment variables of the run pods (hosting tokens, model API keys). Sandbox pods only get the agent allowlist of these (ADR 0050). |
| `runner.env` | object | `{}` | type `"object"`; additionalProperties `{"type": "string"}` | Further environment variables of the run pods. |
| `runner.serviceAccount.annotations` | object | `{}` | — | Of run and sandbox pods (no permissions, token never mounted); e.g. workload identity annotations. |
| `runner.launcher.serviceAccount.annotations` | object | `{}` | — | Of the server: may manage Jobs and pods in the runner namespace. |
| `runner.runtimeClassName` | string | `""` | — | Kubernetes runner: one Job per run, sandboxed commands in separate pods (ADR 0073). |
| `runner.nodeSelector` | object | `{}` | — | Kubernetes runner: one Job per run, sandboxed commands in separate pods (ADR 0073). |
| `runner.tolerations` | list | `[]` | — | Kubernetes runner: one Job per run, sandboxed commands in separate pods (ADR 0073). |
| `runner.workers` | integer | `4` | type `"integer"`; min `1` | Concurrent trigger runs (FABRIKANT_WORKERS of the server); `max_parallel` of a spec applies too. |
| `runner.resources.worker.requests.cpu` | string | `"100m"` | — | Kubernetes runner: one Job per run, sandboxed commands in separate pods (ADR 0073). |
| `runner.resources.worker.requests.memory` | string | `"256Mi"` | — | Kubernetes runner: one Job per run, sandboxed commands in separate pods (ADR 0073). |
| `runner.resources.worker.requests.ephemeral-storage` | string | `"256Mi"` | — | Kubernetes runner: one Job per run, sandboxed commands in separate pods (ADR 0073). |
| `runner.resources.worker.limits.memory` | string | `"2Gi"` | — | Kubernetes runner: one Job per run, sandboxed commands in separate pods (ADR 0073). |
| `runner.resources.worker.limits.ephemeral-storage` | string | `"4Gi"` | — | Kubernetes runner: one Job per run, sandboxed commands in separate pods (ADR 0073). |
| `runner.resources.sandbox.requests.cpu` | string | `"100m"` | — | Kubernetes runner: one Job per run, sandboxed commands in separate pods (ADR 0073). |
| `runner.resources.sandbox.requests.memory` | string | `"256Mi"` | — | Kubernetes runner: one Job per run, sandboxed commands in separate pods (ADR 0073). |
| `runner.resources.sandbox.requests.ephemeral-storage` | string | `"256Mi"` | — | Kubernetes runner: one Job per run, sandboxed commands in separate pods (ADR 0073). |
| `runner.resources.sandbox.limits.cpu` | string | `"2"` | — | Kubernetes runner: one Job per run, sandboxed commands in separate pods (ADR 0073). |
| `runner.resources.sandbox.limits.memory` | string | `"4Gi"` | — | Kubernetes runner: one Job per run, sandboxed commands in separate pods (ADR 0073). |
| `runner.resources.sandbox.limits.ephemeral-storage` | string | `"4Gi"` | — | Kubernetes runner: one Job per run, sandboxed commands in separate pods (ADR 0073). |
| `runner.dataSizeLimit` | string | `"4Gi"` | — | Size limit of each writable volume of a run or sandbox pod. |
| `runner.startupTimeoutSeconds` | integer | `300` | type `"integer"`; min `1` | Kubernetes runner: one Job per run, sandboxed commands in separate pods (ADR 0073). |
| `runner.runTimeoutSeconds` | integer | `3600` | type `"integer"`; min `1` | Kubernetes runner: one Job per run, sandboxed commands in separate pods (ADR 0073). |
| `runner.resultRetentionSeconds` | integer | `3600` | type `"integer"`; min `1` | How long a finished run pod waits for the server to fetch its results. |
| `runner.egressProxy.image` | string | `"vimagick/tinyproxy@sha256:72b441b95ee1e641af948f68f09492f9f795ead72b73954414e339168c98ad8c"` | type `"string"`; pattern `@sha256:[a-f0-9]{64}$` | tinyproxy, the same pinned image as the Docker sandbox (fabrikant.egress.DEFAULT_IMAGE). |
| `runner.egressProxy.port` | integer | `8888` | type `"integer"`; min `1024`; max `65535` | Kubernetes runner: one Job per run, sandboxed commands in separate pods (ADR 0073). |
| `runner.egressProxy.allowlist` | list | `[]` | type `"array"`; items `{"type": "string"}` | Domains in addition to the built-in allowlist (subdomains included). |
| `runner.egressProxy.resources.requests.cpu` | string | `"10m"` | — | Kubernetes runner: one Job per run, sandboxed commands in separate pods (ADR 0073). |
| `runner.egressProxy.resources.requests.memory` | string | `"32Mi"` | — | Kubernetes runner: one Job per run, sandboxed commands in separate pods (ADR 0073). |
| `runner.egressProxy.resources.limits.memory` | string | `"256Mi"` | — | Kubernetes runner: one Job per run, sandboxed commands in separate pods (ADR 0073). |
| `runner.networkPolicy.enabled` | boolean | `true` | — | Needs a network plugin that enforces NetworkPolicies; check with `helm test`. While enabled, run and sandbox pods start only once isolation is in force (an init container fails them otherwise). |
| `runner.networkPolicy.dns.namespaceSelector.kubernetes\.io/metadata\.name` | string | `"kube-system"` | — | Kubernetes runner: one Job per run, sandboxed commands in separate pods (ADR 0073). |
| `runner.networkPolicy.dns.podSelector.k8s-app` | string | `"kube-dns"` | — | Kubernetes runner: one Job per run, sandboxed commands in separate pods (ADR 0073). |
| `runner.networkPolicy.blockedCidrs` | list | `["0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16", "172.16.0.0/12", "192.168.0.0/16"]` | — | The proxy may reach the internet on 80/443, except these ranges (private, link-local/metadata, ...). |
| `runner.networkPolicy.proxyExtraEgress` | list | `[]` | — | Further egress rules (NetworkPolicyEgressRule), e.g. for a model server in your network. |
| `runner.networkPolicy.runExtraEgress` | list | `[]` | — | Kubernetes runner: one Job per run, sandboxed commands in separate pods (ADR 0073). |

<!-- [[[end]]] -->

## fabrikant-steps

<!-- [[[cog gen.helm_values_steps() ]]] -->

| Value | Type | Default | Constraints | Description |
|---|---|---|---|---|
| *(root)* | object |  | — | — |
| `image` | object |  | — | The fabrikant image: renders the proxy's filter rules (fabrikant.egress) and runs `helm test`. Pin it by digest. |
| `egressProxy` | object |  | — | — |
| `egressProxy.resources` | object |  | — | Requests and limits of the proxy pod. |
| `egressProxy.resources.requests` | object |  | — | — |
| `egressProxy.resources.limits` | object |  | — | — |
| `networkPolicy` | object |  | — | — |
| `networkPolicy.dns` | object |  | — | Where the proxy resolves names (the cluster DNS). |
| `networkPolicy.dns.namespaceSelector` | object |  | — | — |
| `networkPolicy.dns.podSelector` | object |  | — | — |
| `executor` | object |  | — | The accounts that create execution pods here (the server's ServiceAccount), e.g. - {name: fabrikant, namespace: fabrikant} They get a Role limited to pods and pods/exec in this namespace. |
| `installation` | string | `"default"` | — | FABRIKANT_K8S_INSTALLATION of the server: the label that tells its pods apart. |
| `image.repository` | string | `"ghcr.io/didaskomathetes/fabrikant"` | — | The fabrikant image: renders the proxy's filter rules (fabrikant.egress) and runs `helm test`. Pin it by digest. |
| `image.tag` | string | `""` | — | default: the chart's appVersion |
| `image.digest` | string | `""` | — | `sha256:...`; wins over `tag`. |
| `image.pullPolicy` | string | `"IfNotPresent"` | — | Kubernetes image pull policy of the check pods. |
| `imagePullSecrets` | list | `[]` | — | Secrets (`- name: ...`) for pulling the images from a private registry. |
| `runAsUser` | integer | `10001` | — | User and group of the proxy and check pods (non-root). |
| `runAsGroup` | integer | `10001` | — | Group of the proxy and check pods. |
| `egressProxy.image` | string | `"vimagick/tinyproxy@sha256:72b441b95ee1e641af948f68f09492f9f795ead72b73954414e339168c98ad8c"` | — | tinyproxy, the same pinned image as the Docker sandbox (fabrikant.egress.DEFAULT_IMAGE). |
| `egressProxy.port` | integer | `8888` | — | Port the proxy listens on. |
| `egressProxy.allowlist` | list | `[]` | — | Domains in addition to the built-in allowlist (subdomains included). |
| `egressProxy.resources.requests.cpu` | string | `"10m"` | — | Requests and limits of the proxy pod. |
| `egressProxy.resources.requests.memory` | string | `"32Mi"` | — | Requests and limits of the proxy pod. |
| `egressProxy.resources.limits.memory` | string | `"256Mi"` | — | Requests and limits of the proxy pod. |
| `networkPolicy.dns.namespaceSelector.kubernetes\.io/metadata\.name` | string | `"kube-system"` | — | Where the proxy resolves names (the cluster DNS). |
| `networkPolicy.dns.podSelector.k8s-app` | string | `"kube-dns"` | — | Where the proxy resolves names (the cluster DNS). |
| `networkPolicy.blockedCidrs` | list | `["0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16", "172.16.0.0/12", "192.168.0.0/16", "198.18.0.0/15", "224.0.0.0/4", "240.0.0.0/4"]` | — | The proxy may reach the internet on 80/443, except these ranges (private, link-local/metadata, benchmarking, multicast, reserved). |
| `networkPolicy.proxyExtraEgress` | list | `[]` | — | Further egress rules of the proxy (NetworkPolicyEgressRule), e.g. for a model server in your network. |
| `executor.serviceAccounts` | list | `[]` | — | The accounts that create execution pods here (the server's ServiceAccount), e.g. - {name: fabrikant, namespace: fabrikant} They get a Role limited to pods and pods/exec in this namespace. |

<!-- [[[end]]] -->
