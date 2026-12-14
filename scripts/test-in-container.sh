#!/usr/bin/env bash
# Run the test suite in a Linux container, the way CI runs it. Meant for macOS, where some tests cannot pass on
# the host: the fake kubelet of tests/test_k8s_runtime.py writes more than macOS's 8 KiB socketpair buffer before
# it reads and hangs, and parts of tests/test_sonar_scan.py and tests/test_sandbox.py fail outside Linux.
#
#   bash scripts/test-in-container.sh                  CI selection: -m "not browser and not perf" -n auto
#   bash scripts/test-in-container.sh tests/test_k8s_runtime.py -x    any pytest arguments instead
#   bash scripts/test-in-container.sh --rebuild [...]  rebuild the runner image first (e.g. after a base image update)
#
# What it does: builds a runner image once (the uv base image + git), streams the files git knows about (tracked
# and untracked, minus .gitignore'd ones such as .venv, fabrikant.env and runs/) into a fresh container, commits
# them as a one-commit repository (git-based tests work from a worktree, too), then `uv sync --frozen` and pytest.
# The checkout is never mounted, so nothing in it changes. The uv cache lives in a named volume between runs.
#
# Environment:
#   CONTAINER_RUNTIME     podman or docker (default: podman if installed, else docker)
#   TEST_CONTAINER_IMAGE  base image (default: uv with the Python version CI uses)
#
# Not covered: browser tests (no Chromium in the image) and the docker/k8s/gitlab integration tests (they need a
# container runtime, a cluster or a GitLab and skip without their environment variables).
set -euo pipefail

DEFAULT_BASE_IMAGE="ghcr.io/astral-sh/uv:python3.12-bookworm-slim"  # Python as in .github/workflows/fabrikant-ci.yml
RUNNER_PREFIX="fabrikant-test-runner"
UV_CACHE_VOLUME="fabrikant-test-uv-cache"
CI_PYTEST_ARGS=(-m "not browser and not perf" -n auto --dist worksteal)
EX_CONFIG=78

cd "$(dirname "${BASH_SOURCE[0]}")/.."

runtime="${CONTAINER_RUNTIME:-}"
if [[ -z "$runtime" ]]; then
  for candidate in podman docker; do
    if command -v "$candidate" >/dev/null; then runtime="$candidate"; break; fi
  done
fi
if [[ -z "$runtime" ]] || ! command -v "$runtime" >/dev/null; then
  echo "test-in-container: no container runtime found (install podman or docker, or set CONTAINER_RUNTIME)" >&2
  exit "$EX_CONFIG"
fi

rebuild=false
if [[ "${1:-}" == "--rebuild" ]]; then rebuild=true; shift; fi
pytest_args=("$@")
if [[ ${#pytest_args[@]} -eq 0 ]]; then pytest_args=("${CI_PYTEST_ARGS[@]}"); fi

base_image="${TEST_CONTAINER_IMAGE:-$DEFAULT_BASE_IMAGE}"
# One runner image per base image, so switching TEST_CONTAINER_IMAGE never reuses a runner built from another base.
runner_image="$RUNNER_PREFIX:$(printf '%s' "$base_image" | cksum | cut -d' ' -f1)"

if $rebuild || ! "$runtime" image inspect "$runner_image" >/dev/null 2>&1; then
  echo "test-in-container: building $runner_image from $base_image" >&2
  printf 'FROM %s\nRUN apt-get update -qq && apt-get install -y -qq --no-install-recommends git >/dev/null \\\n && rm -rf /var/lib/apt/lists/*\n' \
    "$base_image" | "$runtime" build -q -t "$runner_image" - >/dev/null
fi

# Files git knows about, minus ignored ones and tracked files deleted in the working tree.
list_files() {
  git ls-files -z --cached --others --exclude-standard --deduplicate | while IFS= read -r -d '' f; do
    if [[ -e "$f" || -L "$f" ]]; then printf '%s\0' "$f"; fi
  done
}

# shellcheck disable=SC2016  # expanded inside the container
inner='set -eu
mkdir /work && tar -C /work --warning=no-unknown-keyword -xf -
cd /work
git init -q && git add -A && git -c user.name=test -c user.email=test@localhost commit -qm snapshot
export UV_PROJECT_ENVIRONMENT=/opt/venv UV_LINK_MODE=copy
uv sync --frozen -q
exec uv run pytest "$@"'

# stdin carries the file stream, so no `-t`; colours are requested from pytest instead.
color=0
if [[ -t 1 ]]; then color=1; fi

# COPYFILE_DISABLE: macOS tar would otherwise add AppleDouble `._*` files for extended attributes.
# --init: an init process as PID 1 reaps orphans; without it, process groups the tests kill stay zombies of PID 1
# and look alive (tests/test_procs.py, tests/test_steps_shell.py).
list_files | COPYFILE_DISABLE=1 tar --null -T - -cf - | "$runtime" run --rm -i --init \
  -e "PY_COLORS=$color" \
  -v "$UV_CACHE_VOLUME:/root/.cache/uv" \
  "$runner_image" sh -c "$inner" sh "${pytest_args[@]}"
