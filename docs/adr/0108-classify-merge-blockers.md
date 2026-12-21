# ADR 0108: Classify merge blockers per failure class in `pr_merge`

- Status: Accepted
- Date: 2026-12-21
- Issue: #705 (slice 1; #744)
- Builds on: ADR 0010, ADR 0035, ADR 0036, ADR 0062, ADR 0063
- Amends: ADR 0035 (credential rejections during a `pr_merge` wait are retried)

## Context

`pr_merge` treated GitHub's `mergeable_state: blocked` as "required checks still
outstanding" and polled until `update_branch_checks_timeout`. `blocked` also
covers review blockers waiting never clears (unresolved review threads on a
base that requires conversation resolution, changes requested, a missing or
dismissed required review), so a PR blocked on review sat in the wait with no
signal until the deadline.

## Decision

1. `Provider.required_checks` reports the structured review signals of the
   head alongside the required-check rollup in `RequiredChecks`:
   `review_decision` (`CHANGES_REQUESTED`, `REVIEW_REQUIRED`, ...),
   `unresolved_threads`, and `requires_conversation_resolution` from the base's
   rulesets and classic branch protection. Hosts that cannot report them leave
   the fields unknown (`HostingNotSupported` or defaults), preserving the old
   `mergeable_state` fallback.
2. `pr_merge` classifies blockers from the structured signals first and reacts
   per failure class (ADR 0035):
   - review blockers (unresolved threads when resolution is required, changes
     requested, required review missing/dismissed), red required checks and
     conflicts fail `outcome` at once with the blocker named (and the thread
     count for unresolved threads);
   - pending/missing required checks and a branch behind its base are waited
     out with backoff inside the step, as are host errors (5xx, 401, rate limit)
     during these waits, failing `transient` at the deadline so ADR 0036 retries
     the run. A credential rejection during a wait is retried because the
     pipeline may refresh its token (amends ADR 0035); host errors on the
     `update_branch`, merge and enqueue calls themselves are not retried and are
     classified directly (`HostingRefused`/401/403 `environment`, 5xx and rate
     limits `transient`).
3. Both the pre-merge wait and the `update_branch` wait use the same
   classification; a conflict still fails `outcome` without automatic routing
   (#619 stays out of scope).

## Consequences

- Review blockers surface on the first poll instead of consuming the timeout.
- Waiting only covers what waiting can clear; retries only follow transient
  blockers.
- GitLab and other hosts without the structured signals keep today's behaviour;
  GitLab's lack of `required_checks` remains a documented gap (ADR 0062).
- Out of scope: conflict-resolution rounds (#619), merge-gate UI check state
  (#700), general head-SHA approval binding (#620) and the merge-queue path.
