# ADR 0107: Packaged helper scripts follow the running fabrikant version

- Status: Accepted (amended 2026-12-20, #824: compatibility shims for packaged helpers are exempt from drift)
- Date: 2026-12-19
- Issue: #713
- Amends: ADR 0047 (decision 2 and the 2026-12-06 addendum — resolution order for shipped helper scripts)

## Context

fabrikant's helper scripts under the repository's `scripts/` (for example `pr-status.py`,
`gh-token-refresh.py`, `lint.sh`, `sonar-scan.sh`) are run by loops through `scripts/...` paths in shell
commands or via `{fabrikant_scripts}`. Only `pr-status.py` was packaged inside the wheel; deployments that
upgraded fabrikant kept hand-copied scripts in their spec directories, so loops kept running stale helpers
(and could miss fixes for behavior, flags or API contracts). Copying the new files over a deployment's spec
directories on upgrade would overwrite scripts a deployment wrote itself and mutate host data outside the
wheel.

## Decision

1. The wheel build packages every helper from the repository's `scripts/` directory as `fabrikant/scripts/`
   (an existing file in `src/fabrikant/scripts/`, currently the canonical `pr-status.py`, wins; the
   repository copy stays a compatibility shim). The sdist includes `scripts/` and the Hatch build hook so a
   wheel built from the sdist contains the same helpers.
2. Resolution of a safe relative `scripts/...` reference checks the shipped scripts of the running version
   first: if a helper with that relative name is packaged, the packaged copy is used regardless of a
   same-named file in the spec directory, `FABRIKANT_HOME`, `FABRIKANT_DATA` or (optionally) package root.
   Packaging therefore updates helpers with the fabrikant version (Python package, Docker image, Helm chart
   image) without writing into spec directories.
3. Deployment-owned scripts are those whose names fabrikant does not ship. They keep the existing resolution
   order, with the spec directory authoritative, and are never copied over or removed.
4. A same-named local copy of a shipped helper is ignored at run time, but when its bytes differ from the
   packaged copy `fabrikant validate` and server spec loading report a drift warning naming the local and
   packaged paths. The repository's compatibility shim for a packaged helper — a wrapper whose effective
   code only locates and runs the packaged canonical copy of the same relative path — is treated as up to
   date and produces no warning, so syncing the repository's `scripts/` directory does not report
   permanent drift. Files with identical content or unreadable files are not reported. No automatic
   overwrite or deletion happens. *(Amended 2026-12-20, #824.)*
5. Packaged helpers are still excluded from run spec snapshots: they ship with the job image for the running
   version (existing snapshot rule), including in a source checkout where the repository `scripts/` files
   are shipped alongside the package.
6. Existing worktree rules are unchanged: `$PWD/scripts/...` bypasses resolution, and a sandboxed step
   without `github_identity` still runs a worktree copy it has; every other rewrite logs the resolved path
   and warns when a same-named worktree copy differs.

## Consequences

- Upgrading fabrikant updates all shipped helpers for loops that reference them by their standard
  `scripts/...` names; no Helm hook or file copy into `/data` is needed.
- Deployments can add their own helper scripts under other names in their spec directories as before.
- Stale same-named copies are harmless but produce a clear drift warning until the operator removes or
  updates them; the repository's compatibility shims for packaged helpers are recognized and not reported.
- A deployment overriding `env.FABRIKANT_K8S_RUN_JOB_IMAGE` must keep that image on the same fabrikant
  version to get matching helper scripts.
- Bundled templates may only reference scripts that are packaged; the helper check enforces this.
