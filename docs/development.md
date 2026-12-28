<sub>📚 [Docs](README.md) › [Contribute](README.md#-contribute)</sub>

# Development

`uv` project (lock file: `uv.lock`); pytest, ruff, pyright and bandit as the dev group. Python 3.11+ (CI runs
3.12). Contribution rules: [`AGENTS.md`](../AGENTS.md).

```bash
uv sync                 # venv + dependencies (runtime + dev)
uv run pytest           # unit/integration tests
uv run pytest -m "not browser and not perf" -n auto --dist worksteal   # parallel (pytest-xdist), much faster
uv run ruff format .    # format
```

Tests have a per-test timeout of 480 s (`timeout` in `pyproject.toml`, pytest-timeout): a hung test fails as a
normal test failure and the run continues, well below the develop loop's 1800 s test-step budget. Override it for
one run with `uv run pytest --timeout=60`.

```bash
bash scripts/lint.sh    # gate: ruff check + format --check, pyright (types), bandit (SAST, medium and up), generated docs up to date
```

`scripts/lint.sh` is the single source for CI, the develop/refactor `lint_cmd` and the Sonar reports. Ruff checks
the rule families E, W, F, I, B, UP, SIM, C4 and C90 (mccabe cyclomatic complexity, threshold 20 configured in
`pyproject.toml`; no function is exempt). The spec
reference is regenerated with `python scripts/generate-spec-reference.py` (check mode: `--check`).

### Running the tests on macOS

The suite targets Linux, as CI does. On macOS some tests cannot pass on the host: the fake kubelet in
`tests/test_k8s_runtime.py` writes more than the 8 KiB a macOS socketpair buffers before anything reads it, so those
tests hang (on the host, `uv run pytest --timeout 60` turns the hang into a failure), and parts of
`tests/test_sonar_scan.py` and `tests/test_sandbox.py` fail. Run the suite in a Linux container instead, with podman
or Docker:

```bash
bash scripts/test-in-container.sh                         # CI selection: -m "not browser and not perf" -n auto
bash scripts/test-in-container.sh tests/test_k8s_runtime.py -x   # any pytest arguments
bash scripts/test-in-container.sh --rebuild               # rebuild the runner image (uv base image + git)
```

The script copies the files git knows about (tracked and untracked, without ignored ones such as `.venv` or
`fabrikant.env`) into a fresh container, so the checkout itself is never mounted or changed. `CONTAINER_RUNTIME`
picks `podman` or `docker`; `TEST_CONTAINER_IMAGE` overrides the base image (default: uv with the Python version of
CI). Browser tests and the docker/k8s/gitlab integration tests are not covered. Lint runs on the host as usual.

### Generated reference tables

The command tables in [cli.md](cli.md), the tool table in [mcp.md](mcp.md), the parameter tables in
[templates.md](templates.md) and the variable tables in [configuration.md](configuration.md) are generated from the
argument parser, the MCP tool list, the templates' `params:` blocks (their comments are the descriptions) and
`ENV_VARS` in `fabrikant/config.py`. A new `FABRIKANT_*` variable needs an entry there;
`tests/test_env_registry.py` fails without one. The per-type key tables of `docs/steps.md` and `docs/triggers.md`
come from the `x-types` annotation of each step and trigger property in the spec schema: a new property needs one, and
so does a step type that starts reading an existing key (`tests/test_spec_key_types.py`). The YAML examples in the docs
must load as specs (`tests/test_doc_examples.py`). After changing one of these, run
`uv run python scripts/docgen.py` and commit the pages with the code; `scripts/lint.sh` fails otherwise.

A generated block is a [cog](https://cog.readthedocs.io) marker with one call, `<!-- [[[cog gen.<name>() ]]] -->`
up to `<!-- [[[end]]] -->`; edit only the text outside it. Cog runs the code between the markers, so
`scripts/docgen.py` refuses anything but the functions in its `BLOCKS`. Always run it through that script, not with
`cog` directly. A new block needs a function there and, for a new page, an entry in `PAGES`.

### Run store in tests

Tests use the SQL run store (SQLite) — the only backend (#62).

Seed and read runs with `helpers.put_run` / `helpers.stored_run`, not by writing `runs/<project>/<id>.json`:
the SQL store never sees such a file, and it rejects fields and values the engine does not write. The default
database of a test starts as a copy of one migrated SQLite template (`tests/sqlite_support.py`).

To run the suite on PostgreSQL (13 or newer), point `FABRIKANT_TEST_DB_URL` at a throwaway server whose user may
create databases (each test gets a copy of one migrated template database, dropped after the test):

```bash
# pytest -n parallel queries need more PostgreSQL shared memory than Docker's 64 MB default.
# The data stays in memory: every test copies a database, which a slow disk would dominate.
docker run --rm -d --shm-size 1g --tmpfs /var/lib/postgresql/data:size=4g -e POSTGRES_HOST_AUTH_METHOD=trust \
  -p 127.0.0.1:5432:5432 postgres:17
TEST_DB_URL="postgresql+psycopg://postgres@127.0.0.1:5432/postgres"
FABRIKANT_TEST_DB_URL="$TEST_DB_URL" uv run pytest -n auto \
  -m "not browser and not perf"
```

**Browser tests (UI):** `tests/test_ui_browser.py` starts an isolated fabrikant server + Chromium (Playwright)
and checks the interactive UI behavior (scrollbars, run modal, clickable loop specs, chat overlay). Once:
`uv run playwright install chromium`. They also collect Chromium's V8 coverage of `src/fabrikant/web/*.js` and
write `coverage-js.lcov` (LCOV; merged across xdist workers). To skip: `uv run pytest` (addopts already excludes
browser and perf).

**CI:** see [ci.md](ci.md) (`.github/workflows/fabrikant-ci.yml`, PRs + pushes to `main`; jobs `test`,
`postgres`, `sandbox`, `kubernetes`, `gitlab`, `browser`, `package` and `classifier`; coverage gate `fail_under = 90`). Releases: [releasing.md](releasing.md). Code quality scans:
[sonarqube.md](sonarqube.md).
