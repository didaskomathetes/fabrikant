#!/usr/bin/env bash
# Smoke test of the *built* wheel in a clean virtualenv (ADR 0069): install, `fabrikant init`, validate,
# run a loop, run the helper scripts of the bundled templates, serve the UI. Usage: bash scripts/smoke-wheel.sh [path/to/fabrikant-*.whl]
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."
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
"$work/venv/bin/python" -I - <<'PY'
import re
import subprocess
import sys

from fabrikant import config

RUNNERS = {".py": sys.executable, ".sh": "bash"}
# scripts/ of a checkout (via {fabrikant_home} or relative) does not exist next to an installed wheel.
CHECKOUT_REF = re.compile(r"(?:\{fabrikant_home\}/|(?<![\w./}-]))scripts/[\w-]+\.(?:py|sh)")
referenced = set()
for template in sorted((config.PACKAGE_DIR / "templates").glob("*.loop.yaml")):
    lines = template.read_text(encoding="utf-8").splitlines()
    code = "\n".join(line for line in lines if not line.lstrip().startswith("#"))
    if CHECKOUT_REF.search(code):
        sys.exit(f"{template.name}: use {{fabrikant_scripts}}/..., the checkout's scripts/ is not in the wheel")
    referenced.update(re.findall(r"\{fabrikant_scripts\}/([\w./-]+)", code))
if not referenced:
    sys.exit("no bundled template references {fabrikant_scripts}: this check tests nothing")
for name in sorted(referenced):
    script = config.SCRIPTS_DIR / name
    if not script.is_file():
        sys.exit(f"{name}: referenced by a bundled template but missing in the wheel ({script})")
    subprocess.run([RUNNERS[script.suffix], str(script), "--help"], check=True, stdout=subprocess.DEVNULL)
    print(f"helper script OK: {name}")
PY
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
