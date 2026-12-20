# ADR 0108: Quality-report integrity and run-Job agent env extras

- Status: Proposed (2026-12-20, #833)
- Date: 2026-12-20
- Issue: #833

## Context

The PR quality report silently showed zero findings: a failed scan passed with an empty
`quality: cause:`, the review context could read a report for an older head, and the report
dropped PR-analysis issues whose line was outside the diff hunks (function-level rules report on
the `def` line). Run-Job pods also lacked the variables named by `FABRIKANT_AGENT_ENV_EXTRA`,
unless an operator duplicated the names in a chart key list.

## Decision

1. `scripts/sonar-pr-quality.sh` wraps the quality-step scan (`sonar-scan.sh --pr <n> --post`).
   The scan stays advisory, but its last output line states whether a report was posted, or
   `quality: no report made …` with the scan's actual error (never empty). A failed scan posts
   nothing, so the review sees no report for the new head.
2. The review context reads the quality comment only through `scripts/sonar-pr-fetch.py`
   (shared marker/author lookup in `quality_comment.py`), which accepts only a report whose
   marker `sha=` matches the PR head; the bundled `review-pr` template wires that command.
3. The PR report lists every locatable issue returned by the PR analysis (`pullRequest=<n>`),
   regardless of whether its line is in the diff; issues on changed lines are counted. The
   analysis itself scopes the response to new code, so no issue is dropped a second time by line.
4. The dispatcher resolves the names in `FABRIKANT_AGENT_ENV_EXTRA` (plus the variable itself)
   into `secretKeyRef` entries on the run-Job pod, pointing at the Secret named by
   `FABRIKANT_K8S_RUN_JOB_SECRET_NAME` (the chart's `existingSecret`). Values never enter the
   manifest and no RBAC Secret rule is added; explicit `FABRIKANT_K8S_RUN_JOB_SECRET_ENV`
   references still win.

## Consequences

- A failed scan is visible in the step summary and cannot feed a stale report to the review.
- Function-level PR findings on unchanged `def` lines appear in the report at `file:line`.
- Chart deployments get run-Job agent extras automatically; `dispatcher.runJobSecretKeys`
  remains for fixed extras outside the list.
