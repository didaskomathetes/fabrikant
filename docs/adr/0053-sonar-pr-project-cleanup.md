# ADR 0053: Cleaning up Sonar PR projects after merge/close

> Originally written in German; translated to English 2026-11-30 (wording only, content unchanged).

**Status:** Accepted (2026-11-13); references fixed 2026-12-02
**Origin:** follow-up to the PR that added the Sonar quality report to the PR review.

## Context

Until native PR analysis (community branch plugin),
`scripts/sonar-scan.sh --pr <n>` created a separate SonarQube project
`<org>:fabrikant:pr-<n>` per PR, because the Community Edition could not do
PR analysis at the time. After merge or close of the PR the project was never removed
and accumulated in SonarQube (one project per historical PR). Since then,
**no** more `:pr-<n>` projects are created — the set of legacy projects
is static and is only being reduced.

## Overview

The daily main scan lists the Sonar projects, filters the legacy PR projects and deletes only
those whose PR is closed; undetermined statuses are kept (fail-safe).

```mermaid
flowchart TD
    A["daily main scan (after quality gate OK)"] --> B["list all Sonar projects (paginated)"]
    B --> C{"key matches <base>:pr-<n>?"}
    C -- "no" --> D["left untouched (main key, foreign keys)"]
    C -- "yes" --> E["determine PR status (gh api)"]
    E --> F{"status?"}
    F -- "open" --> G["keep"]
    F -- "closed (merged or not)" --> H["delete project"]
    F -- "undetermined (404, API error, broken JSON)" --> G
```

## Decision

1. **Python helper `scripts/sonar-pr-cleanup.py`** (pattern: `scripts/pr-status.py`),
   not shell: pagination, JSON parsing and fail-safe logic are more
   robust and testable in Python.
   - Lists all Sonar projects via `api/projects/search` (paginated, 500/page).
   - Filters keys of the pattern `<base>:pr-<n>` (exact; the main key and foreign keys
     are left untouched).
   - PR status via `gh api repos/<repo>/pulls/<n>` (consistent with the other
     scripts); `state: open` → keep, `closed` (merged or not) → delete
     via `api/projects/delete`.
   - `--dry-run` lists what would be deleted.
2. **Fail-safe:** if the PR status cannot be determined (GitHub unreachable,
   404, broken JSON), the project is **not** deleted. Every failure
   (Sonar or GitHub API, rejected deletion) is only a warning; the
   script always ends with exit 0.
3. **Call in the daily main scan:** `sonar-scan.sh` calls the script after
   quality gate OK (step 7) — only in the main scan (`SONAR_PR` empty), not in
   PR scans (loop `sonar-pr`). Advisory: a failure does not abort the scan
   and does not change its exit code (additionally an `if !`-guarded warning in the
   shell script). The daily call stays as a self-terminating
   legacy cleanup: once no `:pr-<n>` projects exist anymore, the
   run only costs a paginated project list (no GitHub calls, no
   deletions).

## Consequences

- Per daily run: 1 paginated Sonar list + 1 GitHub call per remaining
  PR project (negligible rate limit load; after the cleanup is complete only
  the list).
- Sonar projects of open PRs survive the run; a PR that is reopened after the
  run still has its project (fail-safe works in both
  directions: undetermined → keep).
- The script runs standalone (`--dry-run` for manual checks) and
  can therefore also be used as a one-off command if the daily call is removed
  later.
