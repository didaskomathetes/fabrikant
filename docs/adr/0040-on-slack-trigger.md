# ADR 0040: `on_slack` trigger (polling, bot token, whitelist)

> Originally written in German; translated to English 2026-11-30 (wording only, content unchanged).

**Status:** Accepted (2026-11-13; proposed 2026-10-23); references fixed 2026-12-02.
**Amends:** ADR 0001 (cron + agent + state), ADR 0027 (`on_webhook`).

## Context

Alerts land in Slack (`#alerts` or a DM to the bot). A triage run should start from this without a manual
trigger. Slack offers Socket Mode (WebSocket), the Events API
(public HTTP endpoint) and `conversations.history` (pull).

## Decision

- **Method: polling `conversations.history`** with a bot token (scheduler,
  interval `poll`, default 60 s) — the same pattern as `on_issue`/`on_pr`.
  *Discarded:* Events API (would need a tunnel + signature verification, enlarges the
  attack surface from ADR 0027) and Socket Mode (permanent connection + new
  dependency in the scheduler thread). Both are possible later as an additional source
  behind `SlackClient`; dedup and run start stay the same.
- **Spec:** `type: on_slack`, `token_env` (env name), `channels` (whitelist of
  channel IDs, including DM IDs), optionally `pattern` (regex search in the text; without it =
  every message), `poll`. Channels not listed are never read.
- **Messages:** only normal and `bot_message` messages with text; edits,
  joins, deletes (other `subtype`) do not count.
- **Dedup (state):** `state/slack/<project>__<loop>.json` holds per channel
  `cursor` (highest `ts` seen) and `seen` (started `ts`, max. 500).
  The first poll only sets the cursor (no backlog run). Double delivery
  of the same `ts` → exactly 1 run.
- **One run path:** the scheduler calls `_safe_run` with trigger
  `on_slack:<channel>:<ts>` and initial variables `alert_text`, `alert_channel`,
  `alert_ts` — the same start function as `on_issue`.
- **Secrets:** token only from the env variable `token_env`; a `token` field in the
  spec is rejected. The token is not in the state; error logs contain only the
  Slack error code or exception type. Required scopes: `channels:history`,
  `groups:history`, `im:history`.
- **Untrusted:** `alert_text` is external content (framework §1.4).
- **Limits (optional, defaults in `config`):** `max_pages` (default 20) limits the
  `conversations.history` pages per channel and poll. Slack delivers newest first;
  when the limit is reached, the delivered messages are processed, the `cursor`
  stays where it is, and the gap (`gap_latest`/`gap_high`) is caught up in subsequent polls via
  `latest` — no alert is lost; the order across polls is then
  not chronological. `max_alert_chars` (default 4000) truncates `alert_text` with the marker
  `… [truncated, N characters]`; `pattern` checks the full text.

## Consequences

Latency up to the poll interval; no additional infrastructure. A run that is
rejected at start (limit/lock) stays pending as an alert not yet started
and is tried again on the next poll. Dedup survives restarts
through the state file.

## Trigger matrix

| Trigger | Source | Mechanism | Auth | Dedup |
|---|---|---|---|---|
| `on_issue` | GitHub issues | polling | GitHub token | `seen` set / run records (reconcile) |
| `on_webhook` | any HTTP sender | push (`POST /api/webhook/…`) | HMAC-SHA256 | none (the sender's business) |
| `on_slack` | Slack channels/DMs | polling (`conversations.history`) | bot token (env) | `ts` in state |
