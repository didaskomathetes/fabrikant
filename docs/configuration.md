<sub>📚 [Docs](README.md) › [Write loops](README.md#-write-loops)</sub>

# Configuration

Field-level reference of the spec: [spec-reference.md](spec-reference.md) (generated from
[`fabrikant-spec.schema.json`](../src/fabrikant/fabrikant-spec.schema.json), the single source of truth that
`fabrikant validate` checks against). Template for the env file: [`fabrikant.env.example`](../fabrikant.env.example).

## Environment variables

Values come from the environment or from `fabrikant.env` in `FABRIKANT_HOME` (the environment wins). Never print or
commit the values marked as secret. More on the topics: [authentication](auth.md),
[run store](runs.md#run-store-adr-0034), [agent backends](backends.md),
[security layers](backends.md#security-layers-for-agent-processes), [chat and LLM providers](chat.md#llm-copilot),
[connections](chat.md#connections-adr-0052), [worktrees](operations.md#parallel-runs-and-worktrees-adr-0028),
[deployment profile](#deployment-profile-adr-0056).

The tables are generated from `ENV_VARS` in `fabrikant/config.py` ([how](development.md)).

<!-- [[[cog gen.environment_variables() ]]] -->

### Installation and paths

| Variable | Default | Meaning |
|---|---|---|
| `FABRIKANT_HOME` | — | Home of runs and state. Unset: the current directory if it holds `fabrikant.env`, the checkout, or the XDG data directory |
| `FABRIKANT_DATA` | `FABRIKANT_HOME` | Data directory for own specs and templates |
| `FABRIKANT_PROJECTS_PATH` | — | Extra spec search path, colon-separated |
| `FABRIKANT_WORKTREES` | `$XDG_STATE_HOME/fabrikant/worktrees/<installation>` | Root of the run worktrees |
| `FABRIKANT_LANG` | `en` | Language of user-facing CLI and server messages: `en` or `de` (model prompts, system prompts and MCP instructions stay English) |
| `FABRIKANT_PROFILE` | `homelab` | Deployment profile: `homelab` or `cloud` (`--profile` wins) |
| `FABRIKANT_LOG_LEVEL` | `INFO` | Level of the process log on stderr (`DEBUG`, `INFO`, `WARNING`, `ERROR`) |
| `FABRIKANT_LOG_FORMAT` | `json` | Format of the process log on stderr: `json` (one event per line) or `text` |
| `FABRIKANT_KILL_SWITCH` | `off` | Orchestrator kill-switch on the error rate of the alert tail: `off`, `pause` (new runs held back until it re-arms) or `stop` (held back until restart) |
| `FABRIKANT_STEP_PROGRESS_INTERVAL` | `0` | Seconds between shell-step progress samples (output activity bytes/age and CPU rate, issue #673); `0` disables sampling |
| `FABRIKANT_STEP_IDLE_CPU_THRESHOLD` | `0.05` | CPU-seconds per wall second at or below which a shell step with `stale_after` counts as near idle (issue #675) |
| `FABRIKANT_STEP_IDLE_GRACE` | `5` | Seconds between SIGTERM and SIGKILL when a shell step's `stale_after` idle rule ends it (issue #675) |
| `FABRIKANT_TRIGGERS` | `active` | Server-wide trigger switch: `active` or `paused` (no trigger fires or polls and queued trigger runs are discarded; manual runs stay allowed) — useful for migrations and restores next to another instance |

### Server, authentication and API

| Variable | Default | Meaning |
|---|---|---|
| `FABRIKANT_PORT` | `8321` | Port of `fabrikant serve` (`--port` wins) |
| `FABRIKANT_HOST` | `127.0.0.1` | Bind address of `fabrikant serve` (`--host` wins); other than loopback needs `FABRIKANT_AUTH` |
| `FABRIKANT_URL` | `http://127.0.0.1:8321` | Base URL of the running API, used by the relay dispatcher and as the default for `FABRIKANT_MEMORY_GATEWAY_SERVER_URL`; not used for links to the web UI |
| `FABRIKANT_PUBLIC_URL` | — | Public base URL of the web UI; when set, links to a decision request in comments on PRs and issues (escalations), CLI output and MCP results use it, otherwise comments name the request id and chat links are relative |
| `FABRIKANT_AUTH` | `none` | Login mode: `none`, `local` or `oidc` |
| `FABRIKANT_TOKEN` (secret) | — | Bearer token for the writing API routes |
| `FABRIKANT_SESSION_TTL` | `28800` | Lifetime of a login session in seconds (at least 60) |
| `FABRIKANT_COOKIE_NAME` | `fabrikant_session` | Name of the session cookie (cookie-token characters only; a `__Host-` or `__Secure-` name needs `FABRIKANT_COOKIE_SECURE=1`); with secure cookies the default becomes `__Host-fabrikant_session` in 0.6.0 |
| `FABRIKANT_COOKIE_SECURE` | — | `1` marks the session cookie `Secure` (behind TLS) |
| `FABRIKANT_GIT_PUSH_MAX_CHARS` | `200000` | Character cap of a `git_push` decision request's patch and message together (positive whole number; larger values mean larger stored requests and a larger diff to approve) |
| `FABRIKANT_OIDC_ISSUER` | — | OIDC issuer URL (required for `oidc`) |
| `FABRIKANT_OIDC_CLIENT_ID` | — | OIDC client ID (required for `oidc`) |
| `FABRIKANT_OIDC_CLIENT_SECRET` (secret) | — | OIDC client secret (required for `oidc`) |
| `FABRIKANT_OIDC_REDIRECT_URI` | — | OIDC redirect URI (required for `oidc`) |
| `FABRIKANT_OIDC_ROLE_MAP` | — | `group=role,...` (required for `oidc`) |
| `FABRIKANT_OIDC_SCOPES` | `openid profile email` | Requested OIDC scopes |
| `FABRIKANT_OIDC_GROUPS_CLAIM` | `groups` | ID token claim that holds the groups |
| `FABRIKANT_OIDC_USERNAME_CLAIM` | — | ID token claim used as the user name first (e.g. `cognito:username`); unset: `preferred_username`, `email`, `sub` |
| `FABRIKANT_WEBHOOK_ORIGIN` | — | Origin (`https://host`) of a tunnel that may call the webhook routes; unset: off |
| `FABRIKANT_MCP_HTTP` | — | Truthy: `fabrikant serve` also serves the hosted MCP endpoint `/api/mcp` (per-user API tokens, ADR 0064); refused with `FABRIKANT_AUTH=none` |

### Runs and run store

| Variable | Default | Meaning |
|---|---|---|
| `FABRIKANT_DB_URL` (secret) | SQLite under the state directory | SQLAlchemy URL of the SQL run store (the only backend, #62); may contain a password |
| `FABRIKANT_SECRET_KEY` (secret) | a key file under the state directory | Key that encrypts stored connection secrets |
| `FABRIKANT_WORKERS` | `4` | Worker pool size for trigger runs (loops with `lane: system` use the system lane instead) |
| `FABRIKANT_SYSTEM_WORKERS` | `2` | Concurrency cap of the system lane: trigger runs of `lane: system` loops beyond it wait in the lane's own queue, never in the worker pool |
| `FABRIKANT_LAUNCHER` | `inprocess` | Substrate that executes runs: `inprocess` or `k8s-job` |
| `FABRIKANT_EXECUTION` | `inprocess` | Where runs execute: `inprocess` (the server executes them) or `dispatcher` (the server only enqueues them into the run store; `fabrikant dispatch` claims and executes them) |
| `FABRIKANT_DISPATCH_POLL_INTERVAL` | `5` | Poll interval in seconds of `fabrikant dispatch` (queued runs are claimed and started within one interval) |
| `FABRIKANT_CHECKPOINT_STORE` | `database` on Kubernetes, else `directory` | Store of durable run artifacts (ADR 0082; ADR 0075 / #141): checkpoints, workspace bundles and agent state; `directory` (files next to the run logs) or `database` (chunks in the run store); an installation setting, never a spec's; a paused run's artifacts are deleted on reject/cancel and by the scheduler's periodic orphan sweep once the run is terminal |
| `FABRIKANT_CHECKPOINT_DIR` | the runs directory | Root of the `directory` run-artifact store (on Kubernetes: a ReadWriteMany volume every run job mounts) |
| `FABRIKANT_RUN_LOG_STORE` | `database` on Kubernetes, else `file` | Store of the run logs (ADR 0083): `file` (files next to the run store) or `database` (chunks in the run store); an installation setting, never a spec's. With `database`, a run without a database log falls back to its legacy file at the `file` store location (where the file is reachable), and its first append seeds the database from that file once (#533) |
| `FABRIKANT_RUN_LOG_DIR` | the runs directory | Root of the `file` run log store (on Kubernetes: a ReadWriteMany volume every run job mounts); also the legacy-file fallback location under the `database` store |
| `FABRIKANT_STALE_HOURS` | `6` | A run still `running` after this many hours since its last start/resume ends as `error` |
| `FABRIKANT_MCP_READONLY` | — | Truthy: the MCP server offers no writing tools (the hosted endpoint: to no caller, whatever their role) |
| `FABRIKANT_MCP_ALLOW_APPROVALS` | — | Deprecated, no effect: agents never decide run gates (ADR 0078); accepted with a warning |
| `FABRIKANT_MCP_ALLOW_SPEC_WRITE` | — | Truthy: MCP clients may create `spec_change` decision requests |
| `FABRIKANT_REDACT_PATTERNS` | — | Extra redaction patterns for alert texts (slack/webhook/issue): one regex per line or `;`-separated; matches are replaced with `[REDACTED]` before an alert is posted (e.g. own subdomains) |

### Agent backends

| Variable | Default | Meaning |
|---|---|---|
| `FABRIKANT_AGENT_BACKEND` | — | Agent backend when a step names none |
| `FABRIKANT_AGENT_ENDPOINT` | — | Endpoint of the agent server (opencode) |
| `FABRIKANT_AGENT_MODEL` | — | Model when a step names none |
| `FABRIKANT_AGENT_USERNAME` | — | User name for the agent server |
| `FABRIKANT_AGENT_PASSWORD` (secret) | — | Password for the agent server |
| `FABRIKANT_AGENT_STALE_AFTER` | `900` | Seconds without progress before a session counts as stale (`stale_after` of the step wins) |
| `FABRIKANT_AGENT_ENV_EXTRA` | — | Comma-separated names of further variables passed to agent processes |
| `FABRIKANT_CODEX_SANDBOX` | `workspace-write` | Sandbox mode of the `codex` CLI (`sandbox` of the step wins) |
| `FABRIKANT_COPILOT_TOOLS` | — | Tools the `copilot` CLI may use (`tools` of the step wins) |
| `FABRIKANT_FETCH_DETECTORS` | `regex` | Comma-separated injection detectors of `fabrikant fetch` |

### LLM providers

| Variable | Default | Meaning |
|---|---|---|
| `FABRIKANT_LLM_PROVIDERS` | — | Comma-separated names of the LLM providers |
| `FABRIKANT_LLM_<NAME>_URL` | — | Endpoint of an HTTP provider |
| `FABRIKANT_LLM_<NAME>_CLI` | — | Command-line provider instead of a URL |
| `FABRIKANT_LLM_<NAME>_MODEL` | — | Model of the provider |
| `FABRIKANT_LLM_<NAME>_KEY` (secret) | — | API key of an HTTP provider |
| `FABRIKANT_LLM_<NAME>_SUBSCRIPTION` | — | Any value declares the connection's opencode account a subscription (Go) login — the sandboxed opencode backend records runs on a built-in `opencode` connection as `subscription` billing (the sandbox has no opencode login of its own) |
| `FABRIKANT_LLM_URL` | — | Single unnamed provider: endpoint (older form) |
| `FABRIKANT_LLM_MODEL` | — | Single unnamed provider: model |
| `FABRIKANT_LLM_KEY` (secret) | — | Single unnamed provider: API key |
| `FABRIKANT_CHAT_CONTEXT_TOKENS` | `8000` | Token budget (estimated) of the earlier turns a chat request sends to the model: the newest that fit; `0` sends none |
| `FABRIKANT_CHAT_MCP_URL` | — | Base URL of the chat MCP endpoint's own listener as the chat sandbox reaches it (CLI providers' tools; needs authentication) |
| `FABRIKANT_CHAT_MCP_LISTEN` | — | `host:port` of the chat MCP endpoint's own listener (only `POST /api/chat/mcp`), for the chat containers' network; needs authentication |
| `FABRIKANT_CHAT_MCP_TLS_CERT` | — | PEM file with the chat MCP listener's certificate (chain): it then speaks TLS and `FABRIKANT_CHAT_MCP_URL` must be `https://`; a renewed file is picked up without a restart |
| `FABRIKANT_CHAT_MCP_TLS_KEY` (secret) | — | PEM file with the private key of `FABRIKANT_CHAT_MCP_TLS_CERT` |
| `FABRIKANT_CHAT_MCP_CA` | — | PEM file with the CA that signed the chat MCP listener's certificate; handed to the chat containers, which trust it besides their own list (unset: only publicly trusted certificates) |
| `FABRIKANT_MEMORY_GATEWAY_TOKEN` (secret) | — | Credential of the memory gateway (ADR 0095): enables `POST /api/memory-gateway` and a run token per agent session; unset: agents cannot read memory during a run |
| `FABRIKANT_MEMORY_GATEWAY_SERVER_URL` | `FABRIKANT_URL` | Memory gateway service: base URL of the fabrikant server it forwards reads to |
| `FABRIKANT_MEMORY_GATEWAY_LISTEN` | — | Memory gateway service (`fabrikant memory-gateway serve`): `host:port` it listens on |
| `FABRIKANT_MEMORY_GATEWAY_URL` | — | Base URL of the memory gateway service as the engine reaches it, for registering session id -> run token (#632) and registering it as the opencode session's remote MCP server (`<url>/mcp`, #670); the sandbox uses the same URL, so it must be reachable from there too |

### Agent sandbox and egress proxy

| Variable | Default | Meaning |
|---|---|---|
| `FABRIKANT_SANDBOX` | off | `1`, `true`, `yes` or `on`: agents and sandboxed steps run in containers |
| `FABRIKANT_SANDBOX_RUNTIME` | `docker` | Where sandboxed executions run: `docker` or `kubernetes` (needs `FABRIKANT_SANDBOX=1`) |
| `FABRIKANT_K8S_NAMESPACE` | — | Kubernetes runtime: namespace of the execution pods (required) |
| `FABRIKANT_K8S_CONTEXT` | in-cluster, else the current context | Kubernetes runtime: kubeconfig context |
| `FABRIKANT_K8S_PROXY_URL` | — | Kubernetes runtime: egress proxy `http://host:port` (required with isolation) |
| `FABRIKANT_K8S_NETWORK_ISOLATION` | `required` | Kubernetes runtime: `required` (isolation gate and proxy) or `off` (clusters without NetworkPolicies) |
| `FABRIKANT_K8S_CHAT_PROXY_URL` | — | Kubernetes runtime: the chat egress proxy `http://host:port` of the step chart's chat profile (chat CLI pods) |
| `FABRIKANT_K8S_GATE_IMAGE` | — | Kubernetes runtime: image with `python3` for the isolation gate |
| `FABRIKANT_K8S_STARTUP_TIMEOUT` | `300` | Kubernetes runtime: seconds until an execution pod must run |
| `FABRIKANT_K8S_MAX_SECONDS` | `21600` | Kubernetes runtime: upper bound of a pod's lifetime |
| `FABRIKANT_K8S_INSTALLATION` | — | Kubernetes runtime: label of this server's pods, unique among the servers sharing the namespace (required) |
| `FABRIKANT_K8S_RUNTIME_CLASS` | none | Kubernetes runtime: `runtimeClassName` of the pods |
| `FABRIKANT_K8S_API_REQUIRED` | `true` | Kubernetes runtime: `true` = the server exits at start when the Kubernetes API is unreachable, `false` = it logs a warning and starts |
| `FABRIKANT_K8S_POD_METRICS` | `false` | Kubernetes runtime: sample step-pod CPU/memory from `pods.metrics.k8s.io` (needs the steps chart's `metrics.enabled=true` grant); off preserves the existing behaviour |
| `FABRIKANT_K8S_PULL_POLICY` | `IfNotPresent` | Kubernetes runtime: image pull policy |
| `FABRIKANT_K8S_RUN_JOB_IMAGE` | — | Kubernetes run job: image of the orchestrator container |
| `FABRIKANT_K8S_RUN_JOB_SERVICE_ACCOUNT` | `default` | Kubernetes run job: ServiceAccount of the orchestrator pod |
| `FABRIKANT_K8S_RUN_JOB_TTL_SECONDS` | `86400` | Kubernetes run job: `ttlSecondsAfterFinished` of finished Jobs |
| `FABRIKANT_K8S_RUN_JOB_CPU_REQUEST` | `100m` | Kubernetes run job: CPU request |
| `FABRIKANT_K8S_RUN_JOB_MEMORY_REQUEST` | `256Mi` | Kubernetes run job: memory request |
| `FABRIKANT_K8S_RUN_JOB_CPU_LIMIT` | `1` | Kubernetes run job: CPU limit |
| `FABRIKANT_K8S_RUN_JOB_MEMORY_LIMIT` | `1Gi` | Kubernetes run job: memory limit |
| `FABRIKANT_K8S_RUN_JOB_IMAGE_PULL_SECRETS` | — | Kubernetes run job: comma-separated Secret names for `imagePullSecrets` (references only) |
| `FABRIKANT_K8S_RUN_JOB_SECRET_ENV` | — | Kubernetes run job: JSON list of `{name, secret, key}` Secret environment references (never values) |
| `FABRIKANT_K8S_RUN_JOB_SECRET_NAME` | — | Kubernetes run job: Secret whose keys back `FABRIKANT_AGENT_ENV_EXTRA` in the orchestrator pod (forwarded as secret references) |
| `FABRIKANT_K8S_RUN_JOB_NAMESPACE` | — | Kubernetes run job: namespace the orchestrator Jobs are created in (empty: `FABRIKANT_K8S_NAMESPACE`) |
| `FABRIKANT_K8S_RUN_JOB_ENV` | — | Kubernetes run job: JSON list of `{name, value}` plain environment variables of the orchestrator pod |
| `FABRIKANT_K8S_RUN_JOB_CA` | — | Kubernetes run job: JSON `{secret, key}` Secret mounted into the orchestrator pod as the database CA certificate |
| `FABRIKANT_K8S_RUN_JOB_VOLUME` | — | Kubernetes run job: JSON `{claim, mountPath}` PersistentVolumeClaim mounted into the orchestrator pod |
| `FABRIKANT_K8S_RUN_JOB_AFFINITY` | — | Kubernetes run job: JSON label map of the server pod the orchestrator pod must share a node with (required pod affinity; empty: no affinity) |
| `FABRIKANT_K8S_RUN_JOB_EXTRA_VOLUMES` | — | Kubernetes run job: JSON list of extra Kubernetes volume specs of the orchestrator pod (references only, e.g. a Secret with a GitHub App key) |
| `FABRIKANT_K8S_RUN_JOB_EXTRA_VOLUME_MOUNTS` | — | Kubernetes run job: JSON list of extra volumeMount specs of the orchestrator container; each mount name must be one of FABRIKANT_K8S_RUN_JOB_EXTRA_VOLUMES or a reserved pod volume present in the run Job (data, db-ca) |
| `FABRIKANT_SANDBOX_IMAGE` | `fabrikant/agent-sandbox:latest` | Image of the agent containers |
| `FABRIKANT_SANDBOX_IMAGE_<NAME>` | — | Reference for an image name of a spec's `sandbox.image` or a shell/agent step's `image` (step wins; `godot` → `FABRIKANT_SANDBOX_IMAGE_GODOT`); specs name images, the deployment maps names to references, ideally digest-pinned (ADR 0054 amendment 2026-12-09) |
| `FABRIKANT_SANDBOX_MEMORY` | `4g` | Memory limit per container |
| `FABRIKANT_SANDBOX_CPUS` | `2` | CPU limit per container |
| `FABRIKANT_SANDBOX_PIDS_LIMIT` | `512` | Process limit per container |
| `FABRIKANT_SANDBOX_WORK_SIZE` | `2g` | Size of the working clone's tmpfs, counted against the memory limit |
| `FABRIKANT_SANDBOX_TMP_SIZE` | `2g` | Size of the container's /tmp volume (test runners write temp files there; also holds the uv cache) |
| `FABRIKANT_SANDBOX_USER` | the host user; `10001:10001` as root | `uid:gid` inside the container |
| `FABRIKANT_SANDBOX_NETWORK` | `fabrikant-sandbox` | Docker network of the agent containers |
| `FABRIKANT_SANDBOX_SUBNET` | `172.28.0.0/16` | Subnet of the sandbox network |
| `FABRIKANT_EGRESS_PORT` | `8899` | Host port of the egress proxy |
| `FABRIKANT_EGRESS_IMAGE` | tinyproxy, pinned by digest | Image of the egress proxy |
| `FABRIKANT_EGRESS_SUBNET` | `172.27.0.0/16` | Subnet of the egress network |
| `FABRIKANT_EGRESS_MAX_CLIENTS` | `50` | Maximum concurrent client connections of the egress proxy (tinyproxy MaxClients) |
| `FABRIKANT_EGRESS_IDLE_TIMEOUT` | `600` | Idle timeout in seconds per proxied connection of the egress proxies (tinyproxy Timeout, 1-86400) |
| `FABRIKANT_EGRESS_HTTPS_ONLY` | off | Truthy: the egress proxies render only `ConnectPort 443` (no CONNECT tunnel to port 80) |
| `FABRIKANT_EGRESS_PROXY_URL` | the fabrikant egress proxy | Proxy URL as the agent containers see it |
| `FABRIKANT_EGRESS_ALLOWLIST` | — | Comma-separated domains allowed in addition to the built-in ones |
| `FABRIKANT_EGRESS_ALLOWLIST_FILE` | — | File with further allowed domains |
| `FABRIKANT_CHAT_SANDBOX_NETWORK` | `fabrikant-chat-sandbox` | Docker network of the chat copilot's CLI containers |
| `FABRIKANT_CHAT_SANDBOX_SUBNET` | `172.29.0.0/16` | Subnet of the chat sandbox network |
| `FABRIKANT_CHAT_EGRESS_SUBNET` | `172.30.0.0/16` | Subnet of the chat proxy's bridge; its first address is where the chat MCP listener binds (Docker) |
| `FABRIKANT_CHAT_EGRESS_PORT` | `8898` | Host port of the chat egress proxy |
| `FABRIKANT_CHAT_EGRESS_PROXY_URL` | the fabrikant chat egress proxy | Proxy URL as the chat containers see it |
| `FABRIKANT_CHAT_EGRESS_ALLOWLIST` | — | Comma-separated domains chat containers may reach besides the chat CLIs' API hosts and the MCP host |

### Code hosting

| Variable | Default | Meaning |
|---|---|---|
| `FABRIKANT_ENV_FILE` | `~/.config/fabrikant/fabrikant.env` | Env file with the GitHub tokens |
| `FABRIKANT_COMMIT_VIA` | `git` | How commits are pushed: `git` or `api` (the project's `commit_via` wins) |
| `FABRIKANT_REVIEWER_LOGIN` | — | Reviewer login for the escalation check; unset: asked from `gh`, which GitHub App tokens may not do |
| `FABRIKANT_GITLAB_HOST` | `gitlab.com` | GitLab host fallback (order: URL in the step's `repo`, `gitlab_host`, URL in `github`, this variable, `gitlab.com`) |
| `FABRIKANT_GITLAB_TOKEN` (secret) | — | GitLab token (fallback for every role) |
| `FABRIKANT_GITLAB_BUILDER_TOKEN` (secret) | — | GitLab project access token for the builder (`dev`) role |
| `FABRIKANT_GITLAB_REVIEWER_TOKEN` (secret) | — | GitLab project access token for the reviewer (`reviewer`) role |
| `FABRIKANT_GITLAB_TOKEN_FILE` | `~/.config/gitlab/token` | File holding the GitLab token |

### Set by fabrikant or its tests

| Variable | Meaning |
|---|---|
| `FABRIKANT_RUN_ID` | Id of the current run, set by fabrikant in every shell step's env and every one-shot CLI agent step's env on the host and in the sandbox/step pod (a step's own `env:` wins; the shared `opencode serve` backend gets it in the prompt instead); `pr-status.py review-check`/`post-review` match the review marker's `run=` against it (#608, #623) |
| `FABRIKANT_NETCHECK_UNREACHABLE` | Isolation gate of a chat pod: `host:port` (the step proxy) that must be unreachable, set in its pod spec |
| `FABRIKANT_NETCHECK_MCP` | Isolation gate of a chat pod: the chat MCP URL that must answer through the chat proxy, set in its pod spec |
| `FABRIKANT_NETCHECK_MCP_CA` | Isolation gate of a chat pod: PEM of the CA an https chat MCP URL is verified with, set in its pod spec |
| `FABRIKANT_NETCHECK_HTTPS_ONLY` | Isolation gate check pod: `1` also proves the proxy refuses CONNECT on port 80, set in its pod spec |
| `FABRIKANT_NETCHECK_PROXY` | Egress proxy `host:port` for the isolation gate and the check pod, set in their pod spec |
| `FABRIKANT_EXECUTION_ENV_<NAME>` (secret) | Kubernetes runtime: the execution environment in the client process, kept apart from its own settings |
| `FABRIKANT_RUN_REQUEST` | Serialized run request read by `fabrikant run-job` in the orchestrator container |
| `FABRIKANT_SANDBOX_AGENT_ID` | Marker of one sandbox run on the agent's processes, used to stop all of them |
| `FABRIKANT_CHAT_MCP_TOKEN` (secret) | Chat copilot: the MCP token of one chat request, inside its sandbox container only (memory) |
| `FABRIKANT_CHAT_MCP_CA_PEM` | Chat copilot: the content of `FABRIKANT_CHAT_MCP_CA`, inside the sandbox container only |
| `FABRIKANT_HOSTING` | The spec's `hosting`, set for the shell steps of a run (`pr-status.py` chooses the same provider) |
| `FABRIKANT_GITLAB_BASE_URL` | The spec's `gitlab_base_url`, set for the shell steps of a run (`pr-status.py` chooses the same provider) |
| `FABRIKANT_PROJECT_ENV_FILE` | Marks the env file as project-specific for subprocesses of a run |
| `FABRIKANT_GH_IDENTITY` | The `github_identity` of a step (agent env or sandboxed shell), set by fabrikant: an isolated runtime keeps that identity's token fresh in the sandbox while the step runs (#573). A shell step's `env:` cannot set it (or `FABRIKANT_ENV_FILE`/`FABRIKANT_PROJECT_ENV_FILE`): validation rejects it and the sandbox env keeps fabrikant's derived value or its absence (#594) |
| `FABRIKANT_GH_WRAPPER_ACTIVE` | Recursion guard marker set by the sandbox `gh` wrapper before exec; a re-entered wrapper exits 127 |
| `FABRIKANT_PROTECTED_PATHS` | The spec's `protected_paths` (JSON), set for the agents and shell steps of a run: `python -m fabrikant.push` enforces them (ADR proposal 0078) |
| `FABRIKANT_NO_ENV_FILE` | Set (to anything) to import fabrikant without `fabrikant.env`; used by the tests |

<!-- [[[end]]] -->

Other variables fabrikant reads: `GITHUB_TOKEN` (developer identity) and `GITHUB_REVIEWER_TOKEN` (reviewer
identity), usually in the file named by `FABRIKANT_ENV_FILE`. The CLIs of the agent backends read their own
credentials. If a GitHub `git fetch` or `git push` fails (no `gh` credential helper on the host), fabrikant retries
it once with the developer token as an HTTP Basic header (`x-access-token`), passed through git's environment
configuration: the token appears neither in the remote URL nor in the process list.

## Execution mode (ADR 0102)

`FABRIKANT_EXECUTION=inprocess` (the default) keeps execution in the server process. Set
`FABRIKANT_EXECUTION=dispatcher` to make the server only enqueue run requests (manual runs from the UI, API
and chat, `fabrikant run` from the CLI, triggers, approved resumes and retries) as `queued` records in the run
store; run `fabrikant dispatch` in a separate process to claim and execute them. The CLI prints the queued
run's id and never executes the run in its own process. The UI and API keep reading run state from the
database, and stopping the server does not stop a dispatcher-executed run.

## Environment variables in step commands

A shell step command that reads `${VAR}` (or the guarded `${VAR:?message}`) needs `VAR` in the run
environment. In-process runs inherit the process environment; run-Job pods in dispatcher mode receive only the
run-Job env lists (`FABRIKANT_K8S_RUN_JOB_ENV` and `FABRIKANT_K8S_RUN_JOB_SECRET_ENV`) plus built-ins, not the
server's `envFrom` environment. Therefore every env variable a spec step references must be listed for the
run-Job pods: with the Helm chart, add its key to `existingSecret` and to `dispatcher.runJobSecretKeys` (or to
`FABRIKANT_AGENT_ENV_EXTRA` for sandboxed agent env extras, which the chart forwards automatically).
`fabrikant validate` reports missing names as warnings, and the dispatcher refuses to create the run-Job pod
(naming the missing variables) before any run work starts; an in-process run fails at setup for the same
reason.

## GitLab

fabrikant talks to GitHub or to a GitLab (gitlab.com or self-managed) through its hosting provider (ADR 0062). For
GitLab, set in the spec:

```yaml
hosting: gitlab
gitlab_host: gitlab.example.org  # or gitlab_base_url: http://gitlab.internal/api/v4
loops:
  develop:
    use: develop
    with:
      repo: group/project
      prompt_file: prompts/builder.md
      lint_cmd: make lint
      test_cmd: make test
      builder_model: builder-model
      reviewer_model: reviewer-model
      skip_blocked: false  # GitLab has no issue dependencies
```

and a token. The simplest setup sets `FABRIKANT_GITLAB_TOKEN` (or the file `FABRIKANT_GITLAB_TOKEN_FILE`) for every
role; separate builder and reviewer tokens are described below. A personal access token with the `api` scope
covers the API and git; a project or group access token used as the builder also needs `write_repository`. A
sandboxed agent reaches the GitLab host only once it is on the egress allowlist (`FABRIKANT_EGRESS_ALLOWLIST`).

**Scoped identities.** GitLab has no GitHub Apps, but a project access token has a role and scopes and acts as its
own bot user. Use one token per role for separate builder and reviewer accounts (ADR 0062 amendment 2026-12-24):

| Role | Token variable | Suggested rights |
|---|---|---|
| `dev` (builder) | `FABRIKANT_GITLAB_BUILDER_TOKEN` | Developer; `api`, `read_repository`, `write_repository` |
| `reviewer` | `FABRIKANT_GITLAB_REVIEWER_TOKEN` | Developer; `api`, `read_repository` (cannot push over Git) |

A role without its own token falls back to `FABRIKANT_GITLAB_TOKEN`, then the token file. Set both role tokens
for separate accounts; when only one is set, `fabrikant validate` warns that the other role acts with the general
token (naming the missing variable). With neither or both set there is no warning. Every write through the API
needs the indivisible `api` scope, so a reviewer token can still write issues or files through the API within its
role; only the Git push is blocked by scope. Narrowing is by role and repository scope, not by resource.

What a step receives on a GitLab project:

| Step | GitLab token in its environment |
|---|---|
| in-process step (`pr`, `pr_review`, `pr_merge`, `issue`, `git`) | none; the provider uses the role's token (`pr_review` reads as `dev` and posts as `reviewer`, the others use `dev`) |
| host `shell` step with `github_identity` | the token of that role, as `FABRIKANT_GITLAB_TOKEN` |
| `agent` step, or `shell` with `sandboxed: true`, with `github_identity` and `allow_agent_token: true` (ADR 0054) | the token of that role, as `FABRIKANT_GITLAB_TOKEN` |
| host `shell` step without a `github_identity` | never a role token; the general token as before |
| `agent` or sandboxed step without a `github_identity` | none |

Despite its name, `github_identity` selects the role on both hosts. A step of a GitLab project never receives a
GitHub token, also not through the token delivery of the sandbox runtimes; the GitHub token-expiry check does not
apply to it. `fabrikant validate` warns when an agent or sandboxed shell step opts into `github_identity` with
`allow_agent_token: true`: the sandbox then holds a static GitLab project access token that stays valid until
someone rotates it. Every GitLab token is registered for masking before use, also one read from the token file.

Project access tokens belong to one project each. Since the environment variables are server-wide, a server that
runs several GitLab projects uses group access tokens (which cover multiple projects) or the general
`FABRIKANT_GITLAB_TOKEN` alone; project access tokens in the role variables suit one project per fabrikant
installation.

`pr_merge` runs as the builder (`dev`). With a Developer builder token, GitLab's default protection (only
Maintainers may merge) refuses a merge into the default branch; set the project's **Allowed to merge** setting for
Developers so the builder can merge, rather than making the builder a Maintainer (a leaked Maintainer token could
change the protected branch).

The GitLab host is resolved in this order (first match wins): a non-GitHub URL in the step's `repo`,
`gitlab_host`, a non-GitHub URL in `github`, `FABRIKANT_GITLAB_HOST`, `gitlab.com`. A URL in `github` therefore
wins over the variable (and over the old behaviour that only looked at `gitlab_host` / `FABRIKANT_GITLAB_HOST`).
With `gitlab_base_url` the API calls go to that URL; without `gitlab_host`, a step's `FABRIKANT_GITLAB_HOST` then
names its host too.

`git fetch` and `git push` (the `git` step, `pr_review` fix rounds, run worktrees) authenticate with the GitLab token
when `origin` is an `http(s)` URL on the configured GitLab host: `gitlab_base_url` or the host resolved in the order
above. The token goes to git as an HTTP header in git's environment, not in the remote URL. Other hosts, SSH remotes
and remotes with their own credentials use git's own setup.

**Works on GitLab** (tested against GitLab CE in CI, `tests/test_gitlab_integration.py`):

- triggers `on_issue` and `on_pr` (forks skipped unless `forks: true`; `states: [closed]` includes merged merge
  requests), run retries;
- steps `git`, `pr`, `pr_review` (approval through GitLab's approve call, other verdicts as notes),
  `human_gate`, `pr_merge`, `escalation`, and `issue` (with `number: "{pr_number}"` on the merge request);
- templates: `develop` end to end (with `skip_blocked: false`, see below), `review-pr` and `escalation`.
  `pr-status.py escalation-check` and `escalate` run as the reviewer role and work on merge requests without `gh`.
  `docs`, `dogfood` and `hotfix` use the same steps but are not run end to end in CI.

**GitHub only:**

- `relay` (GitLab support is planned for 0.3.1);
- `commit_via: api` (GitHub signs the API commits);
- native issue dependencies: the `on_issue` option `skip_blocked` and the `issue` actions `block` and `duplicate_of`.
  With `skip_blocked: true` an `on_issue` poll on GitLab starts nothing: the `develop` template has the parameter
  `skip_blocked` (default `true`), set it to `false` there;
- `update_branch` of `pr_merge`: on GitLab the step merges without it, and GitLab refuses a merge that conflicts;
- merge queues (`queue` of `pr_merge`): GitLab merge trains are not supported; `queue: always` fails with a clear
  message, `queue: auto` merges directly as before;
- the other `pr-status.py` commands (`post-review`, `merge-check`, `new-comments`, `threads`, ...), which drive
  `gh`; off GitHub they exit with a message. A review prompt on GitLab writes its verdict as a merge request note
  with the review marker for `escalation-check` to find it.

**Still different on GitLab:** the engine posts `pr_review` verdicts as merge request notes (GitLab has no review
object). An approval is bound to the reviewed commit through the approve call's `sha`, so GitLab refuses it when
the head moved; a plain note has no commit binding, so for a note only the engine's head check before posting
applies (a push in between is not rejected). `list_reviews` reads the notes back, so the verdict marker keeps a
second run for the same SHA from posting another note. Inline comments are folded into the note body (no per-line
anchoring). A merge request opened by the reviewing account (own MR) gets a `COMMENT` note instead of an approval,
because GitLab refuses approval by the author; this happens when builder and reviewer share one token (the
single-token fallback), while separate role tokens make the reviewer a different account. A project whose
approval rules forbid approval by the author would otherwise refuse it.

## Minimal spec

```yaml
name: my-app
description: "Drupal 7→11 migration"
root: ~/src/my-app
max_parallel: 3                             # concurrent runs (default 3)
repo:
  branch: master
  subpath: drupal11
github: acme/my-app                         # for on_issue + github_issue alerts

notify:                                     # alert channels on (default: run_failed)
  slack: https://hooks.slack.com/services/…
  webhooks:                                 # generic: Datadog, CloudWatch, …
    - {name: datadog, url: "https://http-intake.logs.datadoghq.com/v1/input?api_key=…"}
  github_issue: true                        # on run_failed: open an issue in the repo
  issue_labels: [fabrikant]
  events: [run_failed]                      # also: [run_failed, run_passed]; run_failed includes run_exhausted

loops:
  migrate:
    description: "Drupal changes as branch + PR"
    triggers:
      - {type: on_issue, labels: [migration], poll: 300}   # new issue → loop
    steps:
      - {type: git, name: prepare, branch: "fabrikant/{issue_number}"}
      - {type: agent, name: changes, prompt_file: prompts/….md}
      - {type: shell, name: checks, cmd: "bash scripts/run_checks.sh"}
      - {type: git, name: ship, commit: {add: ["."], message: "fabrikant: …"}, push: true}
      - {type: pr, name: pr, repo: acme/my-app, base: master, title: "…", approval: true}
```

Step types: [steps.md](steps.md). Triggers and alerts: [triggers.md](triggers.md).

Duplicate mapping keys are rejected when a spec, loop template or project file is loaded: the error names the key
and both line numbers, so a repeated loop name cannot silently drop the earlier definition (with all its steps).

## Spec sources, `vars` and loop templates (ADR 0047)

**Where specs live** (first hit wins; the same `name:` in two sources is reported as an error by
`fabrikant validate`):

1. `FABRIKANT_PROJECTS_PATH` — colon-separated like `PATH` (folders with `*.fabrikant.yaml` or a repo with `.fabrikant/fabrikant.yaml`)
2. `FABRIKANT_DATA/projects` (without `FABRIKANT_DATA`: `<home>/projects`)
3. Target repos with `.fabrikant/fabrikant.yaml`, registered via `fabrikant project add <repo-path>` (without `name:` the repo folder applies, without `root:` the repo). `fabrikant project remove <repo-path>` deregisters the repository only: it does not delete the spec, the repository, local git exclude entries, or stored project data (runs, memories, pause state), and specs reachable through another source remain visible.
4. The bundled examples in `projects/`

**Paths:** a `scripts/...` path that names a helper shipped with the running fabrikant version resolves to the
packaged copy first (ADR 0107): an upgrade takes effect even if the spec directory still holds an older
same-named file, and a differing local copy produces a drift warning (`fabrikant validate`, spec loading)
while the packaged copy runs. A local copy that is the repository's compatibility shim (the thin wrapper
that locates and runs the packaged canonical helper) is treated as up to date and does not warn. A
`scripts/...` name fabrikant does not ship resolves relative to the spec file,
then relative to the installation (`scripts/...` of the factory — so keep deployment-added script names
unique); scripts a deployment adds to a spec directory stay authoritative. Other relative paths (`prompt_file`,
`prompts/...`) resolve relative to the spec file, then relative to the installation. The shell step logs every
rewritten path. On the host the trusted copy wins; this warning marks a same-named worktree file with
different content (only a sandboxed step without `github_identity` runs the worktree's own copy). Write
`$PWD/scripts/...` when the step must run the worktree's own copy (the resolver leaves that spelling alone). A
sandboxed shell step lists companion helpers of its `cmd` scripts under the step key `helpers:` (extra script
paths, resolved by the same rules; entries are literal, so substituted values never add mounts, and absolute
or `..` paths are refused).

**Spec snapshot per run** (ADR 0075 stage 2). *Stop-gap:* this exists for the 0.4.0 Kubernetes orchestrator
job and is replaced by the spec version tables of ADR 0085 in 1.0.0 (specs as immutable versions; a run then
stores a version id and hashes), when the `spec_snapshots` table is removed. When a run starts, fabrikant
stores a snapshot with the run in the run store. It holds only: the expanded spec, every `prompt_file` the
spec references, the helper scripts a step's `cmd` names literally (`scripts/name.sh`, the same rule as the
sandbox helper mounts — substituted values never add files, a path with `..` is never resolved), the explicit
`helpers:` paths of sandboxed shell steps and the
files the spec lists under the optional top-level key `snapshot_files` (paths relative to the spec directory,
for a neighbour file a named script loads). Nothing else is stored and the spec directory is never walked, so
a `.env` or key file next to a script stays out. A run orchestrator in a Kubernetes Job reads the spec from
there instead of the server's spec directory, and a resumed run always continues with its snapshot, never with
a meanwhile-changed spec.
A record paused before snapshots existed resumes against the current spec, anchoring the paused step by its explicit
name (an unnamed paused step in a changed spec, or a removed or ambiguous paused step, fails with a conflict
message instead of skipping steps). A named file that
cannot be part of the snapshot is refused at load/`fabrikant validate` time with an error naming the file and the step, instead of failing in a pod: a missing
`prompt_file` or `snapshot_files` entry (in any loop — the spec is invalid until it exists next to the spec or
via the installation/package fallbacks for prompts), an absolute `prompt_file` outside the spec directory (and
the installation/package fallbacks), a `..` reference, a symlink (also one leaving the spec directory), or a
file over the snapshot size limits (5 MiB per file, 25 MiB total, 500 files). Not snapshot content: files
bundled with fabrikant (relay prompts, packaged helpers — they ship with the job image), the spec's
`env_file` (host secrets; the orchestrator's deployment provides its own), and `scripts/...` references that
resolve nowhere (the target repo's own worktree scripts). The snapshot is taken at run start; a queued run
snapshots when it starts.

**`vars:`** — `{name}` applies throughout the spec (type-preserving if the string is only `{name}`). Other `{x}`
stay runtime variables (`{issue_number}`, `{root}`, ...; forbidden as `vars` names). `vars` may reference other
`vars` (`a: "{b}"`); cycles are an error.

**Loop templates** (`src/fabrikant/templates/<name>.loop.yaml`; bundled: `develop`, `docs`, `dogfood`, `escalation`, `hotfix`,
`review-pr`, see [templates.md](templates.md)):
`use:` + `with:`. Required parameters (`null` in the template) come from `with` or `vars`; further loop keys
override the template, `insert: [{after: <step>, steps: [...]}]` inserts steps (not together with own `steps:`).
Unknown `with` keys (neither `params` nor placeholders in the template) are an error. A second project (repo
`acme/app`):

```yaml
name: app
root: ~/src/app
github: acme/app
vars: {repo: acme/app, builder_model: claude-sonnet-5-5, reviewer_model: gpt-5.6-luna}
loops:
  develop:
    use: develop
    with: {prompt_file: develop.prompt.md, lint_cmd: make lint, test_cmd: make test}
  review-pr: {use: review-pr, with: {prompt_file: review.prompt.md}}
```

If the spec lives as `.fabrikant/fabrikant.yaml` in the repo, the prompts sit next to it
(`.fabrikant/develop.prompt.md`). `projects/fabrikant.fabrikant.yaml` is itself an instance (repo name only in
`vars`).

## GitHub identity and commits

**GitHub Apps (ADR 0010):** `scripts/gh-token-refresh.py` renews the 1h installation tokens — without arguments
the builder app (`BUILDER_APP_*` → `GITHUB_TOKEN`), with `--role reviewer` the QA app (`REVIEWER_APP_ID`,
`REVIEWER_APP_KEY_FILE`, `REVIEWER_INSTALLATION_ID` → `GITHUB_REVIEWER_TOKEN`). One cron line each, every 30
minutes, or the `deploy/gh-token-refresh*.{service,timer}` units, or the `token-refresh` loop while the server
runs. The script also writes `<KEY>_EXPIRES_AT`: a sandboxed step with `github_identity` does not start (`transient`)
when its token expires within 5 minutes, or, for a token that is not in the token file and so is never refreshed in the
sandbox, within the step's `timeout` plus 5 minutes.

**Push identity for protected paths (ADR proposal 0078):** the builder app deliberately has no `workflows`
permission: a pushed workflow runs with the repository's CI credentials before anyone reviewed it. A project with a
`decide` rule in `protected_paths` ([steps](steps.md#protected-paths-and-git_push-requests)) names a
`push_identity: <name>`, a second GitHub App configured like the others: `<NAME>_APP_ID` (client ID or app ID),
`<NAME>_APP_KEY_FILE` (PEM key) and `<NAME>_INSTALLATION_ID` in `fabrikant.env` or the server environment
(`builder` and `reviewer` are refused as names). Create the app with the repository permissions **Contents: read and
write** (and **Workflows: read and write** when a `decide` rule covers workflow files) and **Metadata: read**, no
events, and install it on the target repository. Loading the spec, starting the server and creating a `git_push`
request check that the installation reaches the repository with those permissions: a missing installation or
permission is a warning at load and an `environment` error before the request names the identity, the repository
and what is missing. No cron job: fabrikant mints its token when a human approves a `git_push` request, narrowed to
the repository and the permissions the patch needs, and keeps it in the server process only (never in a file, an
environment variable, a step or an agent). A failed mint reports GitHub's message. The code-host capability is
`SignedPush` (ADR 0076 ports); hosts without it (GitLab today) cannot use `decide`.

**CI identity for `ci_run` steps:** `ci_identity: <name>` names one more GitHub App,
configured the same way (`<NAME>_APP_ID`, `<NAME>_APP_KEY_FILE`, `<NAME>_INSTALLATION_ID`), with the repository
permissions **Actions: read and write** and **Metadata: read** only, no events, installed on the target repository
only. It must not be the push identity: an app that can write workflow files and also run them, cancel them and delete
their logs is more than either job needs. Fabrikant mints its token per call, narrowed to the repository
(`actions: write` to start, `actions: read` for each poll), in the process that executes the run: the server, or the
run Job pod, which then needs this configuration too. It keeps the token in that process only (never in a file, an
environment variable, a sandboxed step or an agent). The token itself is not limited to one workflow, GitHub has no
such permission: that only the workflow in the spec is started is enforced by fabrikant's code, and the app's
installation limits which repositories it reaches.

**Tokens per project** (GitHub-specific implementation detail, no ADR): `github_env_file: <path>` in a spec
replaces `FABRIKANT_ENV_FILE` for that project: runs, trigger polls, retry attempts, the server's handling of
`git_push` decision requests, and their subprocesses (shell steps, agent `gh`) read `GITHUB_TOKEN`/`GITHUB_REVIEWER_TOKEN` only from this file; global `GITHUB_TOKEN` env
values don't apply there (shell steps get `GH_TOKEN`/`GITHUB_TOKEN` = the project's builder token; subprocesses
recognize the override via `FABRIKANT_PROJECT_ENV_FILE`). Use it for a different app installation (other org) or
a PAT as reviewer. Refresh via cron with an env override, e.g.
`FABRIKANT_ENV_FILE=<path> BUILDER_INSTALLATION_ID=<id> scripts/gh-token-refresh.py`.
With `github_env_file`, `Provider.authenticated_login` reports an unknown login (`""`) for an installation token
(`ghs_…`) from that file, even if it renews the same configured App for another installation: the provider cannot
prove which App minted it. Set `FABRIKANT_REVIEWER_LOGIN` (for example `<app-slug>[bot]`) for `escalation-check`
there.

**Signed commits:** `commit_via: api` in a spec (default `git`) doesn't push with `git push` but rebuilds the
local commits through the Git Data API (`src/fabrikant/apicommit.py`). GitHub signs them itself for the builder
app ("Verified", author = app bot) — for repos with `required_signatures`, without keys on the host. Applies to
`git` steps (`push: true`), the fix rounds of `pr_review` and relay pushes. Agents that push themselves call
`python -m fabrikant.push [--force]` instead of `git push` (the route per project is selected via
`FABRIKANT_COMMIT_VIA`). Limits: no root commit; the local author/timestamp are lost.

## Deployment profile (ADR 0056)

`--profile homelab|cloud` (global, before the subcommand) or `FABRIKANT_PROFILE`; default `homelab`, CLI beats
env. At startup the profile selects the adapter per port (`fabrikant.profiles`): `homelab` → local store,
`cloud` → placeholder (`NotImplementedError`, until the follow-up issues land). New ports/adapters are
registered in the default registry of `fabrikant.profiles`; the business logic doesn't know the profile name (guard test
in `tests/test_profiles.py`).
