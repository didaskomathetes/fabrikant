<sub>📚 [Docs](README.md) › [Operate it](README.md#-operate-it)</sub>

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
| `image` | object |  | type `"object"` | Ship the running fabrikant version and its packaged helper scripts (`fabrikant/scripts/`): `scripts/...` references to shipped helpers use this image's copy, so upgrades apply without copying files into spec dirs (ADR 0107). |
| `auth` | object |  | type `"object"` | — |
| `postgresql` | object |  | type `"object"` | The run store's database (Kubernetes execution ADR (0075), decision 10). By default the chart deploys one PostgreSQL instance from the official image: a generated password, kept (with the volume) across upgrades and `helm uninstall`. No high availability, no automated backups. Needs an image with the `postgres` extra. |
| `postgresql.persistence` | object |  | — | — |
| `postgresql.resources` | object |  | — | Requests and limits of the database pod. ephemeral-storage covers the run/tmp emptyDirs and the server logs (the run store itself is the data volume, persistence.size); Sonar S6897/S6870. |
| `postgresql.resources.requests` | object |  | — | — |
| `postgresql.resources.limits` | object |  | — | — |
| `database` | object |  | type `"object"` | With `postgresql.enabled: false`: an external PostgreSQL (self-hosted or managed; only PostgreSQL is supported). |
| `database.tls` | object |  | type `"object"` | — |
| `serviceAccount` | object |  | type `"object"` | The server's ServiceAccount. Its token is mounted only when the Kubernetes sandbox runtime is on. |
| `sandbox` | object |  | type `"object"` | Kubernetes sandbox runtime (stage 1 of the Kubernetes execution ADR (0075)): agents and `sandboxed: true` shell steps run in their own pods in a step namespace prepared with the chart deploy/helm/fabrikant-steps; bind this server's ServiceAccount there with its `executor.serviceAccounts`. Needs an image with the `k8s` extra. Unmarked shell steps still run in this pod. |
| `sandbox.kubernetes` | object |  | type `"object"` | — |
| `dispatcher` | object |  | type `"object"` | Dispatcher (ADR 0102, #165.5): the separate `fabrikant dispatch` process that claims queued run records from the store and starts them. With the dispatcher on, the server only enqueues runs (FABRIKANT_EXECUTION=dispatcher) and mounts no Kubernetes API token. The dispatcher has its own ServiceAccount, no Service and no container ports, and a NetworkPolicy that denies all ingress. Its RBAC (#653) is a namespace Role of its own in the run namespace: create/get/watch/delete the run Jobs and read pods — no ClusterRole, no Secrets. With the Kubernetes sandbox runtime the dispatcher starts the runs as run Jobs (FABRIKANT_LAUNCHER=k8s-job); the run Jobs run the chart's image (override with `env.FABRIKANT_K8S_RUN_JOB_IMAGE`) and are created in the release namespace. Their pods run under `runJobServiceAccount` and create the execution pods in the step namespace (bind them there with the fabrikant-steps chart's `executor.serviceAccounts`). The data volume is ReadWriteOnce: server and dispatcher pods must land on one node. |
| `dispatcher.serviceAccount` | object |  | type `"object"` | — |
| `dispatcher.runJobServiceAccount` | object |  | type `"object"` | The ServiceAccount of the run Job pods (ADR 0075 stage 3, #653): they create the execution pods in the step namespace — bind them there with the fabrikant-steps chart's `executor.serviceAccounts`. |
| `chatMcp` | object |  | type `"object"` | The chat copilot's MCP listener for CLI providers in chat pods (ADR 0078 "Chat copilot"): a port of its own that serves only POST /api/chat/mcp with per-request tokens of logged-in users. Needs `auth.mode` local or oidc, the Kubernetes sandbox runtime and `chat.enabled` in the fabrikant-steps release. |
| `chatMcp.tls` | object |  | type `"object"` | TLS on the listener: the chat token is then encrypted from the chat pod to the server, through the chat proxy. |
| `chatMcp.chatProxyPodSelector` | object |  | type `"object"`; additionalProperties `{"type": "string"}` | The step namespace's chat proxy pods, the only peers of the listener. |
| `memoryGateway` | object |  | type `"object"` | The memory gateway preview (ADR 0095): the server's credential for the gateway and the URL of the gateway service. Off by default; enabling it adds only a Secret reference (never a value) and the URL. |
| `networkPolicy` | object |  | type `"object"` | Optional NetworkPolicy for the server pods (the scheduler, API and unsandboxed shell steps and checks). It allows egress to pods in the release namespace (the database), cluster DNS, the Kubernetes API server (the control-plane addresses and the `kubernetes` Service ClusterIP), the VPC on the allowed ports and the internet on the allowed ports except private, link-local/metadata and CGNAT ranges; ingress only from the release namespace and the VPC on the server port. The `fabrikant-steps` chart isolates execution pods separately. |
| `networkPolicy.dns` | object |  | type `"object"` | Where the server resolves names (the cluster DNS). |
| `networkPolicy.dns.namespaceSelector` | object |  | type `"object"`; additionalProperties `{"type": "string"}` | — |
| `networkPolicy.dns.podSelector` | object |  | type `"object"`; additionalProperties `{"type": "string"}` | — |
| `service` | object |  | type `"object"` | — |
| `ingress` | object |  | — | — |
| `ingress.tls` | object |  | — | — |
| `persistence` | object |  | — | FABRIKANT_HOME and HOME of the server: users, run logs, keys, specs, registered repositories and their worktrees. Spec directories under it may keep deployment-owned helper scripts; a same-named copy of a shipped helper is superseded by the image's packaged copy and reported as drift by `fabrikant validate` when it differs; the repository compatibility shim that only runs the packaged copy is treated as up to date (ADR 0107). |
| `tmp` | object |  | — | Writable /tmp; the root filesystem is read-only. |
| `resources` | object |  | — | Runs execute inside the server pod (with the Kubernetes sandbox runtime: all but agents and sandboxed steps): size the limits for your loops, not just for the server. The 2Gi default is budgeted for at most 3 concurrent runs (see README.md, "Memory budget and concurrent runs"): 7 concurrent runs (3 heavy develop/reply + 4 shell-only scans) OOMKilled the server container (#788). Raise the limit when you need more concurrency. |
| `resources.requests` | object |  | — | — |
| `resources.limits` | object |  | — | — |
| `image.repository` | string | `"ghcr.io/didaskomathetes/fabrikant"` | type `"string"`; min length `1` | Ship the running fabrikant version and its packaged helper scripts (`fabrikant/scripts/`): `scripts/...` references to shipped helpers use this image's copy, so upgrades apply without copying files into spec dirs (ADR 0107). |
| `image.tag` | string | `""` | type `"string"` | Empty: the chart's appVersion. |
| `image.digest` | string | `""` | type `"string"`; pattern `^(sha256:[a-f0-9]{64})?$` | `sha256:...`; wins over `tag`. |
| `image.pullPolicy` | string | `"IfNotPresent"` | one of `"Always"`, `"IfNotPresent"`, `"Never"` | Kubernetes image pull policy of the server container. |
| `imagePullSecrets` | list | `[]` | — | Secrets (`- name: ...`) for pulling the image from a private registry. |
| `nameOverride` | string | `""` | — | Replaces the chart name in resource names. |
| `fullnameOverride` | string | `""` | — | Replaces the full resource name prefix (default: release name and chart name). |
| `auth.mode` | string | `"local"` | one of `"local"`, `"oidc"` | FABRIKANT_AUTH. The server refuses to listen for other pods without a login mode. `oidc` needs the FABRIKANT_OIDC_* variables; the published image supports both `local` and `oidc`. |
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
| `postgresql.resources.requests.cpu` | string | `"100m"` | — | Requests and limits of the database pod. ephemeral-storage covers the run/tmp emptyDirs and the server logs (the run store itself is the data volume, persistence.size); Sonar S6897/S6870. |
| `postgresql.resources.requests.memory` | string | `"256Mi"` | — | Requests and limits of the database pod. ephemeral-storage covers the run/tmp emptyDirs and the server logs (the run store itself is the data volume, persistence.size); Sonar S6897/S6870. |
| `postgresql.resources.requests.ephemeral-storage` | string | `"256Mi"` | — | Requests and limits of the database pod. ephemeral-storage covers the run/tmp emptyDirs and the server logs (the run store itself is the data volume, persistence.size); Sonar S6897/S6870. |
| `postgresql.resources.limits.memory` | string | `"1Gi"` | — | Requests and limits of the database pod. ephemeral-storage covers the run/tmp emptyDirs and the server logs (the run store itself is the data volume, persistence.size); Sonar S6897/S6870. |
| `postgresql.resources.limits.ephemeral-storage` | string | `"512Mi"` | — | Requests and limits of the database pod. ephemeral-storage covers the run/tmp emptyDirs and the server logs (the run store itself is the data volume, persistence.size); Sonar S6897/S6870. |
| `postgresql.nodeSelector` | object | `{}` | type `"object"` | Scheduling of the database pod. The top-level `nodeSelector`, `tolerations` and `affinity` do not cover the database pod: a volume already bound to a node limits where its pod can run, so applying the server's placement automatically could leave the database pod Pending after an upgrade. Node selector of the database pod. |
| `postgresql.tolerations` | list | `[]` | type `"array"` | Tolerations of the database pod. |
| `postgresql.affinity` | object | `{}` | type `"object"` | Affinity of the database pod. |
| `database.existingSecret` | string | `""` | type `"string"` | Secret in the release namespace with the SQLAlchemy URL, e.g. postgresql+psycopg://host:5432/fabrikant (user and password in the URL). |
| `database.urlKey` | string | `"url"` | type `"string"`; min length `1` | Key of that Secret that holds the URL. |
| `database.tls.caSecret` | string | `""` | type `"string"` | The server verifies the database's certificate and host name (PGSSLMODE=verify-full). Without a CA Secret the system's trusted CAs apply (managed databases); with one, its key `caKey`. |
| `database.tls.caKey` | string | `"ca.crt"` | type `"string"`; min length `1` | Key of the CA Secret that holds the CA certificate (PEM). |
| `serviceAccount.create` | boolean | `true` | type `"boolean"` | Create the ServiceAccount; `false` uses an existing one named by `name`. |
| `serviceAccount.name` | string | `""` | type `"string"` | Empty: the release's full name. |
| `serviceAccount.annotations` | object | `{}` | type `"object"` | Annotations of the ServiceAccount (e.g. a cloud IAM role). |
| `sandbox.kubernetes.enabled` | boolean | `false` | type `"boolean"` | Turn the Kubernetes sandbox runtime on. |
| `sandbox.kubernetes.namespace` | string | `""` | type `"string"` | The step namespace (FABRIKANT_K8S_NAMESPACE). Required. |
| `sandbox.kubernetes.installation` | string | `"default"` | type `"string"`; pattern `^[A-Za-z0-9]([-A-Za-z0-9_.]{0,61}[A-Za-z0-9])?$` | `installation` of the fabrikant-steps release (FABRIKANT_K8S_INSTALLATION). |
| `sandbox.kubernetes.image` | string | `""` | type `"string"` | Image of the execution pods (FABRIKANT_SANDBOX_IMAGE), see deploy/agent-sandbox/. Pin it by digest. Required. |
| `sandbox.kubernetes.proxyUrl` | string | `""` | type `"string"`; pattern `^(http://[^/]+:[0-9]+)?$` | FABRIKANT_K8S_PROXY_URL. Empty: the proxy Service of a fabrikant-steps release named `steps`. |
| `sandbox.kubernetes.gateImage` | string | `""` | type `"string"` | Image with python3 for the isolation gate (FABRIKANT_K8S_GATE_IMAGE). Empty: this chart's image. |
| `sandbox.kubernetes.networkIsolation` | string | `"required"` | one of `"required"`, `"off"` | `required` (default) or `off` for clusters whose network plugin does not enforce NetworkPolicies. |
| `sandbox.kubernetes.startupTimeoutSeconds` | integer | `300` | type `"integer"`; min `1` | How long an execution pod may take to start (seconds) before the step fails. |
| `sandbox.kubernetes.chatProxyUrl` | string | `""` | type `"string"`; pattern `^(http://[^/]+:[0-9]+)?$` | FABRIKANT_K8S_CHAT_PROXY_URL (with `chatMcp.enabled`). Empty: the chat proxy Service of a fabrikant-steps release named `steps`. |
| `dispatcher.enabled` | boolean | `false` | type `"boolean"` | Deploy the dispatcher Deployment; `false`: the server executes runs itself. |
| `dispatcher.serviceAccount.create` | boolean | `true` | type `"boolean"` | Create the ServiceAccount; `false` uses an existing one named by `name`. |
| `dispatcher.serviceAccount.name` | string | `""` | type `"string"` | Empty: the release's full name plus `-dispatcher`. |
| `dispatcher.serviceAccount.annotations` | object | `{}` | type `"object"` | Annotations of the ServiceAccount (e.g. a cloud IAM role). |
| `dispatcher.runJobServiceAccount.create` | boolean | `true` | type `"boolean"` | Create the ServiceAccount; `false` uses an existing one named by `name`. |
| `dispatcher.runJobServiceAccount.name` | string | `""` | type `"string"` | Empty: the release's full name plus `-run-job`. |
| `dispatcher.runJobServiceAccount.annotations` | object | `{}` | type `"object"` | Annotations of the ServiceAccount (e.g. a cloud IAM role). |
| `dispatcher.runJobSecretKeys` | list | `[]` | type `"array"`; items `{"minLength": 1, "not": {"const": "FABRIKANT_DB_URL"}, "pattern": "^[A-Za-z_][A-Za-z0-9_]*$", "type": "string"}`; uniqueItems `true` | The chart also names `existingSecret` in FABRIKANT_K8S_RUN_JOB_SECRET_NAME: the dispatcher then forwards the variables named by FABRIKANT_AGENT_ENV_EXTRA (and the list itself) to the run Job pods as secretKeyRefs without listing them here. `runJobSecretKeys` remains for fixed extras the deployment needs. Key names of `existingSecret` the run Job pods also carry (as secretKeyRefs, env name = key name). The runs execute agent steps that resolve their LLM connections from the store — those secrets are Fernet-encrypted with `FABRIKANT_SECRET_KEY` — and host steps (merge, push) resolve the GitHub tokens from the env file `FABRIKANT_ENV_FILE` names; the reviewer identity comes from `FABRIKANT_REVIEWER_LOGIN`. A dispatcher deployment that runs these steps names the keys it needs, e.g. ["FABRIKANT_SECRET_KEY", "FABRIKANT_ENV_FILE", "FABRIKANT_REVIEWER_LOGIN"]. On GitLab, list the general `FABRIKANT_GITLAB_TOKEN` and both role tokens `FABRIKANT_GITLAB_BUILDER_TOKEN` and `FABRIKANT_GITLAB_REVIEWER_TOKEN` as needed: the pods do not inherit the server's environment, so with only `FABRIKANT_GITLAB_TOKEN` listed both roles silently fall back to it (while `fabrikant validate` on the server sees both role tokens and does not warn). For a self-hosted GitLab, set `gitlab_host` or `gitlab_base_url` in the spec: `FABRIKANT_GITLAB_HOST` does not reach these pods unless listed too, and without a host in the spec they use gitlab.com and send the token there. Do not route these keys through `FABRIKANT_AGENT_ENV_EXTRA`: role tokens are cleared, but on a GitHub project the general `FABRIKANT_GITLAB_TOKEN` still reaches `agent` steps through that list: every one on the host, and in the sandbox those with `github_identity`. Empty: the run Job pods carry only the database URL. The keys must exist in `existingSecret` (Helm cannot check the Secret's contents; a missing key leaves the run Job pod in CreateContainerConfigError). Trust note: the run Job pods are the runs' own orchestrators — listing `FABRIKANT_SECRET_KEY` lets them decrypt every connection secret in the store (the same key the dispatcher/server carry), which is what the agent steps need to resolve their connection. |
| `chatMcp.enabled` | boolean | `false` | type `"boolean"` | Open the listener, its Service and the NetworkPolicy that lets only the chat proxy reach it. |
| `chatMcp.port` | integer | `8766` | type `"integer"`; min `1`; max `65535` | Port of the listener (FABRIKANT_CHAT_MCP_LISTEN) and of its Service. |
| `chatMcp.tls.secretName` | string | `""` | type `"string"` | Secret in the release namespace with `tls.crt`, `tls.key` and `ca.crt` (the shape cert-manager writes), issued for `<fullname>-chat-mcp.<namespace>.svc`. Empty: plain HTTP. Set `chat.mcpUrl` (https://) and `chat.mcpCa` of the fabrikant-steps release to match. |
| `chatMcp.chatProxyPodSelector.fabrikant\.dev/component` | string | `"chat-egress-proxy"` | — | The step namespace's chat proxy pods, the only peers of the listener. |
| `memoryGateway.enabled` | boolean | `false` | type `"boolean"` | Enable memory reads through the gateway: sets FABRIKANT_MEMORY_GATEWAY_TOKEN (secretKeyRef) and FABRIKANT_MEMORY_GATEWAY_URL, and admits the gateway to the server port in the server NetworkPolicy. |
| `memoryGateway.url` | string | `""` | type `"string"`; pattern `^(http://[^/@]+:[0-9]+)?$` | Base URL of the memory gateway service as the engine (and the sandbox) reach it, in the form `http://host:port`. Empty: the Service of a fabrikant-steps release named `steps` in `sandbox.kubernetes.namespace`. |
| `memoryGateway.tokenSecret` | string | `""` | type `"string"` | Secret in the release namespace holding FABRIKANT_MEMORY_GATEWAY_TOKEN. Empty: use `existingSecret`. |
| `memoryGateway.tokenKey` | string | `"FABRIKANT_MEMORY_GATEWAY_TOKEN"` | type `"string"`; min length `1` | Key of that Secret (or of `existingSecret`) holding the credential. |
| `memoryGateway.port` | integer | `8767` | type `"integer"`; min `1`; max `65535` | Port of the gateway service (the default URL's port; matches the steps chart's memoryGateway.port). |
| `networkPolicy.enabled` | boolean | `false` | type `"boolean"` | Render the NetworkPolicy for the server pods. Needs a network plugin that enforces NetworkPolicies. |
| `networkPolicy.apiServerAddresses` | list | `[]` | type `"array"`; items `{"minLength": 1, "type": "string"}` | API server addresses or CIDRs (e.g. the control-plane ENIs or their VPC prefix, and the `kubernetes` Service ClusterIP). Bare IPs get /32 (IPv6 /128). Empty: discover the `kubernetes` Service ClusterIP and Endpoints addresses from the cluster at install/upgrade time (Helm's `lookup`). On clusters whose policy agent matches pre-DNAT destinations (AWS VPC CNI), include the ClusterIP too, not just the ENIs. |
| `networkPolicy.vpcCidr` | string | `""` | type `"string"` | VPC CIDR, e.g. 10.0.0.0/16: allows the API server ENIs and VPC clients on the allowed ports. Also admits ingress to the server port from the VPC. Empty: no VPC rule. |
| `networkPolicy.extraAllowedCidrs` | list | `[]` | type `"array"`; items `{"minLength": 1, "type": "string"}` | Further CIDRs allowed egress on the allowed ports (e.g. an external database in a private network). |
| `networkPolicy.allowedPorts` | list | `[443]` | type `"array"`; items `{"maximum": 65535, "minimum": 1, "type": "integer"}`; minItems `1`; uniqueItems `true` | TCP ports allowed to the external, VPC, API server and extra CIDR rules. |
| `networkPolicy.dns.namespaceSelector.kubernetes\.io/metadata\.name` | string | `"kube-system"` | — | Where the server resolves names (the cluster DNS). |
| `networkPolicy.dns.podSelector.k8s-app` | string | `"kube-dns"` | — | Where the server resolves names (the cluster DNS). |
| `networkPolicy.blockedCidrs` | list | `["0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16", "172.16.0.0/12", "192.168.0.0/16", "198.18.0.0/15", "224.0.0.0/4", "240.0.0.0/4"]` | type `"array"`; items `{"minLength": 1, "type": "string"}` | Internet egress (0.0.0.0/0) is allowed on `allowedPorts` except these ranges: RFC 1918, loopback, link-local (cloud metadata), CGNAT, benchmarking, multicast and reserved. |
| `env` | object | `{}` | type `"object"`; additionalProperties `{"type": "string"}` | Further non-secret environment variables, e.g. FABRIKANT_WORKERS: "2". They win over `existingSecret`. |
| `extraVolumes` | list | `[]` | type `"array"`; items `{"properties": {"name": {"minLength": 1, "not": {"enum": ["data", "tmp", "db-ca", "chat-mcp-tls"]}, "type": "string"}}, "required": ["name"], "type": "object"}` | Extra volumes of the server, dispatcher and run Job pods (Kubernetes volume specs, e.g. a Secret holding a GitHub App private key or a `.env` file). Mount them with `extraVolumeMounts`. Empty: no extra volumes. |
| `extraVolumeMounts` | list | `[]` | type `"array"`; items `{"properties": {"mountPath": {"minLength": 1, "not": {"pattern": "(^\|/)\\.\\.(/\|$)"}, "pattern": "^/.+", "type": "string"}, "name": {"minLength": 1, "not": {"const": "tmp"}, "type": "string"}}, "required": ["name", "mountPath"], "type": "object"}` | Extra volumeMounts of the server and dispatcher containers and run Job pods (e.g. `{name, mountPath, readOnly: true}`). The same mounts are passed to the run Job pods when the dispatcher is enabled. |
| `containerPort` | integer | `8321` | type `"integer"`; min `1024`; max `65535` | Port the server listens on inside the pod (FABRIKANT_PORT). |
| `service.type` | string | `"ClusterIP"` | — | Kubernetes Service type. |
| `service.port` | integer | `8321` | — | Port of the Service. |
| `service.nodePort` | null | `null` | type `["integer", "null"]`; min `30000`; max `32767` | Fixed node port with `type: NodePort` or `LoadBalancer` (ignored for other types). Empty: Kubernetes picks one. The schema allows Kubernetes' default node port range 30000-32767. The kind test cluster (scripts/kind-cluster.sh) maps a fixed node port to the host, so the tests need it pinned. |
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
| `resources.requests.cpu` | string | `"100m"` | — | Runs execute inside the server pod (with the Kubernetes sandbox runtime: all but agents and sandboxed steps): size the limits for your loops, not just for the server. The 2Gi default is budgeted for at most 3 concurrent runs (see README.md, "Memory budget and concurrent runs"): 7 concurrent runs (3 heavy develop/reply + 4 shell-only scans) OOMKilled the server container (#788). Raise the limit when you need more concurrency. |
| `resources.requests.memory` | string | `"256Mi"` | — | Runs execute inside the server pod (with the Kubernetes sandbox runtime: all but agents and sandboxed steps): size the limits for your loops, not just for the server. The 2Gi default is budgeted for at most 3 concurrent runs (see README.md, "Memory budget and concurrent runs"): 7 concurrent runs (3 heavy develop/reply + 4 shell-only scans) OOMKilled the server container (#788). Raise the limit when you need more concurrency. |
| `resources.requests.ephemeral-storage` | string | `"256Mi"` | — | Runs execute inside the server pod (with the Kubernetes sandbox runtime: all but agents and sandboxed steps): size the limits for your loops, not just for the server. The 2Gi default is budgeted for at most 3 concurrent runs (see README.md, "Memory budget and concurrent runs"): 7 concurrent runs (3 heavy develop/reply + 4 shell-only scans) OOMKilled the server container (#788). Raise the limit when you need more concurrency. |
| `resources.limits.memory` | string | `"2Gi"` | — | Runs execute inside the server pod (with the Kubernetes sandbox runtime: all but agents and sandboxed steps): size the limits for your loops, not just for the server. The 2Gi default is budgeted for at most 3 concurrent runs (see README.md, "Memory budget and concurrent runs"): 7 concurrent runs (3 heavy develop/reply + 4 shell-only scans) OOMKilled the server container (#788). Raise the limit when you need more concurrency. |
| `resources.limits.ephemeral-storage` | string | `"2Gi"` | — | Runs execute inside the server pod (with the Kubernetes sandbox runtime: all but agents and sandboxed steps): size the limits for your loops, not just for the server. The 2Gi default is budgeted for at most 3 concurrent runs (see README.md, "Memory budget and concurrent runs"): 7 concurrent runs (3 heavy develop/reply + 4 shell-only scans) OOMKilled the server container (#788). Raise the limit when you need more concurrency. |
| `terminationGracePeriodSeconds` | integer | `30` | — | Seconds the pod gets to shut down. |
| `podAnnotations` | object | `{}` | — | Extra annotations of the server pod. |
| `podLabels` | object | `{}` | — | Extra labels of the server pod. |
| `nodeSelector` | object | `{}` | — | Node selector of the server pod. |
| `tolerations` | list | `[]` | — | Tolerations of the server pod. |
| `affinity` | object | `{}` | — | Affinity of the server and dispatcher pods. The chart keeps these terms and appends its own pod affinity terms (#797.2): the server prefers the release's run Job pods' node, the dispatcher requires the server's node. |

<!-- [[[end]]] -->

## fabrikant-steps

<!-- [[[cog gen.helm_values_steps() ]]] -->

| Value | Type | Default | Constraints | Description |
|---|---|---|---|---|
| *(root)* | object |  | $schema `"https://json-schema.org/draft-07/schema#"` | — |
| `image` | object |  | — | The fabrikant image: renders the proxy's filter rules (fabrikant.egress) and runs `helm test`. Pin it by digest. |
| `egressProxy` | object |  | — | — |
| `egressProxy.resources` | object |  | — | Requests and limits of the proxy pod (ephemeral-storage: Sonar S6897/S6870 — the config and /tmp emptyDirs plus the proxy's logs). |
| `egressProxy.resources.requests` | object |  | — | — |
| `egressProxy.resources.limits` | object |  | — | — |
| `networkPolicy` | object |  | — | — |
| `networkPolicy.dns` | object |  | — | Where the proxy resolves names (the cluster DNS). |
| `networkPolicy.dns.namespaceSelector` | object |  | — | — |
| `networkPolicy.dns.podSelector` | object |  | — | — |
| `chat` | object |  | — | The chat copilot's CLI pods (ADR 0078 "Chat copilot"): a profile of their own. Chat pods (component `chat-sandbox`) reach only the chat egress proxy, whose allowlist is the chat CLIs' API hosts and the server's chat MCP listener — nothing of the steps' allowlist; step pods cannot reach the chat proxy or the listener. |
| `chat.mcpNamespaceSelector` | object |  | — | Where the listener runs: the server pods (NetworkPolicy peer of the chat proxy's egress). |
| `chat.mcpPodSelector` | object |  | — | Labels of the server pods. |
| `chat.resources` | object |  | — | Requests and limits of the chat proxy pod. |
| `chat.resources.requests` | object |  | — | — |
| `chat.resources.limits` | object |  | — | — |
| `memoryGateway` | object |  | type `"object"` | The memory gateway (ADR 0095, preview): a Deployment and Service next to the egress proxy. It serves the memory read tools to sandbox pods and calls the fabrikant server with its own credential. Off by default. |
| `memoryGateway.serverNamespaceSelector` | object |  | type `"object"`; additionalProperties `{"type": "string"}` | Where the fabrikant server pods run (the gateway's NetworkPolicy egress reaches these pods and the cluster DNS). |
| `memoryGateway.serverPodSelector` | object |  | type `"object"`; additionalProperties `{"type": "string"}` | — |
| `memoryGateway.resources` | object |  | type `"object"` | Requests and limits of the gateway pod (ephemeral-storage: the /tmp emptyDir and logs). |
| `memoryGateway.resources.requests` | object |  | type `"object"` | — |
| `memoryGateway.resources.limits` | object |  | type `"object"` | — |
| `executor` | object |  | — | The accounts that create execution pods here (the server's ServiceAccount), e.g. - {name: fabrikant, namespace: fabrikant} They get a Role limited to pods, pods/exec and reading the egress allowlist ConfigMap in this namespace. |
| `limitRange` | object |  | type `"object"` | Optional LimitRange for containers in this namespace (#414): caps execution pods at the given maximum so per-project sandbox overrides cannot exceed the deployment ceiling. Off by default. |
| `limitRange.max` | object |  | type `"object"` | Maximum per container; adjust to the deployment's sandbox limits. |
| `metrics` | object |  | — | Optional CPU/memory usage samples of step pods (issue #681): adds a Role/RoleBinding in this namespace allowing the executor service accounts get/list on pods.metrics.k8s.io. Off by default: existing setups and runs behave exactly as before. The server samples only when FABRIKANT_K8S_POD_METRICS=true as well. |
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
| `egressProxy.allowlist` | list | `[]` | — | Domains in addition to the built-in allowlist (subdomains included). The installation's one allowlist value: add a host here and run `helm upgrade`, which restarts the proxy (its filter is rendered at start). |
| `egressProxy.maxClients` | integer | `50` | type `"integer"`; min `1` | Maximum concurrent client connections (tinyproxy `MaxClients`, env `FABRIKANT_EGRESS_MAX_CLIENTS`). The default 50 was exhausted by parallel dependency downloads (uv opens ~20 connections per sync, on top of the agent session's own connections): the proxy refused new connections and the sandboxed step hung without output until its step timeout. Raise when steps download dependencies in parallel; the chat proxy (if enabled) uses the same value. |
| `egressProxy.idleTimeout` | integer | `600` | type `"integer"`; min `1`; max `86400` | Idle timeout in seconds per proxied connection (tinyproxy `Timeout`, env `FABRIKANT_EGRESS_IDLE_TIMEOUT`, 1-86400). Proxy connections only, not step timeouts or agent session limits; the chat proxy uses the same value. Lower it only if `fabrikant_egress_idle_timeouts_total` stays 0 while connections pile up. |
| `egressProxy.httpsOnly` | boolean | `false` | type `"boolean"` | HTTPS-only egress: no CONNECT tunnel to port 80 (tinyproxy renders only `ConnectPort 443`) and the proxy's NetworkPolicy allows only TCP 443, which also blocks plain HTTP on port 80. DNS and the chat MCP listener are unaffected. The chat proxy has its own `chat.httpsOnly`. |
| `egressProxy.privateHosts` | list | `[]` | type `"array"`; items `{"additionalProperties": false, "properties": {"cidr": {"pattern": "^(10\\.[0-9]{1,3}\\.[0-9]{1,3}\\.[0-9]{1,3}\|172\\.(1[6-9]\|2[0-9]\|3[01])\\.[0-9]{1,3}\\.[0-9]{1,3}\|192\\.168\\.[0-9]{1,3}\\.[0-9]{1,3})/(2[4-9]\|3[0-2])$", "type": "string"}, "ports": {"items": {"maximum": 65535, "minimum": 1, "type": "integer"}, "minItems": 1, "type": "array"}}, "required": ["cidr", "ports"], "type": "object"}` | Private-network hosts the proxy may reach on exactly the listed ports (additive NetworkPolicy for the proxy pods only, never for execution or sandbox pods), e.g. an LLM server in your LAN whose DNS name is public: - {cidr: 192.168.0.10/32, ports: [443]} Only a single host (/32) or a small prefix (/24 or narrower) and explicit ports, and only within the private ranges (10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16): loopback, link-local (cloud metadata) and other special-purpose ranges are rejected (values.schema.json). The name must also be in the allowlist above: each entry makes that host reachable for every agent whose allowlist includes it (docs/security.md). |
| `egressProxy.resources.requests.cpu` | string | `"10m"` | — | Requests and limits of the proxy pod (ephemeral-storage: Sonar S6897/S6870 — the config and /tmp emptyDirs plus the proxy's logs). |
| `egressProxy.resources.requests.memory` | string | `"32Mi"` | — | Requests and limits of the proxy pod (ephemeral-storage: Sonar S6897/S6870 — the config and /tmp emptyDirs plus the proxy's logs). |
| `egressProxy.resources.requests.ephemeral-storage` | string | `"32Mi"` | — | Requests and limits of the proxy pod (ephemeral-storage: Sonar S6897/S6870 — the config and /tmp emptyDirs plus the proxy's logs). |
| `egressProxy.resources.limits.memory` | string | `"256Mi"` | — | Requests and limits of the proxy pod (ephemeral-storage: Sonar S6897/S6870 — the config and /tmp emptyDirs plus the proxy's logs). |
| `egressProxy.resources.limits.ephemeral-storage` | string | `"64Mi"` | — | Requests and limits of the proxy pod (ephemeral-storage: Sonar S6897/S6870 — the config and /tmp emptyDirs plus the proxy's logs). |
| `networkPolicy.dns.namespaceSelector.kubernetes\.io/metadata\.name` | string | `"kube-system"` | — | Where the proxy resolves names (the cluster DNS). |
| `networkPolicy.dns.podSelector.k8s-app` | string | `"kube-dns"` | — | Where the proxy resolves names (the cluster DNS). |
| `networkPolicy.blockedCidrs` | list | `["0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16", "172.16.0.0/12", "192.168.0.0/16", "198.18.0.0/15", "224.0.0.0/4", "240.0.0.0/4"]` | — | The proxy may reach the internet on 80/443, except these ranges (private, link-local/metadata, benchmarking, multicast, reserved). |
| `networkPolicy.proxyExtraEgress` | list | `[]` | — | Further egress rules of the proxy (NetworkPolicyEgressRule), e.g. for a model server in your network. |
| `chat.enabled` | boolean | `false` | — | Deploy the chat egress proxy and the chat NetworkPolicies. |
| `chat.mcpUrl` | string | `""` | — | The chat MCP listener as the chat proxy reaches it (FABRIKANT_CHAT_MCP_URL of the server), e.g. http://fabrikant-chat-mcp.fabrikant.svc:8766. Required when enabled. With TLS on the listener (the server chart's chatMcp.tls): https://. |
| `chat.mcpCa` | string | `""` | type `"string"` | PEM of the CA that signed the listener's certificate (`ca.crt`, public): `helm test` verifies the listener with it. |
| `chat.mcpNamespaceSelector.kubernetes\.io/metadata\.name` | string | `"fabrikant"` | — | Where the listener runs: the server pods (NetworkPolicy peer of the chat proxy's egress). |
| `chat.mcpPodSelector.app\.kubernetes\.io/name` | string | `"fabrikant"` | — | Labels of the server pods. |
| `chat.mcpPort` | integer | `8766` | — | Port of the listener (the server chart's chatMcp.port). |
| `chat.allowlist` | list | `[]` | — | Domains in addition to the chat CLIs' API hosts (e.g. your Copilot plan's host). |
| `chat.httpsOnly` | boolean | `false` | type `"boolean"` | HTTPS-only egress for the chat proxy: no CONNECT tunnel to port 80 (only `ConnectPort 443`) and its NetworkPolicy allows only TCP 443, which also blocks plain HTTP on port 80. |
| `chat.resources.requests.cpu` | string | `"10m"` | — | Requests and limits of the chat proxy pod. |
| `chat.resources.requests.memory` | string | `"32Mi"` | — | Requests and limits of the chat proxy pod. |
| `chat.resources.limits.memory` | string | `"256Mi"` | — | Requests and limits of the chat proxy pod. |
| `memoryGateway.enabled` | boolean | `false` | type `"boolean"` | Deploy the memory gateway and its NetworkPolicies (sandbox pods -> gateway, gateway -> server). |
| `memoryGateway.serverUrl` | string | `""` | type `"string"` | Base URL of the fabrikant server as the gateway reaches it, e.g. http://fabrikant.fabrikant.svc:8321. Required when enabled. |
| `memoryGateway.serverNamespaceSelector.kubernetes\.io/metadata\.name` | string | `"fabrikant"` | — | Where the fabrikant server pods run (the gateway's NetworkPolicy egress reaches these pods and the cluster DNS). |
| `memoryGateway.serverPodSelector.app\.kubernetes\.io/name` | string | `"fabrikant"` | — | The memory gateway (ADR 0095, preview): a Deployment and Service next to the egress proxy. It serves the memory read tools to sandbox pods and calls the fabrikant server with its own credential. Off by default. |
| `memoryGateway.serverPort` | integer | `8321` | type `"integer"`; min `1`; max `65535` | TCP port of the fabrikant server. |
| `memoryGateway.port` | integer | `8767` | type `"integer"`; min `1`; max `65535` | Port the gateway listens on and its Service exposes. |
| `memoryGateway.tokenSecret` | string | `""` | type `"string"` | Secret in this namespace that holds the gateway credential (never a value in a manifest). |
| `memoryGateway.tokenKey` | string | `"FABRIKANT_MEMORY_GATEWAY_TOKEN"` | type `"string"`; min length `1` | Key of that Secret (the variable the gateway reads). |
| `memoryGateway.resources.requests.cpu` | string | `"10m"` | — | Requests and limits of the gateway pod (ephemeral-storage: the /tmp emptyDir and logs). |
| `memoryGateway.resources.requests.memory` | string | `"32Mi"` | — | Requests and limits of the gateway pod (ephemeral-storage: the /tmp emptyDir and logs). |
| `memoryGateway.resources.requests.ephemeral-storage` | string | `"32Mi"` | — | Requests and limits of the gateway pod (ephemeral-storage: the /tmp emptyDir and logs). |
| `memoryGateway.resources.limits.memory` | string | `"256Mi"` | — | Requests and limits of the gateway pod (ephemeral-storage: the /tmp emptyDir and logs). |
| `memoryGateway.resources.limits.ephemeral-storage` | string | `"64Mi"` | — | Requests and limits of the gateway pod (ephemeral-storage: the /tmp emptyDir and logs). |
| `executor.serviceAccounts` | list | `[]` | — | The accounts that create execution pods here (the server's ServiceAccount), e.g. - {name: fabrikant, namespace: fabrikant} They get a Role limited to pods, pods/exec and reading the egress allowlist ConfigMap in this namespace. |
| `limitRange.enabled` | boolean | `false` | type `"boolean"` | Optional LimitRange for containers in this namespace (#414): caps execution pods at the given maximum so per-project sandbox overrides cannot exceed the deployment ceiling. Off by default. |
| `limitRange.max.cpu` | string | `"4"` | — | Maximum per container; adjust to the deployment's sandbox limits. |
| `limitRange.max.memory` | string | `"8Gi"` | — | Maximum per container; adjust to the deployment's sandbox limits. |
| `metrics.enabled` | boolean | `false` | type `"boolean"` | Optional CPU/memory usage samples of step pods (issue #681): adds a Role/RoleBinding in this namespace allowing the executor service accounts get/list on pods.metrics.k8s.io. Off by default: existing setups and runs behave exactly as before. The server samples only when FABRIKANT_K8S_POD_METRICS=true as well. |

<!-- [[[end]]] -->
