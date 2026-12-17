<sub>📚 [Docs](README.md) › [Contribute](README.md#-contribute)</sub>

# Releasing fabrikant

Releases are tag-driven (`.github/workflows/release.yml`); see ADR 0069.

## Prerequisites

Publishing uses PyPI Trusted Publishing (OIDC, no stored token) from the `pypi` GitHub environment, and the
container image goes to GHCR. The maintainers configure both once; contributors don't need to.

## Per release

1. Bump `version` in `pyproject.toml` and `appVersion` in `deploy/helm/fabrikant/Chart.yaml` and
   `deploy/helm/fabrikant-steps/Chart.yaml` (tests compare them), merge to `main`.
2. `git tag vX.Y.Z && git push origin vX.Y.Z`. The workflow runs the whole CI on the tagged commit ([ci.md](ci.md):
   tests on both databases, browser, sandbox, Kubernetes, GitLab, classifier, package) and publishes nothing unless every
   job passes. It then checks tag == version, builds, runs
   `twine check` and the wheel smoke test (`scripts/smoke-wheel.sh`), publishes to PyPI and pushes
   `ghcr.io/didaskomathetes/fabrikant:X.Y.Z`, plus `latest` if this is the highest release (see below).
3. Once the workflow is green, create the GitHub release; the workflow does not. Title `vX.Y.Z`, notes: the
   version's section of `CHANGELOG.md` without its heading, saved as `notes.md`:

   ```bash
   gh release create vX.Y.Z --verify-tag --title vX.Y.Z --notes-file notes.md
   ```

   - Make repo-relative links absolute (`https://github.com/didaskomathetes/fabrikant/blob/vX.Y.Z/…`): they do not
     resolve on the release page.
   - Put `@name` in backticks, or GitHub notifies that user.
   - Name breaking changes in the first line.
   - Add `--latest=false` unless this is the highest release (same rule as the Docker `latest` tag, below).
4. Verify in a clean venv: `pip install fabrikant==X.Y.Z && fabrikant init demo`.

## The Docker `latest` tag

`latest` points at the highest released version, not the most recently tagged one: the image job runs
`scripts/release-latest.py` over the repository's `v*` tags (`git ls-remote`) and sets `latest` only when the
tag is a `vX.Y.Z` release (no pre-release suffix) at least as high as every other `vX.Y.Z` tag, compared
numerically. A patch of an older line (`v0.2.5` after `v0.3.0`) or a pre-release (`v0.4.0rc1`) publishes only
its own version tag. PyPI needs no such rule: it shows the highest version itself.

A release runs the workflow file of the tagged commit, so a release branch (ADR 0074) only gets this behaviour
once the change is on that branch.

## PyPI project page

The PyPI description is the README, rewritten at build time by `hatch-fancy-pypi-readme` (see `pyproject.toml`):
the Mermaid diagram becomes `docs/images/architecture.png` and repo-relative links become absolute GitHub links.
PyPI only picks up README changes with a new release. After editing the diagram, run
`bash scripts/render-architecture.sh` and commit the PNG.
