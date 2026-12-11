# ADR 0077: Observable trigger health on credential rejection

**Status:** Accepted (2026-12-11; proposed 2026-12-03; shipped in #241, silent-failure poll fixed in #305; run-store migration pending stage 2 of #86)
**Affects:** ADR 0075 (run store). Issue #241.

## Context

`on_issue` and `on_pr` poll a hosting API with a token that may expire (e.g. a
suspended token-refresh CronJob). A 401/403 made every poll fail, but the error
was only a generic log line: the project looked healthy in `fabrikant list` and
the UI, no alert was raised, and the outage was found only by calling the API by
hand. Re-alerting on every poll would turn a long outage into alert spam.

## Decision

1. A 401/403 from an `on_issue`/`on_pr` poll is a trigger outage, not a normal
   API failure. Missing credentials (`has_credentials()` false) count as the
   same outage — a missing token must not be quieter than an expired one.
2. The outage is visible: the scheduler logs trigger, repo and status on the
   failed poll, the project is shown as `degraded` with the outage details in
   `fabrikant list` (text and `--json`), `GET /api/projects` and the web UI.
3. A dedicated `trigger_degraded` notify event carries the alert (not a
   synthetic run record — no fake run id is fabricated, and receivers can
   filter outages out).
4. Non-auth failures keep their existing generic log line and do not degrade
   the project. The scheduler never reads raw HTTP errors: classification
   consumes only the normalized port error — `HostingRefused` is the "refused"
   error, whose final naming and shape ADR 0076 settled in stage 2 — and
   plugin providers are translated by the compatibility adapter.

## Consequences

- (+) A rejected or missing credential is visible in the project state and
  raises one alert per outage, not per poll, instead of a silent polling
  outage.
- (+) An alert channel failure does not affect polling; a token fixed while no
  poll is due clears the state only on the next successful poll.
- (−) The outage state is a new persistent piece of state to keep consistent.
- Entries are stored per project/loop/trigger, while alerts are deduped per
  repo: the credential is the repo's, so three loops on one repo send one
  alert, not three. A successful poll clears the entry and the repo's alert
  memory, so a new outage alerts again.
- Operational detail: a successful poll clears the entry (the poll interval
  bounds log and alert frequency); entries that are no longer updated (project
  or loop renamed or removed during an outage) end after a 30-day TTL instead
  of staying degraded forever.

## Storage (ADR 0075 / #86)

The outage state moves into the run store under #86, with cross-replica alert
dedup, once stage 2 of the run-store migration lands; the current
`state/trigger-health.json` file (atomic write) is the single-process form of
the same feature.
