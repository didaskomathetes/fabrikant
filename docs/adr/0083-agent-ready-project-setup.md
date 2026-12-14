# ADR 0083: Agent-ready project setup — create or adopt the target repository, stack presets, bootstrap loop

**Status:** Proposed (2026-12-10; revised 2026-12-11: owner decisions on sandbox, egress scope, create-local, MCP
setup; revised 2026-12-14: review — what adopt configures, the plan/apply guard, presets against the stack table)
**Affects:** ADR 0051 (egress: a project-aware proxy with scoped allowlist entries, see "Changes to ADR 0051"),
ADR 0054 (sandbox: on by default for new installations, installation-level only), ADR 0078 (setup through
`project_change` and `spec_change` requests, see its amendment 2026-12-11)
**Relates to:** ADR 0069 (distribution, `fabrikant init`), ADR 0067 (template library), ADR 0047 (spec sources,
templates), ADR 0076 (code host and issue host ports), ADR 0010 (dual identity), ADR 0075 (Kubernetes execution),
ADR 0064 (MCP server), ADR 0030 (auth, roles), ADR 0056 (deployment profile), ADR 0001 (dogfooding)

## Context

fabrikant ships the pieces of a complete software factory — the `develop` template (issue → PR → cross-model review
→ merge, ADR 0010), `review-pr`, sandbox, egress proxy, approval gates — but a new user does not get there on their
own:

- `fabrikant init` (ADR 0069) scaffolds a `hello` spec that runs `echo`. The step from there to a working
  `develop` loop means filling in required template parameters (`repo`, `prompt_file`, `lint_cmd`, `test_cmd`,
  `builder_model`, …), two identities, tokens, a sandbox image with the project's toolchain and an egress
  allowlist with its package registries.
- The sandbox and the egress proxy are opt-in. A user who stops at "it runs" runs agents on the host.
- Opinionated single-purpose tools (e.g. godark: GitHub issues → reviewed, merged PRs) work for their one
  pipeline right after installation. fabrikant is more general, but feels less finished for the standard case.

Two observations shape the answer:

1. **The user sets fabrikant up with an agent anyway** — Claude Code, ChatGPT, Codex. That agent is the wizard: it
   asks questions, reads the repository and explains choices. What fabrikant lacks is not an interactive form but
   a deterministic, machine-readable setup surface the agent drives, and guard rails the agent cannot talk its way
   around.
2. **The target repository often does not exist yet.** fabrikant is installed first (pip, checkout, Docker or
   Helm); the project it should build may be an existing repository, a new repository on GitHub/GitLab, or a new
   local directory. Detecting the stack only works for the first case. In a Helm deployment the user has no disk
   next to the server at all.

## Overview

```mermaid
flowchart LR
    U(["user"]) <--> A["setup agent<br/>(Claude, ChatGPT, …)<br/>reads the setup guide"]
    A -- "detect --json" --> D["detect<br/>(existing repo)"]
    A -- "init … (plan)" --> P["setup plan<br/>preset · target · pipelines<br/>security summary"]
    D --> P
    PR[("stack presets")] --> D
    PR --> P
    P -- "CLI: user confirms → init … --yes" --> X["apply"]
    P -- "MCP: project_change + spec_change<br/>requests, a human decides" --> X
    X --> T{"target"}
    T -- adopt --> R1["existing repo"]
    T -- "create remote" --> R2["CodeHost.create_repository<br/>+ access, labels, protection"]
    T -- "create local" --> R3["git init on the fabrikant host"]
    X --> S["spec + env<br/>(secure defaults)"]
    S --> B["bootstrap loop<br/>(new/bare repos) → PR"]
    B --> DEV["develop · review-pr"]
```

## Decision

1. **Setup is a deterministic core with a plan/apply interface; agents drive it, they do not replace it.**
   - `fabrikant detect <path | owner/name> [--json]` (new) reports what an existing repository is: languages,
     package managers, lint/test/build commands, default branch, code host, labels, existing CI, and the matching
     stack preset (decision 3) with the evidence (files) for each finding.
   - `fabrikant init` gains a target mode (the ADR 0069 scaffold stays, as the mode without a target):
     `fabrikant init --target <path | owner/name> [--create github|gitlab|local] --preset <name>
     --pipeline develop,review-pr [--set key=value …] [--json] [--yes]`.
     Without `--yes` it changes nothing and prints the **setup plan**: target and whether it is created, preset,
     the expanded commands, sandbox image, proposed egress entries, pipelines and their parameters, the manual
     steps it cannot do (decisions 2 and 3), the security summary (decision 4), and a **plan hash** over that
     printed content. `--yes` requires `--plan-hash <plan-hash>` with the hash just printed: apply recomputes
     the plan from the same inputs and refuses when the hash differs or the plan is older than the configured
     validity (`FABRIKANT_SETUP_PLAN_VALIDITY`, default 24 h) — the human re-reads the new plan instead of
     applying a changed one unseen. This path stays: a human runs it.
     - **Apply is resumable, never blindly repeated.** Each step is checked against its expected end state
       before it runs — the repository (for a created one: its initial commit carries the trailer
       `Fabrikant-Setup: <plan-hash>`), the labels, the protection rule, the identity access, the spec file's
       hash — the same end-state check as the decision-request reconciler (ADR 0078, decision 13). A step
       already in its end state is skipped, so re-running `--yes --plan-hash …` after a failure resumes where
       apply stopped; a repository the plan created is never deleted by setup, because creation is
       irreversible. A half-applied run is reported per step (`done` / `skipped` / `failed` / `manual`),
       including a step whose outcome stayed unknown (the host did not answer): apply stops there and prints
       the resume command. A repository that exists without the trailer was not created by this plan and
       fails its step instead of being adopted silently. Through MCP the same guard is the immutable
       `project_change` subject a human approves (ADR 0078, amendment 2026-12-11); nothing applies beyond it.
   - New: `fabrikant validate --json` and `fabrikant doctor [--json]` report problems as a code, the field and a
     fix, so an agent can correct its input without guessing. (`validate` exists without `--json`; `doctor` does
     not exist yet.)
   - **MCP and HTTP offer only read-only setup tools:** `detect_project` and `plan_setup`. There is no apply tool.
     An agent sets a project up through decision requests (ADR 0078, amendment 2026-12-11), one at a time, each
     decided by a human:
     1. a `project_change` with operation `create`: the project name and its target — adopt an existing
        repository, or create a new one (code host, `owner/name`, visibility). It carries no preset, spec or
        security settings. On approval fabrikant itself creates or adopts the repository with the setup credential
        (decision 2); the agent never gets that credential.
     2. every further step is a `spec_change` request — creating, changing or deleting a spec — approved separately.

     The agent uses `plan_setup` to prepare these requests; each request that affects security shows the security
     summary (decision 4). Creating them needs the opt-in `--allow-spec-write` (ADR 0064) and is never offered with
     `--read-only`. A Helm deployment is set up this way through the UI, the chat or an MCP client.

2. **The target repository is adopted or created.**
   - **Adopt:** an existing local path or remote repository; `detect` runs first and the plan names every gap
     between the repository as found and what the pipelines need. Adopting a **remote** repository then
     configures the same items as create remote (below) — the labels the templates use, access for the builder
     and reviewer identities (ADR 0010), and default-branch protection — but only within the limits of a live
     repository: setup adds what is missing and never loosens or silently overwrites an existing protection
     rule. A protection change is applied only exactly as the approved plan names it (no direct push; required
     checks are added after bootstrap, decision 5); a rule the host already has in a conflicting form is
     reported in the plan, not replaced. Everything adopt cannot do through the API — an invitation the
     invitee must accept, an app installation limited to selected repositories, a protection or access change
     the credential may not make — is a manual step in the plan with a link, never skipped silently, and
     `doctor` keeps reporting it until it is done. Adopt uses the same setup credential as create remote
     (credentials below): through MCP the server performs the adoption with it after the `project_change`
     approval (decision 1), and on the CLI path the human running `init --yes` is the credential holder;
     the agent never gets it. Adopting a **local** path configures nothing remote: labels, protection and
     identity access do not exist there and are reported as such, until `project publish` creates the remote
     (below).
   - **Create remote:** a new `CodeHost` operation `create_repository(owner, name, *, visibility, default_branch,
     initialize)` (ADR 0076), implemented for GitHub and GitLab; a provider without it declares the gap. The
     repository is created **private and with an initial commit**, so that API commits (`commit_via: api`) have a
     parent. Afterwards setup configures what the pipelines need: the labels the templates use, protection of the
     default branch (no direct push; required checks are added after bootstrap, decision 5), and access for the
     builder and reviewer identities (ADR 0010). Whatever the host does not allow through the API (e.g. an
     invitation the invitee must accept, an app installation limited to selected repositories) is listed in the
     plan as a manual step with a link — never skipped silently.
   - **Create local:** `git init` in a directory on the fabrikant host. Supported on a single host (host or Docker)
     and on Kubernetes stages 1–2 of ADR 0075, where the orchestrator runs in the server and the worktree is on its
     disk. Not supported once runs are Kubernetes jobs (stage 3): a job clones from a code host, so setup answers
     "use `--create github|gitlab`" there. A local repository has no code host: loops that need a PR, review or
     merge (`develop`, `review-pr`) are not available, and `validate` names which templates need a host. Local
     loops commit to their run branch as everywhere else, never to the default branch.
     `fabrikant project publish <project> --create github|gitlab` later creates the remote, pushes and switches
     the project to the hosted pipelines.
   - **Credentials for creation** come from a setup credential the human provides as a connection. It is never the
     builder or reviewer identity — they do not need, and should not have, the right to create repositories — and
     it is never handed to an agent. Setup does not need it after apply. The `gh` / `glab` login on the host is a
     fallback only on the CLI path (a human runs `init --yes`), and only where agents run sandboxed, so no agent
     process can reach that login.
   - **Spec location:** by default the spec goes to `FABRIKANT_DATA/projects` (no chicken-and-egg with the
     repository); `--spec-in-repo` puts it into the bootstrap PR as `.fabrikant/fabrikant.yaml` (ADR 0047). On
     Kubernetes the spec goes into the repository: ADR 0078 decision 11 refuses projects-directory writes there.

3. **Stack presets are the one source of stack knowledge.** ("Profile" is taken by the deployment profile,
   ADR 0056.) A preset is a bundled file `src/fabrikant/presets/<name>.preset.yaml`; the user directory
   `FABRIKANT_DATA/presets` overrides it, with the same resolution order as templates (ADR 0067). It declares:
   - **detection rules** (files and lockfiles, e.g. `pyproject.toml` + `uv.lock`),
   - **commands**: lint, test, autofix, build,
   - **toolchain**: its **stack** — the stack name the installation's stack table (ADR 0054, addition
     2026-12-13; #479) maps to digest-pinned image references, looked up exactly per namespaced key (`shell`,
     `agent/<backend>`, …) — and the recipe to build those images. A preset names only the stack, never a
     reference and never the interim `FABRIKANT_SANDBOX_IMAGE_<NAME>` env mapping: that mapping is replaced
     by the stack table and its variables are removed with 1.0.0, so stage 1 must not bake it in. A stack
     with no table entry is a `validate`/`doctor` error before any run, never a guessed fallback. Building
     the images and adding the stack's digest-pinned entries to the table appear in the plan as a manual
     operator step,
   - **egress entries**: the package registries the toolchain needs, proposed as project-scoped entries
     (decision 4),
   - **skeleton**: the files the bootstrap loop creates (project file, test layout, CI workflow per code host,
     `AGENTS.md`),
   - **conventions**: text for the builder prompt and `AGENTS.md`.

   `detect` maps an existing repository to a preset; a new repository gets the preset the user chose. Both paths
   produce the same plan. A repository that matches no preset becomes `custom`: the fields come from `--set`,
   and `validate` reports the missing ones. The first presets: `python-uv`, `node-pnpm`, `go`, `php-composer`.

4. **Secure defaults are installation settings; a project cannot weaken them.**
   - **Sandbox:** installation-level only, and **on by default for new installations**. Changing the default for
     existing installations is a breaking change, acceptable in 0.3.0. A project cannot turn it off. On Kubernetes
     isolation is inherent — every step runs as a pod from an operator-registered image — so "sandbox off" exists
     only for host and Docker deployments, as an operator decision. If Docker is missing, setup fails with the fix
     instead of falling back to the host.
   - **Egress:** one egress proxy per installation, made project-aware ("Changes to ADR 0051"). The allowlist stays
     operator-managed, in the same sources as today; an entry may be scoped to a project, spec or run. A
     project-scoped `*` entry simulates egress being off for that project, while its traffic still passes the
     proxy and stays logged. Because entries live only in operator-managed sources, a spec in a target repository
     can never widen egress. Setup lists the preset's registries as proposed scoped entries for the operator to
     confirm (a manual step in the plan).
   - **Merge:** `develop` keeps its existing criticality gate (`human_gate` for critical changes only, ADR 0010);
     setup does not change the template's meaning.
   - **API auth:** a non-loopback bind already requires authentication (ADR 0030); setup reports it in the summary.
   - Every plan, apply output and setup decision request that affects security carries a **security summary**
     (on / off / why) that the setup guide tells the agent to show the user. Allowlist entries beyond the preset
     are listed one by one.

5. **A `bootstrap` loop template builds the foundation of a new or bare repository.** It runs in the sandbox,
   writes the preset's skeleton (decision 3) and opens a PR; a human merges it (no automatic merge). The first PR
   proves the whole chain — sandbox, egress, identities, push, PR — before any feature work. After the merge,
   `doctor` reports a CI workflow that branch protection does not require yet, with the command that adds it.

6. **A vendor-neutral setup guide tells agents how to set fabrikant up.** `docs/setup-for-agents.md`, printed by
   `fabrikant setup-guide` and served at `/llms.txt`, is written for any agent. Its rules:
   - use `detect`, `init` and `validate`, never hand-written YAML when a shell is available; show the plan and
     apply only after the user confirmed it;
   - over MCP, prepare with `plan_setup` and create the `project_change` and `spec_change` requests (decision 1);
     never try to perform a step itself;
   - for a new repository ask the user for the stack; if the user leaves it open, propose a preset with the
     reason — the plan carries the choice, so the user confirms it with the rest;
   - never ask for or accept tokens: the user adds credentials themselves (the new `fabrikant connection add`, or
     the UI);
   - show the security summary;
   - an agent without a shell or MCP (a plain chat) writes the spec for the user and has them run
     `fabrikant validate`.

   A Claude Code plugin with a setup skill may ship on top; it uses the same guide and the same commands.

### Changes to ADR 0051

This ADR depends on an amendment to ADR 0051, proposed here and written into ADR 0051 when this ADR is accepted:

1. **The proxy is project-aware.** It identifies the run behind each request — e.g. per-run proxy credentials in
   the proxy URL the run's executions receive — and maps it to run, spec and project.
2. **Allowlist entries get a scope.** The sources stay those of the 2026-12-10 amendment (#426) —
   `FABRIKANT_EGRESS_ALLOWLIST_FILE`, `FABRIKANT_EGRESS_ALLOWLIST`, the steps chart's `egressProxy.allowlist` —
   with a second column naming the scope an entry applies to: installation-wide when empty, or a project, spec or
   run. A request passes when an entry of the installation or of its run's scopes matches. A scoped `*` allows
   everything for that scope, still through the proxy and logged.
3. Nothing else in ADR 0051 changes: one value per installation, operator-managed, default deny.

ADR 0054 changes only in "the sandbox is on by default and installation-level" (decision 4); ADR 0078 gains
`project_change` and the operations of `spec_change` in its amendment 2026-12-11.

### Stages

1. Presets, `detect`, `init --target` plan/apply for **adopted** repositories, the security summary,
   `validate --json`/`doctor`, the setup guide.
2. **Create remote:** `CodeHost.create_repository` (GitHub, GitLab), labels, protection, identity access, manual
   steps in the plan; the `bootstrap` template. Sandbox on by default for new installations (0.3.0).
3. **Create local** and `project publish`; setup through MCP and the UI with `project_change` and `spec_change`
   requests (Helm deployments); the project-aware egress proxy with scoped entries.
4. The Claude Code plugin.

## Consequences

- (+) The standard pipeline works right after setup, with the safety features on, on GitHub and GitLab.
- (+) One deterministic core serves every way in: an agent with a shell, a chat without one, the UI, MCP. Setup
  is reproducible and testable (golden tests with sample repositories per preset, like `tests/test_templates.py`).
- (+) Presets hold stack knowledge in one place; detection and greenfield cannot drift apart.
- (+) An agent never holds the setup credential and never applies anything itself: every outward-facing step is a
  decision request a human approves.
- (+) fabrikant can start a project from nothing, which the bootstrap loop turns into a dogfooding showcase.
- (−) Presets are a maintenance surface: toolchain versions, registries, sandbox images and CI templates age.
- (−) Creating repositories and changing protection are outward-facing actions with an extra credential; the
  manual steps differ per host and account type.
- (−) Sandbox on by default breaks existing installations that relied on the default (0.3.0).
- (−) `init` gets a second mode; the scaffold without a target must stay simple.

## Alternatives considered

- **An interactive CLI wizard as the primary interface.** Users already work through an agent that asks better
  questions in plain language. Deferred: a UI form on the same core may follow.
- **Agent-only setup (a skill writes the YAML).** Not reproducible, bound to one vendor, and it would put tokens
  and security switches in the agent's hands. Rejected; agents drive the deterministic core instead.
- **An `apply_setup` MCP tool.** One agent call would create repositories and write specs with the setup
  credential behind it. Rejected: decision requests keep a human on every step.
- **Presets as templates in the template library (ADR 0067).** Templates are loops with parameters; a preset is
  stack knowledge (detection, toolchain, registries, skeleton) that fills the parameters of several templates.
  Kept apart; presets reuse the library's resolution order.
- **Per-project sandbox and egress switches in the spec.** A spec can live in the target repository, so it could
  switch its own protection off. Rejected: both are installation settings (decision 4).
- **Detection only.** Fails for new repositories, where the stack is a design decision. Presets cover both.

## Open questions

1. GitHub: can setup add a newly created repository to an app installation limited to selected repositories, or
   is that always a manual step? Can org policies forbid creation, and how is that reported?
2. Which presets ship in stage 1, and who maintains their sandbox images?
3. Should the spec live in the repository by default once the repository exists?
4. Egress permission levels: who may add which scoped entries (installation, project, spec, run).
5. Create local for Kubernetes stage 3: a local code-host adapter through which the server serves its local
   repositories over Git to run jobs.
