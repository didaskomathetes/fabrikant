<sub>📚 [Docs](README.md) › [Operate it](README.md#-operate-it)</sub>

# SonarQube (local)

`compose.yaml` starts SonarQube Community **with the
[Community Branch Plugin](https://github.com/mc1arke/sonarqube-community-branch-plugin)**
(image `mc1arke/sonarqube-with-community-branch-plugin`): branch and PR analysis plus PR decoration on GitHub,
which the Community Edition lacks.

```bash
docker compose up -d        # http://localhost:9000, first login admin/admin
```

**Pin the version:** plugin version = SonarQube minor (e.g. plugin 26.5 ↔ SonarQube 26.5.x). SonarQube cannot
downgrade its database. On upgrade (`SONARQUBE_TAG`) also delete the volume `fabrikant_sonarqube_extensions`,
because it holds a copy of the plugin JAR.

**Existing installs — database volume migration (one-time):** older versions of `compose.yaml` mounted the named
volume `postgresql` at `/var/lib/postgresql` instead of the image's `PGDATA` (`/var/lib/postgresql/data`). Docker and
podman therefore kept the database in an anonymous volume while `fabrikant_postgresql` stayed empty, and
`docker compose down -v` / `docker volume prune` could delete it. **Run the migration before starting the stack with
the new `compose.yaml`**: a plain `docker compose up -d` (or the automatic compose start in `scripts/sonar-scan.sh`)
already recreates `db` on the new, empty named volume, and `pg_dumpall` would then dump that fresh database instead of
the old data. Migrate once, without `down -v`:

```bash
# precondition: the running db must still mount an anonymous volume at /var/lib/postgresql/data
# (the old container has both: postgresql at /var/lib/postgresql and an anonymous volume at PGDATA)
docker inspect -f '{{json .Mounts}}' postgresql

# stop writes while dumping; the old one-off db container keeps its anonymous volume
docker compose stop sonarqube
docker compose exec -T db pg_dumpall -U sonar > sonar-backup.sql

# recreate db with the fixed mount (named volume at /var/lib/postgresql/data), wait until healthy, then restore
# (errors that role/database "sonar" already exists are expected: POSTGRES_* creates both)
docker compose up -d --wait db
docker compose exec -T db psql -U sonar -d postgres < sonar-backup.sql
docker compose up -d sonarqube

# only after verifying projects/issues/tokens: identify and remove the orphaned anonymous volume
docker volume ls --filter dangling=true
docker volume inspect <name>    # check it holds PGDATA (PG_VERSION) before removing it
docker volume rm <name>         # never use `docker volume prune`: it can delete unrelated volumes
```

Use `podman compose` where applicable, and the podman variants for the volume commands:
`podman volume ls --filter dangling=true`, `podman volume inspect <name>`, `podman volume rm <name>`. The anonymous
volume is not removed by the commands above; once SonarQube shows the migrated data, delete that dangling volume (and
keep `sonar-backup.sql` until you no longer need it).

**Already restarted with the new `compose.yaml`?** The new named volume now holds a freshly initialised, empty
database; the old data is still in the now-dangling anonymous volume (unless `down -v` or `volume prune` removed it).
Recover it into the new setup:

```bash
# stop the new stack and drop its fresh named volume (keep the anonymous one!)
docker compose down
docker volume rm fabrikant_postgresql
# do not remove the dangling volume: start a temporary server on it and dump the old database
docker volume ls --filter dangling=true
docker run -d --name pg-old -v <anonymous-volume>:/var/lib/postgresql/data postgres:17
docker exec pg-old pg_isready -U sonar   # repeat until ready
docker exec pg-old pg_dumpall -U sonar > sonar-backup.sql
docker rm -f pg-old
# then run the migration above, starting from `docker compose up -d --wait db`
```

## Scanning

`scripts/sonar-scan.sh` (tests + coverage → analyzer reports → pysonar → quality gate). The default test
command runs the Python tests (`coverage.xml` via `sonar.python.coverage.reportPaths`) and then the `browser`
tests, which collect JavaScript coverage of `src/fabrikant/web/*.js` (`coverage-js.lcov` via
`sonar.javascript.lcov.reportPaths`; disable with `SONAR_JS_COVERAGE_PATHS=`). When Playwright's Chromium is
not installed (e.g. a step pod/sandbox without a browser), the script skips the browser tests with a warning
and reports no JavaScript LCOV; the Python tests and `coverage.xml` still run. Set `SONAR_TEST_CMD` to override
the test command explicitly (used as is, without the Chromium check) in environments without a browser.

| Call | Analysis |
|---|---|
| `bash scripts/sonar-scan.sh` | main branch (loop `sonar-scan`, daily) |
| `SONAR_BRANCH=auto bash scripts/sonar-scan.sh` | current git branch, locally before pushing |
| `SONAR_PR=42 bash scripts/sonar-scan.sh` | PR #42 (run `gh pr checkout 42` first) |
| `SONAR_PR=auto bash scripts/sonar-scan.sh` | PR of the current branch |

`SONAR_REPORT_FILE=<path>` additionally writes the result (gate, metrics, open issues) as JSON, even when the gate
is red. A sandboxed shell step running `scripts/sonar-scan.sh` lists its companions in `helpers:`
(`scripts/lint.sh`, `scripts/sonar_probe.py`, `scripts/sonar_issues.py`, `scripts/sonar_report.py`,
`scripts/sonar-pr-report.py`, `scripts/sonar-pr-cleanup.py`) so they are mounted next to the script.

**Analyzer reports:** before the scan, `scripts/lint.sh --reports .fabrikant/sonar/lint` writes the findings of
Ruff, Bandit (SAST) and Pyright; Sonar shows them as external issues (they count as new issues for the quality
gate). Sonar-Python imports Ruff and Bandit natively (`sonar.python.{ruff,bandit}.reportPaths`); it doesn't know
Pyright, so `scripts/sonar_issues.py` converts to the generic issue format (`sonar.externalIssuesReportPaths`,
rule IDs `<tool>:<rule>`, e.g. `pyright:reportOptionalMemberAccess`; it also converts ShellCheck output via
`--shellcheck`). `--skip-rule <tool>:<rule>` (repeatable) drops a rule whose findings the scan environment makes
meaningless, e.g. `pyright:reportMissingImports` when a foreign project's `SONAR_LINT_CMD` runs pyright against a
pinned interpreter without the project's packages; the ID needs the tool prefix.
**Non-fabrikant projects:** the default analyzer stage runs `scripts/lint.sh --project` on the checkout. On a
repo where the fabrikant linters are not available (no `uv` project with ruff/pyright/bandit) the run fails
and the scan aborts with exit 78. A repo that has them is analyzed like fabrikant's own.
Set `SONAR_LINT_CMD=` (empty) to skip the analyzer stage for such projects.
Report findings don't fail the scan — the gate for that is plain `scripts/lint.sh` (CI, the `lint` step of
develop/refactor). "New code" of a branch/PR is computed against the analysis of the target branch, which is why
`sonar-scan` runs daily on `main`. For a PR the scanner computes the changed lines against the PR base; it would
prefer a local `refs/heads/<base>`, which in a run worktree is usually the user's stale checked-out branch. The
script therefore fetches `origin/<base>` and makes the scanner look that up first (`CIRCLECI=true` for the
scanner process only); the local branch is never moved. If the fetch fails it warns and the scanner keeps its
default lookup.

**Infrastructure code** (`[tool.sonar]` in pyproject.toml, issue #756): `sources` covers `src`, `scripts`,
`deploy` (the Helm charts), `.github` and the root `Dockerfile`/`compose.yaml` — the Kubernetes/Docker/YAML rules
report on the charts and Dockerfiles, and the shellcheck/hadolint/actionlint findings of `lint.sh --reports` land
as external issues (Sonar drops external issues for files outside `sources`). The test run measures the package
only (`--cov=src`), so everything the tests do not measure is in `sonar.coverage.exclusions` — files without
coverage data would otherwise count as 0 %.

**Sandbox / Kubernetes runner:** starting SonarQube via `docker compose up -d` is a host-only fallback. The per-run
sandbox pod has no docker (ADR 0075); there an unreachable SonarQube without a docker CLI (`SONAR_DOCKER`, default
`docker`) (with `SONAR_HOST_URL` unset) ends with exit 78 and a hint instead of `docker: command not found`. Point the scan at a reachable
instance instead: `SONAR_HOST_URL` + `SONAR_TOKEN` must reach the sandbox env, which only carries the agent
allowlist (ADR 0050) — via `FABRIKANT_AGENT_ENV_EXTRA=SONAR_HOST_URL,SONAR_TOKEN` (this also exposes the token to
agent processes; the step's `env:` is no alternative for the token, it would embed the literal secret in the spec).
If `SONAR_HOST_URL` is set explicitly the script never refuses: an unreachable instance takes the transient
readiness path (exit 75) and is retried.

## PR comments (loops)

Without the GitHub Checks permission, via the existing GitHub apps (ADR 0010):

- **`sonar-pr`** (`on_pr`, poll every 30 min, debounced per head SHA: pushes within one interval produce a single
  scan of the latest state): PR analysis (`SONAR_PR`, head checkout in the script) → `scripts/sonar_report.py`
  renders report and comment from the API responses (template, no LLM) → `scripts/gh-upsert-comment.sh` posts it
  as the **reviewer app** (`pull_requests: write` is enough). Exactly one comment per PR (marker
  `<!-- fabrikant-sonar -->`), updated on every push. A red gate is commented first, then the run fails
  (`outcome`).
- **`token-refresh`** (every 30 min + `on_start`): renews the 1 h tokens of both apps while the fabrikant server
  is running.

The comment is a regular PR comment, not a review: it sets no verdict and doesn't block `review-pr`. `pr-reply`
sees it once per PR as a new comment.

### Alternative: plugin decoration

The branch plugin can decorate PRs itself (check run with annotations + summary comment). That needs a GitHub app
with **Checks: Read & write**; without it the check run fails and the comment is missing entirely. Setup:
`scripts/sonar-github-setup.sh` (documented in the script header). If you bind a project this way, disable
`sonar-pr`, otherwise both comment.

## Other projects

`sonar-scan.sh` scans any repo via environment: `SONAR_PROJECT_DIR` (worktree, e.g. `.`), `SONAR_PROJECT_KEY`,
`SONAR_SCANNER` (`{fabrikant_home}/.venv/bin/pysonar` if the project doesn't have pysonar as a dependency),
`SONAR_SCANNER_ARGS` (`-Dsonar.…`, replaces `[tool.sonar]`), `SONAR_TEST_CMD` + `SONAR_COVERAGE_PATHS`,
`SONAR_PUBLIC_URL` (base of the links in the PR report; unset = `SONAR_HOST_URL`, empty = no links),
`SONAR_LINT_CMD` (writes `ruff.json`, `bandit.json`, `external-issues.json` to `$SONAR_LINT_DIR`; the default runs
the script's own `scripts/lint.sh --project "$SONAR_PROJECT_DIR" --reports "$SONAR_LINT_DIR"` against the scanned
project, also when that differs from the script's checkout; set it empty to skip the analyzer stage). The generic
report merges pyright, shellcheck, hadolint and actionlint (`scripts/lint.sh --reports` → `scripts/sonar_issues.py`).
A missing shellcheck, hadolint or actionlint is skipped with a warning and the other analyzers still report;
`lint.sh --reports DIR --strict` makes it an error (exit 78). `scripts/lint.sh` lints its own checkout by default;
`--project DIR` / `LINT_PROJECT_DIR` selects another project, with all lint paths and relative report dirs resolved
against it. This is how a deployment gets analyzer findings into PR reports from the trusted spec-directory helper:
the helper is mounted read-only, so pointing it at the writable PR checkout (via `--project`, or the default above
when `SONAR_PROJECT_DIR` is the PR worktree) keeps every report and tool cache out of the helper directory and lets
Sonar import ruff, bandit, pyright, shellcheck, hadolint and actionlint from PR scans.
For uv monorepos with a CI test matrix, `scripts/ci-matrix-pytest.py --cov-dir D`
(`--all` = whole matrix, otherwise only packages affected by the diff) writes `D/coverage-<n>.xml`. If pytest dies
from a signal (e.g. SIGSEGV), the entry is rerun once; if it still crashes and nothing is red, the script exits
with 75 (`EX_TEMPFAIL` → failure class `transient`, run retry) instead of 1.

Example: the loops `sonar-main` (daily) and `sonar-pr` (opt-in via the PR label `sonar`, debounced, comment only
after approval) in a production spec (`FABRIKANT_PROJECTS_PATH`). `gh-upsert-comment.sh` recognizes its own comment
by the token's login (PAT) or the bot type (app token).

If the project ships its own scan script (own `sonar-project.properties`, linter imports), the loop calls it as
`SONAR_SCANNER` with `SONAR_TEST_CMD=true` and an empty `SONAR_COVERAGE_PATHS`. The script must pass its arguments
(`-Dsonar.branch.name` / `-Dsonar.pullrequest.*`) through to the scanner.

## PR mode: quality report in the review

`bash scripts/sonar-scan.sh --pr <n> [--post] [--base main]` runs the **native PR analysis** (community branch
plugin) of the current workdir (PR head): the scan uploads under the main project key with `sonar.pullrequest.*`,
the plugin scopes the analysis to the PR's changes — no separate project per PR. A `coverage.xml` stamped for the
current worktree tree (`SONAR_COVERAGE_TREE`, or a stamp file via `SONAR_COVERAGE_STAMP`) is reused in any scan
mode; a stale or absent stamp runs the tests (a producer step writes the stamp with `SONAR_COVERAGE_STAMP=<file> bash scripts/sonar-scan.sh --tree-hash`).
With the default test commands and Playwright Chromium installed, the browser tests still run on a reuse: the stamped
report covers Python only.
Standalone PR scans without a stamp still reuse a `coverage.xml` newer than the HEAD commit. Instead of the gate, `scripts/sonar-pr-report.py`
— resolved from the trusted fabrikant mount next to `sonar-scan.sh` (the running version, never the PR checkout; ADR 0107) —
writes a deterministic Markdown report to stdout: the PR analysis's quality gate (passed, failed with its
failed conditions, or not computed), per changed file whether SonarQube analysed it (`[tool.sonar] sources` and
`tests` of pyproject.toml; a PR with no analysed file says so in one line instead of metrics/findings), every open
finding of the PR analysis (including findings on lines outside the diff hunks, e.g. function-level rules on
the `def` line; findings on changed lines are counted and listed with the others) — total, per severity, the
most affected areas with their findings at `file:line`, and a deep link into the SonarQube issues browser (the base of every link in the report
is `SONAR_PUBLIC_URL` — a cluster's `SONAR_HOST_URL` is a service DNS name no PR reader can open, while the API
calls keep it; unset = links from `SONAR_HOST_URL`, set to the empty string = no links at all),
(the listed findings are deliberately only the PR's — the project's backlog is the sonar-main loop's job:
it turns the backlog into refactoring issues),
analyzer findings on the changed lines (`scripts/`, Dockerfiles, workflows are in `sources` and also indexed
by Sonar — read from the lint reports, the only source for the tools Sonar has no analyzer for: shell, GitHub
Actions; only analyzers that ran and apply to the changed files are named, each with its finding count), coverage of the changed lines (`diff-cover`), PR key figures (new violations, coverage and duplication of new code, new cognitive complexity with a
"not measured" placeholder when the instance does not return it; without coverage rows when coverage was not
measured); a scan without a coverage report (e.g. `SONAR_TEST_CMD=true`) or without an analyzer stage
(`SONAR_LINT_CMD=`) gets `--no-coverage` / `--no-lint` from `sonar-scan.sh` (its own state, never inferred from
files or log text): without measured coverage there is one note that the PR scan does not measure coverage (no
coverage rows) and coverage conditions (`new_coverage`, `coverage`) are omitted from the gate's failed
conditions (if only they failed, the gate line says coverage was not measured by this scan), and the analyzer line
says "not run"; last line `<!-- fabrikant-quality sha=<head> -->`.
`--post` creates it as a single PR comment or updates it. As an `extra_context` source (`trusted: true`, see
[steps.md](steps.md#extra_context-all-llm-nodes)) it lands in every `pr_review` prompt; `review-pr` reads the
comment. Logs go to stderr. A renderer or posting failure ends the scan non-zero with an explicit `NO report was posted` message (distinct from the
successful `PR report posted` / `PR report generated` logs); the step summary never reads as a plain pass without that note.

Where the scan cannot run next to the server (kubernetes: the review `extra_context` `cmd` executes in the server
pod, which has neither SonarQube nor its token), `scripts/sonar-pr-fetch.py` fetches the posted comment through
`gh` instead — the pod needs only `gh` + GitHub auth:
`{name: quality_report, trusted: true, cmd: 'GH_TOKEN="${COPILOT_GITHUB_TOKEN:?COPILOT_GITHUB_TOKEN missing in the run environment}" python3 "{fabrikant_scripts}/sonar-pr-fetch.py" --pr {pr_number} --wait 300', timeout: 360}`.
This is the default `quality_report` context of the bundled `review-pr` template and the pattern for a
deployment whose review step reads a quality comment posted by a separate quality step.
`scripts/sonar-pr-quality.sh --pr <n>` wraps `sonar-scan.sh --pr <n> --post` for a quality step: the scan stays
advisory, but on failure its last line says `quality: no report made …` with the scan's actual error (never an
empty `quality: cause:`), and no report is posted for the head.
`--wait` polls until the (external) scan posted the report for the PR's current head (`sha=` in the marker); a
missing or outdated report is a note, not an error. Because the body is trusted context, only the comment of the
posting account counts, never a foreign one quoting the marker: `--author <login>`, otherwise
`FABRIKANT_REVIEWER_LOGIN`, otherwise the token's own account (`gh api user`), otherwise any bot (GitHub App
tokens). Set `--author` when the scan posts with a different account than the one the pod's `gh` uses.
`sonar-pr-report.py --post` uses the same lookup (`scripts/quality_comment.py`) and only updates its own comment.

## Orphaned legacy PR projects (ADR 0053)

The daily main scan also cleans up orphaned legacy PR projects (`scripts/sonar-pr-cleanup.py`): before native PR
analysis, a separate project `<org>:fabrikant:pr-<n>` was created per PR. All `...:pr-<n>` projects whose
PR is no longer open on GitHub are listed and deleted. Fail-safe: undeterminable PR status → the project stays; a
cleanup failure is only a warning and doesn't change the scan's exit code.
`scripts/sonar-pr-cleanup.py --dry-run` shows what would be deleted.
