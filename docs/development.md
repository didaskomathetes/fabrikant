# Development

`uv` project (lock file: `uv.lock`); pytest, ruff, pyright and bandit as the dev group. Python 3.11+ (CI runs
3.12). Contribution rules: [`AGENTS.md`](../AGENTS.md).

```bash
uv sync                 # venv + dependencies (runtime + dev)
uv run pytest           # unit/integration tests
uv run pytest -m "not browser and not perf" -n auto   # parallel (pytest-xdist), much faster
uv run ruff format .    # format
bash scripts/lint.sh    # gate: ruff check + format --check, pyright (types), bandit (SAST, medium and up), spec-reference up to date
```

`scripts/lint.sh` is the single source for CI, the develop/refactor `lint_cmd` and the Sonar reports. The spec
reference is regenerated with `python scripts/generate-spec-reference.py` (check mode: `--check`).

### Run store backends in tests

Tests use the SQL run store (SQLite), the production default. The marker `run_stores` (`tests/conftest.py`)
changes that:

- `pytestmark = pytest.mark.run_stores`: every test of the module runs once on the SQL and once on the JSON
  backend. Use it whenever the code under test reads or writes runs.
- `@pytest.mark.run_stores("json")`: only for behaviour of the JSON files themselves (broken files, atomic
  rename, import source). A marker on the test wins over the module's.

Seed and read runs with `helpers.put_run` / `helpers.stored_run`, not by writing `runs/<project>/<id>.json`:
the SQL store never sees such a file, and it rejects fields and values the engine does not write. The default
database of a test starts as a copy of one migrated SQLite template (`tests/sqlite_support.py`).

To run the suite on PostgreSQL, point `FABRIKANT_TEST_DB_URL` at a throwaway database (one schema per test,
not dropped afterwards):

```bash
docker run --rm -d -e POSTGRES_PASSWORD=postgres -p 127.0.0.1:5432:5432 postgres:17
FABRIKANT_TEST_DB_URL=postgresql+psycopg://postgres:postgres@127.0.0.1:5432/postgres uv run pytest -n auto \
  -m "not browser and not perf"
```

**Browser tests (UI):** `tests/test_ui_browser.py` starts an isolated fabrikant server + Chromium (Playwright)
and checks the interactive UI behavior (scrollbars, run modal, clickable loop specs, chat overlay). Once:
`uv run playwright install chromium`. To skip: `uv run pytest -m "not browser"`.

**CI:** see [ci.md](ci.md) (`.github/workflows/fabrikant-ci.yml`, PRs + pushes to `main`; jobs `test`,
`postgres` and `browser`; coverage gate `fail_under = 90`). Releases: [releasing.md](releasing.md). Code quality scans:
[sonarqube.md](sonarqube.md).
