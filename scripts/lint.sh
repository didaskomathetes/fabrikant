#!/usr/bin/env bash
# Static checks of the factory — one source for CI (.github/workflows/fabrikant-ci.yml), the lint gate of
# develop/refactor (`lint_cmd` in projects/fabrikant.fabrikant.yaml) and the Sonar reports (scripts/sonar-scan.sh).
#
#   bash scripts/lint.sh [--project DIR] [--reports DIR [--strict]]
#                                        Gate: ruff check + ruff format --check + pyright + bandit (medium and up) +
#                                        generated docs up to date.
#                                        Runs all checks, exit 1 if any is red.
#                                        --project DIR (or LINT_PROJECT_DIR) selects the project to lint;
#                                        default: the script's own checkout. All paths and report dirs
#                                        are resolved against that project, so a trusted lint.sh can
#                                        lint a writable PR checkout from a read-only helper mount.
#   bash scripts/lint.sh [--project DIR] --reports DIR   Sonar reports to DIR (findings are not an error, exit 0):
#                                          ruff.json            → sonar.python.ruff.reportPaths
#                                          bandit.json          → sonar.python.bandit.reportPaths
#                                          external-issues.json → sonar.externalIssuesReportPaths
#                                                                (generic issue format: scripts/sonar_issues.py
#                                                                 merges pyright, shellcheck, hadolint and
#                                                                 actionlint; a linter with no tracked files
#                                                                 is skipped, so is a missing shellcheck,
#                                                                 hadolint or actionlint, with a warning)
#                                        Exit 78 (EX_CONFIG) if a tool itself fails (not: findings).
#   bash scripts/lint.sh --reports DIR --strict
#                                        As above, but a missing shellcheck/hadolint/actionlint is exit 78.
#
# Configuration: [tool.ruff], [tool.pyright], [tool.bandit] in pyproject.toml.
set -euo pipefail

EX_FINDINGS=1
EX_CONFIG=78

log() { echo "[lint] $*"; }

usage() { echo "Usage: lint.sh [--project DIR] [--reports DIR [--strict]]" >&2; }

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
project="${LINT_PROJECT_DIR:-$SCRIPT_DIR/..}"
reports=""
strict=""
while [ $# -gt 0 ]; do
  case "$1" in
    --project)
      [ $# -ge 2 ] || { log "ERROR: --project expects a directory"; usage; exit "$EX_CONFIG"; }
      project="$2"; shift 2 ;;
    --reports)
      [ $# -ge 2 ] || { log "ERROR: --reports expects a directory"; usage; exit "$EX_CONFIG"; }
      reports="$2"; shift 2 ;;
    --strict) strict=1; shift ;;
    *) log "ERROR: unknown option: $1"; usage; exit "$EX_CONFIG" ;;
  esac
done

if [ -n "$strict" ] && [ -z "$reports" ]; then
  log "ERROR: --strict requires --reports"
  usage
  exit "$EX_CONFIG"
fi

if ! resolved="$(cd "$project" 2>/dev/null && pwd)"; then
  log "ERROR: project directory not found: $project"
  exit "$EX_CONFIG"
fi
project="$resolved"
cd "$project"
RUFF_PATHS=(src tests scripts)
REPORT_RUFF_PATHS=(src tests scripts)  # only what Sonar indexes ([tool.sonar] sources + tests), otherwise "unresolved file" warnings
BANDIT_PATHS=(src)
BANDIT=(uv run bandit -c pyproject.toml -q -r "${BANDIT_PATHS[@]}")

if [ -n "$reports" ]; then
  dir="$reports"
  mkdir -p "$dir"
  failed=0
  # Exit 1 = findings (expected); anything above = tool/configuration error.
  report() {
    local name="$1"; shift
    local rc=0
    "$@" || rc=$?
    if [ "$rc" -gt "$EX_FINDINGS" ]; then log "ERROR: $name exit $rc"; failed=1; fi
  }
  # file_linter NAME PATTERN... -- CMD...: run CMD over the git-tracked files matching PATTERN, its JSON
  # stdout → $dir/NAME.json. No matching files = skipped, no report. CMD not installed = skipped with a
  # warning (the other analyzers still report), or a setup error (exit 78) with --strict.
  # A `while read` loop instead of `mapfile`: macOS ships bash 3.2 (sonar-scan.sh runs this there).
  file_linter() {
    local name="$1" patterns=() files=() f
    shift
    while [ "$1" != "--" ]; do patterns+=("$1"); shift; done
    shift
    while IFS= read -r f; do files+=("$f"); done < <(git ls-files -- "${patterns[@]}")
    if [ "${#files[@]}" -eq 0 ]; then return 0; fi
    if ! command -v "$1" >/dev/null 2>&1; then
      if [ -n "$strict" ]; then
        log "ERROR: $name not installed (--strict)"; failed=1
      else
        log "WARNING: $name not installed — skipped, its findings are missing from the report"
      fi
      return 0
    fi
    report "$name" json_report "$dir/$name.json" "$@" "${files[@]}"
  }
  # JSON-linter wrapper: writes the tool's stdout to $1, then the tool (exit code passes through
  # unchanged). Named functions instead of `sh -c '...'` one-liners: no single-quote expansion
  # trap (SC2016) and the exit code reaches `report` without a shell layer in between.
  # SC2317 ("unreachable") is a false positive: invoked indirectly through `report`'s "$@".
  # shellcheck disable=SC2317
  json_report() {
    local out="$1"; shift
    "$@" > "$out"
  }
  report ruff uv run ruff check --output-format json --output-file "$dir/ruff.json" "${REPORT_RUFF_PATHS[@]}"
  report bandit "${BANDIT[@]}" -f json -o "$dir/bandit.json"
  report pyright json_report "$dir/pyright.json" uv run pyright --outputjson
  # The file linters over the repo's own shell/Docker/workflow files (tracked files only).
  file_linter shellcheck '*.sh' -- shellcheck -f json1
  file_linter hadolint '*Dockerfile*' -- hadolint --format json
  file_linter actionlint '.github/workflows/*.yml' '.github/workflows/*.yaml' -- actionlint -format '{{json .}}'
  # One generic issue import report (typing + shell + Docker + workflows). The converter has no
  # notion of "findings": every exit ≠ 0 is an error. Skipped tools left no file → not passed.
  CONV_ARGS=(--pyright "$dir/pyright.json")
  for linter in shellcheck hadolint actionlint; do
    [ ! -s "$dir/$linter.json" ] || CONV_ARGS+=("--$linter" "$dir/$linter.json")
  done
  if [ "$failed" -eq 0 ] && ! python3 "$SCRIPT_DIR/sonar_issues.py" "$dir/external-issues.json" "${CONV_ARGS[@]}"; then
    log "ERROR: sonar_issues"; failed=1
  fi
  if [ "$failed" -ne 0 ]; then exit "$EX_CONFIG"; fi
  log "Reports in $dir"
  exit 0
fi

failed=()
check() {
  local name="$1"; shift
  log "$name …"
  "$@" || failed+=("$name")
}
check "ruff check" uv run ruff check "${RUFF_PATHS[@]}"
check "ruff format" uv run ruff format --check "${RUFF_PATHS[@]}"
check "pyright" uv run pyright
check "bandit" "${BANDIT[@]}" --severity-level medium
# The spec reference must match the schema (issue #131): scripts/generate-spec-reference.py --check
check "spec-reference up to date" uv run python scripts/generate-spec-reference.py --check
# Generated tables in other pages (issue #105)
check "generated docs up to date" uv run python scripts/docgen.py --check
# List of public names, compared by CI for breaking changes (issue #134)
check "public names up to date" uv run python scripts/contract.py --check
if [ "${#failed[@]}" -gt 0 ]; then
  log "FAILED: ${failed[*]}"
  exit "$EX_FINDINGS"
fi
log "all checks green"
