# ADR 0105: `lint.sh` lints an explicit project; trusted analyzer default for every `SONAR_PROJECT_DIR`

Status: Accepted (2026-12-19)

## Context

`scripts/lint.sh` always changed into its own checkout. A deployment runs helper scripts from the
trusted spec directory (a read-only mount for steps with a `github_identity`), so the trusted
`lint.sh` could not lint a PR checkout: creating `.fabrikant` in the helper directory failed with a
read-only filesystem. `scripts/sonar-scan.sh` therefore enabled its default analyzer stage only when
the scanned project was the script's own checkout, and PR scans from deployments silently ran
without ruff, bandit, pyright, shellcheck, hadolint or actionlint.

## Decision

- `lint.sh` accepts `--project DIR` (or `LINT_PROJECT_DIR`), defaulting to its own checkout. It
  resolves the project to an absolute directory, changes into it, and resolves all lint paths and
  relative report directories against it. Its companion `sonar_issues.py` is loaded next to the
  script, so the trusted helper does not execute a file from the scanned checkout.
- `sonar-scan.sh` always defaults `SONAR_LINT_CMD` to the `lint.sh` next to itself, passing
  `--project "$SONAR_PROJECT_DIR"` and `--reports "$SONAR_LINT_DIR"`. The analyzer command receives
  `SONAR_PROJECT_DIR`, `LINT_PROJECT_DIR` and `FABRIKANT_DIR` in its environment. Projects that do
  not use fabrikant's linters opt out with an empty `SONAR_LINT_CMD`.

## Consequences

PR scans with `SONAR_PROJECT_DIR` pointing at a writable worktree run the full analyzer stage from
the trusted script directory without writing there, so PR reports include external analyzer
findings. Foreign projects relying on the old implicit "no analyzer stage" default must set
`SONAR_LINT_CMD=` explicitly. The default stage remains single-sourced in `lint.sh`.
