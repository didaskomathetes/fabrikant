# Changelog

All notable changes to fabrikant are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project adheres to
[Semantic Versioning](https://semver.org/). Releases are described in [docs/releasing.md](docs/releasing.md).

## [Unreleased]

### Added

- Stored chat sessions (#740): a chat in the web UI or through `POST /api/chat` keeps its earlier turns, so the
  copilot knows what "yes" answers. A session belongs to one user and one project, survives a restart, and is listed,
  opened and deleted through `/api/chat/sessions`; text and tool calls are stored masked. `FABRIKANT_CHAT_CONTEXT_TOKENS`
  (default 8000) limits the earlier turns sent to the model. Cancelling works across server processes and only for the
  user's own request. The chat agent's audit name is now `chat:<user>/<session id>`, and the requests it creates carry
  the session id.
- Start page (`#/`, shown while no project is selected) and `GET /api/start`: open decisions first, then what runs now,
  failed runs of the last 7 days that no later run took over or merged, the next planned runs and the last passed ones,
  over all projects. Projects, their tabs and an open run have a URL (`#/project/<name>?tab=&run=`) that survives a
  reload; the "Projects" link in the header is now "Start".
- Project page in tabs: **Runs & loops** shows the latest runs first, titled by the issue or PR they work on, with the
  failed step and the duration, then one compact row per loop. The project overview moved to **Setup**, the run outcome
  statistics to **Models**, pause/disable into a "⋯" menu. A click on the name of the selected project deselects it.
  The rows of `GET /api/runs` searches have `item` and `failed_step`.
- The chat MCP listener can speak TLS (#365): `FABRIKANT_CHAT_MCP_TLS_CERT`, `FABRIKANT_CHAT_MCP_TLS_KEY` and
  `FABRIKANT_CHAT_MCP_CA`, in the charts `chatMcp.tls.secretName` and `chat.mcpCa`. The chat token is then encrypted from
  the chat container to the server, and the CLI and the chat pod's isolation gate verify the certificate. A renewed
  certificate needs no restart. Off by default.
- Shell steps and one-shot CLI agents stream their stdout/stderr into the run log while the command runs, through the run-log port (ADR 0075/0083, #532), on the host, Docker and Kubernetes; output is redacted safely across chunk boundaries (a secret split between reads never reaches the log) and partial output survives timeout and cancel (ADR 0081).
- Per-project `sandbox:` overrides: a `memory` or `cpus` value that neither Docker nor Kubernetes accepts (e.g. `lots`)
  is reported when the spec is loaded instead of when a step starts, and a `memory` limit below the size of the `/work`
  tmpfs logs a warning. `cpus: "500m"` now works on Docker too. The `fabrikant-steps` chart has an optional
  `LimitRange` (`limitRange.enabled`, off by default) that caps the resources of every container (#414).
- Project overview panel (`GET /api/projects/<name>`): shows spec source/path/hash, repository/branch/root/folder,
  sandbox image and resources, worktree root, egress profile, `max_parallel`, role backends/models from vars and
  agent steps, path variables with an exists/missing hint (warning only), and environment variable names
  (never secrets); runs and decision requests link to it and show a one-line project · repo@branch · folder · spec
  summary (#642).
- Helm chart: the bundled PostgreSQL pod has its own `postgresql.nodeSelector`, `postgresql.tolerations` and
  `postgresql.affinity` values (empty by default); the top-level scheduling values still apply to the server and
  dispatcher only (#1149).
- HTTP API docs (issue #634): `GET /api/openapi.json` publishes an OpenAPI 3.1 document generated from the
  route table (method, path, description, query/body schemas and session-cookie + CSRF-header / bearer-token
  auth), and `GET /api/docs` serves a small self-hosted interactive explorer (no CDN) that the footer's
  **api** link now opens instead of `/api/health`.
- The run overview and the log tab's step bar show the run's full planned step chain from its stored spec snapshot: pending future steps, repeated steps collapsed into one step with their current round, a pulsing running step, and pass/fail/skipped states (#259).
- Run outcome statistics per loop and builder model (#939): `GET /api/projects/<name>/model-stats?loop=&since=`,
  `fabrikant_model_*` gauges on `/api/metrics`, and a sortable, date-filtered table in the project view show
  runs/passed runs, pass rate over decided runs excluding `environment`/`transient` failures, failures by step and
  `failure_kind`, review and fix rounds with reviewer attribution, cost/tokens per run and per passed run, and
  median/p95 builder-step and run durations, attributed to the builder step's recorded usage.
- Trusted kill-switch signal sources share a dedicated sample pipeline (`emit_kill_switch_sample`,
  `KILL_SWITCH_PIPELINE`, `register_kill_switch_source`) consumed by the orchestrator switch, kept
  separate from the alert tail and event counters so sample traffic cannot feed the error rate it
  measures; samples are aggregated per interval and every trusted source must sample in each one (#609).
- The `issue` step's `create` action accepts an optional `dedup_key` (substituted, empty/whitespace = off): an open issue in the same repository carrying that hidden key and written by the step's own login gets one comment with this run's title and body instead of a duplicate, and the emit variables name the existing issue; lookup/comment failures or an unknown own login fail the step without creating anything, and a truncated lookup creates the issue with a warning (#82).
- Run notes are now delivered to every LLM prompt built during a run (`agent`, `review`, `pr_review` review and fix
  rounds, `llm` and gate-fix sessions) unless the template places `{note}` itself; `extra_context: false` does not
  suppress it. A note from the run API, the CLI, the scheduler or chat is a trusted operator-instructions section; a
  note from an MCP `start_run` is delivered as marked untrusted data, and its origin is recorded with the run so it
  stays untrusted across queueing, requeue, resume, retry and replay (#597, #1197).

- CI check for dead code paths and Markdown links in accepted, non-superseded ADRs (`scripts/check-adr-links.py`,
  run as an ADR invariant in `tests/test_adr_index.py`); existing dead references on main are listed in
  `scripts/check-adr-links-baseline.txt`, so only new ones fail (#490).
- Trigger health: the project spec can set `trigger_degraded_reminder` (e.g. `7d`, `12h`, `30m`) to repeat the
  `trigger_degraded` alert after that interval while a long outage continues; off by default, so existing setups
  keep alerting once per outage (#488).
- Every new run records the resolved base sandbox image reference it started with in the run record (`sandbox_image`,
  digest-pinned when the deployment mapping is; empty when the sandbox is off or for older runs; per-step `image:`
  overrides remain in `sandbox.step_images`), stores it in the SQL run store (migration 0034), shows the effective
  step images in the run details and the API, and a golden eval refuses a baseline vs. eval image difference as an
  environment mismatch (exit 2) instead of comparing it like-for-like (#415).
- The `fabrikant` Helm chart mounts extra key and env files into the server and dispatcher pods (and passes
  them to the run Job pods) with `extraVolumes` and `extraVolumeMounts` (#358); both default to empty, so the
  rendered manifests are unchanged, and the chart README documents mounting a GitHub App private key and a
  project `github_env_file`.
- Hosting port: `Issue.author` carries the login of the issue writer on GitHub and GitLab, and
  `Provider.authenticated_login` reports the provider's own login also for a GitHub App installation token when
  the token came from the role's configured App (otherwise unknown); unknown logins never compare equal
  (`same_login` / `Issue.is_authored_by`) and an App bot keeps its `[bot]` marker, so it never equals a user of
  the same name.
- Egress tunnel failures the proxy filter let through (e.g. `500 Unable to connect`) get their own hint naming the
  possible causes (host down, name does not resolve, private address); for the agent proxy on Kubernetes a private
  address points at `egressProxy.privateHosts` (with its CIDR and port), outside Kubernetes and for the chat proxy no
  chart value is named (#1162). A bare `ERR_PROXY_TUNNEL` or another status gets a neutral hint pointing at the proxy
  log; only `403 Filtered` / `Proxying refused` keep the allowlist hint.

- `fabrikant project remove <path>` deregisters a target repository from the spec sources without deleting its spec, repository, local git excludes, run history, or pause state; removing an unregistered path fails with an error naming the path.
- The `git_push` decision-request size cap (patch and message together) is configurable with the server setting
  `FABRIKANT_GIT_PUSH_MAX_CHARS` (default 200,000 characters; an invalid value is reported and keeps the default).
  A too-large request names its size, the limit and the setting; a message over its own limit is refused with its
  own text (#345).
- Opt-in CPU/memory usage of step pods on Kubernetes (preview, #681): `metrics.enabled` in the `fabrikant-steps` chart
  adds a Role/RoleBinding (`get`/`list` on `pods.metrics.k8s.io`), `FABRIKANT_K8S_POD_METRICS=true` turns the sampling
  on; both are off by default. Peak and average values are stored next to `step_usage` (a missing sample stays unknown,
  never zero) and exported as `fabrikant_step_cpu_seconds` and `fabrikant_step_memory_peak_bytes`. Step pods now also
  carry the step name as label.
- Bundled `self-improve` loop template preview (#684): deterministic host export of recent runs, running
  runs, aggregates, KPIs, Prometheus lines, active memories, project metadata and earlier suggestions;
  a sandboxed analysis agent with no code-host token that writes falsifiable suggestions (and memory
  proposals only through the ADR 0095 file); and deterministic publish that drops invalid suggestions or
  unknown run ids, keeps at most three and writes `<data>/self-improve/<run_id>.suggestions.{json,md}`.
  The packaged helpers are `self_improve_export.py` and `self_improve_publish.py`; the trigger is manual
  by default (cron example commented) and nothing is posted to a code host.
- Memory gateway preview on Kubernetes (#671): the `fabrikant-steps` chart can deploy the optional gateway
  (`memoryGateway.enabled`, default off) with the fabrikant image, its Service, and NetworkPolicies that admit only
  sandbox pods and the engine to the gateway port and only the gateway to the server port. Both charts reference
  `FABRIKANT_MEMORY_GATEWAY_TOKEN` through a `secretKeyRef` (never a rendered value); the server chart adds
  `FABRIKANT_MEMORY_GATEWAY_URL`. The credential is excluded from agent processes, sandbox environments and session
  files. The manual cluster check is documented in `docs/memory.md`.
- Shell steps can set `stale_after` (seconds, off by default): a step whose output is silent and whose CPU stays near idle for that window ends as `timeout` with `timeout_reason: idle` (SIGTERM grace, then kill) instead of waiting for `timeout`; `timeout` records `timeout_reason: deadline`. The record keeps the last progress sample and running test nodeids; the counter `fabrikant_shell_step_timeouts_total` separates the reasons (#675).
- The published server image now installs the `oidc` extra explicitly, so `auth.mode: oidc` no longer relies on `mcp` pulling in PyJWT; the Helm and auth docs say the image supports both login modes.
- The golden eval report shows why a timed-out step of the evaluated run timed out: its `timeout_reason` (`deadline` or `idle`) and, for `idle`, the nodeids of tests still running from the step record's progress sample (#1160). The comparison, golden file format and pass/fail result are unchanged.
- `fabrikant validate` and spec loading warn when a spec uses a checkout-only path under `{fabrikant_home}`: `{fabrikant_home}/scripts/…` points at `{fabrikant_scripts}` and `{fabrikant_home}/.venv/…` at `{fabrikant_python}`, both of which also exist in the container image; existing checkout deployments keep working (warning only, no error) (#572).

### Changed

- Self-improve exports now include a step's extra records (fix/review rounds, gate retries and fix checks) in
  `runs.json` (`extra_records`) and in the step/model aggregates, grouped without round numbers (e.g.
  `review · check`); base and extra tokens/cost are counted once (#1200).
- Engine internals: step execution types its run bundle as `_Run`, gate/step outcomes are enums, and the
  step/setup traceback limits are named constants; a setup error keeps naming its failing function in the
  run log (no behaviour change).

- Approving an irreversible merge in the inbox UI, with `fabrikant approve` or with `fabrikant requests approve` now
  asks for explicit confirmation naming the merge action and head commit; the confirmation is skipped by `--yes`
  (`-y`) and when stdin is not a terminal, so scripts keep working. In the inbox, reject comes before approve and no
  longer asks for confirmation, approve and reject are visually distinct, and a note that sounds like a rejection
  warns before approving. Requests already open at the upgrade are recognised only when their merge step is named
  `pr_merge` (#661).
- The trace view groups each step's prompt, tool calls and messages into a collapsible step header (name, type,
  round, status, duration); the running step is open, review rounds show their round, and clicking a step in the
  overview or log step bar jumps to its trace header (#260).

- Run logs under the `database` store (`FABRIKANT_RUN_LOG_STORE=database`, the default on Kubernetes) fall back to
  legacy log files at the `file` store location (`FABRIKANT_RUN_LOG_DIR`, or the runs directory by default) while
  no database log exists, so pre-upgrade logs stay readable from the API, UI and live stream. The first append
  seeds the database log from the legacy file once, before the new bytes (concurrent first appends seed exactly
  once, capped at 64 MiB); an over-cap file keeps its leading bytes up to the cap even when the new append is
  rejected; once a database log exists it is authoritative and the file is no longer consulted. This supersedes
  the 0.4.0 warning that existing file logs are not migrated or shown (#533).

### Fixed

- Sandboxed agent sessions get the remote default branch (`origin/main`) in their clone, like sandboxed shell steps, so
  a repository's diff-based checks and agent hooks (`git merge-base origin/main HEAD`) no longer crash there. When the
  agent merges the tip of that ref or fast-forwards to it, the host records the published commit as the merge parent.
- A sandboxed step no longer fails in a shallow clone that cuts off the merge-base with the default branch, and a default
  branch without shared history no longer brings its whole history into the container: only its current files travel.
- A start variable named `root` no longer replaces the project root: the engine keeps the spec's root for fresh runs and resumes and logs that the variable was ignored (#1134).
- Gate fix rounds no longer commit a builder message with unrendered placeholders when the loop's git step message
  uses variables the run does not have yet; they use the neutral fallback message instead (#1201).
- Recovering a checkpoint when the remote work branch already carries part of its work and the base branch moved no
  longer ends in a rejected non-fast-forward push: the branch merges the remote work branch without rewriting its
  commits, keeps the checkpoint's unpushed work and, when the checkpoint had uncommitted changes, turns its snapshot
  back into uncommitted changes (#1198).

### Breaking changes

- Changing a connection's driver while keeping its stored secret is now refused (HTTP 400), also for LLM
  connections (e.g. from `http` to a CLI driver); enter a new secret or clear the stored one.
- Security: the `env:` of a shell step can no longer set `FABRIKANT_GH_IDENTITY`, `FABRIKANT_ENV_FILE` or
  `FABRIKANT_PROJECT_ENV_FILE`; validation rejects such a spec. Remove them and choose the identity with
  `github_identity` (#594).
- The memory gateway answers an oversized request body with HTTP 413 instead of 400 (#638).
- `compose.yaml` (local SonarQube) mounts the `postgresql` volume at another path, so an existing database is not
  visible after the update. Dump it before and restore it after, see [docs/sonarqube.md](docs/sonarqube.md) (#530).
- Four defaults that 0.4.2 announced with a warning now change; the setting in brackets keeps the old behaviour:
  - `hotfix` template: a person approves every merge, not only a critical change, and the loop is tier 1
    (`gate_always: false` with `tier: 2` on the loop; [docs/templates.md](docs/templates.md#hotfix)).
    **Loops that already set `gate_always: false` for 0.4.2 must add `tier: 2`**: without it nobody approves a
    non-critical hotfix. `fabrikant validate` and the server log warn about such a loop.
  - Kubernetes sandbox: the server exits when the Kubernetes API is unreachable at startup
    (`FABRIKANT_K8S_API_REQUIRED=false`).
  - `wait-ci` fails when a required check has not started five minutes after the others (`--missing-grace 0`).
  - Relay's verify command on the host (without the sandbox) gets no hosting token
    (`relay.verify_host_tokens: true`; [docs/relay.md](docs/relay.md)).

### Added

- The opencode agent backend registers the memory gateway as a remote MCP server for a session when reading is
  allowed (ADR 0095, #670): the URL is built from `FABRIKANT_MEMORY_GATEWAY_URL` and the config carries only the
  opaque session id in the `X-Fabrikant-Memory-Session` header, never the gateway credential or run token. The
  prompt names the read tools only in a session that has this entry. Without a gateway, with `memory: false`, with
  `access: {memory-read: forbidden}` and for every other backend nothing changes.
- The shipped dogfood spec now publishes the develop test coverage report and tree stamp as step artifacts, checks out the PR head before the sonar-pr scan, and consumes those artifacts in the scan so a later PR analysis on the same tree reuses the report instead of rerunning the Python tests. The scan and its comment run the trusted scripts, not those of the pull request (#1130).
- Opt-in structured test progress for shell steps (`report_log: <path>` or `true`, issue #674): a JSON-lines report in the session directory adds tests started/finished and currently running nodeids to `step.progress` events, including concurrent workers (pytest-xdist). Write it with the bundled pytest plugin (`pytest -p fabrikant.pytest_plugin --fabrikant-report-log=<path>`) or use pytest's `--report-log` format; `test_start`/`test_end` entries accept `nodeid` and optional `duration`. Only the structured file is read (never console text); a stale pre-existing file is ignored until rewritten or appended to, malformed lines are ignored with a warning, and exceeding the file size cap clears the running nodeids and marks `report_truncated` instead of freezing them. Effective `sandboxed: true` steps do not read the host worktree report and warn when `report_log` is set.
- Step artifacts of a terminally finished run with a push branch are retained in a branch-scoped namespace for 30 days before the run-scoped copies are deleted; paused runs keep them run-scoped until they end (#1128).
- Consumer steps fall back to branch-scoped step artifacts when their run-scoped entry is missing: the branch is resolved from the run's bound push branch, the PR head branch in context, or the code-host provider; the run log names the source and validation stays bound to the exact tree hash (#1129).
- Opt-in shell-step progress sampling (`FABRIKANT_STEP_PROGRESS_INTERVAL`, default `0` = off) emits `step.progress` events with output byte counts/output age and CPU rate, exposed as live Prometheus gauges `fabrikant_step_last_output_age_seconds` and `fabrikant_step_cpu_rate` (ADR 0091/0088, #673). No output text is stored in events; an unavailable CPU source is reported as unknown, never zero. The series are removed when a step ends; under `FABRIKANT_LAUNCHER=k8s-job` they stay in the run Job process and are not visible in the server's `/api/metrics` (see `docs/metrics.md`).
- `claude_code` agent connections authenticate with their own secret when their explicit `auth_mode` is set:
  `api_key` sends it as `ANTHROPIC_API_KEY` (the secret must start `sk-ant-api…`), `subscription` as
  `CLAUDE_CODE_OAUTH_TOKEN` (the secret must not). The mode is stated on the connection (Settings → Connections)
  and never guessed from the secret; saving refuses a secret that does not fit. For those steps
  the server-wide Claude routing (`ANTHROPIC_*`, `CLAUDE_CODE_USE_*` provider switches such as Bedrock or Vertex,
  `AWS_BEARER_TOKEN_BEDROCK`, the other auth variable) stays out of the agent env, and billing follows the mode
  (`api` or `subscription`). Steps without a connection secret keep the server's auth
  ([docs/backends.md](docs/backends.md#claude_code)).
- GitLab supports separate project access tokens for builder and reviewer:
  `FABRIKANT_GITLAB_BUILDER_TOKEN` (`dev` role) and `FABRIKANT_GITLAB_REVIEWER_TOKEN` (`reviewer` role), each
  falling back to `FABRIKANT_GITLAB_TOKEN` / the token file. On GitLab, `github_identity` selects the role
  (`dev` or `reviewer`) and GitLab steps receive the role's token as `FABRIKANT_GITLAB_TOKEN` without any GitHub
  token; `pr_review` and `pr-status.py` use the reviewer role, the other in-process steps the builder role;
  `pr_merge` still runs as the builder, so Developers need GitLab's "Allowed to merge" for the default branch.
  `fabrikant validate` warns when only one role token is set or a sandboxed step opts into the static GitLab token.
  `review-pr`'s `escalation-check` now runs as the reviewer identity on both GitHub and GitLab; without a
  token for the reviewer role (on GitHub `GITHUB_REVIEWER_TOKEN`; on GitLab the reviewer role token or its
  general fallback) it fails before the command runs (non-gating), so a stalled PR is no longer escalated
  ([docs/configuration.md](docs/configuration.md#gitlab)) (#928). The GitLab host is chosen in the order a
  non-GitHub URL in the step's `repo`, `gitlab_host`, a non-GitHub URL in `github`, `FABRIKANT_GITLAB_HOST`,
  `gitlab.com`; a `github` URL now wins over `FABRIKANT_GITLAB_HOST`, and an unreadable host in `github` is a
  validation error instead of falling back to `gitlab.com`.
- `/api/kpis` and `/api/metrics` report gate-fix and `pr_review` fix rounds per loop and per step, with
  per-round durations. The counts come from stored extra-step records (`kind`), never from summary text.
  Extra-record names are always fixed English (`<step> · fix N`, `· retry N`, `· round N`, `· check N`)
  in every language; rounds stored earlier under German names keep their names and are not counted (#682).
- `pr_review` accepts `escalate_on_fix_failure: true` (default `false`): a red `fix_checks` posts an `exhausted`
  escalation marker comment and adds the project's escalation label, so the escalation step opens a `human_input`
  request; nothing is committed or pushed (#940).
- The `develop` and `hotfix` templates accept the opt-in `escalate_on_fix_failure` parameter (default `false`):
  when set to `true`, a check that is red after a fix round posts an escalation comment on the pull request and adds
  the escalation label; the run still ends `outcome` and nothing is pushed. It needs an `escalation` loop whose
  `item_label` is the `pr_label` of these pull requests; validation warns when no escalation
  loop would start for them.
- `fabrikant validate` warns when a `review` or `pr_review` step declares the same model as the last top-level
  `agent` step before it, which the run would refuse; the spec still loads (#71).
- `on_alert` accepts `source: datadog`: fabrikant polls an allowlist of Datadog monitors and starts one run per
  trigger of a monitor group, also when the alert recovered before the poll. It needs no public address, only an
  access token in an env variable (`token_env`); see [triggers](docs/triggers.md) (#266).
- `on_slack` reads a message's blocks and attachments as alert text, not only its `text`: integration bots that
  post with an empty `text` now start runs, and `pattern` matches e.g. an attachment title (#933).
- `sandbox.cpu_request` and `sandbox.memory_request` in a project spec set the Kubernetes requests of its sandbox
  pods (default as before: `100m` and `128Mi`), so the scheduler can account for their real use. Validation refuses a
  request above its limit; the Docker runtime ignores them ([docs/steps.md](docs/steps.md#sandbox-resources-sandbox)).

### Changed

- Local Docker/Podman installs with the sandbox enabled ensure the egress proxies at server start and before every
  sandboxed step (agent, shell, CLI-backed `llm` and relay verify): a stopped proxy is started once, a running proxy
  is never recreated, and a proxy that cannot be ensured fails the step as `environment` before the agent or command
  starts. `/api/health` now exposes the local proxy state and reports `status: "degraded"` while a configured proxy
  is down. Installations that configure their own sandbox network or proxy URL are unchanged; Kubernetes and
  installations with the sandbox off are unchanged.
- Alert deduplication and `issue` step `create_from_file` now share one issue lookup that pages through the
  hosting provider, skips pull requests and can be limited to issues by a given author; behaviour and page limits
  are unchanged (#1165).
- `pr_review` with a GitHub App reviewer now recognises its own pull requests and the reviews it already posted:
  an App reviewing its own PR posts a `COMMENT` review instead of `APPROVE`/`REQUEST_CHANGES`, and a repeated
  review for the same run and head SHA is skipped (previously `GET /user` failed for installation tokens and both
  checks stayed inactive).
- The agent sandbox image is based on Node 26 instead of Node 24. The Node 26 image no longer contains `yarn` and
  `corepack`; `npm` and `npx` stay. If a lint or test command of a target repository calls `yarn` or `corepack`,
  install them in your own image on top. The change applies once you rebuild the sandbox image, and images built on
  top of it, such as the Godot image, need a rebuild too.
- Agent sandbox image: claude-code 2.1.353, codex 0.179.0 and copilot 1.0.129. codex now skips a repository's
  `.codex/config.toml` and its MCP servers, because no folder is trusted in the container.
- Five defaults change in 0.6.0. Until then the old behaviour stays, a warning names the setting, and setting it
  chooses either behaviour now:
  - `pr_merge`: when a commit marks a breaking change and the pull request text does not, `breaking_mismatch: ask`
    lets a person decide before the merge. The default is `host`, the old behaviour: merge, list the commits in the
    run log, and let the host write the squash text. With `pr`, `ask` and `commits` a direct squash merge uses the
    title and body of the pull request as its text; if the repository takes the squash text from the commits, their
    breaking markers then only reach the base branch with `commits`. The `develop` and `hotfix` templates take the setting as a
    parameter (#994).
  - Session cookie: `FABRIKANT_COOKIE_NAME` sets the name, for example one per installation on the same host. With
    `FABRIKANT_COOKIE_SECURE=1`, `__Host-fabrikant_session` is recommended and becomes the default (#1126).
  - `run_loop` called from Python: `claim=True` takes a run slot for the call and raises `RunRefusedError` (exported
    from `fabrikant`) without a free one. Callers that already hold a claim pass `claim_held=True` (#72).
  - Template retries: with `template_retry: true` in the project, loops of the bundled templates repeat runs that
    failed as `interrupted` or `transient`: `develop` and `hotfix` up to 3 more times, `docs` and `dogfood` once. Each
    retry can cost additional model usage. `fabrikant retry-backfill` then covers their failed triggers too. A
    `retry:` block of the loop or project replaces the default, and loops with a cron trigger get none
    ([docs/templates.md](docs/templates.md#default-retry-policy), #68).
  - `auth_mode` for a `claude_code` secret (`api_key` or `subscription`), on a connection or next to a step's
    `password`: without it the secret stays unused and the server's Claude login applies, as before. A step whose
    `password` has no mode uses its connection's secret instead, if that has one. From 0.6.0 a secret without a mode
    is an error (#878).

### Fixed

- The agent step `timeout` now covers the whole step instead of each attempt (#384). A stale or failed attempt
  that restarted the session used to give the retry a fresh, full `timeout` budget, and the retry backoff was not
  counted against the deadline, so attempts and their backoff could overrun the configured timeout by many minutes
  before a final hung attempt reported it. Retries and their backoff now share one deadline, and no new session
  starts once it is used up. A timed-out agent step now has the status `timeout` instead of `fail` in the run
  record and the `step_done` event.
- Git network commands whose TLS handshake fails or is aborted (GnuTLS and OpenSSL wordings) are classified
  `transient` and retried instead of failing the run at once; certificate problems keep the `environment` class
  (#1199).
- Chat CLI providers on Docker are refused with a clear message naming the fix (turn authentication on with
  `FABRIKANT_AUTH=local` or `oidc`, set `FABRIKANT_CHAT_MCP_LISTEN` and `FABRIKANT_CHAT_MCP_URL`, then run
  `fabrikant egress start`) when the chat egress profile is not deployed (`FABRIKANT_CHAT_MCP_URL` unset, notably
  with `FABRIKANT_AUTH=none`) and no chat network of your own is set (`FABRIKANT_CHAT_SANDBOX_NETWORK`), instead of
  failing in the sandbox with `network not found` (#440).
- `fabrikant egress start` now explains how to use an existing egress or sandbox network whose subnet differs: the error names the network's subnet, the expected subnet and the profile's `FABRIKANT_*_SUBNET` variable with the value to set, while still offering `docker network rm` as the alternative (and warning that another instance may be using the network); a wrong `internal` flag or a network without a subnet never suggests the variable.
- Resuming a paused run whose record predates spec snapshots matches the paused step by name in the current spec instead of skipping by index: removing an earlier step no longer skips the paused step and later steps, and an unnamed paused step in a changed spec, or a removed or duplicated paused step, fails with a conflict message naming the step and loop (#67).
- `git_push` decision requests use the project's own token file (`github_env_file`) when the server checks, shows,
  applies or recovers them. Without a global token the stale check failed with "could not read Username" and an
  approval was refused. For a project with its own token file, a global `GITHUB_TOKEN` no longer counts for these
  requests, as in runs and trigger polls: the file must contain a valid `GITHUB_TOKEN` (#1047).
- Rebuilt commits of a shallow sandbox exchange keep their original author, committer, email addresses
  and dates instead of the sandbox identity and the current time (#1114).
- `pr_review` fix rounds on another `fix_backend` no longer inherit the builder's model or variant. Without
  `fix_model`, the model comes from that backend's default connection (else the server's configuration);
  `fix_model`/`fix_variant` still win (#1107).
- `pr_review` fix rounds run on the connection the last `agent` step used, no longer on the reviewer's endpoint and
  credentials with the builder's backend. Loops without an `agent` step keep the reviewer's connection
  ([docs/backends.md](docs/backends.md#connection-of-a-fix-round)).
- `FABRIKANT_AGENT_PASSWORD` reaches the `opencode` backend only. With another backend in `FABRIKANT_AGENT_BACKEND` it
  is ignored.
- An agent session that ends with exit 75 and no other stated cause (e.g. a lost Kubernetes sandbox) is `transient`
  and restarts within the step's `retries` instead of failing as `unknown`; steps with a `github_identity` are not
  restarted for it. A temporary DNS failure of the egress proxy host now exits with 75 instead of 125 (#1012).
- The quality reports request only metrics the SonarQube instance defines. Since the new-code cognitive
  complexity was added, a main/branch scan on an instance without that metric failed with "report data not
  fetchable" and the PR report lost every measure; an undefined metric now shows as not measured.
- An agent session whose push or reply GitHub rejected (expired or invalid token) no longer passes: it is retried with
  a fresh token and otherwise fails, and a sandboxed step does not start with a token that would expire under it (#534).
- `pr_review`: a fix round paused on the human gate resumes with the persisted findings and head instead of
  re-reviewing the approved head (the human's note still reaches the resumed fix); after its fix push the stale
  approved-head binding is dropped so a later `pr_merge` does not fail as "approval stale" (#593).
- `pr_review`: a fix round whose builder committed its fix is detected by a moved `HEAD` and pushed through the
  push policy after the fix checks, instead of pausing as a no-op; remaining uncommitted changes are committed on
  top of the builder's commit (#457).

## [0.4.2] - 2026-12-25

0.4.1 changed the behaviour of existing setups in four places. This release makes each change optional: the 0.4.0
behaviour is the default again, a warning says what 0.5.0 changes, and a setting chooses either behaviour now.

### Changed

- `hotfix` template: a person is asked before the merge only for a critical change again, and the loop is tier 2.
  `gate_always: true` (with `tier: 1` on the loop) asks before every merge
  ([docs/templates.md](docs/templates.md#hotfix)).
- Kubernetes sandbox: an unreachable Kubernetes API at startup is logged as a warning and the server starts, without
  the long wait of 0.4.0. `FABRIKANT_K8S_API_REQUIRED=true` makes the server exit instead.
- `wait-ci` waits the whole timeout for a required check that has not started and warns after five minutes.
  `--missing-grace SECONDS` fails after that time instead. A pull request that conflicts with its base fails at once
  only while required checks are outstanding.
- Relay's verify command on the host (without the sandbox) gets the host environment including hosting tokens again.
  `relay.verify_host_tokens: false` removes them and is recommended ([docs/relay.md](docs/relay.md)).

## [0.4.1] - 2026-12-25

Four entries below change the behaviour of existing setups: the server exit without the Kubernetes API (#565), the
`hotfix` gate, the five-minute grace of `wait-ci` (#910) and the verify command without tokens (#1106). 0.4.2 makes
them optional.

### Changed

- With the Kubernetes sandbox, the server exits with an error that names the API endpoint and likely causes when the
  Kubernetes API is unreachable at startup, instead of hanging without a log line (#565).

### Fixed

- An alert text whose redaction fails is withheld instead of sent unredacted (#1088).
- `reply-pr` runs take part in the durable checkpoint, so work on a pull request branch survives a failed or killed
  run (#590).
- A run that pauses no longer overwrites shared agent state that another run changed in the meantime (#50).
- A run resumed after an approved push continues on the pushed state of the branch (#339).
- Runs waiting while a project is paused keep their trigger claim (#63) and their priority (#1043).
- A trigger outage that lasts longer than 30 days stays visible (#1037).
- A timeout ends the whole process group of network git commands (#976) and of relay's verify command on the
  host (#975).
- A nested git repository without commits no longer breaks staging; it is skipped and reported (#66).
- `labels: "a,b"` on a `pr` step is read as two labels instead of single characters (#1071).
- `codex exec` runs with an explicit approval policy (`never`), so unattended runs do not wait for an approval (#1059).
- `fabrikant egress status` reports the filter of the running proxy and says when it differs from the
  configuration (#59).
- Global memory scopes are labelled as applying to every project in the web UI (#437).
- Target-repo spec changes work on GitLab: the adapter's `commit_files` sends `update` for a file that already
  exists at the start revision instead of always `create`, which GitLab refused (#372).
- The `hotfix` template now waits for a person before every merge: its `human_gate` uses the new `always: true`
  option and the loop runs at tier 1, so a non-critical change still pauses and a critical change asks once
  before the merge (naming its reasons) instead of again at the tier gate after it.
- Relay's verify command on the host (without the sandbox) no longer sees GitHub or GitLab tokens or any
  token-file variable, also not with a project `github_env_file`; it matches the sandbox path and keeps
  `PATH`, `HOME` and the hosting selection (#1106).
- Text masking now covers Amazon Bedrock API keys (long-term `ABSK...` and short-term
  `bedrock-api-key-...`), and `AWS_BEARER_TOKEN_BEDROCK` is treated as a secret env name (#720).
- `wait-ci` now fails at once when the PR conflicts with its base and reports a required check that never
  starts by name after a five-minute grace, without pushing a re-trigger commit (#910).
- The server and agent-sandbox images now install the GitHub CLI (`gh` 2.108.0) from its official release,
  pinned and verified by SHA-256 per architecture instead of Debian's 2.46 package: `gh api --paginate --slurp`
  and other commands added in gh 2.48+ work in containers (#571).

## [0.4.0] - 2026-12-21

### Breaking changes

These changes were not marked when 0.4.0 was released; read them before upgrading from 0.3.x.

- **`fabrikant approve|reject` only records the decision** (ADR 0099, #612): the run is resumed by the
  server's resume worker (or the dispatcher), never in the CLI process. Without a running `fabrikant serve`
  an approved run waits until the next server start. `--wait [--timeout]` follows the run.
- **Run logs on Kubernetes default to the database** (`FABRIKANT_RUN_LOG_STORE`, ADR 0083): logs written to
  files before the upgrade are not migrated and no longer shown. Set `FABRIKANT_RUN_LOG_STORE=file` to keep
  them (run Jobs then need a shared volume). A run log is capped at 64 MiB.
- **Specs with duplicate YAML keys are refused** (#699); before, the last duplicate silently won. Run
  `fabrikant validate` and remove the duplicates.
- **Each run snapshots its spec** (#522): a `prompt_file` outside the spec directory, symlinks and `..`
  references refuse the run; list extra neighbour files in `snapshot_files`.
- **Runs whose commands reference unset env variables are refused at start** (#844): `${VAR}` / `${VAR:?}`
  in `cmd`, `verify` or `fix_checks` must be provided by the run environment (use `${VAR:-default}`
  otherwise; on Kubernetes list them in `FABRIKANT_K8S_RUN_JOB_SECRET_ENV` / `dispatcher.runJobSecretKeys`).
- **`run --var` / `POST /api/runs` refuse names that are spec `vars:` keys** (ADR 0100): the CLI exits
  non-zero, the API answers 400 (see Fixed below).
- **Replay and golden eval refuse runs without a recorded sandbox environment** (#880): that is every run and
  golden recorded before 0.4.0. Pass `--allow-unknown-environment` or re-capture the goldens; the eval now also
  flags vacuous passes.
- **No host fallback when a loop's sandbox image cannot be resolved** (#887): the run fails instead of running
  on the host.
- **Process logs on stderr are JSON by default** (ADR 0091): `FABRIKANT_LOG_FORMAT=text` restores text.
- **Review markers are matched per run** (ADR 0094, #608/#610): a retry or a new run posts its own review for
  the same head instead of passing on an earlier run's marker.
- **Pause states, branch overrides and the active LLM move into the run store** (migrations 0018–0020): the
  legacy `state/*` files are renamed `*.migrated`. A downgrade to 0.3.0 loses them unless they are renamed
  back, so back up first.
- **`pr_merge` deletes the work branch after a merge by default** (`delete_branch: true`, #558); set
  `delete_branch: false` to keep it.
- **A timed-out shell step keeps its declared `failure_kind`** (ADR 0101, #688), which changes retry and
  fix-round handling.
- **`scripts/pr-status.py` reasons, markers and verdicts are English** (#582; `rot:` became `red:`, new `code`
  field): specs that match the old German text must switch to `code`.
- Smaller behaviour changes: a run whose lease expired is reaped as `interrupted` at once (ADR 0099); a second
  run on an issue starts from the default branch instead of a stale local branch (#810); a one-shot agent
  session silent for the stale window fails (see Changed below).

No env variable, API route, CLI command or flag, or Helm value was removed or renamed.

### Added

- Dispatcher mode (ADR 0102): `FABRIKANT_EXECUTION=dispatcher` makes the server only enqueue runs, and
  `fabrikant dispatch` (Helm `dispatcher.*`, with RBAC) claims and executes them; in this mode `fabrikant run`
  enqueues and exits (#820).
- Kubernetes run Jobs (#797): `FABRIKANT_LAUNCHER=k8s-job` runs each run's orchestrator as a Job
  (`fabrikant run-job`, the `FABRIKANT_K8S_RUN_JOB_*` settings), pinned to the server's node; runs survive a
  server restart or pod deletion (#854), and a killed run Job books its run as interrupted (#848).
- Cancel (ADR 0098, #627): `fabrikant cancel` and `POST /api/run/<id>/cancel` stop a running or paused run
  and remove its run Job and pods.
- A paused run's workspace and agent state are stored in the run-artifact store, so approval resumes it in a
  fresh process; reject and cancel clean them up (#141).
- Gate fix rounds (ADR 0097, #617): `fix_round:` on a lint or test gate lets the builder agent fix an
  `outcome` failure and re-runs the gate; a retry reuses the PR gate approval (ADR 0104, #775).
- Project memory for agents through the memory gateway (ADR 0095): `fabrikant memory-gateway serve`, spec keys
  `memory:` and loop `access:`; agent proposals are filed as `memory_change` requests.
- Observability (ADR 0091): event pipeline and process logging (`FABRIKANT_LOG_LEVEL`, `FABRIKANT_LOG_FORMAT`),
  kill switch (`FABRIKANT_KILL_SWITCH`), `/api/observability/alerts`, `/api/observability/kill-switch`,
  `/api/sessions` and `/api/run/<id>/live`.
- Spec keys `artifacts` / `inputs` (step artifacts such as coverage reuse, #708/#807), `snapshot_files`,
  `result_branches` and `delete_branch`.
- Egress proxy limits `FABRIKANT_EGRESS_MAX_CLIENTS` and `FABRIKANT_EGRESS_IDLE_TIMEOUT` (chart `maxClients`,
  `idleTimeout`), ephemeral-storage limits for the proxy and database pods, and `service.nodePort`.

- CI builds the agent sandbox and its Godot derivative and checks their bundled tools on changes to either image.
  The base image sets its default home to `/home/agent` so the bundled OpenCode CLI starts under the numeric user.

- Explicit `helpers:` step key for sandboxed shell steps (ADR 0103): a template-only list of
  companion script paths resolved like `scripts/...` command references (bare names live under
  `scripts/`, `./name` at the spec root; substituted values never add mounts and absolute or `..`
  paths are refused) and mounted read-only next to the referenced scripts and stored in the spec
  snapshot.
- Run history and run view show who started a run and through which channel (`started_by`, ADR 0030): "by dom
  via MCP", "by alice via CLI", "by dom" for the web UI; the run overview also lists the note, the run it retries
  or replays, and who approved or rejected it. The history search matches `started_by` too, and its rows carry it.
- Hosted MCP profile (ADR 0064, #589): with `FABRIKANT_MCP_HTTP=1` and authentication on, `fabrikant serve`
  serves the MCP tools over streamable HTTP at `/api/mcp` for any MCP client with a personal API token
  (`fabrikant token create|list|revoke`, `/api/tokens`): hashed at rest, optional expiry, revocable from the next
  call. A token is void after a password change or re-creation of its user; with an OIDC login
  only admins manage tokens. Each call is checked against the token user's ADR 0030 role and audited as `mcp:<user>`
  ([docs/mcp.md](docs/mcp.md#hosted-profile)).
- Loop template `bugfix-hitm` (human in the middle): bug issue → agreed failing test → root cause → fix →
  checks → cross-model review → pull request, with an engineer gate after the test, the root cause and the review.
  The agreed test is pinned: the run fails if the fix changes it. It never merges.
- Flow map (`#/flow/<project>`): the project's loops as a graph — triggers, hand-offs between them, external
  entries and exits, the memory attached to each loop — from the step specs alone, with certainty per edge
  (solid = certain, dashed = possible) and a per-loop step drill-down (ADR 0092, #562). New endpoint
  `GET /api/projects/<name>/flow`.
- `/api/metrics` exports per-step durations, agent-backend sessions, attempts, tokens, tool calls and time to
  first token, and egress requests and denials per host (#284, [docs/metrics.md](docs/metrics.md)). Egress bytes
  per host are not exported yet.

### Changed

- The SonarQube analysis covers the infrastructure code too (#756): `[tool.sonar] sources`
  spans `src`, `scripts`, `deploy` (the Helm charts), `.github` and the root `Dockerfile`/
  `compose.yaml` — the Kubernetes/Docker/YAML rules report on the charts and Dockerfiles, and the
  shellcheck/hadolint/actionlint findings of `scripts/lint.sh --reports` land as external issues
  instead of being dropped on files outside `sources`. Files the test run does not measure stay out
  of coverage (`sonar.coverage.exclusions`), so the coverage figure does not drop.
- An agent step polls its session after 0.5 s and then doubles the pause up to 15 s, instead of always
  waiting 15 s: a short session ends its step sooner.
- One-shot agent backends judge staleness by the time since the last output byte, not the session's age,
  and `opencode_cli` and `claude_code` no longer opt out (ADR 0081, #466): a silent session fails
  retryable and `step.retries` restarts it. The window is the step's `stale_after` (default 900 s),
  floored at 1800 s for those two backends, which can be silent while working; `stale_after: 0` disables
  the check. A step whose timeout is shorter than the window still ends at the timeout.

### Fixed

- Host-side git steps (`ship`, review and gate fix rounds) no longer fail with "Author identity unknown" on a
  fresh installation, e.g. in a Kubernetes run Job pod: without `GIT_AUTHOR_*` / `GIT_COMMITTER_*` and without
  `user.name` / `user.email` in git config they commit as fabrikant's local identity (#888).
- Follow-ups to PR head binding (#809): a PR gate whose PR number or repository cannot be resolved fails closed too
  (a `pr_url`-only run on a spec without `github` no longer opens unbound); gate PR resolution prefers the gate's own
  PR link over the mutable `pr_number`; a cancel during the head read is no longer a transient error; `step_run` gate
  subjects keep only `head_sha`; and `pr_merge` accepts a head reached through the run's own update-branch edges.
- Sandboxed agent results that merge another branch (e.g. the default branch into a PR branch) keep the
  merge instead of squashing it into the run's commit: the host commit gets the merge's parents, so the push
  policy's `git_push` request contains only the round's own change (#832).
- Compatibility shims for packaged helpers no longer produce a permanent script-drift warning in
  `fabrikant validate` (ADR 0107, #824).
- Run Job pods take over the server's sandbox limits (`FABRIKANT_SANDBOX_MEMORY`, `_CPUS`, `_PIDS_LIMIT`, `_USER`,
  `_WORK_SIZE`, `_TMP_SIZE`): their execution pods no longer fall back to the defaults, where a 1g `/tmp` got
  test steps evicted mid-run (#828).
- A run paused at a gate releases its local branch while keeping its worktree and changes: HEAD is detached at the
  same commit, so another run can check out, commit and push the same PR branch. Resuming re-attaches the branch
  when free (or stays detached at the saved commit when another worktree holds it), and a resumed merge step still
  reports a PR head moved by the other run (#709).
- A run paused on a branch origin already carries no longer saves a same-tree re-commit of the published head as
  its pause artifact: the published head (synced best effort, so a stale tracking ref cannot hide it) stands
  instead, so the resumed branch does not diverge from the remote by SHA and its next push — which requires the
  remote head as an ancestor — no longer refuses forever (#850). A squash refusal that still sees a divergence
  names the local head, the remote head and the merge-base.
- PR merges are bound to the head the run's gate approved (#620, ADR 0105): a gate records the approved PR
  number and head (`pr_approved_head_number`, `pr_approved_head_sha`), and `pr_merge` merges or enqueues only that
  head (or the update-branch commit the step made from it), failing `outcome` as "approval stale (head moved
  X → Y)" on a foreign push. A gate whose PR head cannot be read when it opens fails closed (retryable) instead
  of opening unbound. This also covers manual runs started with only `pr_number` or `pr_url`.
- A gate step fixed by a fix round now shows its final `pass` outcome in `fabrikant runs show` and the
  typed run record (`parse_run`): the read model resolves a stored fail → fix → retry-pass sequence to the
  deciding retry's status and summary, while the gate's own record keeps its original failure/output (#767).
- `scripts/check-adr-numbers.py`: `fix`/`next` fail (exit 2, cause on stderr) when the open-PR lookup fails
  instead of warning and counting only the base, so a collision with a parallel open PR can no longer slip
  through a `fix && check` step (#707); `--no-prs` opts out. `fix` also refuses to renumber while a merge,
  rebase, cherry-pick or revert is in progress. ADR 0032's rules stay: ADRs of the base are never touched,
  references to renamed ADRs are updated only in the lines the branch added (ambiguous ones to review).
- `fabrikant run --var` (and the `vars` payload of `POST /api/runs`) refuses a variable whose name is also a
  spec `vars:` key: such a value had no effect (`expand_spec` fixes spec vars when the spec loads, the run
  silently kept the spec value), so the start is now refused before any claim — the CLI exits non-zero, the
  API answers 400, no run record is written and there is no `--force` (ADR 0100, amending ADR 0047). The
  `--var` help text states that spec variables can't be overridden.
- The review verdict marker now carries the posting run's id (`run=`, ADR 0094, amending ADR 0024; active in 0.4.0):
  `pr-status.py review-check` (the review loops' `posted` step) and the posting idempotency of the
  `pr_review` step / `post-review` scope by run, so with two review loops on the same PR and head SHA
  each loop needs — and posts — its own review instead of passing on the other loop's (#608). Shell
  steps carry `FABRIKANT_RUN_ID`; unstamped markers stay parseable.
- `pr_merge` classifies why a merge is blocked instead of reading `mergeable_state: blocked` as pending
  checks (#705): green checks with unresolved review threads on a base requiring conversation resolution,
  changes requested, or a missing/dismissed required review fail `outcome` on the first poll with the blocker
  named (and the thread count); pending checks, a behind branch and host errors (5xx, 401, rate limit)
  during the pre-merge and update-branch waits wait and retry inside the step and fail `transient` at the
  deadline, while host errors on the update-branch, merge and queue calls themselves are classified directly;
  conflicts still fail `outcome` at once.
- `pr_merge` waits for the required checks of the head it merges — also when a required check has not
  started yet (right after `update_branch` the new head may have no check runs at all while GitHub reports
  a non-blocking state; `RequiredChecks.missing`, filled from the base branch's protection/rulesets) and
  also without `update_branch` (bounded by `update_branch_checks_timeout`); a merge refused with HTTP 405
  because required checks are in progress waits and retries inside the timeout instead of failing (#606).
- A sandboxed agent result may now also descend from host refs the execution names explicitly
  (`ExecutionRequest.result_refs`, pinned at exchange start), not only from the sandbox base. This is groundwork
  for steps that check out the PR branch inside the container (#581). If no ref is named, the result must still
  descend from the base. A result that rewrites a named head or ends on any other branch is rejected and retried.
- An agent step with a `github_identity` no longer restarts its session when the sandbox rejects the result
  ("does not descend from the base commit"): its agent may already have pushed or replied on GitHub, and a
  fresh session repeated that. The step fails as an `outcome` instead; steps without an identity still restart (#595).
- Flow map (ADR 0092): a placeholder in `remove_labels` (`"{label}"`) now downgrades the hand-off to possible
  like one in the added labels — the issue handler substitutes both lists, so it may take a required label
  away (#562).
- The `scripts/pr-status.py` shim runs again with any `python3`, as it promises: started with a Python older than
  the package's 3.11 (e.g. macOS's system Python 3.9, which specs calling `python3 {fabrikant_home}/scripts/…` get
  on a Mac host), it re-executes the packaged script with the checkout's `.venv` interpreter, or exits 78 with a
  clear message when there is none. In 0.3.0 the packaged script's `datetime.UTC` import crashed every such step
  (`review-pr`'s context, `pr-reply-gate`, `pr-merge`'s merge-check) with an `ImportError`.
- A failed GitLab API call names what GitLab rejected: the error message carries the start of the response
  body, not only the status line.
- A Docker or Kubernetes sandbox without network no longer stalls about 10 s per execution: git in the
  entrypoint has an identity, so it does not look up the container's host name.
- A sandboxed agent run that fails or times out no longer loses its evidence (#466, root-cause half of
  #427): the run log and the step record's `output` carry the end of the CLI's stdout/stderr, the idle
  time and byte count, and on Kubernetes the pod's status (restart count, `OOMKilled`), read before the
  pod is deleted. Up to 4000 characters of raw agent output per stream are kept, with pattern-based
  redaction.

## [0.3.0] - 2026-12-13

### Added

- Durable run checkpoints (ADR 0082, #298) for loops with a pushing step: after every step a run with
  changes of its own stores its worktree state (its own commits plus a snapshot of the uncommitted
  changes, as a git bundle) in the installation's run-artifact store, and the run record names the store
  and the sha. `FABRIKANT_CHECKPOINT_STORE` picks the adapter per installation: `directory` (next to the
  run logs, or under `FABRIKANT_CHECKPOINT_DIR`; the default on a host and in the Docker sandbox) or
  `database` (1 MiB `BLOB`/`bytea` chunks in the run store, new migration 0015; the default on
  Kubernetes); 64 MiB cap per checkpoint. The server start warns about `directory` on Kubernetes (it
  needs `ReadWriteMany` storage every run job reaches) and refuses it for a launcher that starts runs
  outside the server pod without `FABRIKANT_CHECKPOINT_DIR`. A retried run for the same
  project/loop/issue resumes from the last checkpoint (newer than the issue's last finished run): only
  from the recorded store, only the recorded sha, after the push policy's protected-path check and the
  secret scan, rebased onto the current base; the snapshot becomes uncommitted changes again, so no
  "run checkpoint" commit reaches the pull request. A pod death loses at most the in-flight step.
  Retention is minimal: a checkpoint is deleted once a successor has taken it over or the work shipped
  (`pass`/`rejected`); the full policy is #493. Recovery is best effort and never fails a run;
  replays/golden evals always start from their pinned base. A checkpoint ref on the code host is not
  part of this release (#495).

- Egress proxy: the opt-in for a private-network LLM host (`egressProxy.privateHosts` of the `fabrikant-steps`
  chart). An additive NetworkPolicy lets the **proxy pods only** — never execution or sandbox pods — reach the
  listed private CIDRs on the listed ports; the chart's values schema keeps every entry to a `/32` or a small
  prefix (never wider than `/24`) within the private ranges only (`10.0.0.0/8`, `172.16.0.0/12`,
  `192.168.0.0/16`; loopback, link-local and other special-purpose ranges are rejected), with explicit ports, and
  the default-deny behaviour is unchanged without the value. Each entry makes that host reachable for every agent
  whose name allowlist (`egressProxy.allowlist`) includes it; a private-network host must be in both lists
  (docs/security.md).

- Sandbox exchange measurement (#148): `scripts/measure-sandbox-exchange.py` times the phases of one isolated
  execution's exchange — the full-history bundle of the old way, the shallow bundle now, the Kubernetes transfer
  payload, the container-side clone, (with `--docker IMAGE`) the whole `docker run`, and (with `--k8s` and a
  reachable cluster) the Kubernetes pod phases — pod create, pod start and the transfer upload — on a built or an
  existing repository, so the cost of an execution can be attributed (bundle, transfer, pod start, clone) instead
  of guessed.

- `pr_merge` supports GitHub merge queues (#399; ADR 0010 amended). When the base branch requires a merge queue,
  the step adds the PR to the queue (GraphQL `enqueuePullRequest`, bound to the head it read, which must be the
  trigger's `pr_head_sha` when the step merges the trigger's PR, or a head the run pushed and checked itself: an
  approved `pr_review` fix round, the step's own update-branch) instead of merging, and
  passes with the verdict `queued`; GitHub creates the signed merge after the queue's checks. A later run on the PR
  reports `merged`, leaves a queued PR alone, or fails (`outcome`, verdict `removed`) with GitHub's reason when the
  queue removed the PR; the same head is not queued again. Nothing reports a removal without such a run yet (the
  issue-triggered templates never run again on their PR); a `dequeued` watcher is planned (#417). The queue is
  detected with GraphQL `Repository.mergeQueue`, so a queue required by classic branch protection counts too. New step option `queue: auto | always | never` (default
  `auto`: read the PR once — an already merged PR is confirmed as `merged` — then merge directly as before, enqueue
  after GitHub's merge-queue refusal and remember the queue per repo and
  branch for 10 minutes; `always`: detect first, fail without a queue; `never`: a clear error instead of HTTP 405).
  With a queue a different `method` is a warning and `update_branch` is skipped. The hosting port gains
  `merge_queue`, `merge_queue_status` and `enqueue_pr` (GitLab: not supported, merge trains are a documented gap).
  `pr-status.py sync-base --merge-queue keep|skip` stops update-branch loops from pushing queued PRs out of the queue
  (`keep`) or from updating behind PRs the queue tests anyway (`skip`). Without a queue nothing changes.

- Per-project sandbox overrides: an optional top-level `sandbox:` block (`image`, `memory`, `cpus`) in a project spec
  overrides the global `FABRIKANT_SANDBOX_*` deployment defaults for that project's sandboxed steps. `image` names an
  operator-configured image (#163): the deployment maps names to references (`FABRIKANT_SANDBOX_IMAGE_<NAME>`, ideally
  digest-pinned), never the other way round — a spec can come from a target repository (ADR 0047), so the image choice
  stays with the operator. Empty or missing fields keep the deployment defaults, so existing specs are unaffected.

- Project memory, stage 1 (ADR 0079, #380; ADR 0079 amended: the identifiers of the stored versions): approved facts,
  decisions, goals, conventions and gotchas in the run-store database (SQLite and PostgreSQL). Every version is an immutable row (`memory_id` across versions, `version`, `supersedes_id`,
  `content_hash`, status `active | superseded | expired`, who asked and who approved, the request, the source run);
  scope bindings and tags are data, validated against the default scope types (a project memory without bindings is
  bound to `{type: project}`, a global one has none); tags are stored sorted, text is NFC-normalised, and one active
  version per memory is enforced by a partial unique index. `run_memory_refs` exists for the injection of stage 3.
  Runs are not given memories yet.
  - A memory is written only through a `memory_change` decision request: `create`, `update` (a new version; made on
    the `base_version`/`base_hash` the creator read, refused when stale, `stale` when the memory moved before the
    response) and `expire`. Validated (kind, title ≤ 200, body ≤ 4 000 characters, scopes, tags, `valid_until`; a
    global memory cannot bind `project`), secret-shaped values and invisible or control characters (bidi overrides,
    zero-width and tag characters, `\r`) refused; an internal effect written in the response's transaction. The
    inbox review shows the entry, the diff against the current version and similar active memories of the project (a
    word match; full-text ranking follows in stage 2). Only a human operator decides; a rejection needs a note.
  - Agents propose with the MCP tool `propose_memory` and read with `list_memories`/`get_memory`; the chat copilot has
    the same tools (`propose_memory` for a logged-in `operator` and up, as `chat:<user>`).
  - The **Memory** view in the web UI (list by project, status and kind; a memory's page with every version), `GET
    /api/memories[/<id>]` for every signed-in user, and `fabrikant memory list|show`.
  - Nothing deletes a memory yet: `expire` is the only way out of use, so the history stays complete. Deletion
    follows separately.

- Loop-level `max_parallel` (issue #387, ADR 0028 amendment 2026-12-08): at most n runs of a loop at once across all
  issues/PRs, e.g. `max_parallel: 1` for a loop that uses a host-wide docker compose stack. The project limit still
  applies. Trigger runs over the limit are dropped and fire again on the next poll; manual, chat and API runs and
  approved resumes wait without holding a worker and without a new approval; paused runs hold no loop slot. Applies
  to `worktree: false` and `lane: system` loops too. `/api/schedule` shows `queue.loops` (limit, running, waiting).
- Dashboard: a top-level view (`#/dashboard`, next to Projects and Approvals) with stat tiles, charts (run status,
  runs and shipped commits over time, approvals, cost and tokens per month, failure classes) and a searchable,
  sortable table per loop, filtered by project and time range. It replaces the KPI side panel. New endpoint
  `GET /api/kpis/dashboard`; Chart.js 4.6.3 (MIT) is vendored under `web/vendor/`.
- Spec changes are `spec_change` decision requests (ADR 0078, "Stage 3: `spec_change`"; ADR 0064/0066 amended). The
  creator sends `{base_hash, patch | content, reason?}`; fabrikant stores the complete new spec (validated, the base
  text, the source revision, the expected result hash) and refuses a stale hash, an invalid or renamed spec, more than
  256 KiB and secret values the change adds. A masked value (`***redacted***`, `[REDACTED]`) sent back exactly as read
  keeps the spec's own — restored only from the same item (key, the step with the same `name`, or the one equal once
  masked), never by position; a mask in a changed text, a moved one, or one on a line the change adds is refused. The
  inbox shows the whole file diff beside the complete new spec (kept secrets masked; a line whose secret changed
  behind the same mask is marked). Agents (`get_decision_request`, chat and MCP) read a request without its spec
  texts: the masked review has them.
  - A projects-directory spec is written when a human operator approves (reject needs a note), with a compare-and-set
    on the file hash and a `.bak`; startup reconciliation compares the file with the expected result hash. Refused on
    Kubernetes.
  - A target-repository spec (`.fabrikant/fabrikant.yaml`) gets a branch `fabrikant/spec-change/<id>`, started at the
    commit the spec was read from (an upstream change since is a conflict, never reverted), and a pull request when
    the request is created; the server's reconcile mirrors a merge as `applied` and a close as `rejected`, and
    fabrikant refuses a response. A passing host failure leaves the request pending for the reconcile (logged, backed
    off); a withdrawal closes the pull request with a comment. This writes a ref outside the push service (#338).
  - The chat copilot's one write tool, `create_spec_change` (logged-in `operator` and up, as `chat:<user>`); its prompt carries the latest decisions on each
    project's spec changes as trusted `<human_decision>` blocks, so a rejection's note steers the next suggestion.
    MCP clients use `create_decision_request` with `kind: spec_change` (only with `--allow-spec-write`).
  - Pending JSON proposals become requests at server start (stale ones are closed with the reason).

- The chat copilot reads fabrikant through read-only tools (ADR 0078, "Chat copilot"; ADR 0064 amended):
  `list_projects`, `get_spec` (expanded or `raw`), `validate_spec` (also a dry run of a patch), `list_runs`,
  `get_run`, `get_run_log`, `list_decision_requests`, `get_decision_request`, `get_schedule` — one registry, masked
  results, capped at 24 000 characters (logs cut to their tail, anything else refused with a hint), acting as the
  agent `chat:<user>`, which never responds to a request. HTTP providers get them as function calling (8 rounds, 8
  calls per round, the chat timeout, cancel before every completion and call); CLI providers get them as an MCP
  server over HTTP, `POST /api/chat/mcp` (the SDK's streamable-HTTP app), with a token per chat request that
  reaches the sandbox only in memory and authenticates nothing else.
  - **Tools only for logged-in users** (ADR 0064 "Profiles" amended): with `FABRIKANT_AUTH=none`, the API token or
    `fabrikant chat` the copilot has no tools and says so; the token carries the session user and role, every call
    acts as `chat:<user>`, and the registry checks the ADR 0030 role per tool. The server refuses to start with
    `FABRIKANT_CHAT_MCP_URL`/`FABRIKANT_CHAT_MCP_LISTEN` while authentication is off.
  - The MCP endpoint has a **listener of its own** (`FABRIKANT_CHAT_MCP_LISTEN`): only `POST /api/chat/mcp`, only
    chat tokens; the main server never serves it and need not bind beyond loopback.
  - Chat with a CLI provider always runs in the sandbox, behind a chat egress profile of its own. Docker: its own
    network and a second proxy (`fabrikant-chat-egress-proxy`, started by `fabrikant egress start` when
    `FABRIKANT_CHAT_MCP_URL` is set). Kubernetes: chat pods (`chat-sandbox`) reach only the step chart's chat proxy
    (`chat.enabled`), whose allowlist is the chat CLIs' API hosts and the listener; the server chart's `chatMcp`
    adds the listener port, a Service and a NetworkPolicy admitting only the chat proxy; the isolation gate and
    `helm test` check the chat profile. At most two chat CLI executions per user.
  - New settings: `FABRIKANT_CHAT_MCP_URL`, `FABRIKANT_CHAT_MCP_LISTEN`, `FABRIKANT_CHAT_SANDBOX_NETWORK`,
    `FABRIKANT_CHAT_SANDBOX_SUBNET`, `FABRIKANT_CHAT_EGRESS_SUBNET` (the chat proxy's own bridge, whose host side is
    where the listener binds on Docker), `FABRIKANT_CHAT_EGRESS_PORT`, `FABRIKANT_CHAT_EGRESS_PROXY_URL`,
    `FABRIKANT_CHAT_EGRESS_ALLOWLIST`, `FABRIKANT_K8S_CHAT_PROXY_URL`; chart values `chatMcp.*` and
    `sandbox.kubernetes.chatProxyUrl` (server), `chat.*` (steps).
  - Every CLI is narrowed to the same tools: `claude` by `--strict-mcp-config`, `copilot` by the allowlist
    `--available-tools mcp:fabrikant-<tool>,…` (the model sees no built-in tool). `opencode` gets no tools in the
    chat, for every user (degraded with a note, not refused): opencode 2.2.5 lists its tools before its MCP servers
    are connected. `opencode.ai` is on the chat egress allowlist.
- `opencode` is an LLM CLI provider for chat and `llm` steps, next to `claude` and `copilot`: the built-in
  `opencode` connection (free models) now appears in the chat's model dropdown (`GET /api/llm`) and can be selected
  as an LLM driver in the settings, and `FABRIKANT_LLM_<NAME>_CLI=opencode` works as an env provider. Each call runs
  `opencode run --standalone --format json` with an own agent: the system prompt replaces opencode's coding prompt
  and every permission is denied; on the host in a fresh empty directory without the user's opencode config. The
  agent-backend use of the connection is unchanged ([chat](docs/chat.md#opencode-as-llm-provider)). The built-in
  connection never becomes the active chat/`llm` provider by fallback (as the only LLM connection, or through its
  default flag, which picks the agent steps' connection): chat and `llm` steps use it only when it is chosen in the
  model dropdown or pinned by an `llm` step's `provider:`, so repo content does not go to opencode.ai's free models
  unasked. A built-in connection's model now reads the same on both paths: a bare name is `opencode/<model>`,
  `provider/model` stays as it is (agent steps used to make it `opencode/provider/model`).
- Run gates are `step_run` decision requests (ADR 0078, "Stage 2: `step_run`"): `approval: true`, `approval_when`,
  a gate a step sets at runtime (`human_gate` among them) and the tier gate. The engine makes the request when the
  run reaches the gate and the run waits on it; its approval record keeps only the reference
  (`{reason, step, decision_request}`), and the subject holds what is decided (loop, step and position, why it waits
  — the `approval_when` expression and the values that matched it, `human_gate`'s reasons —, the step's reason and
  permissions, tier, trigger, issue/PR). The inbox shows the gate with approve and reject (note required).
  - Approved: the run resumes at the gate, `approved_by` is the decider, the note reaches the resumed run's prompts
    as a `<human_decision>` block. Rejected: the run ends `rejected` at once, with `decision_note` saying why. The
    next run of the same loop on the same trigger key gets the newest earlier rejection (if no approval followed) as
    the `decision_*` variables and a `<human_decision>` block, so the reason steers the next attempt.
  - Runs paused at a run gate before this release get a `step_run` request at server start (their approval record is
    replaced by the reference); a crash between a response and the wake is caught at the next start. With the JSON
    run store run gates keep the run approval, with the same note and principal rules.
  - A response that arrives while the run is still writing its pause is kept (the request is not marked stale), and
    the run is woken once the pause is written — for `step_run`, `git_push` and `human_input` alike. A run whose
    request was decided but whose wake was dropped (its loop disabled, the worker not started) gets a **Resume** action
    in the run view and on the request's page (operators), and is woken when its loop or project is enabled or
    unpaused again (API, chat, an expired `until`; `fabrikant resume` lists them). An unreadable request keeps the gate
    closed; a pause that cannot be written withdraws its request.
- Escalations are `human_input` decision requests (ADR 0078, "Stage 2: `human_input`"; ADR 0059 amended). The
  `escalation` step turns the item's latest `fabrikant-escalate` marker into a request (question, why, what, kind
  `blocked`/`stalled`/`exhausted`/`scope`, the item, links, optional `choices`) and its run waits on it; the request
  is the state, the `needs human` label and one comment with the request link (`FABRIKANT_URL` when set) are its
  notification. Only requests the escalation step made (a marker fabrikant sets in `context`) touch the label or
  post comments; a `human_input` request made over the API or MCP has no host side effects, its `repo` must be one
  of the project's repositories, and a creator's `context.label` is ignored (the label comes from the project's
  escalation step).
  - Answer on the request's page (choices as buttons, a free-text answer, a note) or with
    `fabrikant requests answer <id> --response TEXT`; `respond` takes `{"response": <choice or text>, "note"?}`.
    Every text is an answer, `reject` in any letter case included; choices cannot be `approve`, `reject` or
    `give up`. Giving up is an explicit action with a note — `{"action": "give_up", "note"}`, the give-up button,
    `fabrikant requests reject <id> --note` — and the label stays. Only human operators answer; agents, MCP and
    `FABRIKANT_TOKEN` get `403`. A PR comment is never an answer. The UI, the API (`status_label`) and the CLI name
    the statuses for the kind: "answered" (`applied`), "given up" (`rejected`).
  - The answer reaches the work as trusted input: the escalation run resumes with `decision_response`/
    `decision_note`, removes the label and grants a fresh round budget; later runs on the item (`pr_number`,
    `issue_number`, in the trigger's repository: an item is repository, type and number) get the latest answer as the same variables (set by the engine only: `decision_*` start
    variables are dropped and a resume clears stale ones) and, in agent and LLM prompts, as a framed
    `<human_decision>` block rendered from the store (the tag is neutralized in all other prompt text). The block
    holds only what the human wrote — the request id, the answer and the note — and carries a per-run `nonce`; its
    header says it appears only in the initial prompt. The agent-written question follows it as untrusted context.
    A run over several items at once (no item variable) gets no answer; the notices say "runs bound to this item".
  - A label removed by hand without an answer withdraws the request ("resolved outside fabrikant", ADR 0059 §5):
    the waiting run ends and later runs get no answer. The server's reconcile (about every two minutes) and the
    escalation run notice it, re-read the request first and never set the label again. A closed item makes its
    request `stale`. A label set again by hand after the latest marker was decided asks a fresh manual question
    instead of the old builder question; the earlier answer stays. Escalation runs paused on a run approval before this release
    are migrated to a request at server start.
  - The kind's effect is internal. An internal-effect kind now goes from `pending` straight to `applied` in the
    transaction that records the response (ADR 0078's status machine amended; before, `approved` and `applied` were
    two transactions), so recovery has nothing to recover; a row left `approved` by an earlier version is completed
    at the next start and wakes the run once. The packaged `pr-status.py` keeps fabrikant's notices out of the builder's new comments.
- git step `detach: true`: checks out the commit of a branch on origin as a detached HEAD, for read-only loops (review, scan, probe). A branch can be checked out in one worktree only, so a run paused at an approval gate made every other loop's checkout of that PR branch fail with "already used by worktree". Not with `commit`, `push` or `track: false` (detach reads origin only): the spec fails to load.
- `lane: system` for light, worktree-less loops: their trigger runs use the system lane, a separate bounded pool (`FABRIKANT_SYSTEM_WORKERS`, default 2, with its own queue), so housekeeping such as a token refresh no longer queues behind long agent runs (with `FABRIKANT_WORKERS=1` a queued refresh let tokens expire and later runs fail with 401). The lane's cap is the enforcement; the spec's step allowlist only describes which loops belong there. Shell steps in a system-lane loop default to a 120 s timeout. The launcher status (schedule view, MCP `queue_status`) reports `system_workers`, `system_busy` and `system_queue`; `beside` counts manual/resume runs. At server end the launcher refuses new system-lane work, drops queued (not yet started) system-lane runs, whose triggers fire again after the restart, waits up to 20 s for the running ones, and then terminates every step process group.
- Decision requests (ADR proposal 0078, stage 1): one record for what a human decides, in the run-store database
  (table `decision_requests`, run store migration `0009`).
  The first kind is `git_push`:
  - Projects declare `protected_paths: [{paths: [<globs>], action: block|decide}]` and `push_identity`. Pushes
    fabrikant makes (`git` step, `pr_review` fixes, relay, `python -m fabrikant.push`) are checked: `block` refuses,
    `decide` turns the push into a request whose subject is the patch from the remote base (the push boundary, which
    must be a published remote commit and an ancestor of the run's head). The check is enforced in the server
    process; child processes get the policy through their environment, where it is cooperative only (#338). A path is protected if it
    or a parent directory matches; globs that never match a repository path, and a `decide` rule without a push
    identity or without a code host that can push as one (GitHub today), fail when the spec is loaded.
  - A patch is stored and shown whole or refused: over the size cap, binary or `.gitattributes`-made non-text
    changes, symlink or submodule changes on protected paths, rename or copy headers, secret-shaped values in added
    lines or the message (removing a hardcoded secret is allowed), or a patch that does not apply. Like every push,
    a request (also one made over the API or MCP) is refused for a `block` path or a protected branch, at creation
    and again before the push; the files a patch touches are read from the tree it produces, not its headers.
  - An approval applies the patch on its base and creates one commit through the code host as the push identity
    (a GitHub App whose token is minted per push for that repository, in memory only), fast-forward only; it fails
    if the result differs from the run's own commit, and becomes `stale` if the remote moved. The commit carries the
    trailer `Fabrikant-Decision: <id>`; the request's result names the pushed sha. The run's branch then follows the
    pushed commit.
  - Crash recovery: an external effect is recorded as started with the approval (`effect_started_at`, and the
    owning process in `effect_owner`, run store migration `0010`); an effect that raises is checked with the
    reconciler before `failed` or `stale` is recorded (a push whose answer was lost ends `applied`). At server start,
    in a background thread, a request left `approved` is reconciled once no live process still runs its effect (a
    10-minute lease, cut short when the owner is provably gone) — for `git_push`, a commit with its trailer on the
    remote branch makes it `applied`, otherwise the patch is pushed again (fast-forward only against the observed
    head) or the request becomes `failed` with the reason — and its run is woken once. An unreachable host is
    retried with backoff (up to 5 minutes apart); `failed` ("outcome unknown") only 24 hours after the approval. A
    code host that does not answer when an approval applies its effect (e.g. the protected-branch check, now a
    `transient` failure for retry chains too) leaves the request `approved`: it is retried in the background, then
    its run is woken.
    Database-only effects commit in the same transaction as `applied`. A kind with an external effect must declare
    a reconciler. Approving a run whose request is already decided resumes it (when the wake-up was dropped).
  - One push policy for every push path (`pushpolicy.evaluate`), from server-owned inputs:
    - **One branch per run:** the engine binds a run's push branch at start (from the loop's `git` branch template
      and the run's start variables, or the pull request's head) and stores it on the run (`runs.push_branch`, run
      store migration `0011`, immutable; a run waiting on a `git_push` request across the upgrade is bound to its
      branch). A resumed run never binds from its variables (step, LLM and agent outputs). Start variables are as
      trusted as whoever starts runs (manual, API, MCP `initial_vars`); a template using variables a trigger does
      not pass is warned about at load. The `git` step, `pr_review` fixes, `python -m fabrikant.push` and
      `git_push` requests push only to it; a request must name its run (`run_id`, also over the API and MCP). A
      loop whose pushing steps name different branches fails when the spec is loaded, as does a pushing step after a
      `detach: true` checkout.
    - **Protected branches:** new project key `protected_branches` (names or globs); the repository's default
      branch (new code-host port operation `default_branch`, GitHub; other hosts: a declared gap) and branches
      GitHub rulesets restrict (`branch_rules`, readable with `metadata: read`) are protected too, besides
      `main`/`master`. A host that fails to answer refuses the push. The step-level `protected` key is deprecated
      and has no effect (a warning at load).
    - **The net patch decides:** a `block` or `decide` path counts when the run's own change touches it — the diff
      to the head from the push base merged with the published commits the run merged in, so a base branch merged
      into a PR branch is not the run's change (a merge counts in the history only with its conflict resolution).
      Protected paths only in the pending history (changed, then reverted) squash the pending commits into one
      commit, pushed as the builder without a request; it keeps merged-in published commits as parents, the
      squashed messages with deduplicated trailers (refused if the message holds a secret), and moves the branch
      only from the planned head. A `git_push` request's patch is the own change too (`merged` in its subject). A `git_push` request whose patch touches no
      `decide` path is refused.
  - The `git` step's run waits on the request; only the response wakes it. Whether a run waits is stored per
    request (`blocks`, the kind's default unless the creator says otherwise): `pr_review` fix rounds make
    non-blocking requests. A rejection needs a note, which reaches the run as the variable `decision_note` (with
    `decision_status`, `decision_response`, `decision_result`; stage-1 aliases, to be replaced by typed step results,
    #340).
  - Only a human with the operator role responds, in the web UI (logged in, with CSRF) or with
    `fabrikant requests list|show|approve|reject --note` (the local operator; the CLI calls the store directly);
    runs, MCP sessions and the chat copilot can create and withdraw requests, never respond. The API token
    `FABRIKANT_TOKEN` is a machine credential: it creates, reads and withdraws, and `respond` refuses it with `403`.
    `FABRIKANT_AUTH=none` treats every local caller as the operator — a single-user convenience, not a boundary
    against agents with shell access on the host (#341). Chat answers "approve dr_…" with a link.
  - API: `GET/POST /api/decision-requests`, `GET …/<id>`, `GET …/<id>/file?path=` (the full file with the patch
    applied), `POST …/<id>/respond`, `POST …/<id>/withdraw`; MCP tools `list_decision_requests`,
    `get_decision_request`, `create_decision_request`, `withdraw_decision_request`.
- Approvals inbox: one top-level page (**Approvals** in the header, `#/requests`) for every decision of the instance:
  decision requests, run gates and spec proposals side by side, filterable by project, kind and status. A request's
  page shows the patch per file (protected files first, each expandable to the full file) with approve/reject and a
  note box; past decisions (status filter) list who decided when, the note and the result. The run modal links the
  request a run waits on; project badges open the inbox filtered by the project. It replaces the per-project
  approval list and the spec-proposal modal.
- LLM provider calls send `User-Agent: fabrikant/<version>`; calls to opencode.ai endpoints also send the
  `x-opencode-session` header that OpenCode Go requires — the run id for `llm` steps (one stable session per run,
  for routing and prompt caching), a fresh ID per chat call. Without it, opencode.ai Go models rejected the requests.
- `pr_review` `comment_only: true` posts every verdict as a COMMENT review that names the verdict, so a loop can
  review without approving or blocking a PR (the decision stays with a person). A COMMENT review on one's own PR
  now names the verdict too.
- Agent trace: `tool_call` events in the session log carry the call's arguments (capped), the result size and its
  start time, and one `step_finish` event per model call with its context tokens — the summed prompt tokens of an
  agent step double-count the cache, the step summary now shows the number of model calls next to the tokens.
- pr_review: a review session that exits non-zero but delivered prose (no error event, e.g. a local model that
  ends with review text) is no longer treated as a backend error: it goes through the bounded verdict retry and,
  if it still yields no verdict, is reported as "no verdict" with the end of its output and failure class
  `outcome` instead of `unknown`.
- `docs/helm-values.md`: the values of both Helm charts (path, type, default, description), generated from the
  commented `values.yaml` by `scripts/docgen.py`; `--check` (in `lint.sh` and CI) fails when it is stale. The hand-written
  value tables of the chart READMEs are gone.
- `develop` and `hotfix` templates: parameter `autofix_cmd` (default `true`, a no-op) and a sandboxed `autofix` step before `lint`; it also runs before every review fix push, so formatter fixes and generators can live there (#279).
- `list`: paused/disabled projects and loops are marked (`⏸`, with the resume time of `pause --until`), and `list --json` carries the run state of each project and loop. The trigger poller logs once at server start which loops are paused/disabled and therefore skipped.
- `pr-status.py`: read-only subcommands `linked-issues <pr>` (title + body of the issues the PR closes,
  i.e. the acceptance criteria) and `quality-report <pr>` (latest `fabrikant-quality` comment), both
  capped and untrusted. The `review-pr` template ships them as the default `review_context` entries:
  they run on the host with the engine's credentials and feed the review prompt, which again checks the
  linked issue's criteria and reads the quality report despite the tokenless reviewer (ADR 0071 s.2).

- The public-contract check (issue #134) now lists the values of the Helm charts `deploy/helm/fabrikant` and
  `deploy/helm/fabrikant-steps` as `helm/<chart>/...` entries in `docs/public-contract.json`: the properties of a
  chart's `values.schema.json` (path, type, enum, required), else the keys of its `values.yaml`. Removing or renaming a value, making one required,
  or narrowing its type or enum is reported as a breaking change and needs `!` in the PR title.
- [Step types](docs/steps.md#keys-per-step-type) and [triggers](docs/triggers.md#keys-per-trigger-type): a table of the
  keys each type reads, generated from the spec schema.
- Templates `develop` and `hotfix`: parameter `title_prefix` sets what the PR title and commit subject start with
  (default unchanged), e.g. for repositories that require Conventional Commits.
- Runtime variable `{issue_commit_type}` for issue runs: `feat`, `fix` or `docs` from the label `enhancement`, `bug` (or
  `hotfix`) or `documentation`, else `chore`. Use it as `title_prefix` to type each pull request.
- GitLab: `pr-status.py escalation-check` and `escalate` (what the templates `review-pr` and `escalation` run) work
  on merge requests through fabrikant's hosting provider, without `gh`. Shell steps of a run get the spec's
  `hosting`, `gitlab_host` and `gitlab_base_url` as `FABRIKANT_HOSTING`, `FABRIKANT_GITLAB_HOST` and
  `FABRIKANT_GITLAB_BASE_URL`, so the script picks the same provider. The other `pr-status.py` commands stay
  GitHub-only and say so instead of failing in `gh`. New port methods `Provider.pr_commits` and
  `Provider.authenticated_login` (default: not supported).
- GitLab support for the bundled loops `develop`, `review-pr` and `escalation`: the `develop` loop runs end to end on
  a real GitLab in CI with a stand-in agent. What is GitHub-only (relay, `commit_via: api`, native issue
  dependencies, `update_branch`) is listed in [configuration](docs/configuration.md#gitlab). Template `develop`:
  parameter `skip_blocked` (default `true`, unchanged); set it to `false` on GitLab, which has no issue dependencies.
  Spec fields `gitlab_host` and `gitlab_base_url` are now in the schema and the spec reference.
- Connection form: hints for the name rule and, for HTTP LLM providers, the full endpoint URL.
- Kubernetes sandbox runtime (`FABRIKANT_SANDBOX_RUNTIME=kubernetes`, extra `fabrikant[k8s]`, ADR 0075 stage 1): each
  agent session and sandboxed shell step runs in its own hardened pod, with the same git exchange and checks as Docker;
  output is forwarded while the command runs (frame by frame, bounded while reading), and credentials travel into a
  memory-backed volume only (#115, #138). `FABRIKANT_K8S_INSTALLATION` is required. Without `FABRIKANT_SANDBOX=1`
  the runtime setting is an error, never a silent fallback to the host.
  A `kind` CI job runs the runtime contract suite and the `develop` loop on Kubernetes (#169).
- Network isolation of Kubernetes execution pods (ADR 0075): the step namespace chart `deploy/helm/fabrikant-steps`
  (egress proxy with the ADR 0051 allowlist, default-deny NetworkPolicies, a Role limited to pods and `pods/exec`)
  and an isolation gate in every pod that fails it before untrusted code runs unless the policies are in force.
  Required by default (`FABRIKANT_K8S_NETWORK_ISOLATION`, `FABRIKANT_K8S_PROXY_URL`, `FABRIKANT_K8S_GATE_IMAGE`);
  the `kind` CI job tests it (#115, #140).
- Extra `postgres` (the PostgreSQL driver); the server image contains the extras `k8s` and `postgres` (ADR 0075).
- A [Helm chart](deploy/helm/fabrikant/README.md) for the fabrikant server on Kubernetes (restricted Pod Security
  Standard, persistent volume, login required, optional ingress). Runs execute inside the server pod, without the
  Docker sandbox.
- Helm chart: PostgreSQL by default (`postgresql.enabled`, official image, generated password kept across upgrades and
  uninstall; the server waits for it, bounded by `postgresql.waitTimeoutSeconds`) or an external database from a
  Secret with certificate verification; the server's ServiceAccount and the settings of the Kubernetes sandbox runtime
  (`sandbox.kubernetes.*`, step namespace from `deploy/helm/fabrikant-steps`) (Kubernetes execution ADR proposed in
  #174, #115).

### Changed

- Sonar PR quality report runs on the **native PR analysis** (community branch plugin):
  `sonar-scan.sh --pr <n>` no longer creates a throwaway separate project (`<key>:pr-<n>`), but analyzes the
  PR head under the main project key with `sonar.pullrequest.*` — the plugin scopes the analysis to the PR's
  changes. The report (`sonar-pr-report.py`) queries issues and metrics PR-scoped (`pullRequest=<n>`), and
  reads the lint reports directly for the files Sonar does not index (`scripts/`, Dockerfiles, workflows:
  pyright, shellcheck, hadolint, actionlint — Sonar discards their findings there), so the builder gets every
  finding of the PR at `file:line`. The live `ruff check`/`mypy` runs are gone: Ruff reaches the report through
  Sonar's Ruff import, Pyright replaced mypy (issue #18) and comes through the external-issues report.
  Report and script output are in English; the metrics render as a labeled table instead of a `key=value` dump.
  The findings section is strictly PR-scoped — it lists only the open findings **on the PR's diff** (total, per
  severity, most-affected areas with their findings at `file:line`, deep link), never the project's backlog; the
  flat "Sonar issues (PR analysis)" list merged into it (same data, one section).
- **Breaking:** `scripts/lint.sh --reports` writes the generic Sonar issue report as `external-issues.json`
  (was `pyright-sonar.json`). It now merges pyright, shellcheck, hadolint and actionlint, and `sonar-scan.sh`
  imports only the new name. **Migration:** a `SONAR_LINT_CMD` of another project that writes
  `pyright-sonar.json` must write `external-issues.json` instead, otherwise its findings are no longer imported.
  A missing shellcheck, hadolint or actionlint is skipped with a warning (`--strict` makes it exit 78).
  `scripts/sonar-pr-fetch.py` gives a review step the posted quality report. It only returns the trusted
  author's report comment for the current PR head; `sonar-pr-report.py --post` updates only its own comment.
- `sonar-scan.sh` no longer needs `curl`: every SonarQube HTTP call goes through
  `scripts/sonar_probe.py` (python3 stdlib, curl-compatible exit codes 0/22/6/28), so the script
  runs in the curl-free agent sandbox (ADR 0054). A `SONAR_TOKEN` environment variable now wins
  over the token file and the admin-creds generation, so a sandboxed run takes the scanner token
  from the step env instead of a token file (ADR 0050). Credentials reach the probe through its environment
  (`SONAR_PROBE_AUTH`), never its command line, and `SONAR_TEST_CMD` / `SONAR_LINT_CMD` (which run the
  scanned PR head's code) run without `SONAR_TOKEN` and `SONAR_ADMIN_PASSWORD`.

- An agent or llm step whose prompt (or an `extra_context` `value:` source) references issue variables
  (`{issue_title}`, `{issue_body}`, …) that the run has no value for now **fails** (`environment`) instead of
  running with the literal placeholders in the prompt —
  the agent would otherwise guess the task or refuse it (a hollow "pass" on the wrong work). Runs get the
  values from the `on_issue` trigger or from `--var issue_<name>=…`.
- Sandbox exchange (#148): every isolated execution ships a *shallow* bundle — the worktree state, not the
  full repository history. A step without a diff base gets the state as one parentless commit; a step whose
  scripts diff against a ref (the remote default branch) gets a *grafted* history: the state and that ref are
  rebuilt (tree, message, author kept) above one parentless boundary commit carrying the merge-base tree, so
  `git merge-base` and three-dot diffs keep working in the container while the history below the boundary
  stays on the host. Large repositories transfer their current state instead of their whole history (the
  ~134 MB full-history bundle of a deep repository shrinks to the size of its state), deleted files and old
  secrets stay on the host (ADR 0054 residual risk), and the transfer no longer blocks cancel and timeouts.
  The exchange checks are unchanged: fsck'd fetch, descent from the base commit, path/mode rules, size caps.
- **Breaking (hosting adapters, ADR 0063):** `Provider.commit_files` takes `start_sha` (base a new branch on that
  commit), and the port has `delete_branch`; an adapter that overrides `commit_files` must accept the new keyword.
  GitHub's `commit_files` now creates a new branch based on another one (it used to try to move a branch that did not
  exist yet).
- **Breaking:** the chat refuses a CLI provider without the sandbox (`FABRIKANT_SANDBOX=1` and a runtime with a chat
  profile; with tools also the listener and its URL) instead of running it on the host; choose an HTTP provider or
  set the sandbox up. `llm` steps are unchanged.
- **Breaking:** the chat copilot has no tools without a login (`FABRIKANT_AUTH=none`, API token, `fabrikant chat`).
- **Breaking:** the copilot's prompt holds a summary (projects, loops with their latest run status, open decision
  requests) instead of every spec file and the logs of failed runs; specs no longer reach the prompt unmasked.
- **Breaking:** the old spec proposals are removed: the chat's `apply <project>` and yaml proposals,
  `GET /api/spec-proposals[/<id>]`, `POST /api/spec-proposals/<id>/apply|reject`, `fabrikant proposals`, the MCP
  tools `propose_spec_change`/`list_spec_proposals` and the project list's `pending_proposals` (now
  `pending_spec_changes`). Use `spec_change` requests: `fabrikant requests`, the approvals inbox, `create_spec_change`,
  `create_decision_request`.
- **Breaking:** a rejection needs a note everywhere, checked by the server: `respond`, `POST /api/reject`
  (`{project, run_id, note}`; `400` without) and `fabrikant reject <run> --note …` (exit 2 without); a missing note is
  now `400` (was `422`) for every kind. Approving may carry a note (`--note`, `note`).
- **Breaking:** only human principals decide run gates: `FABRIKANT_TOKEN` gets `403` on `/api/approve|reject`
  too, and the MCP tools `approve_run`/`reject_run` are removed (`--allow-approvals` and
  `FABRIKANT_MCP_ALLOW_APPROVALS` are accepted and only warn). The chat commands `approve|reject <run>` decide
  nothing and answer with the link to the gate. The history list, the run modal and the chat panel have no approve or
  reject buttons any more: they link to the gate's page. `/api/approve|reject` and `fabrikant approve|reject` are
  thin wrappers over the run's request; a run waiting on a request of another kind gets `409` with its link.
- **Breaking:** a decision note (every kind) and a `human_input` answer that look like a secret are refused (`422`),
  like a request's subject: notes reach the waiting run and, for a rejected run gate, the next attempt's agent.
- Only an agent or the API token withdraws a request as its source by name; a human user whose name equals a source
  (e.g. `run:<id>`) is not that source.
- **Breaking (0.3.0, ADR 0054 amendment, #49):** a step with `github_identity` on an agent or `sandboxed: true`
  shell step is now a validation error unless it opts in with `allow_agent_token: true`. The old warning
  (`specs.github_identity_token_readable`) is gone. Relay-generated agent steps carry the opt-in automatically;
  bundled templates are unaffected (they do not use `github_identity`).

- Trigger health (#241): the hosting adapters raise the port error `HostingRefused` (ADR 0076 "refused") instead
  of a raw `urllib.error.HTTPError` when the host rejects the credentials (401/403, but not a rate-limited 403).
  **Breaking:** code (plugins) that catches `HTTPError` from provider calls to handle a rejected token should
  catch `fabrikant.hosting.base.HostingRefused` instead; other HTTP errors are unchanged. The trigger-health
  alert is the dedicated `trigger_degraded` notify event (deduped per repo), not a synthetic run record —
  receivers of `run_failed` no longer see outage alerts as runs.
- Trace: tool calls of the `opencode` sandbox backend carry their arguments (capped), status, result size and start
  time (`opencode` and `claude_code`; `claude_code` now runs with `--output-format stream-json --verbose`), and the trace view shows the tool name with its first argument in the summary line (#252, part 3).
- **Breaking:** the `review-pr` template now uses a `pr_review` step with `max_rounds: 0`: the engine posts the
  review with the reviewer identity, and the review agent no longer gets a host token. A custom `prompt_file`
  must contain the `{target}` placeholder (the PR diff) and the JSON verdict contract the engine parses; a prompt
  without `{target}` is a configuration error.
- Sandbox: shell steps and one-shot CLI agents run through a sandbox runtime port ("run this command on this
  workspace", `fabrikant.execution`, ADR 0075): on the host in the worktree, or isolated through the ADR 0054
  exchange in Docker (`FABRIKANT_SANDBOX_RUNTIME`, default `docker`). Host and Docker behaviour are unchanged,
  except that an isolated agent CLI no longer has to be on the server's `PATH` as well: only the sandbox image needs
  it, and a CLI missing there fails the step as `environment` with a message naming it. A
  contract suite pins what every runtime must do, including output forwarded while a command runs and kept after a
  timeout; a test keeps the core from importing an adapter; the bundled `develop` loop runs end to end with a
  stand-in agent on the host and in Docker (#162, #169). With `FABRIKANT_SANDBOX` on, the server reports at start
  why the runtime cannot work (e.g. no `docker` CLI).
- Clearer `fabrikant --help` texts (and the command tables in the CLI docs generated from them).
- A registry of the `FABRIKANT_*` environment variables (`fabrikant.config.ENV_VARS`): the table in
  [configuration](docs/configuration.md#environment-variables) is generated from it, and a test fails for a variable
  the code reads but the registry lacks. `fabrikant.env.example` names every operator setting.
- Contributing: commit subjects and PR titles follow Conventional Commits; CI checks PR titles.
- Contributing: CI fails a pull request that removes or newly requires a public name without `!` in its title.

### Fixed

- Trigger runs no longer get lost on a server restart (#70). A trigger run is stored as a `queued` record before
  it enters the worker pool, and the next server start requeues it through the trigger path, applying the
  pause/disable check at that point. A trigger dropped for lack of a free slot leaves an `error` record without
  its trigger, so a reconcile poll fires it again. The start checks (pause/disable, duplicates) are now one rule
  shared by manual and trigger starts. A cron `on_start` run that was requeued at start is not fired a second
  time (docs/operations.md).
- Starting `fabrikant mcp` or a second server no longer marks live runs as `interrupted` (#51). Besides the
  host-local lease file, a running run now holds a heartbeat row in the run store (`run_leases` table, new
  migration 0014). The reaper at server/MCP start skips a run while another live process holds either lease,
  including a process on another host that shares only the database (ADR 0075 stage 2). If the store lease
  can't be claimed, the run continues with the file lease alone. If the reaper can't read the store lease, it
  doesn't reap the run.
- opencode sandbox backend: `cost_usd` is no longer always unknown for custom-configured models (#289). opencode
  reports `cost: 0` for a model it has no price for (every model fabrikant configures from a connection) and for
  opencode Go requests within the plan limits; fabrikant now prices such a run from the connection's `models`
  entry (`input`, `output`, optional `cache_read`/`cache_write`, USD per 1M tokens) as the API list-price
  equivalent. A cost the CLI reports still wins; without prices the cost stays unknown (NULL), never a fake `0`.
  The connections API rejects a malformed price with 400. Billing already follows the connection (#403).

- Release workflow: the Docker `latest` tag moved to every `v*` release, so a patch of an older line (0.2.5
  after 0.3.0) would have pointed `ghcr.io/didaskomathetes/fabrikant:latest` back at the old line. `latest` is
  now set only for the highest `vX.Y.Z` release among the repository's tags (`scripts/release-latest.py`);
  pre-releases never get it (#145).
- CLI commands no longer crash in environments without a resolvable username: `_cli_actor()` (the audit
  name for `started_by`/`approved_by`) called `getpass.getuser()`, which raises `OSError` when neither
  `USER`/`LOGNAME` env nor a passwd entry for the uid exists — exactly the k8s agent-sandbox case, where
  it turned 14 CLI/decision tests red in sandboxed runs (e.g. the `sonar-main` scan). The audit name now
  falls back to `cli:uid<uid>` (non-POSIX: `cli:unknown`) (#469).
- Sonar gate/measures/issues queries used the default project key `fabrikant` instead of the project's real
  key (`[tool.sonar] projectKey` in `pyproject.toml` = `fabrikant:fabrikant`): every API query answered 404,
  so a successful analysis still ended in "quality gate status not fetchable" (exit 75, gate UNKNOWN) —
  including the PR analyses of the `sonar-pr` loop. `sonar-scan.sh` now derives the key from the project's
  `pyproject.toml` (the same source the scanner reads); `SONAR_PROJECT_KEY` still overrides.
- `pr_merge` with `update_branch`: after the head update the step waits for the required checks on
  the NEW head (`update_branch_checks_timeout`, default 1800 s, `0` disables the wait; an integer >= 0, checked
  when the spec loads) before merging — the update invalidates the checks a previous `wait-ci` gate passed on the
  old head, and merging while they are pending makes the merge API answer HTTP 405, dropping an otherwise-green run
  (#451). The step merges only the commit update-branch created: a push by anyone else during the wait fails the
  step (`outcome`). A red required check fails it at once; a base that moves on during the wait gets another
  update (at most 3 in all). When the wait runs out the step merges anyway and the host's answer decides (HTTP 405
  is an `outcome` failure). New hosting port operation `Provider.required_checks` (GitHub: GraphQL
  `statusCheckRollup`; GitLab: not supported).

- Kubernetes: one egress allowlist value per installation (#239, #426; ADR 0051 amended). The steps chart value
  `egressProxy.allowlist` is rendered once into a ConfigMap (`<installation-slug>-<hash>-egress-allowlist`), which
  the proxy's init container reads. A missing ConfigMap keeps the proxy from starting. Add a host there and run
  `helm upgrade`, which restarts the proxy. On Kubernetes the server checks an LLM connection's endpoint host
  against that ConfigMap (read through the API) instead of its own `FABRIKANT_EGRESS_ALLOWLIST`; the steps chart's
  executor Role now grants `get` on it, so upgrade the steps chart with the server. A missing or unreadable
  ConfigMap fails the check closed. A `403 Filtered` failure of a sandboxed session gets a hint
  naming the setting for the current runtime (`egressProxy.allowlist`/`chat.allowlist` and `helm upgrade` on
  Kubernetes, `FABRIKANT_EGRESS_ALLOWLIST`/`FABRIKANT_CHAT_EGRESS_ALLOWLIST` and `fabrikant egress start` on
  Docker). It also names the host when the backend knows it and the host is not on the built-in list.

- The sandboxed opencode backend records billing and cost the way the connection and the CLI report them
  (issue #289, still open for cost): billing is derived from the connection — the opencode Go endpoint
  (`/inference/go`, matched on path segments) or a declared opencode account subscription
  (`FABRIKANT_LLM_<NAME>_SUBSCRIPTION`) → `subscription`, a secret → `api`, else `unknown`; a step's
  `billing:` still wins. Token usage (input, output, cache read/write) is recorded for every run regardless of
  billing. `cost_usd` is recorded only when the CLI reports a real cost; opencode reports `cost: 0` for a model
  it has no price for (every custom-configured model) and when the endpoint charged nothing (Go usage within the
  plan limits), so such runs store `cost_usd` as unknown (NULL), never as a fake `0`.
- `llm` steps on an OpenAI-compatible endpoint now record cache writes when the provider reports them
  (`usage.prompt_tokens_details.cache_write_tokens`, e.g. OpenRouter); before, only cache reads were kept.
- `pr_review` and `review` never post or hand over a finding without text (#297): a finding's text is mapped from
  common alternative keys (`description`, `title`, `finding`, `message`, `body`, `detail` — local models deviate
  from the JSON contract) to `text`, and a finding with no text under any of them invalidates the verdict —
  `pr_review` retries the round a bounded number of times (like an unparseable verdict), `review` fails the step.
  The posted review, the run record and the fix prompt never carry an empty `- [severity]` line again.
- Settings → connections no longer blows up the layout when a test result is long: the result text
  wraps on its own line under the buttons (the action cell no longer stretches the table out of the
  panel). The connection form also stops showing two conflicting free-text fields for LLM
  connections: the model list is edited as rows (`+`/`−`, one id per row) and a row's radio picks
  the default model, which is what the server stores as `model` (the wire field stays `model` — a
  rename would break existing payloads; the UI no longer exposes it for LLM connections). Repeated ids are
  saved once, and a single-model connection saved unchanged keeps its empty list (no one-entry chat picker).
- Connection test (Settings → Test) no longer fails CLI-driver LLM connections whose CLI lives in the sandbox
  image. It now asks the runtime that will start the CLI (`has_program`, ADR 0075), like a real LLM CLI call: with
  `FABRIKANT_SANDBOX` on, the CLI comes from the agent image (ADR 0054), so the test passes unverified ("runs in
  the sandbox image"), even when the server's own PATH has the CLI. Without the sandbox a missing CLI still fails,
  and a runtime that cannot be loaded (unknown `FABRIKANT_SANDBOX_RUNTIME`, missing `fabrikant[k8s]` extra, or a
  non-default runtime with the sandbox off) fails the test with that error.

- Approved runs waiting for a loop or project slot no longer show as awaiting approval (issue #397). A run with
  `approval_queued` keeps the status `needs_approval` but every consumer now goes through one helper
  (`runs.awaits_human`, mirrored as `awaitsHuman` in the web UI): the project card counts only runs awaiting a human
  and shows the queued ones in their own ⏳ badge; the approvals inbox no longer lists them (the inbox item's `queued`
  field is gone); `/api/schedule` moves them from `queue.approval` to `queue.queued_resumes` with `waits_for`,
  `limit`, `running`, `position`, `waiting`, `approved_by` and `approved_at`; `/api/projects` has `queued_resumes`
  and `/api/run/<id>` a `queued_resume`; the run list labels them "approved, waiting for a slot" with a new status
  filter `approval_queued` (`needs_approval` now finds only runs awaiting a human); the run view and the modal show
  who approved and when plus the place in line; MCP `queue_status` has `queued_resumes`; `fabrikant runs` and `runs
  show` print `approval_queued`.
- The approvals inbox's kind filter no longer lists "run gate" twice (#395): the legacy `run_gate` pseudo-kind (a run
  paused before gates became decision requests) is labelled "run gate (legacy)" / "Run-Gate (alt)" with a tooltip,
  and is offered only while such a run is in the current list or it is the selected filter. No two kind options share
  a label; a test keeps the `inbox.kind.*` labels unique per language.
- Text quoted or posted on a code host is inert in forms that still got through: GitHub linked URLs despite the
  defusing, and mentioned people after a non-ASCII letter, `_` or `.` and through `&commat;`-style entities (escalation
  notices, PR reviews, issue titles in comments); escalation notices also no longer cross-reference GitLab merge
  requests (`!12`) or epics (`&5`).
- A failed write to the SQL session log is no longer silent (#348): the record is kept in the local SQLite log,
  transcript, export and usage totals include it, and the run's first failure is logged as a warning without the
  error text (it would quote prompts and replies).
- Web UI: Chrome's password manager now offers to save and fill the local login. The username and password inputs
  carry `name` and `type` attributes, and the password is cleared only after the form is hidden, so a successful
  fetch-based login looks submitted rather than abandoned. A trusted certificate is still needed: Chrome does not save
  passwords on a page with a certificate error.
- Cron triggers no longer miss their minute when a scheduler tick is slow (#389): a due minute a tick jumped over
  fires in the next tick, once and logged as `cron <project>/<loop> fired late by N s` (look-back bounded to twice
  the cron's shortest interval; nothing is caught up from before the server start or from a pause). Each tick
  evaluates the cron triggers of all projects before the code-host polls, the polls stop 20 s into a tick and
  continue first in the next, and a tick over 30 s logs a warning with its slowest trigger. `GET /api/schedule` shows
  per cron loop `next_due` and `last_fire`. Before, a slow poll could keep `token-refresh` from firing for 90 minutes.
- A pending decision request whose subject no longer applies is stored `stale`, not only shown so (#378): a
  `git_push` whose branch moved or whose base no longer matches, a `step_run` of a PR or issue run whose item was
  closed or merged after the request (unless the loop's `on_pr` trigger fires on closed PRs) or, for
  `reconcile: head`, whose PR head moved, and a projects-directory `spec_change` whose spec file changed. It is found
  when the request is opened (inbox page, `fabrikant requests show`), when someone approves it, and by the server's
  reconcile every two minutes (host lookups cached per poll); the move `pending → stale` is a compare-and-set that
  stores the reason and the time, so an approval racing it either wins or is refused. The waiting run ends with a
  run-log line instead of waiting forever (an escalation run still resumes to clean up its label), so the loop's next
  trigger redoes the work. The list API and the inbox return the stored `stale_reason`, and the inbox's "stale"
  filter lists these requests. A check that cannot be made (the code host does not answer) never marks a request
  stale: a `git_push` or `spec_change` approval is refused for now (`503`), a `step_run` or `human_input` stays
  approvable. The `human_input` escalation reconcile stores a closed item's request stale through the same path.

- The `answered` and `given-up` notices on an escalated PR or issue no longer end with the answer instruction
  ("Answer in the fabrikant approvals inbox, request `dr_…` (or `fabrikant requests answer dr_…` …)"), which invited
  a second answer that cannot be given. They name the request in the inbox, linked when `FABRIKANT_URL` is set; the
  `asked` notice is unchanged (#375).
- Decision buttons in the web UI show that a decision is being sent and send it once (#377): while the POST runs
  (a `git_push` approval waits for the push), every response control of that request or run is disabled and the
  clicked one is busy (`aria-busy`, a spinner and "Pushing …" for a `git_push` approval, "Sending …" otherwise). A
  second click sends nothing, also after a refresh re-rendered the page. This covers approve, reject, give up,
  answer and the choices of a request, a run gate's approve and reject, and Resume in the inbox and the run modal.
  On an error the controls come back with the error shown.
- `copilot` as a tool-less LLM provider (chat, `llm` steps) was offered all its tools: copilot 1.0.108 treats an
  empty `--available-tools` as no filter. It now gets a name that matches no tool.
- The chat's model dropdown is filled after a login (`FABRIKANT_AUTH=local`/`oidc`): it was loaded only at page
  load, before the sign-in, and stayed empty until a connection was saved in Settings. It also refreshes when the
  chat opens (the newest answer wins), is emptied on logout, and with no LLM provider it shows a hint that opens
  Settings to whoever can add a connection there. It lists only LLM providers: the chat
  cannot use agent connections or the built-in opencode provider.
- The `human_input` notice on an escalated PR or issue now shows what is asked: the question, why and the options
  (`what`, numbered `choices`) quoted under "Question", with a link to the marker comment; the answered notice
  quotes the answer (not the note; an answer that looks like a secret is not quoted: "answer given, see the fabrikant
  inbox"). The inbox answer form and `fabrikant requests answer` say so. Quoted text is cut at 3000 characters
  ("full text in the inbox") and made inert: `@mentions`, `#123`/`org/repo#123`/`GH-123` references and URLs get a
  zero-width space so they neither ping, backlink nor autolink, `[` and `![` are escaped so no link or image renders,
  and HTML tags and comments (forged markers, `<human_decision>`) are escaped. The notice keeps its marker, so
  builders still skip it.
- Kubernetes: the `ship` step's host-side `git push` no longer fails with `could not read Username` when the server
  has no `gh` credential helper (#315). A failed GitHub `git push` — like `git fetch` — is retried once with the
  developer token as an HTTP Basic header against `origin`, so `--force-with-lease` and the remote-tracking refs
  behave as without the retry; the token is no longer put into the remote URL. The `git` step's `fetch` uses
  the same authenticated fetch.
- `scripts/ci-matrix-pytest.py` takes the test environment (e.g. `PYTHONPATH`) from the step that runs pytest.
  Before, a step that only installs a pytest plugin (`uv pip install pytest-cov==…`) matched first, and packages
  that import a sibling failed at collection.
- `scripts/sonar-scan.sh` runs on macOS: possibly empty arrays no longer fail under bash 3.2 with `set -u`, and
  the coverage-age check uses the platform's `stat` flags.
- Comment markers written before the `fabrik` → `fabrikant` rename (`fabrik-reply`, `fabrik-review`, `fabrik-escalate`,
  `fabrik-followup`) are read again. Open pull requests from before the rename had their answered reviews answered
  again, and their verdicts and escalations went unseen. Markers are still only written as `fabrikant-…`, and agent
  text is stripped of the old form too.
- `scripts/gh-upsert-comment.sh` finds its own comment when `FABRIKANT_REVIEWER_LOGIN` names a GitHub App without
  `[bot]` (or as `app/<name>`): it posted a new comment on every run instead of updating the existing one.
- `scripts/gh-upsert-comment.sh` no longer fails with a jq parse error under a GitHub App token: the 403 body
  `gh api user` prints was taken as the login. It now falls back to matching any bot comment with the marker.
- A sandboxed agent session whose result does not descend from the base commit (the agent rewrote history, e.g.
  amended the base commit) is retried with a fresh session instead of failing the step: the rejection is a
  `SandboxResultRejected` with `retryable` set. Tampering such as touching `.git` stays a final failure (#296).
- The agent step restarts a session (`retries`, default 2) that failed only because the model ended with prose
  (`prose_failure`) or because of a text-classified transient error such as a truncated stream
  (`OpenAI Chat stream ended without finish_reason`). A `develop` builder run that did its work no longer dies in
  the `changes` step on a summary sentence or a stream hiccup.
- `on_issue`/`on_pr` polls rejected with HTTP 401/403 no longer fail silently: the scheduler logs trigger, repo
  and status, marks the project `degraded` in `fabrikant list` and the web UI, and (with `notify`) alerts once per
  outage; a successful poll clears the state. Persisted in `state/trigger-health.json` (#241, ADR 0077).
- The failure text of a failed agent session is cut once, at the end: the step previously took the
  first 120 characters of the backends' last-300 excerpt, so the run log showed a fragment starting
  mid-word. A cut text now starts at a word boundary and begins with an ellipsis.
- Manual runs (API, CLI, MCP) that pass only `issue_number` now get `issue_title`, `issue_body` and
  `issue_commit_type` from the hosting provider, as `on_issue` runs do; explicit `vars` win. A failed lookup is
  logged and does not stop the start. An agent prompt that still contains an unresolved issue placeholder
  (e.g. `{issue_body}`) now logs a warning naming it (#257).

- Spec schema: `pr_review` `fix_commit` is the commit message of fix rounds (a string, default
  `fabrikant: review fixes ({run_id})`), not a boolean; specs that set a message validate again.
- A missing home directory (no `HOME`, no passwd entry) now fails with a message that names the way out
  (`HOME`, or `FABRIKANT_HOME`, `FABRIKANT_ENV_FILE`, `XDG_STATE_HOME`) instead of a bare `RuntimeError`.
- GitLab: an approving review keeps its text as a note (the approve call has none), and a merge guarded by a
  head SHA is refused if the source branch moved on.
- GitLab: `pr_merge` waits (up to a minute) while GitLab still computes whether a new merge request can be merged;
  before, a merge right after the merge request was created failed with HTTP 405. The `escalation` step reads and
  changes the merge request (comments, labels) instead of the issue with the same number.
- GitLab: `git fetch` and `git push` (the `git` step, `pr_review` fix rounds, run worktrees) authenticate with
  the GitLab token when `origin` is on the configured GitLab host (`gitlab_base_url`, `gitlab_host`,
  `FABRIKANT_GITLAB_HOST`, default `gitlab.com`); before, they needed a git credential helper set up by hand.
  The token is passed as an HTTP header in git's environment, never in the remote URL.
- GitLab: `on_pr` with `states: [closed]` also fires on merged merge requests, as it does on merged pull requests
  on GitHub. The `issue` step with `number: "{pr_number}"` labels, comments, edits and closes the merge request
  instead of the issue with the same number. `pr_merge` with `update_branch: true` merges without the update
  (GitLab has none) instead of failing.
- GitLab: comments are read oldest first, as the port promises; the `escalation` step showed the oldest
  escalation reason of a merge request instead of the latest.
- GitLab: the `pr` step labels the merge request (before: the issue with the same number) and finds an open merge
  request for its branch again instead of failing to create a second one.
- GitLab: `on_issue` and retries of issue and merge request runs use the project's code host; before, they expected
  GitHub. `skip_blocked` starts nothing there, since GitLab has no issue dependencies. Merge request diffs name
  their files. Listing open issues and comparing branches work: the first was rejected by GitLab, the second always
  reported no new commits, so the `pr` step created no merge request.
- `on_pr` with GitLab: the trigger reads merge requests correctly. Before, it expected GitHub's payload and could
  not start runs.
- The `git` step took any failure of its branch check for "the branch exists" and then failed with a misleading
  checkout error. It now reports git's own error.
- `replay_protection` on an `on_alert` trigger made every alert fail with `401`. The spec is now rejected when it
  loads: remove the setting (it applies to `on_webhook` only).
- Sandboxed steps no longer carry git's `Nothing specified, nothing added.` in their output and summary.
- Templates `develop`, `docs`, `dogfood` and `hotfix`: a new work branch starts at the pull request's `base`, not at
  the project branch. A `hotfix` pull request into a release branch carried every unreleased commit. The `git` step
  accepts `base` for this. A work branch that already exists is reused as it is: delete one an earlier run created.
- Docs: four YAML examples (minimal spec, `claude_code` tools, `extra_context`, alert triage) did not load; examples
  are now checked in CI.
- German UI: the chat help, usage hint and input sample showed `lauf` instead of the `run` command
  (`lauf` keeps working as an alias).
- The chat's LLM dropdown was empty when no provider is configured; it now says so.
- The run log, the server log and `alert test` (CLI and chat) reported alerts as sent when delivery failed. Delivered
  and failed channels are now listed separately, in the configured language.
- The run variable `{branch}` was `HEAD` in run worktrees; it is now the project's `repo.branch`. This also applies
  to `pr_review` and `human_gate` without a PR number, which look up the open pull request of that branch.

- An approved `approval: true` gate runs its step again (a regression from the decision requests, #337). The engine
  handed the resumed step its own `step_run` gate request, and a `git` step with `push` took that for the outcome
  of a `git_push` request: it skipped branch, commit and push and still passed. Now only a step's own request
  (`git_push`, `human_input`) reaches it. A run that paused after a failed `gate: false` step also resumed at that
  step instead of at the gate, so the gate opened a second request every time it was approved. It now resumes at the
  step it waited at, and the earlier failure still ends the run `fail`.

### Deprecated

- Hosting providers that do not subclass `fabrikant.hosting.BaseProvider`. They still work, through a
  compatibility wrapper that logs a warning, and will be rejected by a later release.

### Removed

- **Breaking:** the JSON run store backend (#62). The SQL store is the only backend since 0.3.0:
  `FABRIKANT_RUN_STORE` and `FABRIKANT_SESSIONLOG` are gone — a leftover value is rejected at startup with a
  migration hint, instead of a deprecation warning (`fabrikant migrate-runs` itself still starts). The local
  `sessionlog.db` fallback and the command `fabrikant import-runs` were removed; run history from before arrives
  via `fabrikant migrate-runs` (still reads the legacy `runs/*.json` and `sessionlog.db` read-only, and archives
  imported JSON to `state/runs-archive/`; new `--sessionlog PATH` for a session log file that lived outside
  `$FABRIKANT_HOME`; its report follows `FABRIKANT_LANG`). Run logs stay files. Memory and decision requests no
  longer answer "unsupported" — they always live in the SQL store.

### Security

- `pr_review`: **Breaking:** the review rounds are read-only by default — `read` is allowed, `bash`, `edit`, `webfetch` and `websearch` are
  denied (opencode/opencode_cli: deny rules; claude_code: built-ins limited to `Read`, `Grep`, `Glob`), whatever
  the backend default is. The PR text is untrusted: a reviewer with shell and web tools is a data path out for an
  instruction injected into the diff. A reviewer that needs to look at files or run commands opts in via
  `permissions` (opencode) or `tools` (claude_code, copilot). The fix rounds keep the builder defaults. copilot
  has no read-only default (no documented read-only tool list).
- `pr_review`: the review body and inline comments the engine posts no longer carry fabrikant markers from the
  agent's text — an injected reviewer can no longer plant a verdict marker.
- `on_pr` triggers skip pull requests from forks. **Breaking:** loops that are meant to handle them need
  `forks: true` on the trigger. Their text and diff come from outsiders and reach agents that may hold
  credentials. Retries of a run on such a pull request start nothing either. Third-party hosting providers
  should set `PullRequest.from_fork`: left unset (`None`), their pull requests are skipped unless the trigger
  sets `forks: true`, and the log names the provider and the field. Without `updated_at`, only new commits count
  as a change, which the log says as well. Earlier versions: restrict the trigger with a label only maintainers can set.
- Git commands fabrikant runs on the host (`git` step, run worktrees, relay commits and pushes, the sandbox
  exchange, the review worktree) no longer run the repository's hooks or its `core.fsmonitor` command. A hook in
  a `core.hooksPath` inside the worktree (husky, for example), or one that reads tracked config such as
  `.pre-commit-config.yaml`, ran with fabrikant's rights on content an agent session could change.
  **Breaking:** no hook runs on these commands, including git-lfs's `pre-push` hook (LFS objects are no longer
  uploaded by fabrikant's push) and operator `pre-commit`/`commit-msg` hooks; there is no setting to turn them
  back on. Run such checks as a `sandboxed: true` shell step before the `git` step, and upload LFS objects with
  `git lfs push` in a shell step before the push. Earlier versions: do not set `core.hooksPath` to a directory
  inside the repository and keep `.git/hooks` free of hooks that run tracked code.

## [0.2.4] - 2026-12-02

### Security

- Relay: with `FABRIKANT_SANDBOX=1` the `verify` command of a task now runs in the agent container instead of on
  the host, in the worktree the agent session just changed.
  **Breaking:** the command gets the agent environment only (no GitHub token), needs its tools in the sandbox
  image and reaches only what the egress allowlist permits. A command that fails for that reason shows up as
  unchanged progress and blocks the task after a few sessions. 0.2.3 and earlier: remove the ```` ```verify ````
  block from relay briefs; do not turn the sandbox off, which would run the agent on the host as well.

## [0.2.3] - 2026-12-02

### Security

- The authenticated retry of a failed `git fetch` applies only to `https://github.com` remotes. Remotes on other
  hosts use git's own credential setup.
- Sandbox: a step `workdir` that goes through a symlink leaving its git worktree is rejected. Before, the exchange
  followed it and could bundle another repository on the host and write the result into it.

## [0.2.2] - 2026-12-01

### Security

- HTTP API: `GET /api/projects/<name>/spec.yaml` serves only the spec of a known project. Before, it could
  return `*.fabrikant.yaml` files from outside the projects directory to a viewer (with login off: to anyone who
  reaches the server).

### Fixed

- The `llm-guard` detector (extra `injection-llm-guard`) failed to import as installed. It no longer uses the
  `llm-guard` library, which is no longer maintained (archived upstream), and loads the same model through
  `transformers` 5.10 or newer. Detector and extra keep their names; findings now show the model's injection
  probability. This drops the vulnerable versions of `transformers` and `json-repair`. A GPU is not needed.

## [0.2.1] - 2026-11-30

### Security

- The password inside a URL value such as `FABRIKANT_DB_URL` is masked in run logs, run records, exports and the API.
  It was shown in clear text when a step printed the variable. Records written by 0.2.0 or earlier are not rewritten.

## [0.2.0] - 2026-11-29

### Added

- `fabrikant validate` and spec loading (server start) warn about `github_identity` on agent steps and on
  `sandboxed: true` shell steps: the agent or step can read that token. A warning only; limit the token's
  permissions, or do the GitHub calls in a separate shell step.
- `pr_review`: `fix_checks_sandboxed: true` runs the `fix_checks` in the agent container, without any GitHub token.
- The bundled templates (`develop`, `hotfix`, `dogfood`, `docs`) run their lint, test, docs-check and fix-check
  commands sandboxed. With `FABRIKANT_SANDBOX` on, the agent sandbox image therefore needs the project's tools, and
  package installs go through the egress allowlist. With the sandbox off nothing changes except a warning per step.
  GitHub token variables listed in `FABRIKANT_AGENT_ENV_EXTRA` no longer reach sandboxed shell steps.
- Shell steps: `sandboxed: true` runs the command in the per-run agent container (ADR 0054), with a clone of the
  worktree plus the remote default branch and fabrikant's `scripts/` mounted read-only; `github_identity: dev|reviewer`
  runs `gh`/`git` as that role. Both keys are now rejected on step types that ignore them.
  In a sandboxed step without `github_identity` a `scripts/…` path the worktree has itself runs from the worktree;
  on the host, and whenever the step has a token, the spec directory's helper keeps running. Repo code run by a step
  with `github_identity` can read that token.
- The agent sandbox image builds on arm64 too (per-architecture OpenCode binary and checksum).
- Loop option `exclusive_group`: loops of the same group never run at the same time for the same issue/PR (e.g. a
  review loop and a fix loop on one PR). A trigger run blocked this way is dropped like one over `max_parallel`
  (with `reconcile` it fires again on the next poll); queued manual runs and resumes wait. A run paused for
  approval keeps holding its issue/PR for the whole group.
  `fabrikant replay` and `eval` now claim with the original run's issue/PR, so they are refused while it is busy.
- Variable `{fabrikant_scripts}`: the helper scripts shipped inside the package (also mounted read-only at the same
  path into the agent sandbox). Bundled templates use it. The server Docker image now includes `gh`.
- `fabrikant validate` warns about spec keys the schema doesn't know (`⚠ <project>: unknown spec key <path>: <key>`).
  The engine ignores them, so a typo or a key from a newer fabrikant version would otherwise silently have no
  effect. `x-` keys and keys a step plugin declares in its schema (literal or via `patternProperties`) are exempt
  (steps of a plugin without a key list or with open `additionalProperties` are not checked); the exit code is
  unchanged.
- The spec schema documents the backend step options `sandbox` (codex), `tools` (copilot) and `username`/`password`
  (opencode).
- `scripts/pr-status.py`: new subcommands `review-check` (did the reviewer actually post a marker review for the
  head?), `sync-base` (keep a PR on its base via `update-branch`, conflict label), `reply-context` / `post-replies`
  (host-side gate and posting for the pr-reply loop: reply drafts with `re=` markers, checked issue references,
  follow-up issues labelled `fabrikant-followup`) and `issue-candidates` (issue lookup list for sandboxed agents).
  `post-review --sha` lets the host build the verdict marker from a `verdict` field; forged fabrikant markers in the
  body are stripped. `new-comments` gains `--ignore-bots`/`--keep-bot`, skips machine-reviewer receipts and treats
  comments named in reply markers as answered (the `--state` file is optional). Non-fatal problems are reported on
  stderr as `::fabrikant-warning::<text>`.
- `scripts/sonar_issues.py`: converts Pyright and ShellCheck JSON into one SonarQube generic issue report (rule IDs
  `<tool>:<rule>`); replaces `scripts/pyright_sonar.py`.
- `claude_code` agent steps: `tools` is the hard limit on the available built-in tools (`--tools`);
  `allowed_tools` sets pre-approval rules (`--allowedTools`) and runs the CLI in `dontAsk` mode, denying calls
  that would prompt (calls needing no approval and `settings.json` approvals still run). Both keys accept a list
  or a comma-separated string; copilot's `tools` now accepts a list too.
- `on_pr` trigger `reconcile: updated`: reconciles per observed PR state (`updated_at` at poll time), so pushes,
  comments, reviews and label changes fire a run, also across a server restart — one run per observed snapshot:
  several changes between two polls collapse into one run. New variable `{pr_updated_at}`.
- `on_pr` reconcile keys (`on_pr:#N@<sha>`, `on_pr:#N@u<stamp>`) are deduplicated at execution time too (a
  delayed queued copy no longer runs twice; like for `on_issue`/`on_slack`, the record check now runs while
  holding the run claim, closing the gap where the earlier run finished between check and claim), and retry attempts carry the same key form as the retried run
  (`@u<stamp>` for `reconcile: updated`), so the next poll sees them. Plain `on_pr:#N` stays repeatable.
- Shell step markers: with the opt-in `done_marker: true`, a line `::fabrikant-done::` (exit 0) ends the run
  early and successfully (without the key the line is ordinary output, so test/lint output or echoed PR text
  cannot skip later gates); lines `::fabrikant-warning::<text>` report non-fatal problems (⚠ in the run log, `WARNING:` at the end of the output).
- Docs: [getting started](docs/getting-started.md) lists recommended opt-ins that are off by default.

### Security

- `claude_code` steps with `tools` or `allowed_tools` no longer load the working directory's project/local
  settings, `.mcp.json` or project/user hooks (`--setting-sources user --strict-mcp-config`, hooks disabled;
  administrator-managed hooks still apply): a PR under review can no longer run commands through its own
  `.claude/settings.json`. On hosts with an enterprise `managed-mcp.json` Claude Code refuses
  `--strict-mcp-config`, so such steps fail as a configuration error (`environment`).

### Deprecated

- The JSON run store (`FABRIKANT_RUN_STORE=json`) is deprecated and will be removed in 0.3.0 (#62). Switch with
  `fabrikant migrate-runs`.

### Fixed

- `scripts/fabrikant-autoupdate.py` looks for active runs in the configured run store. It only read the JSON run
  files, so with the default SQL store it restarted the service during running runs.
- File changes made by the review session of a `review` or `pr_review` step are discarded (since 0.1.0 they stayed
  in the run worktree, and a fix round committed and pushed them, e.g. a lock file written while running the tests).
  The run log names the discarded files. In a project without a `repo` block they are only reported.
- The pause message of an approval step prints a working command (`fabrikant approve <run_id> --project <name>`).
- Runs with a `review` or `pr_review` step were not saved by the SQL run store (the default) since 0.0.1:
  `review.acceptance` was rejected, so the approval pause or run end crashed and the run stayed `running`. The
  acceptance criteria are now stored (new table `review_acceptance`; the database migrates on first access).
  Results of runs affected before the upgrade are not recoverable from the database.
- A run whose record the store rejects now ends as `error` (`failure_kind: environment`) instead of staying
  `running`.
- Review summaries, findings and acceptance evidence are masked for secrets like other run-record texts.
- The bundled `review-pr` template ran `{fabrikant_home}/scripts/pr-status.py`, which neither the wheel nor the
  Docker image contained; as the step is non-gating, escalation silently never happened. The helper now ships in
  the package (`fabrikant/scripts/pr-status.py`); `scripts/pr-status.py` in a checkout is a shim for existing specs
  and prompts. The wheel smoke test runs `--help` on every script a bundled template references.
- A `claude_code` step whose login is dead (`OAuth token revoked` or `expired`) fails as `environment` instead of
  `unknown`.
- Network blips (DNS, dropped connections) no longer fail a run whose work is done: GitHub/GitLab API calls and
  `git fetch`/`push`/`pull` retry transient errors with growing waits (about 2 minutes) before the step fails as
  `transient` ([run retry](docs/runs.md#run-retry-adr-0036)). A write POST (new issue, comment, GraphQL mutation) is
  replayed only if it never reached the server, so a lost answer cannot create a duplicate; git blob/tree uploads
  and GraphQL queries are always replayed.
- A failed step no longer hides its cause behind a noisy tail: the run log shows a failure-aware excerpt (windows
  around pytest failures, tracebacks, crashes and verdict lines, plus the tail; cuts are stated), and a failed
  shell step's summary names the last failure-marker line instead of the last stdout line, which could be a
  green partial result ([failure summary](docs/runs.md#failure-summary-and-log-excerpt)). Over-long output of a
  failed shell step keeps the windows around failure markers, its start and its end in the run record instead of
  only the start.
- An agent session that exhausts the model's context window is no longer retried with the same input: the run log
  warns to rescope the work and the step fails as `outcome` instead of `unknown`/`transient`
  ([backends](docs/backends.md)).
- A failed `codex` session reports its `ERROR:` lines (e.g. a spend cap or auth error) as the failure text instead of
  the first 300 characters of stderr, which were mostly banner and prompt
  ([codex](docs/backends.md#codex-openai-codex-cli)).
- `scripts/pr-status.py`: `gh` calls ride out network blips (reads retry on any network error, writes only when no
  connection was made); a persisting network error exits with 75 (`transient`). Escalation counts verdicts and fix
  rounds only since the last escalation, so resuming an escalated PR grants a fresh budget.
- `scripts/ci-matrix-pytest.py`: pytest dying from a signal is a crash, not a red result — the entry is rerun once
  and a lasting crash exits with 75 (`transient`) instead of 1.
- With `FABRIKANT_SANDBOX=1`, command-line LLM providers (`FABRIKANT_LLM_*_CLI`) failed on every call (`not a git
  repository`). Each call now runs in the container in an empty throwaway repository. The container does not see the
  host's CLI login: set the credential in the environment
  ([CLI providers and the sandbox](docs/chat.md#cli-providers-and-the-sandbox)).
- Sandboxed `copilot` failed with `ENOSPC`: the CLI unpacks about 260 MB into `HOME`, a 256 MB tmpfs in the container.
  The agent sandbox image now brings the package unpacked; rebuild the image. The Copilot API hosts are still not in the
  default egress allowlist; [backends](docs/backends.md#copilot-github-copilot-cli) says which to add. A reply from a signed-in `copilot` in the sandbox has not been verified yet.

### Changed

- The source distribution contains only what the package build needs (`src/fabrikant`, `README.md`,
  `LICENSE` and project metadata). Docs, tests, CI and deployment files are no longer shipped; get them from
  the repository.
- The command, MCP tool and template parameter tables of the docs are generated from the code
  (`uv run python scripts/docgen.py`, checked by `scripts/lint.sh`; #105). Hand-maintained gaps in the API routes,
  environment variables and agent step keys are filled in.

## [0.1.0] - 2026-11-25

First public release.

### Added

- Local software factory: agentic development loops defined as YAML specs, run with gates, steered from a web UI
  or chat (see [README](README.md) and [docs/](docs/README.md)).
- Community files: code of conduct, issue and PR templates, Dependabot, CODEOWNERS.

[Unreleased]: https://github.com/didaskomathetes/fabrikant/compare/v0.4.2...HEAD
[0.4.2]: https://github.com/didaskomathetes/fabrikant/releases/tag/v0.4.2
[0.4.1]: https://github.com/didaskomathetes/fabrikant/releases/tag/v0.4.1
[0.4.0]: https://github.com/didaskomathetes/fabrikant/releases/tag/v0.4.0
[0.3.0]: https://github.com/didaskomathetes/fabrikant/releases/tag/v0.3.0
[0.2.4]: https://github.com/didaskomathetes/fabrikant/releases/tag/v0.2.4
[0.2.3]: https://github.com/didaskomathetes/fabrikant/releases/tag/v0.2.3
[0.2.2]: https://github.com/didaskomathetes/fabrikant/releases/tag/v0.2.2
[0.2.1]: https://github.com/didaskomathetes/fabrikant/releases/tag/v0.2.1
[0.2.0]: https://github.com/didaskomathetes/fabrikant/releases/tag/v0.2.0
[0.1.0]: https://github.com/didaskomathetes/fabrikant/releases/tag/v0.1.0
