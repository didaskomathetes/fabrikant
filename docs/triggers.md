<sub>📚 [Docs](README.md) › [Write loops](README.md#-write-loops)</sub>

# Triggers, pause/disable and alerts

Trigger types (`config.TRIGGER_TYPES`): `manual`, `cron`, `on_file`, `on_issue`, `on_pr`, `on_webhook`,
`on_alert`, `on_slack`.

- **manual** — UI button, CLI, API, chat
- **cron** — 5 fields (`min hour dom mon dow`, `*`, `*/n`, `a-b`, lists). `on_start: true` additionally fires
  once after server start (or on the first tick after a resume) — e.g. for `token-refresh`, so that after a
  server pause no loop starts with an expired 1h token. Until this run is done (max. 2 min), the project's other
  triggers (cron, file, issue and PR polls) wait.
  **Catch-up (#389):** the scheduler remembers the minute it last evaluated each cron trigger. If a tick took longer
  than a minute and jumped over a due minute (say `:00` of `*/30`), the next tick fires it late, once, and logs
  `cron <project>/<loop> fired late by N s`. Several minutes missed in one gap fire once (the latest). The look-back
  is bounded to twice the cron's shortest interval (1 h if that can't be computed), so a long gap fires at most once.
  There is no catch-up for the time before the server started or while the loop was paused or disabled: the first
  evaluation then counts only the current minute. For loops like `token-refresh`, combine the schedule with
  `on_start: true`; that covers the restart and the resume, catch-up covers slow ticks while the server runs.
  Each tick evaluates the cron triggers of all projects before any polls; the polls (file, issue, PR, Datadog, Slack) stop
  20 s after the tick start, and the rest continue first in the next tick. A tick slower than 30 s logs a warning
  with its slowest trigger. `GET /api/schedule` shows per cron loop `next_due` and `last_fire` (`at`, `due`,
  `late_s`, since server start)
- **on_file** — fires when a file in the glob (relative to `root`) changes and has been stable for `debounce`
  seconds
- **on_issue** — polls the code host, GitHub or GitLab (`repo` from spec or trigger, optional `labels`), starts the loop for every new
  issue. With `reconcile: true` (ADR 0014) it instead fires for every open issue for which the loop has never
  had a run — survives restarts; max. `max_per_poll` (default 2) runs per poll, oldest first. Optional
  `priority_labels` (ADR 0021, e.g. `[p0, p1, p2, p3]`): issues with a higher priority label first, unlabeled
  last. `skip_blocked: true` (ADR 0031, only with `reconcile`): issues with unresolved GitHub "blocked by"
  dependencies don't start, but on the first poll after the last blocker was closed as `completed`
  (`duplicate`/`not_planned` keep blocking). GitHub only: GitLab has no issue dependencies, so there the poll
  fails and starts nothing. `exclude_labels` (also on **on_pr**, ADR 0059, e.g.
  `[needs human]`): items with one of these labels do not start; once the label is removed they fire again
- **on_pr** — polls GitHub pull requests or GitLab merge requests (`repo` from spec or trigger, optional `labels` (AND semantics), `poll` in
  seconds, `states: [open|closed]` (default `[open]`)), starts the loop for new/updated PRs (updated_at change)
  and on state changes (e.g. open→closed if `closed` is in `states`; `closed` includes merged pull requests, on GitLab too). Dedup: a PR fires only on change — polling
  the same PR again doesn't trigger a second run. Variables: `{pr_number}`, `{pr_title}`, `{pr_url}`, `{pr_author}`,
  `{pr_head_ref}`, `{pr_head_sha}`, `{pr_updated_at}`, `{pr_body}`. `reconcile: true` (ADR 0011): also fires for existing PRs, but only if no previous `on_pr` run
  exists (status irrelevant; restart-proof; reconciling controller). `reconcile: head` (ADR 0023): like `true`,
  but per head SHA (`on_pr:#N@<sha>`) — every new push fires exactly once, a discarded trigger (lock busy,
  restart) is caught up on the next poll. `reconcile: updated`: like `head`, but per observed PR state (`updated_at` at
  poll time, `on_pr:#N@u<stamp>`) — pushes, comments, reviews and label changes fire a run, also when they
  happened during a restart (e.g. a loop answering review comments). A third-party
  provider without `updated_at` keys on the head SHA instead ([plugins.md](plugins.md#custom-hosting-providers)). The guarantee is one run per observed
  snapshot, not per change: several changes between two polls collapse into the latest `updated_at` and fire
  once, so the loop must read the PR's current state (all new comments), not assume a single event. The loop's own PR actions (reply comment,
  push, label) also bump `updated_at` and fire it once more: it needs a gate step that ends without touching the
  PR when there is nothing new (e.g. `done_marker: true` + `::fabrikant-done::`, see runs.md), otherwise it retriggers itself endlessly.
  In both `head` and `updated` mode the key is also the execution-time dedup (a delayed queued copy of a key
  that already has a run record is discarded) and the key of retry attempts (the attempt carries the PR's
  current SHA/`updated_at`, so the next poll sees it as done). Additional variables: `{pr_head_sha}`,
  `{pr_updated_at}`
  Pull requests from forks are skipped (logged once per PR): their title, body and diff are written by
  outsiders. `forks: true` includes them; use it only for loops whose agents hold no credentials. A pull
  request whose origin the host does not report counts as a fork. Retries follow the same rule: a retry of a
  run on a fork's pull request starts nothing unless the trigger sets `forks: true`.
- **Polling failures** — when an `on_issue`, `on_pr` or Datadog `on_alert` poll is rejected with HTTP 401/403 (expired/invalid
  token; a rate-limited 403 is transient and does not degrade), the scheduler logs the trigger, repo (or Datadog site) and
  status, and marks the project degraded in
  `fabrikant list` and the web UI. The project stays degraded until a poll succeeds again. With `notify`
  configured, one alert is sent per outage (not per poll). Persisted state: `state/trigger-health.json` (ADR 0077).
  Entries and per-repo alert memory expire after 30 days without a recorded failure, so an ongoing outage stays one outage.
  Set `trigger_degraded_reminder` (e.g. `7d`, `12h`, `30m`; off by default) at the project top level to repeat the
  `trigger_degraded` alert after that interval while a long outage continues. The reminder clock is kept per repo
  across projects (like the outage alert), so projects polling the same repo share one reminder schedule.
- **on_webhook** — `POST /api/webhook/<project>/<loop>` (ADR 0027). Auth via HMAC-SHA256 of the raw body in the
  header `X-Fabrikant-Signature: sha256=<hex>`; wrong/missing → `401`. Opt-in replay protection
  (`replay_protection: true`) via `X-Fabrikant-Timestamp`/`X-Fabrikant-Nonce` (ADR 0058). Payload→variables via `map` (dot paths; invalid JSON
  `400`, missing field `422`). CORS only for `FABRIKANT_WEBHOOK_ORIGIN` (tunnel origin, never `*`); over this
  host only the webhook route is reachable.
  ```yaml
  triggers:
    - type: on_webhook
      secret_env: MYAPP_HOOK_SECRET   # env name, never the value
      map: {issue_number: issue.number, title: issue.title}
  ```
- **on_alert** (`source: sentry` or `cloudwatch`) — `POST /api/alert/<project>/<loop>` (ADR 0045): Sentry/CloudWatch intake. Auth as with
  `on_webhook` (HMAC in `X-Fabrikant-Signature`; Sentry additionally `Sentry-Hook-Signature`), otherwise `401`.
  Variables: `alert_source|title|message|level|service|url|fingerprint`. CloudWatch state ≠ `ALARM` →
  `200 ignored`, no run. Reachable via the tunnel host.
- **on_alert** (`source: datadog`) — polls Datadog monitors (ADR 0045), so it needs no public address, and starts
  exactly one run each time a monitor group triggers.
  ```yaml
  triggers:
    - type: on_alert
      source: datadog
      token_env: DATADOG_TOKEN        # env name, never the value
      site: datadoghq.eu              # optional, default datadoghq.com; the API is https://api.<site>
      monitors: [1234567, 1234568]    # required allowlist of monitor ids
      poll: 60                        # optional, seconds
  ```
  The token is a Datadog personal or service access token with permission to read monitors (scope `monitors_read`),
  sent as `Authorization: Bearer`; no API or application key. A loop has at most one Datadog trigger.
  - **Variables:** those of the other sources, plus `alert_monitor_id`, `alert_group` and `alert_triggered_at` (epoch
    in seconds). `alert_title` is the monitor's name, `alert_message` its message template, `alert_service` the
    `service:` tag, `alert_level` the group's status at the time of the poll (`OK` if it already recovered). An
    ungrouped monitor has the group `total`, or `*` if it is a composite one. Names, messages, tags and groups are
    untrusted: in `llm` steps only via `untrusted:`, in `shell` steps only via `env:` — never inline in `cmd` (ADR 0008).
  - **What counts:** a new `last_triggered_ts` of the group, not its current state, so an alert that recovered before
    the poll still starts its run. Recoveries and renotifications start none. Datadog keeps only the latest trigger
    per group: if a group triggers several times between two polls, one run starts. The status at trigger time (alert
    or warn) is not known, and muted monitors are not filtered out.
  - **Dedup:** `state/datadog/` keeps the last handled trigger per group and the transitions whose run has not
    started. A run rejected at start (limit, lock) is tried again on the next poll. After a restart or downtime the
    first poll starts at most one run per group, for its latest trigger.
  - **First poll, pause:** the first poll of a monitor only records what triggered so far. A paused or disabled loop
    drops its state, so its first poll after the resume does the same: alerts that triggered during the pause, or
    were still waiting for their run, start none. (`on_slack` instead catches up on the messages since its last
    poll.) `FABRIKANT_TRIGGERS=paused` counts as downtime.
  - **Errors:** a missing token or HTTP 401/403 marks the project degraded, like a failed `on_issue` poll. Everything
    else (429, 5xx, network, a response cut off) is logged and caught up by the next poll.
- **on_slack** — polls Slack channels (ADR 0040) and starts exactly one run per new message matching the pattern
  (dedup via `ts` in `state/slack/`). Variables: `{alert_text}`, `{alert_channel}`, `{alert_ts}`. `alert_text` is
  untrusted (any Slack user in the channel can set it): in `llm` steps only via `untrusted: [alert_text]`, in
  `shell` steps only via `env:` — never inline in `cmd` (ADR 0008). Token only via an env variable
  (`token_env`), never in the spec; only channels on the `channels` whitelist are read.
  ```yaml
  triggers:
    - type: on_slack
      token_env: SLACK_BOT_TOKEN      # env name, never the value
      channels: [C0123ALERTS]         # whitelist (channel/DM IDs)
      pattern: "^(ALERT|FIRING)"      # optional, regex
      poll: 60
      max_pages: 20                   # optional, history pages (of 100) per channel and poll
      max_alert_chars: 4000           # optional, longer alert_text is truncated (marker with the character count)
  ```
  If `max_pages` is reached, the poll processes the newest messages and catches up on the older gap in the
  following polls (warning in the log) — no alert is lost, only the order across polls is then not
  chronological. `pattern` always checks the full text, truncation happens only afterwards.

  The alert text is the message `text` plus the text of its blocks and attachments, one part per line, so
  integration bots that post with an empty `text` (monitoring notifications, for example) count too:
  `header`/`section`/`context` blocks (section fields and context elements included), then per attachment
  `pretext`, `title`, `title_link`, `text` and `fields` as `title: value` (plus the attachment's own blocks),
  or its `fallback` if all of these are empty. Empty and repeated parts are dropped; a message with only `text`
  yields that text unchanged. A message counts as an alert when this combined text is non-empty, and `pattern`
  matches it (`^` anchors at the first part, e.g. an attachment title like `Triggered: …`). Links from
  attachments stay plain text and are never followed.

| Trigger | Source | Mechanism | Auth |
|---|---|---|---|
| `on_issue` | GitHub/GitLab issues | polling | GitHub/GitLab token |
| `on_webhook` | HTTP sender | push | HMAC-SHA256 |
| `on_alert` | Sentry / CloudWatch | push | HMAC-SHA256 |
| `on_alert` | Datadog monitors | polling | access token (env) |
| `on_slack` | Slack channels/DMs | polling | bot token (env) |

## Keys per trigger type

Generated from the spec schema; types and meanings are in the [spec reference](spec-reference.md#trigger). Required
means required by the schema; `on_issue` and `on_pr` also need a `repo`, here or at project level.

<!-- [[[cog gen.trigger_keys() ]]] -->

Every trigger type takes `type`.

| Type | Required | Optional |
|---|---|---|
| `manual` | — | — |
| `cron` | — | `cron`, `on_start` |
| `on_file` | — | `glob`, `debounce` |
| `on_issue` | — | `repo`, `labels`, `priority_labels`, `exclude_labels`, `poll`, `reconcile`, `skip_blocked`, `max_per_poll` |
| `on_pr` | — | `repo`, `labels`, `exclude_labels`, `poll`, `reconcile`, `forks`, `states` |
| `on_webhook` | `secret_env` | `map`, `replay_protection` |
| `on_alert` | `source` | `poll`, `secret_env`, `monitors`, `site`, `token_env` |
| `on_slack` | `token_env`, `channels` | `poll`, `pattern`, `max_pages`, `max_alert_chars` |

<!-- [[[end]]] -->

## Pause / Disable (ADR 0019)

**Second instance / restore:** with `reconcile` triggers (ADR 0011/0014), a fresh installation has no
previous runs, so its first poll starts runs for every open issue and PR (up to `max_per_poll` per poll).
Two instances polling the same repository then duplicate comments, PRs and reviews. Register the project
paused and resume it when the other instance is out of the way:
`fabrikant project add <path> --paused` (API: `POST /api/projects` with `{"path": "...", "paused": true}`).
The pause state lives in the shared run store, so it survives restarts and applies to every instance on
the same database. For migrations and restores you can instead start the whole process with
`FABRIKANT_TRIGGERS=paused`: no trigger fires or polls and queued trigger runs are discarded, while manual
runs stay allowed. Unset it (or set `active`) and restart to resume all triggers; project and loop pauses
stay in effect.

State per project and loop: `active` | `paused` (triggers don't fire, manual runs allowed) | `disabled`
(additionally no manual runs). Project state beats loop state; running runs finish. Optional `until` (ISO 8601,
without a time zone = UTC) → automatic resume. Persisted in the run store (`loop_states` table; not in the spec,
so several instances on one database share it); every change is in its audit trail (`loop_state_changes`:
who, when, from, to, until). Legacy `state/run-states.json` / `state/run-state-changes.jsonl` files are
imported once into the store and then renamed aside (`.migrated`); a legacy audit record with a missing or unknown
`from`/`to` state is skipped, never rewritten (the trail must not invent history).
`fabrikant list` marks paused/disabled projects and loops (`⏸`, with the resume time); when a project overrides
a loop, the loop's own state and resume time are shown too. `list --json` carries the effective state per project
and loop, plus the loop's own state.

```bash
fabrikant pause <project> [loop] [--until 2026-01-31T18:00]
fabrikant disable <project> [loop]
fabrikant resume <project> [loop]
```

Chat: `pause|resume|disable <project> [loop]`; UI: buttons per project/loop; API:
`POST /api/projects/<p>/state`. An emergency stop for all projects is not part of v1. Access: role `operator`
([auth](auth.md)).

## Incident round trip

Alert → triage → hotfix → verify → PR (ADR 0045). Further intake sources: `on_slack` (ADR 0040)
and Datadog monitors (`on_alert` with `source: datadog`, polled). The ACP backend status is in ADR 0044 (watching).

```yaml
loops:
  triage:
    worktree: false
    triggers:
      - {type: on_alert, source: sentry, secret_env: SENTRY_HOOK_SECRET}  # or cloudwatch
    steps:
      - name: triage            # read-only: classification only, alert fields untrusted
        type: llm
        prompt: "Classify the alert {alert_title}: {alert_message}"
        untrusted: [alert_title, alert_message]
        schema:
          category: {type: string, enum: [bug, infra, noise, unknown], default: unknown}
      - {name: route, type: alert_route, routes: {bug: hotfix}}   # unknown/noise → no hotfix
  hotfix:                       # runs as its own run with alert_* + category
    steps:
      - {name: fix, type: agent, prompt_file: prompts/hotfix.md}
      - {name: test, type: shell, cmd: "make test"}
```

`replay_protection` is for `on_webhook` only; on `on_alert` the spec is rejected, as alert senders sign the body
alone.

Push sources: **Sentry** — internal integration/webhook to the URL, client secret as `secret_env`. **CloudWatch** —
alarm → SNS → relay (Lambda/API Gateway) that signs the body with HMAC (`X-Fabrikant-Signature: sha256=<hex>`)
and forwards it; the SNS envelope is unpacked. The hotfix run is subject to the normal tier/approval gates.

## Alerts (`notify`)

After every run whose status is in `events`:

- **slack** — Slack webhook URL (string or `{url: ...}`)
- **webhooks** — arbitrary HTTP POST targets (Datadog HTTP intake, CloudWatch, custom endpoints); payload keys
  (German, kept for compatibility): `projekt, loop, status, lauf, trigger, message, log_tail`; on `run_failed`
  additionally `failure_kind` (also in the text and issue title; `environment` highlighted, ADR 0035)
- **github_issue** — on `run_failed`, create an issue in the `github` repo (title + log tail + label).
  **Dedup:** the same failure pattern (project/loop + failed step + error text without run/session IDs, i.e.
  UUIDs and hex tokens with a-f; decimal numbers — even long ones like timestamps — are kept) → as long as the
  issue is open, it is commented on instead of creating a new one. The lookup paginates over all open issues with
  the `issue_labels` (AND-combined — after a label change old issues no longer match). Tuning constants in
  `config.py`: `ALERT_OPEN_ISSUES_PAGE` (max. 100), `ALERT_LOOKUP_MAX_PAGES`, `ALERT_FP_LEN`,
  `ALERT_REASON_CAP` (details: ADR 0025)
- **log_tail policy:** known secrets (env/token files) are already masked in the log; in addition
  fabrikant redacts bearer/API/AWS keys, private key blocks, `key=`/`token=` assignments **and long
  base64/hex token shapes** (default-deny; commit SHAs stay) **and PII** (absolute paths under
  deployment roots such as `/data/…` and `/home/<user>/…`, local hostnames — `localhost`, bare names
  with a port like `gpu01:8080`, names under a self-hosted suffix like `*.duckdns.org`, `*.ts.net`,
  `*.internal`, private/loopback/CGNAT IPs incl. IPv6 unique-local, email addresses and `user@host`)
  to `[REDACTED]` — in the log tail (issue body, slack, webhook) and in the issue title (switch
  `config.ALERT_LOG_REDACTION`, on by default; on a redaction error fail-safe: the original text is
  withheld and a short fixed text is sent + a warning is logged without the text). Bare hostnames without port and everything else you want scrubbed (e.g. your subdomain):
  `FABRIKANT_REDACT_PATTERNS`, one regex per line.
  Heuristic — still keep the targets restricted (ADR 0025, ADR 0026)

Test: `fabrikant alert test [--project X]` or `alert test` in the chat.
