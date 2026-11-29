#!/usr/bin/env bash
# Smoke test of the *built* wheel in a clean virtualenv (ADR 0069): install, `fabrikant init`, validate,
# run a loop, run the helper scripts of the bundled templates, serve the UI.
# Usage: bash scripts/smoke-wheel.sh [path/to/fabrikant-*.whl]
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."
repo="$PWD"
work="$(mktemp -d)"
trap 'kill "${pid:-0}" 2>/dev/null || true; rm -rf "$work"' EXIT

wheel="${1:-}"
if [ -z "$wheel" ]; then
  uv build --wheel --out-dir "$work/dist" >/dev/null
  wheel="$(ls "$work"/dist/fabrikant-*.whl)"
fi

python3 -m venv "$work/venv"
"$work/venv/bin/pip" install -q "$wheel"
export PATH="$work/venv/bin:$PATH"
unset FABRIKANT_HOME FABRIKANT_DATA
export XDG_DATA_HOME="$work/xdg"

mkdir "$work/factory" && cd "$work/factory"   # outside any checkout: cwd is not a source tree
fabrikant init . >/dev/null
fabrikant validate projects/hello.fabrikant.yaml
fabrikant run hello greet | grep -q "hello from fabrikant"
# Every helper script a bundled template runs must ship in the wheel (-I: only the installed package).
"$work/venv/bin/python" -I "$repo/scripts/check-bundled-helpers.py"
port=$((20000 + RANDOM % 10000))
fabrikant serve --port "$port" >"$work/serve.log" 2>&1 &
pid=$!
for _ in $(seq 40); do
  curl -fs "http://127.0.0.1:$port/" -o "$work/index.html" && break
  sleep 0.25
done
grep -q "<html" "$work/index.html"
curl -fs "http://127.0.0.1:$port/app.js" -o /dev/null
[ ! -e "$work/xdg/fabrikant" ] || { echo "data leaked into XDG default although cwd is a fabrikant home" >&2; exit 1; }
echo "wheel smoke test OK"
