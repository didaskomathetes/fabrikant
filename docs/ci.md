# CI

Workflow: `.github/workflows/fabrikant-ci.yml` (GitHub only reads workflows from there). Jobs: `test`, `postgres`,
`sandbox`, `browser`, `package`, `classifier`; tag releases use `release.yml` ([releasing.md](releasing.md)). It runs on pull requests and pushes to `main`
with Python 3.12, a uv cache keyed on `uv.lock`, actions pinned by commit SHA and `contents: read` permissions.
Jobs run in the repository root (no `working-directory`).

## Jobs

- `test`: `uv sync --frozen`, then JS lint (Biome, `biome.json`, only `src/fabrikant/web/app.js`; errors block,
  warnings don't) and a dependency audit (`pip-audit` against the locked environment), then `scripts/lint.sh`
  (ruff check + format, pyright, bandit from severity medium), `fabrikant validate --offline projects/*.fabrikant.yaml`
  (specs incl. vars/templates, without the host-dependent `root` check) and
  `pytest -m "not browser and not perf" -n auto` (parallel via pytest-xdist, with `--cov=fabrikant`; coverage gate
  `fail_under = 90` in `pyproject.toml`). Finally `pytest -m perf` runs serially, because wall-clock budgets don't
  tolerate CPU contention from parallel workers.
- `postgres`: `pytest -m "not browser and not perf" -n auto` against a PostgreSQL service container
  (`FABRIKANT_TEST_DB_URL`, see [development.md](development.md#run-store-backends-in-tests)).
- `browser`: `playwright install --with-deps chromium` (browser **and** system libraries), then
  `pytest -m browser`. Blocking (no `continue-on-error`).
- `classifier`: the `llm-guard` detector with the extra `injection-llm-guard` and the real model
  (`pytest -m classifier`). torch comes from PyTorch's CPU index, the rest at the locked versions; the model (about
  0.7 GB) is cached. Elsewhere the tests are skipped unless `FABRIKANT_TEST_CLASSIFIER` is set.
- `sandbox`: integration tests with a real agent container (`pytest -m docker`). It builds the tiny image from
  `tests/sandbox_stub/` (git plus stand-in agent CLIs), so it needs no tokens, model or network at test time.
  Elsewhere these tests are skipped unless `FABRIKANT_TEST_SANDBOX_IMAGE` names that image.
- `package`: builds the wheel and runs the clean-venv smoke test (`scripts/smoke-wheel.sh`).

## No leaks through artifacts

`state/` (tokens, SQLite logs) must never be uploaded. The workflow uploads no artifacts; if
`actions/upload-artifact` is added later, list explicit paths only (e.g. `coverage.xml`), never `.` or `state/`.
`tests/test_ci_workflow.py` enforces this.
