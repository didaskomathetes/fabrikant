# ADR 0047: Spec sources, path resolution, `vars` and loop templates

> Originally written in German; translated to English 2026-11-30 (wording only, content unchanged).

**Status:** Accepted (2026-10-26; proposed 2026-10-23, 2026-10-25 number 0041 → 0047 because of a collision with an open PR, note on the `scripts/` fallback; 2026-11-03 addendum: run worktrees outside the source checkout; 2026-12-06 addendum: host script rewrites stay trusted, worktree copies use `$PWD`; 2026-12-19 addendum: packaged helper scripts of the running fabrikant version resolve before local copies, ADR 0107; 2026-12-20 addendum amended: compatibility shims for packaged helpers are exempt from drift, ADR 0107); references fixed 2026-12-02
**Origin:** issue "Specs and prompts outside the Fabrikant repo" (portability). Related: data directory decision (no. 0016, not yet merged;
`FABRIKANT_DATA` is introduced here minimally as `config.DATA_DIR`), ADR 0001 (dogfooding).

## Context

Specs were fixed in `FABRIKANT_HOME/projects`, `prompt_file` was resolved relative to `FABRIKANT_HOME`, and
`fabrikant.fabrikant.yaml` named the repo 24 times. Private projects mixed with the tool code; a
fork or a second instance had to commit specs or search and replace.

## Decision

1. **Spec sources** (first hit wins):
   1. `FABRIKANT_PROJECTS_PATH` — colon-separated like `PATH`; every entry is a folder with
      `*.fabrikant.yaml|json` or a repo with `.fabrikant/fabrikant.yaml`;
   2. `FABRIKANT_DATA/projects` (`config.PROJECTS_DIR`; without `FABRIKANT_DATA` = `FABRIKANT_HOME`, i.e. as before);
   3. target repos registered via `fabrikant project add <path>` (`state/registered-projects.json`), whose
      `.fabrikant/fabrikant.yaml` is found automatically;
   4. bundled examples `FABRIKANT_HOME/projects`.

   The same `name:` in two sources is an error: the higher source wins at runtime,
   `fabrikant validate` reports every shadowed spec and ends with exit 1. Spec in the target repo: without `name:` the
   repo folder applies, without `root:` the repo itself.
2. **Paths relative to the spec file:** `prompt_file` (agent, review) and `scripts/…` references in
   shell commands are resolved first relative to the spec, then relative to `FABRIKANT_HOME` (bundled
   prompts and scripts, backward compatibility); absolute paths stay. Shell commands keep
   the project worktree as `cwd`; only existing `scripts/…` paths are inserted into the command as absolute paths.
3. **`vars:`** (top-level mapping): `{name}` is replaced in all strings of the spec at load time. If a
   string consists only of `{name}`, the type is preserved (list, number). Only keys from `vars` are replaced;
   all other `{x}` remain runtime variables. Names of the runtime variables (`project`, `root`,
   `issue_number`, …) are forbidden as `vars` keys. `connection:` references are follow-up work.
4. **Loop templates:** `templates/<name>.loop.yaml` (search: `<spec-folder>/templates`, `FABRIKANT_DATA/templates`,
   `FABRIKANT_HOME/templates`) with `params:` (defaults; `null` = required) and `loop:`. A project includes one via
   `use: <name>` and `with: {…}`. Precedence of the parameters: `with` > spec `vars` > template default. Further
   loop keys (`description`, `triggers`, `steps`, …) override those of the template; `insert:
   [{after: <step>, steps: […]}]` inserts steps after named template steps. Bundled: `develop`,
   `review-pr`. Expansion runs before `vars`. We use only `use:` (no additional `extends:`).
5. **Prompts:** `prompts/fabrikant-*.prompt.md` stay project-specific (instance parameter `prompt_file`);
   what is generic is the pipeline (template), not the prompt text.

## Consequences

- A second project: 5–10 lines of spec (see README). `fabrikant.fabrikant.yaml` is an instance of the templates.
- Private specs/prompts no longer
  live in the repo; migration in the README.
- The spec hash of a run covers only the spec file, not the template.
- A spec from `FABRIKANT_PROJECTS_PATH`/a target repo can contain shell steps: sources must be kept as trustworthy
  as `FABRIKANT_HOME/projects`.
- On a name clash, the `FABRIKANT_HOME` fallback for `scripts/…` can hit a Fabrikant script where a target repo
  means its own worktree script (`scripts/x` is missing next to the spec but exists in the installation).
  Keep script names unique between the installation and target repos.

## Addendum 2026-11-03: Run worktrees outside the source checkout

**Context.** The per-run worktrees (ADR 0028) were under `<repo>/.fabrikant/worktrees` —
outside `fabrikant/` (OpenCode loads `AGENTS.md` from the workdir upwards), but in the repo.
An IDE with the repo as its project thus indexes every run checkout including `.venv`. On
2026-11-02 the IntelliJ heap overflowed doing this (`OutOfMemoryError`, 2 GB heap dump), the
machine swapped (29 GB RAM + 7.9 GB swap) and had to be restarted. The same
principle as above for specs applies to runtime data: it does not belong in the tool checkout.

**Decision.**
1. `config.WORKTREES_DIR` = `FABRIKANT_WORKTREES`, otherwise
   `$XDG_STATE_HOME/fabrikant/worktrees/<install_id>` (without `XDG_STATE_HOME`:
   `~/.local/state/…`). XDG state instead of cache: worktrees of paused runs must survive
   restarts.
2. `<install_id>` = `<folder name of FABRIKANT_HOME>-<8 hex sha256 of the path>`. Two checkouts
   with identically named projects would otherwise share a root, and
   `cleanup_orphaned_worktrees` of one would clear away the running runs of the other.
   `FABRIKANT_WORKTREES` is used unchanged (one installation per path remains the operator's
   responsibility).
3. Transition: `<repo>/.fabrikant/worktrees` stays readable as a legacy root. A run worktree
   present there wins on resume; the startup cleanup searches both roots.
   New runs are only created under the new root; the old one drains.

**Consequences.**
- IDEs, indexers and file watchers of the repo no longer see run checkouts.
- Which instructions agents load does not change: instruction files reach the worktree only as
  versioned files of the target repo; untracked ones are missing there in both locations.
  As before, no directory of the Fabrikant package (its `AGENTS.md`/`CLAUDE.md`) lies on the
  way up, so agents do not additionally load instructions of the main checkout.
- `CLAUDE.md` (`@AGENTS.md`) is versioned: Claude Code does not read `AGENTS.md`; without
  the file, `claude_code` agents in Fabrikant runs would not get the rules from `AGENTS.md`.
- Containers/systemd: set `FABRIKANT_WORKTREES` to a persistent volume if `$HOME`
  is ephemeral.
- The legacy root including the lookup can be dropped once no installation has paused
  runs from before 2026-11 anymore.

## Addendum 2026-12-06: Host script rewrites stay trusted, worktree copies use `$PWD`

**Context.** Without the sandbox, a shell step rewrites `scripts/x` to the trusted copy next to the
spec or in `FABRIKANT_HOME`. A script that changes into its own parent directory (e.g.
`scripts/lint.sh`) then checks the installation tree instead of the run worktree and can stay green
although the change under test is broken. Preferring the trusted copy is intentional (ADR 0054):
a PR could otherwise ship a same-named script that runs on the host with the step's tokens.

**Decision.** The resolution order does not change: on the host the trusted copy still wins.
Instead, the shell step logs every rewrite (written reference → absolute path) and warns when the
worktree has a same-named file with different content. Specs that mean the worktree's own script
write `$PWD/scripts/...`; the resolver leaves such paths alone, so the command runs the checkout's
copy without weakening the token protection. `projects/fabrikant.fabrikant.yaml` uses this for its
lint, Sonar, and ADR-check steps.

**Consequences.** A run log makes the chosen copy diagnosable. A step that needs the worktree's
script must opt in explicitly with `$PWD`; a forgotten prefix still runs the trusted copy, now with
a visible rewrite and a diff warning.

## Addendum 2026-12-19: Packaged helper scripts (ADR 0107)

**Context.** fabrikant now packages every helper script from the repository's `scripts/` into the wheel as
`fabrikant/scripts/` (ADR 0107). Decision 2 above and the 2026-12-06 addendum make the trusted copy next
to the spec (or in the installation) win for every `scripts/…` reference; a deployment upgrading fabrikant
therefore kept running stale hand-copied helpers in its spec directories.

**Decision.** For a safe relative `scripts/…` reference that names a helper shipped with the running
fabrikant version, the packaged copy resolves first — before a same-named file in the spec directory,
`FABRIKANT_HOME`, `FABRIKANT_DATA` or the package root (ADR 0107 decision 2). Deployment-owned script
names (not shipped with fabrikant) keep the resolution order of decision 2 above and the 2026-12-06
addendum; their spec-directory copies stay authoritative. The worktree rules of the 2026-12-06 addendum
are unchanged: a same-named worktree copy still never wins on the host or in a step with
`github_identity`, and `$PWD/scripts/…` remains the explicit opt-in to the worktree's copy.

**Consequences.** Upgrades update shipped helpers without copying files into spec directories. Differing
same-named local copies are reported as drift by `fabrikant validate` and spec loading; compatibility
shims for packaged helpers are treated as up to date (ADR 0107 decision 4, amended 2026-12-20).
