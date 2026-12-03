# ADR 0077: Observable trigger health on credential rejection

**Status:** Proposed (2026-12-03)

## Context

`on_issue` and `on_pr` poll a hosting API with a token that may expire (e.g. a
suspended token-refresh CronJob). A 401/403 made every poll fail, but the error
was only a generic log line: the project looked healthy in `fabrikant list` and
the UI, no alert was raised, and the outage was found only by calling the API by
hand. Re-alerting on every poll would turn a long outage into alert spam.

## Decision

- A 401/403 from an `on_issue`/`on_pr` poll is a trigger outage, not a normal
  API failure.
- The outage is persisted per project/loop/trigger in
  `state/trigger-health.json` (atomic write), with trigger, repo, status and
  `since`. A successful poll clears the entry.
- `fabrikant list` (text and `--json`) and `GET /api/projects` expose
  `degraded` plus the outage details; the web UI shows a `degraded` badge.
- The scheduler logs trigger, repo and status on the failed poll (the poll
  interval already bounds the frequency). The alert goes out as the dedicated
  `trigger_degraded` notify event (not a synthetic run record — receivers can
  filter outages out, and no fake run id is fabricated). The alert is deduped
  **per repo**: the credential is the repo's, so three loops on one repo send
  one alert, not three. A later successful poll closes the outage and clears
  the repo's alert memory, so a new outage alerts again.
- Missing credentials (`has_credentials()` false) are treated the same as a
  rejected token: recorded as a 401 outage and alerted — a missing token must
  not be quieter than an expired one.
- Non-auth failures keep their existing generic log line and do not degrade the
  project.
- Classification consumes only the normalized port error
  (`HostingRefused`, ADR 0076 "refused"); the scheduler never reads raw HTTP
  errors. Plugin providers are translated by the compatibility adapter.

## Consequences

The state survives restarts and is visible to the separate `fabrikant list`
process. An alert channel failure does not affect polling. A token fixed while
the trigger has no poll due (long `poll` interval) clears the state only on the
next successful poll.

Entries that are no longer updated (project or loop renamed or removed during
an outage) end after a 30-day TTL instead of staying degraded forever.

## Storage note (ADR 0075 / #86)

`state/trigger-health.json` with an in-process lock cannot dedup alerts across
two server processes on one PostgreSQL database — the acceptance criterion of
the run-store migration (ADR 0075, #86, stage 2). This state therefore moves
into the run store under #86, with cross-replica dedup; the file is the
single-process (and single-replica) form of the same feature.
