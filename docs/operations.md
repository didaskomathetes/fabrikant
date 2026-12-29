<sub>📚 [Docs](README.md) › [Operate it](README.md#-operate-it)</sub>

# Operations

## Local operation (systemd user units)

Permanent operation runs as a user service instead of a foreground `fabrikant serve`, so that scheduler/cron
triggers survive closing the terminal and reboots. Only one `serve` process at a time
([single node](runs.md)). The units below are for a source checkout; for a pip install see
[plugins.md](plugins.md#install) and the Docker image.

The units in `deploy/` contain no checkout paths. They read `FABRIKANT_HOME` (the root of the checkout, same
meaning as in `config.py`) from **one** file per machine and switch there via
`/bin/sh -c 'cd "$FABRIKANT_HOME" && exec ...'` (systemd doesn't expand variables in `WorkingDirectory=`). If the
variable is missing, the unit aborts with "FABRIKANT_HOME missing".

```bash
# ~/.config/fabrikant/deploy.env — create once per machine, from the repo root
mkdir -p ~/.config/fabrikant
echo "FABRIKANT_HOME=$PWD" > ~/.config/fabrikant/deploy.env
# example content: FABRIKANT_HOME=/home/<user>/src/fabrikant
```

```bash
cp deploy/fabrikant.service deploy/fabrikant-autoupdate.{service,timer} ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now fabrikant.service fabrikant-autoupdate.timer
journalctl --user -u fabrikant -u fabrikant-autoupdate -f      # logs
```

systemd starts without a shell profile: agent CLIs outside `/usr/bin` (`copilot` via nvm, `claude`, `opencode`)
are otherwise missing from `PATH` → agent steps fail with "CLI '...' not in PATH". Set it per machine via a
drop-in:

```ini
# ~/.config/systemd/user/fabrikant.service.d/path.conf
[Service]
Environment=PATH=%h/.nvm/versions/node/<version>/bin:%h/.local/bin:%h/.opencode/bin:/usr/local/bin:/usr/bin:/bin
```

Don't forget `enable`, or nothing starts after a reboot (`systemctl --user is-enabled fabrikant`); without a
login you also need `loginctl enable-linger`.

**Auto-update after merges** (`scripts/fabrikant-autoupdate.py`, timer every 5 min): pulls `main` from `origin`
with `--ff-only` (only on branch `main`; with local commits/conflicts it aborts with exit 1, nothing is
overwritten), runs `uv sync` if `pyproject.toml`/`uv.lock` changed and restarts `fabrikant.service` if anything
in the checkout has changed since the start commit (`state/serve-commit`, written via `ExecStartPre`). Restarts
happen only when idle — if the run store has `running`/`queued` runs, it is deferred to the next tick (a restart would orphan
them as `error`/`interrupted`; auto-retry kicks in if configured, ADR 0036). `needs_approval` runs don't block.

GitHub App token refresh units (`deploy/gh-token-refresh*.{service,timer}`): see
[configuration.md](configuration.md#github-identity-and-commits).

## Packaged helper scripts (ADR 0107)

The helper scripts in the repository's `scripts/` are packaged into the `fabrikant` wheel as
`fabrikant/scripts/`, so the Docker image and the Helm chart's image ship the scripts of their own version. A
spec `scripts/...` reference whose name fabrikant ships resolves to that packaged copy before the spec
directory: after upgrading the Python package, replacing the Docker image or running `helm upgrade`, loops use
the new helpers without copying anything into spec directories. Under the Kubernetes sandbox runtime the
execution pods and run Jobs run the server image (unless `env.FABRIKANT_K8S_RUN_JOB_IMAGE` overrides it — keep
an override on the same fabrikant version so its helpers match).

Scripts a deployment adds under its own names (not shipped with fabrikant) keep resolving from the spec
directory and are never overwritten. A same-named local copy of a shipped script is left on disk but no longer
runs; when its content differs from the packaged copy, `fabrikant validate` and server spec loading report a
drift warning naming both files. Delete the stale copy to silence it (or update it if the deployment keeps its
own copy in source control). A local copy that is the repository's compatibility shim (the thin wrapper that
locates and runs the packaged canonical helper) is treated as up to date, so syncing the repository's `scripts/`
directory does not warn permanently. `$PWD/scripts/...` still runs the project worktree's own copy deliberately.
One exception in the sandbox: a step without a code-host token resolves `scripts/...` worktree-first (e.g.
`scripts/check-adr-numbers.py`), so when the project worktree carries the file it runs that worktree copy;
otherwise it runs the packaged copy of the running fabrikant version, so deploying a new fabrikant package/image
carries the fix.

## Kubernetes

The server can run on Kubernetes with the [Helm chart](../deploy/helm/fabrikant/README.md). Runs then execute inside
the server pod, without the Docker sandbox; with the chart's Kubernetes sandbox runtime, agents and `sandboxed: true`
shell steps run in isolated pods ([backends](backends.md#security-layers-for-agent-processes)).

The step namespace and workers have no server state database, so connections created in the web UI (ADR 0052) do not
reach them. Configure a complete env provider instead (`FABRIKANT_LLM_PROVIDERS`, `FABRIKANT_LLM_<NAME>_URL`,
`FABRIKANT_LLM_<NAME>_MODEL`): an `llm` step selects it with `provider: <env-provider>` (optionally `model: <model>`);
a sandboxed `opencode` agent step references `<env-provider>/<model>`. Other agent steps can use `FABRIKANT_AGENT_*`
(`connection: env`). Stage 3 will resolve connections in the run orchestrator, which has the database, and hand only
the values a step needs to the execution explicitly; execution pods still get no database access (ADR 0075).

### Egress allowlist: one value, one place

Each installation has one egress allowlist value (ADR 0051, amendment 2026-12-10):

- **Kubernetes:** the Helm value `egressProxy.allowlist` of
  [deploy/helm/fabrikant-steps](../deploy/helm/fabrikant-steps/README.md) (`chat.allowlist` for the chat proxy).
  Add a host and run `helm upgrade`; it restarts the proxy, which renders its filter at start. Execution pods need
  no restart. The server checks an LLM connection's endpoint host against the same value: it reads the chart's
  ConfigMap through the Kubernetes API (the chart's Role grants `get` on it; the value is reused for 30 s), so a
  missing host fails when the connection is resolved. A missing or unreadable ConfigMap fails that check closed,
  as the proxy does not start without it either.
- **Docker:** `FABRIKANT_EGRESS_ALLOWLIST` (or `FABRIKANT_EGRESS_ALLOWLIST_FILE`; `FABRIKANT_CHAT_EGRESS_ALLOWLIST`
  for the chat proxy) in the server's env. Run `fabrikant egress start` to replace the proxy with the new filter.
  `fabrikant egress status` reports the filter of the running proxy (its mounted filter file) and calls out when
  it differs from the current configuration.
  The same variable feeds the endpoint-host check, so a missing host fails when the connection is resolved
  (`… is not on the egress allowlist`).

When a sandboxed session fails with `403 Filtered`, fabrikant appends a hint naming the setting and the restart for
the current runtime, and the host when it knows it (an opencode connection's endpoint). Otherwise the proxy log
names the refused host. A failed tunnel that the filter let through (for example `500 Unable to connect`) gets a
different hint: the host is down, its name does not resolve, or it has a private address — for the agent proxy on
Kubernetes naming `egressProxy.privateHosts` (Helm chart fabrikant-steps, with the address's CIDR and port);
outside Kubernetes or for the chat proxy naming no chart value. A bare `ERR_PROXY_TUNNEL` or another status gets a
neutral hint pointing at the proxy log, which shows whether the filter refused the host or the connection failed.

### Egress proxy after a host or VM restart

On local Docker/Podman installations with the sandbox enabled the egress proxies live outside the server process
(`--restart unless-stopped` does not bring a container back if it was stopped, and a VM restart or a manually
stopped container can leave the proxy down). The server now ensures the agent proxy — and the chat proxy when
`FABRIKANT_CHAT_MCP_URL` is set — at startup, and every sandboxed step (agent, shell, CLI-backed `llm` and relay
verify) ensures the relevant proxy before running. A stopped proxy is started once; a running proxy is checked and
never recreated. If the proxy is running but does not answer, or cannot be started, the sandboxed step fails as
`environment` with a message naming the proxy before any agent or command runs. `fabrikant egress start` remains the
explicit way to replace the proxy (for example after changing its allowlist or configuration), and
`fabrikant egress status` still reports the running proxy's state. Kubernetes installations are unaffected: their
egress proxy is managed by the step chart, and with the sandbox off no local proxy is checked. Installations that
configure their own sandbox network (`FABRIKANT_SANDBOX_NETWORK` / `FABRIKANT_CHAT_SANDBOX_NETWORK`) or proxy URL
(`FABRIKANT_EGRESS_PROXY_URL` / `FABRIKANT_CHAT_EGRESS_PROXY_URL`) do not use fabrikant's proxy: it is neither
ensured nor reported in health. `/api/health` exposes the local proxy state in `egress` and reports
`status: "degraded"` while the sandbox is enabled and a configured local proxy is not answering; liveness (`ok`)
stays `true`.

### Proxy connection cap

`egressProxy.maxClients` (Kubernetes, default 50) / `FABRIKANT_EGRESS_MAX_CLIENTS` (Docker) sets tinyproxy's
`MaxClients` — the concurrent client connections the proxy accepts. Sandboxed steps that fetch dependencies in
parallel (e.g. `uv` resolving packages, ~20 connections per sync) share this cap with the agent session's own
connections. When it is exhausted the proxy refuses new connections and the affected step stalls without output
until its step timeout — a step that times out while idle is the signature. Raise the value (and restart the
proxy via `helm upgrade` / `fabrikant egress start`) when steps fetch dependencies in parallel.

### HTTPS-only egress

`egressProxy.httpsOnly: true` (Kubernetes; `chat.httpsOnly` for the chat proxy) / `FABRIKANT_EGRESS_HTTPS_ONLY`
(Docker) drops `ConnectPort 80`: the proxy renders only `ConnectPort 443` and accepts no CONNECT tunnel to port 80.
On Kubernetes the chart's NetworkPolicies also allow only TCP 443, which blocks plain absolute-form HTTP to port 80
as well. On Docker there is no NetworkPolicy, and tinyproxy's `ConnectPort` governs the CONNECT method only, so a
plain `GET http://allowed-host/` still leaves the proxy on port 80. The default keeps ports 80 and 443. DNS and the
chat MCP listener are unaffected.

### Egress proxy idle timeout

`egressProxy.idleTimeout` (Kubernetes) / `FABRIKANT_EGRESS_IDLE_TIMEOUT` (Docker), default 600, range 1-86400,
sets tinyproxy's `Timeout` for both proxies: seconds a proxied connection may stay idle before the proxy closes it.
It applies to proxy connections only, not to step timeouts or agent session limits.

A measurement on one installation (20,171 paired connections) found lifetimes p50/p90/p99 of 0.3 s / 3.7 s / 81 s,
0.09 % above 600 s (live API streams that kept moving data), **0** idle-timeout closes, and 633 `MaxClients 50`
refusals: slots ran out from bursts of parallel downloads, so raising `maxClients` is the fix and a lower timeout
would not have freed a slot. Change the timeout only if `fabrikant_egress_idle_timeouts_total` stays 0 while
`fabrikant_egress_max_clients_refused_total` grows and `fabrikant_egress_connection_seconds` shows many long-lived
connections ([metrics](metrics.md)). The log has no byte timings: the lifetime histogram is an upper bound for the
quiet gaps inside a stream.

## Worker pool

Trigger runs execute on a bounded pool of daemon workers (`FABRIKANT_WORKERS`, default 4). For local development
/ initial testing: `FABRIKANT_WORKERS=1` → all runs serially on a single agent worker (no parallel LLM
sessions). Daemon threads: Ctrl+C (or SIGTERM/SIGHUP) ends the process without waiting for running pool runs;
running shell steps and one-shot agents are terminated together with their process group.

**System lane.** Trigger runs of loops with `lane: system` (light, worktree-less housekeeping such as a token
refresh or merge checks) do not use the worker pool, so they never queue behind long agent runs, even with
`FABRIKANT_WORKERS=1`. They run in a second, small bounded pool with its own queue (`FABRIKANT_SYSTEM_WORKERS`,
default 2): beyond the cap, system-lane runs wait in the lane's queue. The cap is the enforcement. The spec's step
allowlist for `lane: system` only describes which loops belong there (specs are trusted operator config), it does
not prove a loop is light. Shell steps in a system-lane loop default to a 120 s timeout instead of 600 s. The
schedule view and MCP `queue_status` report the lane's cap and its running and queued runs (`system_workers`,
`system_busy`, `system_queue`). At server end, fabrikant refuses new system-lane work, drops the queued (not yet
started) system-lane run closures — their persisted `queued` records are resumed after the restart — and waits up to 20 s for the running ones;
then it terminates all step process groups. A second SIGTERM/SIGHUP/Ctrl+C cuts the wait short, and the step
processes are terminated anyway. The 20 s stay clearly below the Helm `terminationGracePeriodSeconds` (30 s); keep
that margin if you lower the grace period.

## Parallel runs and worktrees (ADR 0028)

Each run works in its own git worktree (`<WORKTREES_DIR>/<project>/<run_id>`; `FABRIKANT_WORKTREES`, default
`~/.local/state/fabrikant/worktrees/<installation>` — deliberately outside the checkout so IDEs don't index the
run checkouts, ADR 0047 addendum), which is cleaned up at the end (or on reject, and after a crash on the next
server start); a run in `needs_approval` keeps it for the resume, but detaches its local branch (HEAD at the same
commit, including uncommitted changes) so another run can check out, commit and push that branch. Resuming
re-attaches the branch when it is free again; if another worktree still holds it, the resume stays detached at the
saved commit and a later merge step still sees the moved PR head ([ADR 0106](adr/0106-paused-run-releases-branch.md)).
If the released branch was advanced before the resume and is free again, re-attaching rewinds it to the saved
commit; the displaced tip is kept in the shared repo under `refs/fabrikant/branch-backup/<run_id>/<sha>`. List
these refs with `git for-each-ref refs/fabrikant/branch-backup` in the project checkout; delete one with
`git update-ref -d <ref>` once nothing needs the displaced commits.
`max_parallel` (project spec, default 3) limits
concurrent runs per project; specs without `repo:` run without isolation in `root` and are therefore fixed at
`max_parallel: 1`. Trigger runs over the limit are dropped, manual/chat runs and approved resumes are queued
(ADR 0015) and wait for a free slot. `worktree: false` loops (ADR 0020) don't occupy a slot. At most one active
run runs per loop + issue/PR. Trigger runs are persisted as `queued` records before they enter the pool, so a
trigger waiting for a worker survives a server restart (requeued at start, with the pause/disable check applied
then); a trigger discarded because no slot was free leaves an `error` record without its trigger, so reconcile
polls fire it again. `state/replied-comments.json` and `state/reviewed-prs.json` are merged under lock
into `state/agent/<project>/`. Operation: exactly **one** fabrikant process per project (see ADR 0028). True
parallelism needs `FABRIKANT_WORKERS` > 1.

**`exclusive_group`** (loop option, e.g. on `review-pr` and `pr-reply`): loops with the same group never run at the
same time for the same issue/PR.

- A trigger run blocked this way is dropped like one over the limit (with `reconcile` it fires again on the next
  poll); queued runs wait.
- A run paused for approval holds its issue/PR for the whole group until it is decided; of two paused group-mates on
  the same issue/PR, the older one resumes first. Waiting runs recheck the run store every five seconds, so decisions
  made by another process release them too.
- Slots, dedup, loop limits and `exclusive_group` only hold within one fabrikant process: a standalone
  `fabrikant run`/`approve` next to a running server sees only the server's paused runs (from the run store), not its running ones, and can
  start a group-mate for the same issue/PR. Don't start loops of a project by CLI while its server is running.

**Loop `max_parallel`** (loop option, integer ≥ 1, ADR 0028 amendment 2026-12-08): at most that many runs of
the loop at once, across all issues/PRs, e.g. `max_parallel: 1` for a loop that uses a host-wide resource (a local
docker compose stack with a fixed project name, container names and ports). The project's `max_parallel` still
applies; both limits must have room.

- Same rules as the project slots: a trigger run over the loop limit is dropped (with `reconcile` it fires again on
  the next poll); manual, chat and API runs and approved resumes are queued and wait for a free loop slot on their
  own thread, without holding a pool worker and without asking again for approval.
- A run paused for approval holds no loop slot; its resume waits for one like any queued run.
- It applies to every loop that sets it, also `worktree: false` and `lane: system` loops: the limit is about the
  loop, not the worktree or the pool.
- While a queued run waits only for its loop slot, trigger runs of the project's other loops are not held back;
  trigger runs of the same loop yield to it.
- `/api/schedule` lists every loop with its own limit under `queue.loops` (`limit`, `running`, `waiting`); the
  schedule view shows them next to the project slots.
- An approved run whose resume waits for a loop or project slot is decided: it keeps the status `needs_approval`
  (with `approval_queued: <time>`) but is shown as **"approved, waiting for a slot"** with the limit and its place in
  line (e.g. `trace-run 1/1, #2 of 2 in line`), who approved it and when (issue #397). It is not counted as awaiting
  approval anywhere: not in the project card's ⏸ badge (it gets its own ⏳ badge), the approvals inbox, the run list
  filter `needs_approval` (filter `approval_queued` instead), `/api/schedule` `queue.approval` (it is listed under
  `queue.queued_resumes`) or MCP `queue_status`/`list_approvals`. The place in line orders the scope's waiting runs
  by the time they started waiting; the slot goes to whichever waiter wakes first, so it is an estimate.
- Like the project slots, the loop limit holds only within one fabrikant process (see above).

## One-off: label migration (`ready to develop` → `ready for development`)

Relabel existing issues once (needs `gh`, create the label first):

```bash
gh label create "ready for development" --repo OWNER/REPO || true
for n in $(gh issue list --repo OWNER/REPO --label "ready to develop" --state all --limit 500 --json number -q '.[].number'); do
  gh issue edit "$n" --repo OWNER/REPO --add-label "ready for development" --remove-label "ready to develop"
done
gh label delete "ready to develop" --repo OWNER/REPO --yes   # optional, afterwards
```
