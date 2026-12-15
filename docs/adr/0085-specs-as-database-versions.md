# ADR 0085: Specs are immutable versions in the database

**Status:** Accepted (2026-12-15; merge of #537; the open questions below are still undecided)
**Relates to:** issue #478; ADR 0004 (branch overrides), ADR 0047 (spec sources), ADR 0061 (replay), ADR 0065 (golden
runs), ADR 0066 (spec review), ADR 0067 (template library), ADR 0069 (distribution), ADR 0075 (Kubernetes), ADR 0078
(decision requests), issues #153, #476, #477, #483 (roles, a separate ADR), #486, #491
**Would amend (on acceptance):** ADR 0047, 0061, 0065, 0066, 0067, 0078 (see "Amendments")
**Breaking:** candidate for 1.0.0

## Context

A spec is a file, read from four sources in precedence order (ADR 0047). Prompts and `scripts/…` are resolved
relative to it. Registered repositories are a JSON file (`state/registered-projects.json`), and registering one
fails unless it already contains a spec. A run records 12 hex characters of the spec file's hash, which covers
neither templates nor prompts. This has costs:

- Which text a run used cannot be reconstructed, and there is no history of who changed what.
- On Kubernetes the server's disk is ephemeral, and a merged spec never reaches the server: nothing pulls the clone.
- Anyone who can push to a target repository can write a spec, and a spec can contain host steps.
- A project without a spec cannot exist.

## Decision

1. **A spec version is an immutable bundle:** the spec plus every prompt and script it references, as named parts of
   one version. Parts are stored as original text, comments kept. Binary parts are refused; each part and each bundle
   has a size cap. Parts are content-addressed: stored once, shared between versions.
2. **The database is the only runtime source**, locally and on Kubernetes alike. The source does not depend on the
   deployment. Files exist only through import and export: `spec import`, `spec export` (`--all` for backups), and
   `fabrikant validate <file>` as an import dry run, so CI keeps validating files. Tests use a file-backed adapter.
3. **Origins of a new version:** the UI, MCP and decision requests (decided by the required role, #483),
   `fabrikant spec edit` (an `$EDITOR` round trip) and `spec import`. A GitOps sync is a later origin (#476). UI and
   MCP edits name the part they change. The review of a change is the diff in the decision request.
4. **Trust comes from who approved a version, not from its origin.** A change that adds, removes or modifies a host
   step (open question 2) needs an admin-approved version; on Kubernetes host steps are refused.
5. **Identity is exact.** A part's hash is sha256 of its raw bytes, normalised only for line endings and BOM; there
   is no canonical form. The bundle hash is the hash of a manifest of (part path, file mode, part hash). A run stores
   the version id, the bundle hash (identity) and the hash of the expanded spec (what actually ran), in full length.
   The expanded spec is taken after branch overrides (ADR 0004) and environment expansion
   (`$FABRIKANT_REPO_ROOT`), and is recorded with the run. Export followed by import gives the same hash.
6. **A version is locked.** It pins its template versions and the package version; a bump is an explicit action that
   creates a new version. Built-ins come from the package, and replay reports a package-version mismatch.
7. **Bundle scope:** the references a static scan finds after `vars` and templates are expanded, plus an explicit
   `bundle:` list (for example script directories). Never `$PWD/…`: that means the worktree's copy under test. The
   file mode is kept. How a bundle is materialised is defined for the host, the sandbox (mounts) and the k8s pod.
8. **Writes are atomic** (one transaction) and every edit carries its base version: a concurrent change is a
   conflict, never a lost update.
9. **An active-version pointer per project** is moved by an audited compare-and-set; rollback is a pointer move.
   Triggers, the scheduler and webhooks read only the pointer (cached). Paused and resumed runs stay on the version
   they started with.
10. **A project is a record, not a spec.** A registration record with an immutable project id replaces
    `state/registered-projects.json`. A project may exist without a spec (not set up yet, no triggers).
11. **Safety rules:**
    - Import and export are confined to the spec directory or repository: no `..`, no symlinks leading outside.
    - Secret-shaped literals are refused when a version is created (as ADR 0078 decision 3). The personal-data check
      (#491) runs on new versions.
    - Purge is a tombstone: bytes removed, hash and manifest kept, export blocked. Purging a shared part affects
      every version that uses it. The design belongs to the erasure ADR (#486).

## Amendments

These take effect when this ADR is accepted. The amended ADRs' texts are not changed here.

- **ADR 0047:** decision 1 (spec sources, shadowing) and decision 2 (paths relative to the spec file) are replaced by
  decisions 1, 2 and 7. `vars` and loop templates stay and are expanded when a version is built and recorded; where
  templates are searched changes (open question 4). The `$PWD` rule of the 2026-12-06 addendum stays. The worktree
  addendum is unaffected.
- **ADR 0078:** a `spec_change` creates a new database version. The `base_hash` of a file becomes a base version,
  and the request is `stale` when that is no longer current. Decision 11 (target-repository pull request,
  `PROJECTS_DIR` write) and the matching parts of "Stage 3" end. The effect is then a database change, so it becomes
  an internal effect (decision 13) without a file or host reconciler.
- **ADR 0061:** replay keys on the version and checks the expanded hash.
- **ADR 0065:** a golden baseline pins a version id; it can no longer be a file beside the spec (open question 5).
- **ADR 0066:** diff and staleness are computed against the database version, not the file on disk.
- **ADR 0067:** using a template creates a version; a file is an export.

## Migration

- A one-time auto-import of every discovered spec, following ADR 0047's precedence and shadowing rules.
- Pending `spec_change` requests (`projects_dir` and `target_repo`) are converted.
- Golden baselines are changed to pin version ids.
- ADR 0001's dogfooding spec is imported; the repository file is no longer read at runtime.
- The `FABRIKANT_HOME` / `FABRIKANT_DATA` / `FABRIKANT_PROJECTS_PATH` layout (ADR 0047, ADR 0069) and the
  knock-on effects on ADR 0075 are reworked with it.

## Consequences

- One model for laptop and cluster, with history, rollback and an exact answer to "what did this run use".
- The merged-spec problem on Kubernetes and "repository write access is a shell on the host" no longer exist for the
  runtime source; what remains is the import path and agent-proposed versions, both covered by decision 4.
- Editing a repository file no longer changes anything until it is imported. Teams that want Git as the source wait
  for the GitOps sync (#476); a GitOps-managed project will then take no direct UI or MCP edits.
- Specs stay plain sha256 without per-item keys, so identity works across instances. A purged part stays confirmable
  by guessing if only a small piece of it, such as a name, is unknown.
- The database holds executable content; its backups become part of the security boundary.
- Every breaking change of the 1.0.0 rework needs one list with versions (open question 3).

## Alternatives considered

- **The repository file stays the source, each merge imported as a version:** covers the Kubernetes problem, but
  specs edited in the UI or through MCP would have two sources to reconcile.
- **Both, database edits written back as pull requests:** the same reconciliation problem.
- **Versioning the spec without its prompts and scripts:** a run's behaviour would still depend on mutable files.
- **A canonical-YAML or similarity hash as identity:** a similarity hash collides by design (`sandboxed: true` and
  `false` differ in one token); canonical forms lose comments and add rules that two implementations can disagree on.

## Open questions

Not decided. Each has a recommendation.

1. **Local trust without Docker. Decided (2026-12-15):** an approval is a check on who approved only where a step
   cannot reach the server's state directory (database, `users.json`, key files) or its management API. That holds
   with `FABRIKANT_SANDBOX=1` (ADR 0054: no state mount, internal network behind the egress proxy, filtered
   environment) when fabrikant runs on the daemon's host, and with the Kubernetes runtime (ADR 0075). It also needs
   `auth: local` or `oidc`, so the approver is a signed-in human. With host steps, or with `auth: none` (every caller
   is an operator, ADR 0078 decision 5), the approval is a record of who approved, nothing more; a proven human
   principal is #341. A server in a single container without a sandbox runtime is in that second group, because the
   Docker runtime does not work from inside a container (docs/backends.md). Later: whether a sandbox runtime for
   single-container hosting is worth building; not urgent.
2. **What is a host step? Decided (2026-12-15):** the ADR no longer says "trusted step"; `trusted` is already a
   different setting (`extra_context`: content treated as instruction, not as data). A **host step** is a step that
   runs a command on the host, as the server's OS user, where it can reach the server's state, key files and the
   credential files of every project: a `shell` step without `sandboxed: true`; an `agent` step with a legacy `cmd`
   and no backend; a `pr_review` step with `fix_checks` and without `fix_checks_sandboxed`. Whether an `agent` step
   is isolated depends on the deployment (`FABRIKANT_SANDBOX`), not on the spec, so it is not a host step by itself
   (question 1). Credentials the spec hands to a step on purpose (`github_identity`, `allow_agent_token`, a
   `connection`) are **grants**, not host access: they work inside the sandbox and are limited to their scope. They are
   decided separately (ADR 0086, question 2). The admin requirement for a host step attaches to the **change**: a
   version needs an admin when its diff to the previous version adds, removes or modifies a host step. An ordinary
   edit (a prompt, a model) in a version that contains host steps stays with `operator`. With several users and
   `auth: local` or `oidc` this is enforced by role; with one user, or where steps are not isolated, the approval
   screen flags "adds host execution" and the approval is a record (question 1). `done_marker` is not a host setting;
   whether it needs an admin is ADR 0086 question 2.
3. **Release plan.** Partly decided (2026-12-14, 2026-12-15): the sandbox-by-default flip (#482) and the required
   roles per kind and operation (#483, ADR 0086) ship in 0.4.0; specs in the database, the registration record and
   instance ids in branch names (#487) in 1.0.0, and sealing stage 3 (ADR 0089, with its migration from the stage 1
   hashes) in 1.0.0 at the earliest; it can be late. The roles start simple: only the existing ADR 0030 roles, `admin`
   and `operator` (`viewer` stays read-only); no further roles (no privacy role, ADR 0089), and finer ones only when
   a need shows. The list of what ships when is the GitHub milestones (0.4.0 exists) plus `docs/roadmap.md`, not a new
   document; #482 and #483 still need the 0.4.0 milestone, and breaking changes are marked in the milestone.
   Egress scopes and the proxy replacement (the egress ADR proposed in PR #539) are planned for 0.4.x, not 0.4.0
   (decided 2026-12-15): the metrics need a client-aware proxy, but the change needs the project id (#478), a
   credentials design (#477) and a Squid reconfigure test first. Until then the metrics PR (#540) reports egress
   at subnet level.
   Decided (2026-12-15): the Kubernetes orchestrator job (ADR 0075 stage 2, #114) works in 0.4.0, so the per-run spec
   snapshot (#522) ships in 0.4.0 as an interim measure and the version tables of this ADR replace it in 1.0.0; its
   `restore_snapshot` part carries over. #531 (pause state and branch overrides into the store) ships in 0.4.0 and is
   unrelated to this ADR. The two migrations clash on number 0017: #522 lands first, #531 renumbers. #443 is
   re-sequenced after the registration record.
4. **Where do installation and user templates live** (`FABRIKANT_DATA/templates`, `<spec-folder>/templates`)?
   Recommendation: spec-folder templates become parts of the bundle; installation templates are imported as versioned
   template objects that versions pin.
5. **Where are golden baselines stored?** Recommendation: database records that reference a version id, with export
   to a file for review.
6. **Do `spec edit` and `spec import` apply directly or create a decision request?** ADR 0078 decision 7 allows
   `direct` for a human in the UI or CLI. Recommendation: direct, only if that human holds the role the change
   requires (#483), and the version records them as approver.
7. **Does approving a `spec_change` also move the active pointer?** Recommendation: yes, in the same transaction.
8. **Is the spec of a one-off run stored?** Recommendation: yes, as a version with origin `one-off` and a parent,
   never activated, so the run can be replayed.
9. **Where is a project's repository cloned**, now that specs no longer come from it? **Decided (2026-12-14):** into
   a configured directory keyed by project id (PR #443).
10. **The import path's "spec directory"** once the path layout is reworked. Recommendation: the directory or
    repository named on the command line.
11. **GitOps lock and conflicts** depend on the team model (#476).
