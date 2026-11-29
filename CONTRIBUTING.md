# Contributing

Thanks for your interest in fabrikant! Setup, tests and the lint gate are described in
[docs/development.md](docs/development.md); the conventions we follow are in [AGENTS.md](AGENTS.md).

Please follow our [Code of Conduct](CODE_OF_CONDUCT.md). Notable changes go into [CHANGELOG.md](CHANGELOG.md).

In short:

- Open an issue or discussion before large changes; significant design decisions are recorded as ADRs in
  [docs/adr/](docs/adr/README.md).
- Keep changes small and tested (`scripts/lint.sh` and `pytest` must pass; the coverage gate is 90%).
- Parts of the reference docs are [generated](docs/development.md#generated-reference-tables); don't edit them by hand.
- Write docs, comments, commit messages and PR descriptions in English.
- Commit subjects and PR titles follow [Conventional Commits](https://www.conventionalcommits.org/)
  (see [below](#commit-messages-and-versioning)); CI checks the PR title.
- Step plugins live in their own packages: see [docs/plugins.md](docs/plugins.md).

## Commit messages and versioning

`type(scope): description`, for example `fix(review): discard what a review session changes`. The scope is optional.
Pull requests are squash-merged, so the PR title becomes the commit on `main`.

| Subject | Meaning | Version bump ([SemVer](https://semver.org/)) |
|---|---|---|
| `feat:` | new behaviour for users | minor |
| `fix:`, `perf:` | bug or performance fix | patch |
| `docs:`, `test:`, `refactor:`, `build:`, `ci:`, `chore:`, `style:` | no change in behaviour for users | none |
| `revert:` | undoes an earlier commit | as the undone change |
| `!` before the colon, or a `BREAKING CHANGE:` footer | incompatible change | major; minor while the version is 0.x |

Versions are still set by hand ([releasing](docs/releasing.md)); the subjects prepare automatic versioning.

By contributing you agree that your contribution is licensed under the Apache License 2.0 ([LICENSE](LICENSE)).
