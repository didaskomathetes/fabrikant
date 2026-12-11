#!/usr/bin/env bash
# Static checks of the factory — one source for CI (.github/workflows/fabrikant-ci.yml), the lint gate of
# develop/refactor (`lint_cmd` in projects/fabrikant.fabrikant.yaml) and the Sonar reports (scripts/sonar-scan.sh).
#
#   bash scripts/lint.sh                 Gate: ruff check + ruff format --check + pyright + bandit (medium and up) +
#                                        generated docs up to date.
#                                        Runs all checks, exit 1 if any is red.
#   bash scripts/lint.sh --reports DIR   Sonar reports to DIR (findings are not an error, exit 0):
#                                          ruff.json            → sonar.python.ruff.reportPaths
#                                          bandit.json          → sonar.python.bandit.reportPaths
#                                          external-issues.json → sonar.externalIssuesReportPaths
#                                                                (generic issue format: scripts/sonar_issues.py
#                                                                 merges pyright, shellcheck, hadolint and
#                                                                 actionlint; a linter with no tracked files
#                                                                 is skipped — shellcheck, hadolint and
#                                                                 actionlint must be on PATH)
#                                        Exit 78 (EX_CONFIG) if a tool itself fails (not: findings).
#
# Configuration: [tool.ruff], [tool.pyright], [tool.bandit] in pyproject.toml.
set -euo pipefail

EX_FINDINGS=1
EX_CONFIG=78

cd "$(dirname "${BASH_SOURCE[0]}")/.."
RUFF_PATHS=(src tests scripts)
REPORT_RUFF_PATHS=(src tests)  # only what Sonar indexes (sources + tests), otherwise "unresolved file" warnings
BANDIT_PATHS=(src)
BANDIT=(uv run bandit -c pyproject.toml -q -r "${BANDIT_PATHS[@]}")

log() { echo "[lint] $*"; }

if [ "${1:-}" = "--reports" ]; then
  dir="${2:?Usage: lint.sh --reports DIR}"
  mkdir -p "$dir"
  failed=0
  # Exit 1 = findings (expected); anything above = tool/configuration error.
  report() {
    local name="$1"; shift
    local rc=0
    "$@" || rc=$?
    if [ "$rc" -gt "$EX_FINDINGS" ]; then log "ERROR: $name exit $rc"; failed=1; fi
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
  # The file linters over the repo's own shell/Docker/workflow files (git ls-files: tracked only).
  # No tracked files = tool skipped (no report written); tool missing = setup error (exit 78).
  mapfile -t SHELL_FILES < <(git ls-files '*.sh')
  if [ "${#SHELL_FILES[@]}" -gt 0 ]; then
    report shellcheck json_report "$dir/shellcheck.json" shellcheck -f json1 "${SHELL_FILES[@]}"
  fi
  mapfile -t DOCKER_FILES < <(git ls-files '*Dockerfile*')
  if [ "${#DOCKER_FILES[@]}" -gt 0 ]; then
    report hadolint json_report "$dir/hadolint.json" hadolint --format json "${DOCKER_FILES[@]}"
  fi
  mapfile -t WORKFLOW_FILES < <(git ls-files '.github/workflows/*.yml' '.github/workflows/*.yaml')
  if [ "${#WORKFLOW_FILES[@]}" -gt 0 ]; then
    report actionlint json_report "$dir/actionlint.json" actionlint -format '{{json .}}' "${WORKFLOW_FILES[@]}"
  fi
  # One generic issue import report (typing + shell + Docker + workflows). The converter has no
  # notion of "findings": every exit ≠ 0 is an error. Skipped tools left no file → not passed.
  CONV_ARGS=(--pyright "$dir/pyright.json")
  [ ! -s "$dir/shellcheck.json" ] || CONV_ARGS+=(--shellcheck "$dir/shellcheck.json")
  [ ! -s "$dir/hadolint.json" ] || CONV_ARGS+=(--hadolint "$dir/hadolint.json")
  [ ! -s "$dir/actionlint.json" ] || CONV_ARGS+=(--actionlint "$dir/actionlint.json")
  if [ "$failed" -eq 0 ] && ! python3 scripts/sonar_issues.py "$dir/external-issues.json" "${CONV_ARGS[@]}"; then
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
