#!/usr/bin/env bash
# Quality step wrapper for the SonarQube PR report: runs `sonar-scan.sh --pr <n> --post` and makes a
# failed or skipped scan visible in the step summary instead of passing silently.
#
# The scan stays advisory (exit 0, the review continues), but its last output line is always
# `quality: ...`: on success that the report was posted; on failure that no report was made, with
# the scan's actual error (the last `ERROR:` line, else the last non-empty output line, else the
# exit code). No report is posted on failure, so the review's `sonar-pr-fetch.py` sees no report
# for the head rather than a stale one.
#
# Usage: scripts/sonar-pr-quality.sh --pr <n> [--base <branch>]
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PR=""
args=("$@")
while [ $# -gt 0 ]; do
  case "$1" in
    --pr)
      [ $# -ge 2 ] || { echo "quality: no report made — --pr expects a PR number"; exit 0; }
      PR="$2"; shift 2 ;;
    *) shift ;;
  esac
done

out="$(mktemp)"; err="$(mktemp)"
# SC2317 ("unreachable") is a false positive: `cleanup` runs via the trap below,
# which shellcheck cannot see as an invocation.
# shellcheck disable=SC2317
cleanup() { rm -f "$out" "$err"; }
trap cleanup EXIT

rc=0
bash "$SCRIPT_DIR/sonar-scan.sh" "${args[@]}" --post >"$out" 2>"$err" || rc=$?

if [ "$rc" -eq 0 ]; then
  cat "$out"
  echo "quality: report posted for PR #${PR:-?}"
  exit 0
fi

cat "$err" "$out"
error="$(cat "$err" "$out" | grep -E '^(\[sonar-scan\] )?(ERROR|FATAL)\b' | tail -n 1 || true)"
if [ -z "$error" ]; then
  error="$(cat "$err" "$out" | grep -iE '(^|[^a-z])(error|fatal)([^a-z]|$)' | tail -n 1 || true)"
fi
if [ -z "$error" ]; then
  error="$(cat "$err" "$out" | grep -v '^[[:space:]]*$' | tail -n 1 || true)"
fi
if [ -z "$error" ]; then
  error="scan exited $rc without output"
fi
error="$(printf '%s' "$error" | sed -E 's/^\[sonar-scan\][[:space:]]*//' | tr '\n' ' ' | cut -c1-500)"
printf 'quality: no report made for PR #%s — scan failed (exit %s): %s\n' "${PR:-?}" "$rc" "$error"
exit 0
