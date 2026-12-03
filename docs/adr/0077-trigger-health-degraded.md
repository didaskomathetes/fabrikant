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
  interval already bounds the frequency). The first failure of an outage sends
  one alert through the project's configured `notify` channels; further failed
  polls do not. A later successful poll closes the outage, so a new outage
  alerts again.
- Non-auth failures keep their existing generic log line and do not degrade the
  project.

## Consequences

The state survives restarts and is visible to the separate `fabrikant list`
process. An alert channel failure does not affect polling. A token fixed while
the trigger has no poll due (long `poll` interval) clears the state only on the
next successful poll.
