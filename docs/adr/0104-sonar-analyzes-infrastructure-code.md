# ADR 0104: SonarQube analyses the infrastructure code too

Status: Proposed (2026-12-18; pending the maintainer's decision, #756)

## Context

`[tool.sonar]` in pyproject.toml pointed the analysis at `src` only. The infrastructure code —
the Helm charts (`deploy/helm/*`), the Dockerfiles (root, `deploy/agent-sandbox*`, the sandbox
stub) and `compose.yaml`, the helper scripts (`scripts/*.py`, `scripts/*.sh`) that pipeline steps
run with code-host identities, and the workflows (`.github/workflows/`) — was never analysed. The
Community Build in use analyses Kubernetes manifests, Docker, YAML and JSON, but has no shell or
GitHub Actions analyzer; for those, `scripts/lint.sh --reports` already passes shellcheck,
actionlint and hadolint findings as external issues — but SonarQube drops external issues for
files outside `sources`, so those findings never reached the analysis either.

## Decision

- `[tool.sonar] sources` covers `src`, `scripts`, `deploy`, `.github`, the root `Dockerfile` and
  `compose.yaml`; `test` stays `tests`. The Kubernetes/Docker/YAML rules then report on the charts
  and Dockerfiles, and the external issues of shellcheck/hadolint/actionlint (and Pyright on
  `scripts/`) land on indexed files. Ruff report paths follow what Sonar indexes (`src tests
  scripts` in `scripts/lint.sh --reports`).
- Coverage stays meaningful: the test run measures the package only (`--cov=src`), so everything
  the tests do not measure (helper scripts, charts, workflows) goes into
  `sonar.coverage.exclusions` — files without coverage data would otherwise count as 0 % and drop
  the coverage figure of `main`.
- Generated or vendored files under the new sources are excluded when they appear (none today);
  findings the wider analysis reports go to the refactor sweep, not this change. A commercial
  edition for the shell and GitHub Actions analyzers is out of scope.

## Consequences

The main-branch scan and the PR quality step read `[tool.sonar]`, so both analyses widen with it.
The PR report (#755) reads the lint reports directly for the tools Sonar has no analyzer for —
unchanged. The coverage figure of `main` must not drop because of the new sources.
