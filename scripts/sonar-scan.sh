#!/usr/bin/env bash
# SonarQube scan (Python via pysonar) — default: the fabrikant project; other projects via SONAR_PROJECT_DIR & co.
#
# Flow:
#   1. Start SonarQube (compose.yaml) if not reachable — host-only fallback: without a docker CLI
#      (e.g. the k8s sandbox pod, ADR 0075) exit 78 with a hint to configure SONAR_HOST_URL + SONAR_TOKEN
#   2. Load/create the scanner token (cache it; admin creds only for the first run)
#   3. Wait for readiness (api/system/health → GREEN, auth via token)
#   3b. For PR runs (SONAR_PR_HEAD_REF) check out the PR head in the worktree (detached)
#   4. Tests + coverage reports (SONAR_TEST_CMD → Cobertura XML + JavaScript LCOV)
#   4b. Analyzer reports (SONAR_LINT_CMD: ruff, bandit, pyright, shellcheck, hadolint, actionlint →
#       external issues in Sonar)
#   5. Run the scanner (pysonar reads [tool.sonar] from pyproject.toml, SONAR_SCANNER_ARGS add to it;
#      coverage via sonar.python.coverage.reportPaths and sonar.javascript.lcov.reportPaths)
#   6. Check the quality gate (wait for analysis completion, status must be OK)
#   7. (main scan only, SONAR_PR empty) Clean up orphaned legacy PR projects (ADR 0053, advisory):
#      `scripts/sonar-pr-cleanup.py` deletes `<PROJECT_KEY>:pr-<n>` projects from the time before
#      native PR analysis whose PR is merged/closed. Failure = warning only —
#      the exit code of the scan (quality gate) is unaffected.
#
# Env overrides:
#   SONAR_HOST_URL        (default: http://127.0.0.1:9000)
#   SONAR_PUBLIC_URL      base of every link in the PR report (sonar-pr-report.py): a cluster's
#                         SONAR_HOST_URL is a service DNS name no PR reader can open. The API calls
#                         keep SONAR_HOST_URL. Unset = links from SONAR_HOST_URL; set to the empty
#                         string = no links at all.
#   SONAR_TOKEN           scanner token from the environment — wins over the token file and the
#                         admin-creds generation (the agent sandbox has no token file; ADR 0050)
#   SONAR_ADMIN_USER      (default: admin)
#   SONAR_ADMIN_PASSWORD  (default: admin — only relevant if no token is cached)
#   SONAR_COMPOSE_FILE    (default: <fabrikant>/compose.yaml)
#   SONAR_DOCKER          docker CLI for the compose bootstrap (default: docker); missing = no bootstrap
#   SONAR_PROJECT_KEY     (default: fabrikant)
#   SONAR_PROJECT_DIR     repo/directory to scan (default: <fabrikant>; relative = to the calling cwd)
#   SONAR_TEST_CMD        tests + coverage, `bash -c` in the project (default: fabrikant pytest → coverage.xml,
#                         then browser tests → coverage-js.lcov; when Playwright Chromium is missing, the browser
#                         half is skipped with a warning and no JS LCOV is reported). Use as is when set — the
#                         override for environments without a browser; exit 1/2 = tests red
#   SONAR_COVERAGE_PATHS  Cobertura reports for Sonar, comma/wildcards (default: coverage.xml);
#                         set empty = not passed (the project's sonar-project.properties applies)
#   SONAR_COVERAGE_TREE   git tree hash the provided coverage report is stamped for (e.g. from the engine's
#                         step artifact binding). Matches the current worktree → tests skipped; a stale stamp
#                         never reuses data. Takes precedence over SONAR_COVERAGE_STAMP. The default browser
#                         tests still run (JavaScript coverage), if Playwright Chromium is installed.
#   SONAR_COVERAGE_STAMP  path to a stamp file holding that tree hash (written by a producer step with
#                         `sonar-scan.sh --tree-hash`); read when SONAR_COVERAGE_TREE is empty. --tree-hash
#                         and a test run both write the current tree hash there (creating the parent dir).
#                         When given, a stale/missing stamp forces a test run instead of the mtime fallback.
#   SONAR_JS_COVERAGE_PATHS  JavaScript LCOV reports for Sonar, comma/wildcards (default: coverage-js.lcov
#                         when SONAR_COVERAGE_PATHS is non-empty); set empty = not passed
#   SONAR_LINT_CMD        writes analyzer reports to $SONAR_LINT_DIR, `bash -c` in the project (default:
#                         <fabrikant>/scripts/lint.sh --project "$SONAR_PROJECT_DIR" --reports "$SONAR_LINT_DIR",
#                         also when SONAR_PROJECT_DIR differs from the script's own checkout; set empty = no import).
#                         Every command receives SONAR_PROJECT_DIR, SONAR_LINT_DIR and FABRIKANT_DIR; the default
#                         command also receives LINT_PROJECT_DIR (= SONAR_PROJECT_DIR). A custom command keeps the
#                         caller's own LINT_PROJECT_DIR.
#                         Recognized files → scanner parameters: ruff.json → sonar.python.ruff.reportPaths,
#                         bandit.json → sonar.python.bandit.reportPaths, external-issues.json (generic issue
#                         format: pyright, shellcheck, hadolint, actionlint via scripts/sonar_issues.py)
#                         → sonar.externalIssuesReportPaths. Exit ≠ 0 = setup error (findings are not one).
#   SONAR_LINT_DIR        report directory, relative to the project (default: .fabrikant/sonar/lint; emptied beforehand)
#   SONAR_SCANNER         scanner command (default: `uv run pysonar` in the project; foreign projects without a
#                         pysonar dependency: <fabrikant>/.venv/bin/pysonar; or the project's own scan script —
#                         it receives the -D parameters as arguments and must pass them on to the
#                         scanner). Exit ≠ 0 AFTER the upload (CE task in the output, e.g. tests red): gate and
#                         report still run, result exit 1.
#   SONAR_SCANNER_ARGS    additional `-Dsonar.…=…` parameters, separated by spaces (without
#                         [tool.sonar]: at least -Dsonar.projectKey=… -Dsonar.sources=…)
#   SONAR_READY_TIMEOUT   (default: 180 s)
#   SONAR_PR_HEAD_REF     (branch of the PR head, set by the on_pr trigger via `env:`; empty or
#                          an unresolved placeholder `{…}` (cron run) = no PR → default checkout)
#   SONAR_BRANCH          branch analysis (community branch plugin, compose.yaml):
#                         branch name or `auto` (= current git branch). Default: empty → main branch.
#   SONAR_PR              PR analysis: PR number or `auto` (= PR of the current branch, via gh).
#                         If the project is bound to a GitHub App (scripts/sonar-github-setup.sh),
#                         SonarQube decorates the PR (check run + summary comment; needs checks permission).
#                         Takes precedence over SONAR_BRANCH. The local HEAD should match the PR head.
#                         Unresolved placeholders `{…}` (cron run) count as unset for both.
#   SONAR_REPORT_FILE     additionally write the result (gate, metrics, open issues) as JSON —
#                         even with a red gate.
#   SONAR_COMMENT_FILE    with SONAR_REPORT_FILE: additionally render the PR comment as Markdown
#   SONAR_LINK_BASE       required with SONAR_COMMENT_FILE: https://github.com/<repo>/blob/<sha> (issue links)
#
# Examples:
#   SONAR_BRANCH=auto bash scripts/sonar-scan.sh   # locally before pushing
#   SONAR_PR=42 bash scripts/sonar-scan.sh         # review of PR #42 (first `gh pr checkout 42`)
#   SONAR_COVERAGE_STAMP=.fabrikant/coverage.tree bash scripts/sonar-scan.sh --tree-hash
#                                                  # print + write the worktree tree hash (producer stamp)
#
# PR mode (advisory, for extra_context in pr_review):
#   sonar-scan.sh --pr <n> [--post] [--base <branch>]
#   Native PR analysis (community branch plugin): scans the current workdir (PR head)
#   under the main key with sonar.pullrequest.* — the plugin scopes the analysis to
#   the PR's changes (no throwaway key; the main analysis stays untouched). A
#   coverage.xml stamped for the current tree (SONAR_COVERAGE_TREE/SONAR_COVERAGE_STAMP)
#   is reused; without a stamp, standalone PR scans still reuse a coverage.xml younger
#   than the HEAD commit. Instead of
#   the quality gate, scripts/sonar-pr-report.py writes the report to stdout
#   (PR-scoped Sonar issues, external linter findings and lint + diff coverage —
#   each only on the changed lines); --post additionally creates it as a PR
#   comment or updates it.
#
# Logs go to stderr, stdout carries only the PR report.
#
# Exit codes (error class per ADR 0035, sysexits.h):
#   0  quality gate OK (main) or report generated (PR mode)
#   1  quality gate != OK or tests red (spec: failure_kind: outcome)
#   75 EX_TEMPFAIL — SonarQube not reachable/ready, analysis aborted, PR head not fetchable (→ transient)
#   78 EX_CONFIG   — docker start (or no docker CLI), admin creds, scanner token or scanner output do not fit, other
#                    unexpected script error (→ environment)
#   126/127        — tool not executable/missing (e.g. pysonar) (→ environment)
#   >128           — pytest/pysonar terminated by a signal (→ unknown)
set -euo pipefail

EX_GATE_RED=1
EX_TEMPFAIL=75
EX_CONFIG=78
EX_NOEXEC=126
EX_NOTFOUND=127
EX_SIGNAL_BASE=128

# Unexpectedly failed command (set -e): otherwise exit 1 = "gate/tests red" (outcome) for a setup error.
trap 'rc=$?; echo "[sonar-scan] ERROR: unexpected error (exit $rc, line $LINENO)"; exit "$EX_CONFIG"' ERR
# Temporary files/directories, removed on every exit (including early error exits).
TMP_PATHS=()
cleanup_tmp() { rm -rf ${TMP_PATHS[@]+"${TMP_PATHS[@]}"}; }
trap cleanup_tmp EXIT

# Platform: the userland differs between GNU/Linux and BSD/macOS (stat flags), and macOS ships bash 3.2,
# where "${arr[@]}" of an empty array fails under `set -u` — so possibly empty arrays expand as
# ${arr[@]+"${arr[@]}"} below.
case "$(uname -s)" in
  Darwin | *BSD) file_mtime() { stat -f %m "$1"; } ;;
  *) file_mtime() { stat -c %Y "$1"; } ;;
esac

# Git tree hash of PROJECT_DIR's current worktree state (tracked + untracked, minus ignored, the
# coverage report/stamp and harness exchange directories) using a temporary index — the same binding
# the engine's step artifacts use (src/fabrikant/step_artifacts.py tree_hash). Never touches the
# worktree's index or HEAD.
current_tree_hash() {
  local tmp idx excl stamp
  tmp="$(mktemp -d)"
  TMP_PATHS+=("$tmp")
  idx="$tmp/index"
  GIT_INDEX_FILE="$idx" git -C "$PROJECT_DIR" read-tree HEAD
  GIT_INDEX_FILE="$idx" git -C "$PROJECT_DIR" add -A
  # The harness dirs (config.HARNESS_DIR / HARNESS_PRIVATE_DIR) are force-added into the sandbox clone
  # and carry the per-step step-exchange staging dir; they are not part of the scanned worktree.
  excl=(
    "$PROJECT_DIR/coverage.xml"
    "$PROJECT_DIR/.fabrikant-session"
    "$PROJECT_DIR/.fabrikant-harness"
  )
  stamp="${SONAR_COVERAGE_STAMP:-}"
  if [ -n "$stamp" ]; then
    case "$stamp" in /*) excl+=("$stamp") ;; *) excl+=("$PROJECT_DIR/$stamp") ;; esac
  fi
  for path in "${excl[@]}"; do
    GIT_INDEX_FILE="$idx" git -C "$PROJECT_DIR" rm -r -q --cached --ignore-unmatch -- "$path" >/dev/null 2>&1 || true
  done
  GIT_INDEX_FILE="$idx" git -C "$PROJECT_DIR" write-tree
}

FABRIKANT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# HTTP via the stdlib probe, not curl: the agent sandbox image is deliberately curl-free (ADR 0054).
PROBE="$FABRIKANT_DIR/scripts/sonar_probe.py"
# probe AUTH URL [OPTION ...] — AUTH ("user:pass", empty = none) goes to the probe through its environment, never
# through argv: the command line of every process is world-readable (ps, /proc/<pid>/cmdline).
probe() {
  local auth="$1"
  shift
  SONAR_PROBE_AUTH="$auth" python3 "$PROBE" "$@"
}
# sonar_api URL [OPTION ...] — probe authenticated with the scanner token (set in step 2).
sonar_api() { probe "$TOKEN:" "$@"; }
# Secrets that must not reach commands running the scanned (PR head) code: SONAR_TEST_CMD and SONAR_LINT_CMD.
SECRET_ENV_UNSET=(-u SONAR_TOKEN -u SONAR_ADMIN_PASSWORD)
HOST_URL="${SONAR_HOST_URL:-http://127.0.0.1:9000}"
DOCKER="${SONAR_DOCKER:-docker}"
ADMIN_USER="${SONAR_ADMIN_USER:-admin}"
ADMIN_PASS="${SONAR_ADMIN_PASSWORD:-admin}"
COMPOSE_FILE="${SONAR_COMPOSE_FILE:-$FABRIKANT_DIR/compose.yaml}"
PROJECT_DIR="$(cd "${SONAR_PROJECT_DIR:-$FABRIKANT_DIR}" && pwd)"

# PR mode (advisory, CLI): --pr <n> [--post] [--base <branch>] — native PR analysis, report instead of gate.
# Reuses the SONAR_PR analysis path: the community branch plugin diffs the PR head against the base
# branch (sonar.pullrequest.*), so the analysis is scoped to the PR's changes (no throwaway key).
CLI_PR=""
POST=""
BASE="main"
TREE_HASH_ONLY=""
while [ $# -gt 0 ]; do
  case "$1" in
    --pr)
      [ $# -ge 2 ] || { echo "[sonar-scan] --pr expects a PR number" >&2; exit 2; }
      CLI_PR="$2"; shift 2 ;;
    --post) POST="--post"; shift ;;
    --base)
      [ $# -ge 2 ] || { echo "[sonar-scan] --base expects a branch name" >&2; exit 2; }
      BASE="$2"; shift 2 ;;
    --tree-hash) TREE_HASH_ONLY=1; shift ;;
    *) echo "[sonar-scan] unknown option: $1" >&2; exit 2 ;;
  esac
done
if [ -n "$CLI_PR" ] && ! [[ "$CLI_PR" =~ ^[0-9]+$ ]]; then
  echo "[sonar-scan] --pr expects a PR number (got: $CLI_PR)" >&2
  exit 2
fi
# Handled before anything else: a producer step on the host needs git only, no code of the scanned project.
if [ -n "$TREE_HASH_ONLY" ]; then
  tree="$(current_tree_hash)"
  printf '%s\n' "$tree"
  if [ -n "${SONAR_COVERAGE_STAMP:-}" ]; then
    case "$SONAR_COVERAGE_STAMP" in
      /*) stamp_file="$SONAR_COVERAGE_STAMP" ;;
      *) stamp_file="$PROJECT_DIR/$SONAR_COVERAGE_STAMP" ;;
    esac
    mkdir -p "$(dirname "$stamp_file")"
    printf '%s\n' "$tree" > "$stamp_file"
  fi
  exit 0
fi

# Project key of the API queries (gate, measures, issues, dashboard): SONAR_PROJECT_KEY
# overrides, otherwise [tool.sonar] projectKey of the project's pyproject.toml — the same
# source the scanner (pysonar) reads, so the queries cannot drift from the uploaded
# project (wrong key = 404 = gate UNKNOWN). Fallback: fabrikant.
PROJECT_KEY="${SONAR_PROJECT_KEY:-}"
if [ -z "$PROJECT_KEY" ]; then
  PROJECT_KEY="$(python3 -I -c 'import sys, tomllib
with open(sys.argv[1], "rb") as f:
    print(tomllib.load(f).get("tool", {}).get("sonar", {}).get("projectKey", ""))' \
    "$PROJECT_DIR/pyproject.toml" 2>/dev/null || true)"
fi
if [ -z "$PROJECT_KEY" ]; then
  # A silent fallback would recreate the 404/gate-UNKNOWN bug the derivation exists to prevent
  # (python3 < 3.11 has no tomllib; a foreign project has no [tool.sonar]) — make it visible.
  echo "[sonar-scan] WARNING: project key not derivable from $PROJECT_DIR/pyproject.toml — falling back to 'fabrikant' (set SONAR_PROJECT_KEY)" >&2
  PROJECT_KEY="fabrikant"
fi
DEFAULT_PYTHON_TEST_CMD='uv run pytest -m "not browser and not perf" --cov=src --cov-report=xml:coverage.xml -q'
DEFAULT_BROWSER_TEST_CMD='uv run pytest -m "browser and not perf" -n 4 --dist worksteal -q'
DEFAULT_TEST_CMD="$DEFAULT_PYTHON_TEST_CMD && $DEFAULT_BROWSER_TEST_CMD"
# Deterministic Playwright Chromium probe (does not launch a browser): the executable path the
# installed Playwright version expects must be present and executable.
# -I here and in every inline Python below: the current directory is the scanned project, and without it a
# playwright/ or json.py there would be imported and run with this script's environment.
browser_available() {
  (cd "$PROJECT_DIR" && env "${SECRET_ENV_UNSET[@]}" uv run --no-sync python -I -c 'from pathlib import Path
from playwright.sync_api import sync_playwright
with sync_playwright() as p:
    exe = Path(p.chromium.executable_path)
    raise SystemExit(0 if exe.is_file() else 1)') >/dev/null 2>&1
}
TEST_CMD="${SONAR_TEST_CMD:-}"
BROWSER_TESTS_SKIPPED=""
if [ -z "$TEST_CMD" ]; then
  if browser_available; then
    TEST_CMD="$DEFAULT_TEST_CMD"
  else
    TEST_CMD="$DEFAULT_PYTHON_TEST_CMD"
    BROWSER_TESTS_SKIPPED=1
  fi
fi
COVERAGE_PATHS="${SONAR_COVERAGE_PATHS-coverage.xml}"  # set empty = project config applies
# JavaScript coverage from the browser tests: read next to the Python report when coverage is configured.
# When the automatic browser-test skip removed those tests, no LCOV is expected (and a stale one is not claimed).
JS_COVERAGE_PATHS="${SONAR_JS_COVERAGE_PATHS-${COVERAGE_PATHS:+coverage-js.lcov}}"
if [ -n "$BROWSER_TESTS_SKIPPED" ] && [ -z "${SONAR_JS_COVERAGE_PATHS+x}" ]; then
  JS_COVERAGE_PATHS=""
fi
# The trusted lint.sh next to this script lints the scanned project (which may be a read-only
# helper mount's PR checkout elsewhere); single quotes are the point: LINT_CMD's executor expands
# $SONAR_LINT_DIR later, while SONAR_PROJECT_DIR/FABRIKANT_DIR are passed in its environment.
# shellcheck disable=SC2016
DEFAULT_LINT_CMD='bash "$FABRIKANT_DIR/scripts/lint.sh" --project "$SONAR_PROJECT_DIR" --reports "$SONAR_LINT_DIR"'
LINT_CMD="${SONAR_LINT_CMD-$DEFAULT_LINT_CMD}"  # set empty = no analyzer reports
LINT_DIR="${SONAR_LINT_DIR:-.fabrikant/sonar/lint}"
# Report file (from SONAR_LINT_CMD) → scanner parameter that imports it.
LINT_REPORTS=(
  "ruff.json=sonar.python.ruff.reportPaths"
  "bandit.json=sonar.python.bandit.reportPaths"
  "external-issues.json=sonar.externalIssuesReportPaths"
)
SCANNER="${SONAR_SCANNER:-}"
read -ra EXTRA_SCANNER_ARGS <<< "${SONAR_SCANNER_ARGS:-}"
# Token file: shareable via SONAR_TOKEN_FILE (e.g. main repo instead of worktree,
# so that worktree runs reuse the same token and do not create a flood of tokens).
TOKEN_FILE="${SONAR_TOKEN_FILE:-$FABRIKANT_DIR/state/sonar-token.txt}"
READY_TIMEOUT="${SONAR_READY_TIMEOUT:-180}"
BRANCH="${SONAR_BRANCH:-}"
PR="${SONAR_PR:-}"
AUTO=auto
REPORT_FILE="${SONAR_REPORT_FILE:-}"
COMMENT_FILE="${SONAR_COMMENT_FILE:-}"
REPORT_METRICS="new_coverage,new_duplicated_lines_density,new_violations,new_cognitive_complexity,new_security_hotspots,coverage"
REPORT_METRIC_SEARCH_PS=500  # the API's maximum page size; a truncated list means: request all metrics
REPORT_MAX_ISSUES=100
# Unresolved spec placeholders (`{pr_number}` in a cron run) mean "unset".
case "$BRANCH" in "{"*) BRANCH="" ;; esac
case "$PR" in "{"*) PR="" ;; esac

# PR mode: stdout carries only the PR report → intermediate command output (server start,
# tests, analyzer reports) goes to stderr. Main/branch modes keep everything on stdout.
OUT_FD=1
[ -n "$CLI_PR" ] && OUT_FD=2

if [ -n "$CLI_PR" ]; then
  # Native PR analysis (community branch plugin): analyze under the MAIN key tagged with
  # sonar.pullrequest.* (the plugin diffs against the base branch and scopes issues to the PR's
  # changes). PR reuses the SONAR_PR analysis path below; the report replaces the gate (step 6b).
  PR="$CLI_PR"
fi

# PR mode: logs to stderr (stdout carries only the PR report); default: stdout (as for main).
log() {
  if [ -n "$CLI_PR" ]; then
    echo "[sonar-scan] $*" >&2
  else
    echo "[sonar-scan] $*"
  fi
}

# 1) Start SonarQube (if not up)
# (api/system/status needs no auth — api/system/health always answers 401 without a token.)
if ! probe "" "$HOST_URL/api/system/status" --max-time 3 --output /dev/null; then
  if ! command -v "$DOCKER" >/dev/null 2>&1; then
    if [ -z "${SONAR_HOST_URL:-}" ]; then
      log "ERROR: SonarQube not reachable at $HOST_URL and no '$DOCKER' to start one (sandbox/k8s runner?)" \
        "— point SONAR_HOST_URL (+ SONAR_TOKEN) at a reachable SonarQube (docs/sonarqube.md)"
      exit "$EX_CONFIG"
    fi
    # Explicit remote instance: may be a transient outage → fall through to the readiness wait (exit 75, ADR 0036).
    log "SonarQube not reachable at $HOST_URL and no '$DOCKER' to start one; waiting for the configured instance"
  else
    log "SonarQube not reachable → docker compose up -d ($COMPOSE_FILE)"
    if ! "$DOCKER" compose -f "$COMPOSE_FILE" up -d >&"$OUT_FD"; then
      log "ERROR: docker compose up failed"
      exit "$EX_CONFIG"
    fi
  fi
fi

# 2) Token (env var wins; otherwise cache it, create a new one).
#    Before the readiness check, so that the cached token also serves as the auth
#    source — the admin password changes after the first login and is
#    no longer known afterwards (and e.g. in worktrees).
if [ -n "${SONAR_TOKEN:-}" ]; then
  # Agent sandbox: no token file, the token comes from the step env (ADR 0050 allowlist).
  TOKEN="$SONAR_TOKEN"
  log "Using SONAR_TOKEN from the environment"
else
  mkdir -p "$(dirname "$TOKEN_FILE")"
  if [ -s "$TOKEN_FILE" ]; then
    TOKEN="$(cat "$TOKEN_FILE")"
    log "Using the cached scanner token"
  else
    log "Generating a scanner token (admin creds: $ADMIN_USER) …"
    rc=0
    resp="$(probe "$ADMIN_USER:$ADMIN_PASS" "$HOST_URL/api/user_tokens/generate?name=fabrikant-scanner" \
      --method POST --max-time 10)" || rc=$?
    if [ "$rc" -ne 0 ]; then
      # probe exit 22 = HTTP error (e.g. 401: admin password changed) → human; otherwise network/timeout.
      log "ERROR: token generation failed (probe exit $rc)"
      if [ "$rc" -eq 22 ]; then exit "$EX_CONFIG"; fi
      exit "$EX_TEMPFAIL"
    fi
    if ! TOKEN="$(printf '%s' "$resp" | python3 -I -c 'import sys,json; print(json.load(sys.stdin)["token"])' 2>/dev/null)"; then
      log "ERROR: the token generation response contains no token"
      exit "$EX_CONFIG"
    fi
    printf '%s' "$TOKEN" > "$TOKEN_FILE"
    log "Token generated"
  fi
fi

# 3) Wait for readiness (health=GREEN, basic auth with scanner token).
#    401/403: token revoked or SonarQube reset — waiting does not heal that (→ environment).
log "Waiting for SonarQube readiness (max ${READY_TIMEOUT}s) …"
status=""
HEALTH_FILE="$(mktemp)"
TMP_PATHS+=("$HEALTH_FILE")
for i in $(seq 1 "$READY_TIMEOUT"); do
  # probe --write-status: body → HEALTH_FILE, status code → stdout (the old curl -s -w shape).
  # A connection failure prints no status → empty → the loop simply retries.
  http_code="$(sonar_api "$HOST_URL/api/system/health" --max-time 3 \
    --write-status --output "$HEALTH_FILE" 2>/dev/null || true)"
  if [ "$http_code" = "401" ] || [ "$http_code" = "403" ]; then
    log "ERROR: scanner token rejected (HTTP $http_code) — check SONAR_TOKEN or $TOKEN_FILE"
    exit "$EX_CONFIG"
  fi
  status="$(python3 -I -c 'import sys,json; print(json.load(open(sys.argv[1])).get("health",""))' "$HEALTH_FILE" 2>/dev/null || true)"
  if [ "$status" = "GREEN" ]; then
    log "SonarQube is ready (GREEN)"
    break
  fi
  if [ "$i" = "$READY_TIMEOUT" ]; then
    log "ERROR: SonarQube not GREEN after ${READY_TIMEOUT}s (last status: ${status:-?})"
    exit "$EX_TEMPFAIL"
  fi
  sleep 1
done

# 3b) PR run: run worktrees are detached on origin/<repo.branch> — without a checkout the PR trigger
#     would scan main. Empty or starting with `{` (unresolved placeholder, cron) = no PR.
PR_HEAD_REF="${SONAR_PR_HEAD_REF:-}"
case "$PR_HEAD_REF" in "{"*) PR_HEAD_REF="" ;; esac
if [ -n "$PR_HEAD_REF" ]; then
  log "PR run: checking out PR head '$PR_HEAD_REF' (detached)"
  if ! git -C "$PROJECT_DIR" fetch --quiet origin "refs/heads/$PR_HEAD_REF" \
    || ! git -C "$PROJECT_DIR" checkout --quiet --detach FETCH_HEAD; then
    log "ERROR: PR head '$PR_HEAD_REF' not fetchable/checkoutable (branch deleted? network?)"
    exit "$EX_TEMPFAIL"
  fi
fi

# Resolve the analysis target → SCAN_ARGS (pysonar parameters) + GATE_QUERY (filter for project_status).
# After the PR head checkout (3b, HEAD comparison) and before the expensive test run (call errors early).
SCAN_ARGS=()
GATE_QUERY=""
SCANNER_ENV=()  # environment for the scanner process only (PR mode: base ref lookup, see below)
if [ "$BRANCH" = "$AUTO" ] || [ "$PR" = "$AUTO" ]; then
  BRANCH_AUTO="$(git -C "$PROJECT_DIR" symbolic-ref --short -q HEAD || true)"
  if [ -z "$BRANCH_AUTO" ]; then
    log "ERROR: SONAR_BRANCH/SONAR_PR=auto, but HEAD is detached"
    exit "$EX_CONFIG"
  fi
  [ "$BRANCH" = "$AUTO" ] && BRANCH="$BRANCH_AUTO"
fi
if [ -n "$PR" ]; then
  pr_ref="$PR"; [ "$PR" = "$AUTO" ] && pr_ref="$BRANCH_AUTO"
  if ! pr_info="$(cd "$PROJECT_DIR" && gh pr view "$pr_ref" --json number,headRefName,baseRefName,headRefOid \
      -q '[.number, .headRefName, .baseRefName, .headRefOid] | @tsv' 2>/dev/null)"; then
    log "ERROR: PR '$pr_ref' not found (is gh installed/logged in?)"
    exit "$EX_CONFIG"
  fi
  IFS=$'\t' read -r PR PR_HEAD PR_BASE PR_SHA <<< "$pr_info"
  if [ "$(git -C "$PROJECT_DIR" rev-parse HEAD)" != "$PR_SHA" ]; then
    log "WARNING: local HEAD ≠ PR head ($PR_SHA) — comments may land on the wrong lines (gh pr checkout $PR)"
  fi
  # The scanner's SCM "changed lines" resolve the PR base as refs/heads/<base> before
  # refs/remotes/origin/<base> (GitScmProvider.resolveTargetRef in sonar-scanner-engine). A stale local base
  # branch moves the merge base back, and everything the base gained since then counts as new code of the
  # PR. That local branch is often checked out (run worktrees are added from the user's checkout, which has
  # <base> checked out) and must not be moved. So refresh origin/<base> instead and make the scanner prefer it:
  # with CIRCLECI=true it looks the remote ref up first (its workaround for CircleCI's missing local refs).
  # CIRCLE_SHA1 pins the analysed revision to HEAD, the scanner's default anyway. refs/heads/<base> stays as is.
  if git -C "$PROJECT_DIR" fetch --quiet origin "+refs/heads/$PR_BASE:refs/remotes/origin/$PR_BASE"; then
    SCANNER_ENV=(CIRCLECI=true "CIRCLE_SHA1=$(git -C "$PROJECT_DIR" rev-parse HEAD)")
  else
    log "WARNING: git fetch origin $PR_BASE failed — the base for new lines may be stale"
  fi
  SCAN_ARGS=("-Dsonar.pullrequest.key=$PR" "-Dsonar.pullrequest.branch=$PR_HEAD" "-Dsonar.pullrequest.base=$PR_BASE")
  GATE_QUERY="&pullRequest=$PR"
  log "Target: PR #$PR ($PR_HEAD → $PR_BASE)"
elif [ -n "$BRANCH" ]; then
  SCAN_ARGS=("-Dsonar.branch.name=$BRANCH")
  GATE_QUERY="&branch=$BRANCH"
  log "Target: branch $BRANCH"
fi
# 4) Tests + coverage report (Cobertura XML) — without coverage data the quality gate fails on
#    new_coverage (default: >= 80 %). fabrikant default: perf tests excluded (as in CI), their
#    wall-clock budget breaks under coverage instrumentation.
cd "$PROJECT_DIR"
# A provided report is reused only when it is stamped for the current worktree tree (injected step
# artifact or explicit producer stamp) — never on its word alone. A stale/missing stamp forces a test
# run; without any stamp (standalone PR scan) a coverage.xml younger than HEAD is still reused.
COVERAGE_TREE="${SONAR_COVERAGE_TREE:-}"
if [ -z "$COVERAGE_TREE" ] && [ -n "${SONAR_COVERAGE_STAMP:-}" ]; then
  if [ -f "$SONAR_COVERAGE_STAMP" ]; then
    COVERAGE_TREE="$(tr -d '[:space:]' < "$SONAR_COVERAGE_STAMP")"
  else
    log "WARNING: coverage stamp file not found: $SONAR_COVERAGE_STAMP"
  fi
fi
STAMP_PROVIDED=""
if [ -n "$COVERAGE_TREE" ] || [ -n "${SONAR_COVERAGE_STAMP:-}" ]; then STAMP_PROVIDED=1; fi
REUSE_COVERAGE=""
if [ -n "$COVERAGE_TREE" ] && [ -f coverage.xml ]; then
  current_tree="$(current_tree_hash 2>/dev/null || true)"
  if [ -n "$current_tree" ] && [ "$current_tree" = "$COVERAGE_TREE" ]; then
    REUSE_COVERAGE=1
    log "Using provided coverage report (stamped for the current tree) — tests skipped"
    # The report covers Python only. With the default commands the browser tests still run: without their LCOV
    # report every changed line of JavaScript would count as uncovered.
    if [ -z "${SONAR_TEST_CMD:-}" ] && [ -z "$BROWSER_TESTS_SKIPPED" ] && [ -n "$JS_COVERAGE_PATHS" ]; then
      REUSE_COVERAGE=""
      TEST_CMD="$DEFAULT_BROWSER_TEST_CMD"
      log "Browser tests still run for the JavaScript coverage"
    fi
  else
    log "WARNING: coverage report stamp does not match the current tree — ignoring stale report"
    rm -f coverage.xml
  fi
elif [ -z "$STAMP_PROVIDED" ] && [ -n "$CLI_PR" ] && [ -f coverage.xml ] \
  && [ "$(file_mtime coverage.xml)" -ge "$(git log -1 --format=%ct)" ]; then
  REUSE_COVERAGE=1
  log "Using existing coverage report (newer than HEAD) — tests skipped"
fi
if [ -z "$REUSE_COVERAGE" ]; then
  if [ -n "$BROWSER_TESTS_SKIPPED" ]; then
    log "WARNING: Playwright Chromium not found — skipping browser tests (Python tests + coverage.xml only;" \
      "set SONAR_TEST_CMD to choose the tests explicitly)"
  fi
  log "Tests + coverage report ($TEST_CMD) …"
  rc=0
  env "${SECRET_ENV_UNSET[@]}" bash -c "$TEST_CMD" >&"$OUT_FD" || rc=$?
  # pytest: 1 = tests red, 2 = collection error/aborted (code result); 3–5 = internal/usage error,
  # no tests (setup); pass signals (>128) through unchanged.
  case "$rc" in
    0) ;;
    1|2) log "ERROR: tests failed (pytest exit $rc)"; exit "$EX_GATE_RED" ;;
    *)
      log "ERROR: pytest failed (exit $rc)"
      if [ "$rc" -gt "$EX_SIGNAL_BASE" ]; then exit "$rc"; fi
      exit "$EX_CONFIG"
      ;;
  esac
  # Stamp a freshly produced report for this tree, so a later scan can reuse it.
  if [ -n "${SONAR_COVERAGE_STAMP:-}" ] && [ -f coverage.xml ]; then
    mkdir -p "$(dirname "$SONAR_COVERAGE_STAMP")"
    current_tree_hash > "$SONAR_COVERAGE_STAMP" 2>/dev/null || true
  fi
fi

# No coverage file → Sonar reports 0 % only as an analysis warning; make it visible here. Not an error:
# a PR without an affected test package legitimately produces none. COVERAGE_PRODUCED also tells the
# PR report (step 6b) whether coverage was measured at all — never inferred from files/log text there.
COVERAGE_ARGS=()
COVERAGE_PRODUCED=""
if [ -n "$COVERAGE_PATHS" ]; then
  COVERAGE_ARGS=("-Dsonar.python.coverage.reportPaths=$COVERAGE_PATHS")
  IFS=',' read -ra cov_patterns <<< "$COVERAGE_PATHS"
  cov_found=""
  for pattern in ${cov_patterns[@]+"${cov_patterns[@]}"}; do
    if compgen -G "$pattern" >/dev/null; then cov_found=1; fi
  done
  [ -n "$cov_found" ] || log "WARNING: no coverage report for '$COVERAGE_PATHS' in $PROJECT_DIR"
  COVERAGE_PRODUCED="$cov_found"
fi
# JavaScript coverage (browser tests): same treatment, passed as the JS report path of the scanner.
JS_COVERAGE_PRODUCED=""
if [ -n "$JS_COVERAGE_PATHS" ]; then
  COVERAGE_ARGS+=("-Dsonar.javascript.lcov.reportPaths=$JS_COVERAGE_PATHS")
  IFS=',' read -ra js_patterns <<< "$JS_COVERAGE_PATHS"
  js_found=""
  for pattern in ${js_patterns[@]+"${js_patterns[@]}"}; do
    if compgen -G "$pattern" >/dev/null; then js_found=1; fi
  done
  [ -n "$js_found" ] || log "WARNING: no JavaScript coverage report for '$JS_COVERAGE_PATHS' in $PROJECT_DIR"
  JS_COVERAGE_PRODUCED="$js_found"
fi

# 4b) Analyzer reports (ruff/bandit/pyright) → external issues. Empty beforehand: no upload of stale reports.
LINT_ARGS=()
if [ -n "$LINT_CMD" ]; then
  rm -rf "$LINT_DIR"
  mkdir -p "$LINT_DIR"
  log "Analyzer reports ($LINT_CMD) …"
  rc=0
  lint_env=(SONAR_LINT_DIR="$LINT_DIR" SONAR_PROJECT_DIR="$PROJECT_DIR" FABRIKANT_DIR="$FABRIKANT_DIR")
  if [ "$LINT_CMD" = "$DEFAULT_LINT_CMD" ]; then lint_env+=(LINT_PROJECT_DIR="$PROJECT_DIR"); fi
  env "${SECRET_ENV_UNSET[@]}" "${lint_env[@]}" bash -c "$LINT_CMD" >&"$OUT_FD" || rc=$?
  if [ "$rc" -ne 0 ]; then
    log "ERROR: analyzer reports failed (exit $rc) — set SONAR_LINT_CMD=\"\" to skip the analyzer stage"
    # 126/127 (tool missing) and signals unchanged; otherwise setup error — findings themselves are not an exit ≠ 0.
    if [ "$rc" -eq "$EX_NOEXEC" ] || [ "$rc" -eq "$EX_NOTFOUND" ] || [ "$rc" -gt "$EX_SIGNAL_BASE" ]; then exit "$rc"; fi
    exit "$EX_CONFIG"
  fi
  for entry in ${LINT_REPORTS[@]+"${LINT_REPORTS[@]}"}; do
    file="$LINT_DIR/${entry%%=*}"
    if [ -s "$file" ]; then LINT_ARGS+=("-D${entry#*=}=$file"); fi
  done
  log "Analyzer reports: ${#LINT_ARGS[@]} of ${#LINT_REPORTS[@]} found"
fi

# 5) Scan (pysonar reads [tool.sonar] from pyproject.toml in PROJECT_DIR, if present).
#    Output is tee'd so that we can extract the CE task ID for step 6
#    (pysonar prints: …/api/ce/task?id=<uuid>).
export SONAR_HOST_URL="$HOST_URL"
export SONAR_TOKEN="$TOKEN"
log "Running the scanner (projectKey=$PROJECT_KEY) …"
# Check the scanner beforehand: `uv run` reports a missing command with exit 2 — below that would look like a
# failed upload (75, transient) instead of an environment error (127, ADR 0035).
if [ -n "$SCANNER" ]; then
  read -ra SCANNER_CMD <<< "$SCANNER"
  if ! command -v "${SCANNER_CMD[0]}" >/dev/null 2>&1; then
    log "ERROR: scanner not found: ${SCANNER_CMD[0]} (SONAR_SCANNER)"
    exit "$EX_NOTFOUND"
  fi
elif uv run --no-sync sh -c 'command -v pysonar' >/dev/null 2>&1; then
  SCANNER_CMD=(uv run pysonar)
else
  log "ERROR: pysonar not found (check uv sync / pyproject.toml)"
  exit "$EX_NOTFOUND"
fi
SCAN_LOG="$(mktemp)"
TMP_PATHS+=("$SCAN_LOG")
rc=0
if [ -n "$CLI_PR" ]; then
  # PR mode: logs to stderr, stdout carries only the PR report (sonar-pr-report.py).
  env ${SCANNER_ENV[@]+"${SCANNER_ENV[@]}"} "${SCANNER_CMD[@]}" ${COVERAGE_ARGS[@]+"${COVERAGE_ARGS[@]}"} ${LINT_ARGS[@]+"${LINT_ARGS[@]}"} \
    ${EXTRA_SCANNER_ARGS[@]+"${EXTRA_SCANNER_ARGS[@]}"} ${SCAN_ARGS[@]+"${SCAN_ARGS[@]}"} 2>&1 \
    | tee "$SCAN_LOG" >&2 || rc=$?
else
  env ${SCANNER_ENV[@]+"${SCANNER_ENV[@]}"} "${SCANNER_CMD[@]}" ${COVERAGE_ARGS[@]+"${COVERAGE_ARGS[@]}"} ${LINT_ARGS[@]+"${LINT_ARGS[@]}"} \
    ${EXTRA_SCANNER_ARGS[@]+"${EXTRA_SCANNER_ARGS[@]}"} ${SCAN_ARGS[@]+"${SCAN_ARGS[@]}"} 2>&1 \
    | tee "$SCAN_LOG" || rc=$?
fi
TASK_ID="$(grep -oE 'api/ce/task\?id=[a-f0-9-]+' "$SCAN_LOG" | tail -1 | cut -d= -f2 || true)"
SCANNER_RC=0
if [ "$rc" -ne 0 ] && [ -n "$TASK_ID" ]; then
  # Upload succeeded, the project's scan script then reports an error (e.g. tests red):
  # gate + report anyway (PR comment), exit 1 at the end instead of "transient".
  SCANNER_RC="$rc"
  log "WARNING: scanner reports exit $rc after the upload — the analysis is still evaluated, result red"
elif [ "$rc" -ne 0 ]; then
  log "ERROR: scanner failed (exit $rc)"
  # 126/127: scanner not executable (environment); signal: unknown; otherwise the upload to SonarQube fails.
  if [ "$rc" -eq "$EX_NOEXEC" ] || [ "$rc" -eq "$EX_NOTFOUND" ] || [ "$rc" -gt "$EX_SIGNAL_BASE" ]; then exit "$rc"; fi
  exit "$EX_TEMPFAIL"
fi

# 6) Check the quality gate.
#    IMPORTANT: first wait for CE task completion. Otherwise the first
#    gate check reads the STALE status of the PREVIOUS analysis (race: upload is
#    synchronous, processing asynchronous) → false 'ERROR' despite a green result.
#    After CE SUCCESS the gate status of the current analysis is definitive.
if [ -z "$TASK_ID" ]; then
  log "ERROR: no CE task ID found in the pysonar output"
  exit "$EX_CONFIG"  # scanner output does not match the script
fi
log "Waiting for analysis completion (CE task $TASK_ID) …"
task_status=""
for i in $(seq 1 300); do
  task_status="$(sonar_api "$HOST_URL/api/ce/task?id=$TASK_ID" --max-time 10 \
    | python3 -I -c 'import sys,json; print(json.load(sys.stdin)["task"]["status"])' 2>/dev/null || echo UNKNOWN)"
  case "$task_status" in SUCCESS|FAILED|CANCELED) break ;; esac
  sleep 1
done
log "CE task: $task_status"
if [ "$task_status" != "SUCCESS" ]; then
  log "ERROR: analysis task not SUCCESS ($task_status)"
  exit "$EX_TEMPFAIL"  # FAILED/CANCELED/not retrievable: server side, no code result
fi

# PR mode (advisory, CLI): report instead of gate. The report queries the native PR analysis
# (pullRequest=<n>, scoped to the PR's changes) and reads the lint reports directly — the only
# source for the tools Sonar has no analyzer for (shell, GitHub Actions; issue #756).
if [ -n "$CLI_PR" ]; then
  git fetch -q origin "$BASE" >&2 || log "WARN: git fetch origin $BASE failed — using the local state"
  # Flags from the scan's own state (never inferred by the report from files/log text):
  # no coverage report found for COVERAGE_PATHS → one note, no coverage rows; no analyzer stage → "not run".
  REPORT_ARGS=()
  if [ -n "$COVERAGE_PATHS" ] && [ -z "$COVERAGE_PRODUCED" ]; then
    REPORT_ARGS+=(--no-coverage)
  fi
  [ -n "$JS_COVERAGE_PRODUCED" ] && REPORT_ARGS+=(--javascript-coverage)
  [ -n "$LINT_CMD" ] || REPORT_ARGS+=(--no-lint)
  # The renderer comes from the trusted mount (the running fabrikant version, next to this driver),
  # never from the PR checkout: a lagging branch must not supply a stale/incompatible script
  # (ADR 0107). The branch decides the analysed code, not the report renderer.
  REPORT_SCRIPT="$FABRIKANT_DIR/scripts/sonar-pr-report.py"
  rc=0
  uv run python "$REPORT_SCRIPT" --pr "$CLI_PR" --project-key "$PROJECT_KEY" --base "$BASE" \
    --lint-dir "$LINT_DIR" ${REPORT_ARGS[@]+"${REPORT_ARGS[@]}"} $POST || rc=$?
  if [ "$rc" -ne 0 ]; then
    log "ERROR: PR report rendering/posting failed (exit $rc) — NO report was posted for PR #$CLI_PR"
    if [ "$rc" -eq "$EX_NOEXEC" ] || [ "$rc" -eq "$EX_NOTFOUND" ] || [ "$rc" -gt "$EX_SIGNAL_BASE" ]; then
      exit "$rc"
    fi
    exit "$EX_CONFIG"
  fi
  if [ -n "$POST" ]; then
    log "PR report posted for PR #$CLI_PR"
  else
    log "PR report generated for PR #$CLI_PR"
  fi
  exit 0
fi

# Gate status (definitive after CE completion; transient values: UNKNOWN/NONE).
log "Checking the quality gate …"
gate="UNKNOWN"
for i in $(seq 1 60); do
  gate="$(sonar_api "$HOST_URL/api/qualitygates/project_status?projectKey=$PROJECT_KEY$GATE_QUERY" \
    --max-time 10 \
    | python3 -I -c 'import sys,json; print(json.load(sys.stdin)["projectStatus"]["status"])' 2>/dev/null || echo UNKNOWN)"
  case "$gate" in OK|ERROR|WARN) break ;; esac
  sleep 1
done
log "Quality gate: $gate"
if [ "$gate" = "UNKNOWN" ]; then
  log "ERROR: quality gate status not fetchable"
  exit "$EX_TEMPFAIL"
fi

# 6b) Result report (SONAR_REPORT_FILE, optionally SONAR_COMMENT_FILE) — before the gate evaluation, so that
#     a red gate also lands in the PR (loop `sonar-pr`). Rendering: scripts/sonar_report.py (no LLM).
#     Follow-up steps thus need no Sonar token.
if [ -n "$REPORT_FILE" ]; then
  RAW_DIR="$(mktemp -d)"
  TMP_PATHS+=("$RAW_DIR")
  sonar_get() { sonar_api "$HOST_URL/api/$2" --max-time 10 --output "$RAW_DIR/$1.json"; }
  # The measures API rejects the whole request when one key is unknown to the instance (not every
  # edition/version defines every new_* metric): request only the defined ones. Same rules as
  # known_metrics() in scripts/sonar-pr-report.py: an unreadable, empty or truncated list -> all.
  metrics="$REPORT_METRICS"
  if sonar_get metrics "metrics/search?ps=$REPORT_METRIC_SEARCH_PS"; then
    metrics="$(python3 -I - "$RAW_DIR/metrics.json" "$REPORT_METRICS" <<'PY' 2>/dev/null || printf '%s' "$REPORT_METRICS"
import json, sys
with open(sys.argv[1]) as f:
    data = json.load(f)
entries = data.get("metrics") if isinstance(data, dict) else None
wanted = sys.argv[2]
if not isinstance(entries, list):
    print(wanted)
    sys.exit()
paging = data.get("paging") if isinstance(data.get("paging"), dict) else {}
total = paging.get("total")
known = {m.get("key") for m in entries if isinstance(m, dict) and m.get("key")}
if not known or (isinstance(total, int) and total > len(entries)):
    print(wanted)
else:
    print(",".join(m for m in wanted.split(",") if m in known) or wanted)  # none defined: request all
PY
)"
  fi
  if ! { sonar_get gate "qualitygates/project_status?projectKey=$PROJECT_KEY$GATE_QUERY" \
      && sonar_get measures "measures/component?component=$PROJECT_KEY$GATE_QUERY&metricKeys=$metrics" \
      && sonar_get issues "issues/search?components=$PROJECT_KEY$GATE_QUERY&resolved=false&ps=$REPORT_MAX_ISSUES"; }; then
    log "ERROR: report data not fetchable"
    exit "$EX_TEMPFAIL"
  fi
  report_args=(--gate "$RAW_DIR/gate.json" --measures "$RAW_DIR/measures.json" --issues "$RAW_DIR/issues.json"
    --project-key "$PROJECT_KEY" --repo-prefix "$(git -C "$PROJECT_DIR" rev-parse --show-prefix)"
    --dashboard "$HOST_URL/dashboard?id=$PROJECT_KEY$GATE_QUERY" --report "$REPORT_FILE")
  if [ -n "$COMMENT_FILE" ]; then
    report_args+=(--comment "$COMMENT_FILE" --link-base "${SONAR_LINK_BASE:?SONAR_LINK_BASE missing (needed for SONAR_COMMENT_FILE)}")
  fi
  [ -n "$JS_COVERAGE_PRODUCED" ] && report_args+=(--javascript-coverage)
  rc=0
  python3 "$FABRIKANT_DIR/scripts/sonar_report.py" "${report_args[@]}" || rc=$?
  if [ "$rc" -ne 0 ]; then
    log "ERROR: report rendering failed (exit $rc) — NO report was written: $REPORT_FILE"
    if [ "$rc" -eq "$EX_NOEXEC" ] || [ "$rc" -eq "$EX_NOTFOUND" ] || [ "$rc" -gt "$EX_SIGNAL_BASE" ]; then
      exit "$rc"
    fi
    exit "$EX_CONFIG"
  fi
  rm -rf "$RAW_DIR"
  log "Report written: $REPORT_FILE${COMMENT_FILE:+ + comment $COMMENT_FILE}"
fi

if [ "$gate" = "NONE" ]; then
  log "ERROR: no quality gate configured for $PROJECT_KEY"
  exit "$EX_CONFIG"
fi
if [ "$gate" != "OK" ]; then
  log "ERROR: quality gate is '$gate' (expected: OK)"
  exit "$EX_GATE_RED"
fi
if [ "$SCANNER_RC" -ne 0 ]; then
  log "ERROR: quality gate OK, but the scanner reported exit $SCANNER_RC (e.g. failing tests)"
  exit "$EX_GATE_RED"
fi
log "SonarQube scan succeeded (Quality Gate OK)"

# 7) Clean up orphaned legacy PR projects (ADR 0053, advisory) — only in the main scan
#    (SONAR_PR empty), not in PR scans: delete `<PROJECT_KEY>:pr-<n>` projects from the time before
#    native PR analysis whose PR is merged/closed. The script is
#    fail-safe (undeterminable PR status → no deletion) and ends with exit 0 on errors;
#    the additional `if !` guard ensures that no failure breaks the successful
#    scan.
if [ -z "$PR" ]; then
  log "Cleaning up orphaned Sonar PR projects …"
  if ! uv run python scripts/sonar-pr-cleanup.py; then
    log "WARNING: cleaning up the Sonar PR projects failed (ignored)"
  fi
fi
