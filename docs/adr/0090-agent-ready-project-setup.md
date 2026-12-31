# ADR 0090: Agent-ready project setup — create or adopt the target repository, stack presets, bootstrap loop

**Status:** Accepted (2026-12-15, merge of #443; proposed 2026-12-10; reworked 2026-12-14 onto the decisions of 2026-12-12: archive instead of delete,
specs in the database, egress by project id, sandbox by default; renumbered from 0081 and 0083)
**Affects:** ADR 0069 (`fabrikant init`), ADR 0076 (a `create_repository` operation), ADR 0078 (the new kind
`project_change`, see its proposed amendment)
**Relates to:** ADR 0010 (dual identity), ADR 0030 (auth, roles), ADR 0047 (templates), ADR 0051 (egress), ADR 0054
(sandbox), ADR 0064 (MCP server), ADR 0067 (template library), ADR 0075 (Kubernetes), ADR 0001 (dogfooding); issues
#476, #477 (credentials), #478 (specs as versions), #479 (stack table), #482 (sandbox by default), #483 (roles and
operations), #484 (egress), #486 (erasure), #494 (archive), #516

**Builds on:** specs as database versions (#478, PR #537), decision-request
roles and operations (#483, PR #538) and egress (#484, PR #539, not accepted yet). This ADR refers to them
and does not restate them; if the egress proposal changes before acceptance, this ADR follows. Detection and stack presets (stage 1) do not depend on
them.

## Context

fabrikant ships the pieces of a complete software factory — the `develop` template (issue → PR → cross-model review
→ merge, ADR 0010), `review-pr`, sandbox, egress proxy, approval gates — but a new user does not get there on their
own:

- `fabrikant init` (ADR 0069) scaffolds a `hello` spec that runs `echo`. The step from there to a working `develop`
  loop means filling in required template parameters (`repo`, `prompt_file`, `lint_cmd`, `test_cmd`,
  `builder_model`, …), two identities, tokens, a sandbox image with the project's toolchain and an egress allowlist
  with its package registries.
- The sandbox and the egress proxy are opt-in. A user who stops at "it runs" runs agents on the host.
- Opinionated single-purpose tools (e.g. godark: GitHub issues → reviewed, merged PRs) work for their one pipeline
  right after installation. fabrikant is more general, but feels less finished for the standard case.

Two observations shape the answer:

1. **The user sets fabrikant up with an agent anyway** — Claude Code, ChatGPT, Codex. That agent is the wizard: it
   asks questions, reads the repository and explains choices. What fabrikant lacks is not an interactive form but a
   deterministic, machine-readable setup surface the agent drives, and guard rails the agent cannot talk its way
   around.
2. **The target repository often does not exist yet.** It may be an existing repository, a new one on GitHub or
   GitLab, or a new local directory. Detecting the stack only works for the first case. In a Helm deployment the user
   has no disk next to the server at all.

## Overview

```mermaid
flowchart LR
    U(["user"]) <--> A["setup agent<br/>(Claude, ChatGPT, …)<br/>reads the setup guide"]
    A -- "detect --json" --> D["detect<br/>(existing repo)"]
    A -- "init … (plan)" --> P["setup plan<br/>preset · target · pipelines<br/>security summary · plan hash"]
    D --> P
    PR[("stack presets")] --> D
    PR --> P
    P -- "CLI: a human runs init … --yes" --> X["apply"]
    P -- "MCP/UI: project_change + spec_change<br/>requests, a human decides" --> X
    X --> R["project record (id) +<br/>repository: adopt · create remote · create local"]
    X --> S["spec version in the database"]
    S --> B["bootstrap loop<br/>(new/bare repos) → PR"]
    B --> DEV["develop · review-pr"]
```

## Decision

1. **Setup is a deterministic core with a plan/apply interface; agents drive it, they do not replace it.**
   - `fabrikant detect <path | owner/name> [--json]` (new) reports what an existing repository is: languages, package
     managers, lint/test/build commands, default branch, code host, labels, existing CI, and the matching stack
     preset (decision 3) with the evidence (files) for each finding.
   - `fabrikant init` gains a target mode (the ADR 0069 scaffold stays, as the mode without a target):
     `fabrikant init --target <path | owner/name> [--create github|gitlab|local] --preset <name>
     --pipeline develop,review-pr [--set key=value …] [--json] [--yes --plan-hash <hash>]`. Without `--yes` it
     changes nothing and prints the **setup plan**: target and whether it is created, preset, expanded commands,
     stack, proposed egress hosts, pipelines and their parameters, the manual steps it cannot do, the security
     summary (decision 4) and a **plan hash** over that content.
   - **Apply guard.** `--yes` requires `--plan-hash` with the hash just printed. Apply recomputes the plan from the
     same inputs and refuses when the hash differs or the plan is older than the configured validity
     (`FABRIKANT_SETUP_PLAN_VALIDITY`, default 24 h).
   - **Apply is resumable, never blindly repeated.** Each step is checked against its expected end state before it
     runs — the repository, the labels, the protection rule, the identity access, the project record, the spec
     version's bundle hash — the same end-state check as the decision-request reconciler (ADR 0078, decision 13). A
     step already in its end state is skipped, so re-running after a failure resumes where apply stopped. A created
     repository is recognised by the marker on its initial commit (`Fabrikant-Setup: <plan-hash>`, decision 2) and
     is never deleted by setup, because creation is irreversible. A half-applied run is reported per step (`done` /
     `skipped` / `failed` / `manual`), including a step whose outcome stayed unknown: apply stops there and prints
     the resume command.
   - New: `fabrikant validate --json` and `fabrikant doctor [--json]` report problems as a code, the field and a fix.
     (`validate` exists without `--json`; `doctor` does not exist yet.)
   - **Agents create requests; they do not apply.** The setup tools on MCP and HTTP are read-only (`detect_project`,
     `plan_setup`); there is no apply tool. An agent sets a project up through decision requests, each decided by a
     human with the required role (#483):
     1. a `project_change` with operation `create`: the project name and its target (adopt, or create with code
        host, `owner/name`, visibility). On approval fabrikant performs it with the setup credential (decision 2);
        the agent never gets that credential.
     2. a `spec_change` per spec. It creates a spec version in the database (#478); a spec with host or `trusted`
        steps needs an admin.

     Allowlist additions are requests of their own (#484). Creating requests needs the opt-in `--allow-spec-write`
     (ADR 0064; retired by ADR 0078, "Amendment 2026-12-25") and is never offered with
     `--read-only`. A UI form creates the same requests. `init --yes` is a
     human's action: it applies directly and needs the roles the same changes would need as requests. An agent with
     a shell prepares the plan and leaves `--yes` to the human. **This is a documented rule, not enforced:** an agent
     with a shell can run `--yes` with the printed hash. With `auth: none` (loopback only) `init --yes` is allowed
     and records the operating-system user; the role check there is a record, not a boundary.
   - **The chat copilot may create `project_change` requests**, decided by a human like any other. Its write tool
     `create_spec_change` is renamed or a second one added, a change of its permissions that the implementation
     states.

2. **A project is a record; its repository is adopted or created.** The record with its immutable project id (#478)
   holds the name, the repository binding and, later, the archive state. A project may exist without a spec ("not
   set up yet", no triggers). Specs are versions in the database: setup writes no spec file into a projects
   directory or into the target repository.
   - **Adopt:** an existing local path or remote repository; `detect` runs first and the plan names every gap between
     the repository as found and what the pipelines need. Adopting a **remote** repository configures the same items
     as create remote — the labels the templates use, access for the builder and reviewer identities (ADR 0010) and
     default-branch protection — within the limits of a live repository: setup adds what is missing and **never
     loosens or silently overwrites an existing protection rule**. A protection change is applied only exactly as the
     approved plan names it; a conflicting existing rule is reported, not replaced. What the API or the credential
     cannot do is a manual step in the plan with a link, which `doctor` keeps reporting until it is done. Adopting a
     **local** path configures nothing remote: labels, protection and access do not exist there and are reported as
     such, until `project publish` creates the remote.
   - **Create remote:** a new `CodeHost` operation `create_repository(owner, name, *, visibility, default_branch,
     initialize)` (ADR 0076), implemented for GitHub and GitLab; a provider without it declares the gap. The
     repository is created **private and with an initial commit**, so that API commits (`commit_via: api`) have a
     parent. fabrikant writes that commit itself, because a commit generated by the host cannot carry the marker
     ; it holds a README only, the skeleton comes with the
     bootstrap PR (decision 5). The marker check applies to created repositories only, never to adopted ones; a repository
     that exists without it is not treated as created by this plan, and the step fails instead of adopting it
     silently. Labels, protection (no direct push; required checks are added after bootstrap, decision 5) and
     identity access follow; what the host does not allow through the API is a manual step.
   - **Create local:** `git init`, default branch `main` with the same README commit, in a directory on the fabrikant host. Supported on a single host and on Kubernetes
     stages 1–2 of ADR 0075; from stage 3 a run is a job that clones from a code host, so setup answers "use
     `--create github|gitlab`". A local repository has no code host: `develop` and `review-pr` are not available, and
     `validate` names which templates need a host. `fabrikant project publish <project> --create github|gitlab` later
     creates the remote, pushes and switches the project to the hosted pipelines.
   - **Reading and clones.** `detect <owner/name>` reads a private repository with the builder identity, never the
     setup credential; without access it says so. Repositories fabrikant clones go into a configured directory, one
     folder per project id.
   - **Setup credential.** A named connection dedicated to setup (ADR 0052: encrypted at rest, never returned by the
     API, masked in logs and records). It is never the builder or reviewer identity and is never handed to an agent:
     only the connection **name** appears in a plan or a request. Through MCP or the UI the server uses it after the
     `project_change` approval; on the CLI the human running `init --yes` holds it. The host's `gh` / `glab` login is
     a fallback on the CLI path only, and only where agents run sandboxed. Where credentials live is settled with
     #477.
     - **Lifetime:** creating a repository does not consume it, and every later creation or `project publish` is its
       own approved plan or request — no standing authorization. It stays until the human removes the connection or
       revokes the token at the host; setup never deletes, renews or rotates it. The setup guide recommends a token
       with an expiry (at most 30 days) issued for setup alone; `doctor` lists a still-configured setup connection as
       a leftover to remove or confirm.
     - **Blast radius:** one named owner (user, organization or group) on one code host: create a repository under
       that owner, or adopt the named one, plus only the labels, default-branch protection and builder/reviewer
       access that the approved plan names for that repository. No owner or host administration, no other
       repositories, no identities. What a host cannot scope that way is a manual step, never a wider token used
       silently.
     - **Rotation and removal:** by the human only. Removal means deleting the host token **and** the connection;
       deleting the connection alone does not revoke the token, and the guide says so.
     - **What the approver sees:** the connection name, host and owner, the repository (visibility, default branch,
       initial commit), each protection, access and label change, the manual steps, and that the credential stays
       configured afterwards.

3. **Stack presets are the one source of stack knowledge.** ("Profile" is taken by ADR 0056.) A preset is a bundled
   file `src/fabrikant/presets/<name>.preset.yaml`; installations override or add presets, with the same resolution
   order as templates (ADR 0067; where installation files live after the database rework follows #478). It declares:
   - **detection rules** (files and lockfiles, e.g. `pyproject.toml` + `uv.lock`),
   - **commands**: lint, test, autofix, build,
   - **stack**: the stack name that the installation's stack table (#479) maps to digest-pinned image references,
     looked up exactly (`shell`, `agent/<backend>`, …), and the recipe to build those images. A preset never names a
     reference or the interim `FABRIKANT_SANDBOX_IMAGE_<NAME>` variable. A missing table entry is a
     `validate`/`doctor` error before any run, never a fallback,
   - **egress hosts**: the package registries the toolchain needs, proposed for the project (decision 4),
   - **skeleton**: the files the bootstrap loop creates (project file, test layout, CI workflow per code host,
     `AGENTS.md`),
   - **conventions**: text for the builder prompt and `AGENTS.md`.

   `detect` maps an existing repository to a preset; a new repository gets the preset the user chose. A repository
   that matches no preset becomes `custom`: the fields come from `--set`, and `validate` reports the missing ones.
   The first presets: `python-uv` and `node-pnpm`, looked after by fabrikant's maintainers. Whoever needs another
   stack can implement a preset and open a pull request against fabrikant.
   - **Published images:** for now fabrikant publishes toolchain (`shell`) images only. Agent images contain
     third-party CLIs whose redistribution terms are unchecked (#65, #479); they are checked per backend later.
     Until then operators build them (locally through `init`; on Kubernetes an in-cluster build job or their own
     registry).

4. **Secure by default; a spec cannot weaken it.**
   - **Sandbox** (#482): `init` writes `FABRIKANT_SANDBOX=1` for new installations and builds the configured images
     when missing. The sandbox is the default for every step. A host step is an exception: **refused on Kubernetes**,
     locally only in a spec version approved by an admin (a laptop without Docker stays possible). Flipping the code
     default is a breaking change of 0.4.0. If setup needs a container runtime and finds none, it
     fails with the fix instead of falling back to the host.
   - **Egress** (#484): scopes are installation and project, keyed by the immutable project id; there is no spec or
     run scope. The allowlist stays the only source. Setup proposes the preset's registries for the project; each
     takes effect only when an admin adds it, directly or by approving a request. A spec cannot grant itself access.
   - **Merge:** `develop` keeps its criticality gate (`human_gate` for critical changes only, ADR 0010).
   - **API auth:** a non-loopback bind already requires authentication (ADR 0030); setup reports it.
   - Every plan, apply output and setup request that affects security carries a **security summary** (on / off / why)
     that the setup guide tells the agent to show the user. Proposed hosts are listed one by one.

5. **A `bootstrap` loop template builds the foundation of a new or bare repository.** It runs in the sandbox, writes
   the preset's skeleton and opens a PR; a human merges it (no automatic merge). The first PR proves the whole chain —
   sandbox, egress, identities, push, PR — before any feature work. The spec is not part of the PR. After the merge,
   `doctor` reports a CI workflow that branch protection does not require yet, with the command that adds it.

6. **A vendor-neutral setup guide tells agents how to set fabrikant up.** `docs/setup-for-agents.md`, printed by
   `fabrikant setup-guide` and served at `/llms.txt`. Its rules:
   - use `detect`, `init` and `validate`, never hand-written YAML when a shell is available; show the plan; do not
     run `--yes`, hand the command to the user;
   - over MCP, prepare with `plan_setup` and create the `project_change` and `spec_change` requests;
   - for a new repository ask the user for the stack; if the user leaves it open, propose a preset with the reason;
   - never ask for or accept tokens: the user adds credentials themselves (`fabrikant connection add`, or the UI);
   - show the security summary;
   - an agent without a shell or MCP writes the spec for the user, who runs `fabrikant validate` and
     `fabrikant spec import`.

   A Claude Code plugin with a setup skill may ship on top; it uses the same guide and commands.

### Archiving instead of deleting

`project_change` has no `delete`. Its operations are `create | change | archive | unarchive` (#483); the archive flow
and state are the ADR 0019 amendment of #494, and purge belongs to the erasure ADR (#486). Archiving keeps the
registration, specs, runs and memories, keeps the name reserved and never touches the repository. **Gap until #486:**
a hard delete of a project is a manual database operation.

### Stages

1. Presets, `detect`, the plan of `init --target` for **adopted** repositories, the security summary,
   `validate --json` / `doctor`, the setup guide. Independent of the database rework.
2. After the specs-in-database ADR: the project record, apply for adopted repositories, **create remote**
   (`create_repository`, labels, protection, access), the `bootstrap` template.
3. After the roles ADR: `project_change`, setup through MCP and the UI, **create local** and `project publish`.
4. The Claude Code plugin.

The sandbox-by-default flip ships in 0.4.0; the registration record ships in 1.0.0, with the database rework.
Whether a GitHub app installation limited to selected repositories can take a new repository, and how organization
policies that forbid creation are reported, is checked during stage 2; what setup cannot do becomes a manual step
with a link.

Each stage adds its commands to the generated CLI reference (ADR 0072). Project-scoped egress hosts are usable once
the egress ADR is implemented; until then the plan lists the registries as manual additions to the installation
allowlist.

## Consequences

- (+) The standard pipeline works right after setup, with the safety features on, on GitHub and GitLab.
- (+) One deterministic core serves every way in: a shell, a chat without one, the UI, MCP. Setup is reproducible and
  testable (golden tests with sample repositories per preset).
- (+) Presets hold stack knowledge in one place; detection and greenfield cannot drift apart.
- (+) An agent never holds the setup credential. Through MCP and the UI it cannot apply anything itself; in a shell
  that is a documented rule only (decision 1).
- (−) Presets are a maintenance surface: toolchain versions, registries, images and CI templates age.
- (−) Creating repositories and changing protection are outward-facing actions with an extra credential; the manual
  steps differ per host and account type.
- (−) Sandbox by default breaks existing installations that relied on the old default.
- (−) Full setup waits for three other ADRs; only stage 1 can start now.

## Alternatives considered

- **An interactive CLI wizard as the primary interface.** Users already work through an agent that asks better
  questions. Deferred: a UI form on the same core.
- **Agent-only setup (a skill writes the YAML).** Not reproducible, bound to one vendor, and it would put tokens and
  security switches in the agent's hands.
- **An `apply_setup` MCP tool.** One agent call would create repositories with the setup credential behind it;
  decision requests keep a human on every step.
- **Presets as templates in the template library (ADR 0067).** Templates are loops with parameters; a preset is stack
  knowledge that fills the parameters of several templates.
- **Deleting projects.** It would remove the records that runs, memories and the audit refer to (#494, #486).
- **Detection only.** Fails for new repositories, where the stack is a design decision.

## Open questions

None. The questions of the draft were decided on 2026-12-14; the two GitHub checks are scheduled for stage 2
(Stages).
