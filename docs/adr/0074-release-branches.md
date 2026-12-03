# ADR 0074: Release Branches and Backports

**Status:** Proposed (2026-11-30)
**Affects:** ADR 0047 (templates), ADR 0067 (template library), ADR 0069 (releases).

## Context

Releases are tags. Fix-only releases need a place that does not carry unreleased work: 0.2.1 had to be built
on a branch cut by hand from `v0.2.0`, because `main` already held a new feature. Breaking changes must not
reach users of a compatible release by accident. The same questions arise in projects that use fabrikant,
so the workflow should be something they can adopt, not something only this repository knows.

Considered instead: keep `main` compatible and collect breaking changes on a branch for the next major
version. Rejected, because that branch lives long and drifts, every change has to be carried into it, and
squash merges make the final merge back painful. Users install releases, not `main`.

## Decision

### Branches
1. **`main` is the next version.** Breaking changes may merge there, marked with `!` in the pull request title
   (checked by CI, see CONTRIBUTING).
2. **`release/X.Y` receives selected fixes only:** no features, no breaking changes, even marked ones. Its
   releases are patch versions. It is cut from the tag `vX.Y.0` when the line first needs a fix.
3. **A fix lands on `main` first** and is then cherry-picked (`git cherry-pick -x`) to the release branch.
   Only a fix for code that no longer exists on `main` goes to the release branch directly.
4. A release branch is never merged back. After a patch release, `main` takes over only its CHANGELOG section.

### What stays with a person
5. Choosing what to backport, tagging and publishing. No loop tags or publishes.

### How the workflow is encoded
Projects opt in; one that releases straight from `main` needs none of this.

6. **Settings:** release branch name and backport label, as template parameters. A section of their own in the
   spec format only if several templates end up repeating them.
7. **Automation:** loop templates, one to cut a release branch and `backport`: a pull request labelled for a
   line is cherry-picked after its merge, an agent resolves conflicts, then the usual tests, review and human
   gate.
8. **Enforcement:** branch protection and CI checks, because a loop cannot stop anyone from bypassing it.
   Offered as an opt-in component. fabrikant's agent identities get no rights to change branch protection; a
   person applies it.
9. The breaking-change check is the project's own command, like its lint and test commands. fabrikant's
   `scripts/contract.py` knows only fabrikant's interfaces.
10. This repository uses the same templates and component as other projects.

## Consequences

- (+) A patch release contains only what was chosen for it.
- (+) Development, review and fabrikant's loops keep targeting `main`.
- (−) Every backport is a second pull request, and conflicts grow with the distance between the lines.
- (−) Each supported line needs its own protection and CI; checks added to `main` later are missing there.
- (−) A release workflow runs as it is in the tagged commit, so fixes to it must be backported too.

## Not decided here

- How many release lines are supported at a time.
- Whether a breaking change on `main` needs an approval that agents cannot give. Today the `!` is enough.
