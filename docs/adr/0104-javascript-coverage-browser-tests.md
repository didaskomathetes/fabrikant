# ADR 0104: JavaScript coverage of the web UI from the browser tests

**Status:** Accepted (2026-12-18)
**Origin:** issue #758.

## Context

The web UI (`src/fabrikant/web/*.js`) is analysed by SonarQube, but the browser tests (Playwright/Chromium,
pytest marker `browser`) produced no coverage report: the Python `coverage.xml` covers only Python, so the UI
files always showed 0 % and dominated the uncovered lines. The browser tests run the UI in Chromium, which can
provide V8 precise coverage through the Chrome DevTools Protocol (CDP).

## Decision

1. Browser tests transparently collect Chromium V8 precise coverage for every Playwright page. `tests/conftest.py`
   wraps `playwright.sync_api.sync_playwright` for the pytest session (`tests/js_coverage.py`), attaches a CDP
   `Profiler` to each page created via `browser.new_page()`, snapshots coverage when the browser closes, and maps
   served `/…js` URLs back to `src/fabrikant/web/…js` (excluding `vendor/`).
2. V8 function ranges are converted to line coverage (innermost range wins) and written as LCOV to
   `coverage-js.lcov` (override: `FABRIKANT_JS_COVERAGE_REPORT`). Parallel xdist workers write JSON partials under
   `.fabrikant/js-coverage/`; the controller merges them into the final report.
3. `scripts/sonar-scan.sh` reads the JavaScript LCOV report next to the Python Cobertura report
   (`sonar.javascript.lcov.reportPaths`; `SONAR_JS_COVERAGE_PATHS`, default `coverage-js.lcov`) and its default test
   command runs both the non-browser and browser test selections so the main scan has both reports.
4. Python coverage and the CI `test` job coverage gate are unchanged; the browser CI job runs the browser tests
   (and therefore produces the JavaScript report).

## Consequences

- UI files show measured coverage in SonarQube instead of 0 %.
- Browser tests need Chromium (as before) and gain a small CDP instrumentation cost; the main scan now also runs
  the browser test suite.
- The JavaScript report is LCOV; no CI coverage gate is added for JavaScript in this step.
