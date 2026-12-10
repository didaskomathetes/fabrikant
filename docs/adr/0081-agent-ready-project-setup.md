# ADR 0081: Agent-ready project setup — create or adopt the target repository, stack presets, bootstrap loop

**Status:** Proposed (2026-12-10)
**Relates to:** ADR 0069 (distribution, `fabrikant init`), ADR 0067 (template library), ADR 0047 (spec sources,
templates), ADR 0076 (code host and issue host ports), ADR 0010 (dual identity), ADR 0051 (egress default-deny),
ADR 0054/0075 (sandbox), ADR 0064 (MCP server), ADR 0056 (deployment profile), ADR 0001 (dogfooding)

## Context

fabrikant ships the pieces of a complete software factory — the `develop` template (issue → PR → cross-model review
→ merge, ADR 0010), `review-pr`, sandbox, egress proxy, approval gates — but a new user does not get there on their
own:

- `fabrikant init` (ADR 0069) scaffolds a `hello` spec that runs `echo`. The step from there to a working
  `develop` loop means filling in required template parameters (`repo`, `prompt_file`, `lint_cmd`, `test_cmd`,
  `builder_model`, …), two identities, tokens, a sandbox image with the project's toolchain and an egress
  allowlist with its package registries.
- The recommended safety features (sandbox, egress, merge approval, API auth) are opt-in. A user who stops at
  "it runs" runs agents on the host.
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
    P -- "user confirms → init … --yes" --> X["apply"]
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
   - `fabrikant detect <path | owner/name> [--json]` reports what an existing repository is: languages, package
     managers, lint/test/build commands, default branch, code host, labels, existing CI, and the matching stack
     preset (decision 3) with the evidence (files) for each finding.
   - `fabrikant init` gains a target mode (the ADR 0069 scaffold stays, as the mode without a target):
     `fabrikant init --target <path | owner/name> [--create github|gitlab|local] --preset <name>
     --pipeline develop,review-pr [--set key=value …] [--json] [--yes]`.
     Without `--yes` it changes nothing and prints the **setup plan**: target and whether it is created, preset,
     the expanded commands, sandbox image, egress entries, pipelines and their parameters, the manual steps it
     cannot do (decision 2), and the security summary (decision 4). With `--yes` it applies exactly that plan.
   - `fabrikant validate --json` and `fabrikant doctor --json` report problems as a code, the field and a fix,
     so an agent can correct its input without guessing.
   - The same core backs the HTTP API and MCP tools (`detect_project`, `plan_setup`, `apply_setup`), so a Helm
     deployment is set up through the UI, the chat or an MCP client. `apply_setup` creates repositories and
     writes specs: it needs the admin role (ADR 0030), is never offered with `--read-only`, and needs an explicit
     opt-in flag like `--allow-spec-write` (ADR 0064).

2. **The target repository is adopted or created.**
   - **Adopt:** an existing local path or remote repository; `detect` runs first.
   - **Create remote:** a new `CodeHost` operation `create_repository(owner, name, *, visibility, default_branch,
     initialize)` (ADR 0076), implemented for GitHub and GitLab; a provider without it declares the gap. The
     repository is created **private and with an initial commit** — API commits (`commit_via: api`) cannot create
     a root commit. Afterwards setup configures what the pipelines need: the labels the templates use, protection
     of the default branch (no direct push; required checks are added after bootstrap, decision 5), and access for
     the builder and reviewer identities (ADR 0010). Whatever the host does not allow through the API (e.g. an
     invitation the invitee must accept, an app installation limited to selected repositories) is listed in the
     plan as a manual step with a link — never skipped silently.
   - **Create local:** `git init` in a directory on the fabrikant host (in a cluster deployment: the data volume;
     the Helm chart does not offer it by default). A local repository has no code host: loops that need a PR,
     review or merge (`develop`, `review-pr`) are not available, and `validate` names which templates need a host.
     Local loops commit to their run branch as everywhere else, never to the default branch.
     `fabrikant project publish <project> --create github|gitlab` later creates the remote, pushes and switches
     the project to the hosted pipelines.
   - **Credentials for creation** come from a setup credential the human provides (a connection, or the `gh` /
     `glab` login on the host). It is never the builder or reviewer identity — they do not need, and should not
     have, the right to create repositories — and it is never handed to an agent. Setup does not need it after
     apply.
   - **Spec location:** by default the spec goes to `FABRIKANT_DATA/projects` (works for every deployment, no
     chicken-and-egg with the repository); `--spec-in-repo` puts it into the bootstrap PR as
     `.fabrikant/fabrikant.yaml` (ADR 0047).

3. **Stack presets are the one source of stack knowledge.** ("Profile" is taken by the deployment profile,
   ADR 0056.) A preset is a bundled file `src/fabrikant/presets/<name>.preset.yaml`; the user directory
   `FABRIKANT_DATA/presets` overrides it, with the same resolution order as templates (ADR 0067). It declares:
   - **detection rules** (files and lockfiles, e.g. `pyproject.toml` + `uv.lock`),
   - **commands**: lint, test, autofix, build,
   - **toolchain**: the sandbox image or its build arguments,
   - **egress entries**: the package registries the toolchain needs (ADR 0051),
   - **skeleton**: the files the bootstrap loop creates (project file, test layout, CI workflow per code host,
     `AGENTS.md`),
   - **conventions**: text for the builder prompt and `AGENTS.md`.

   `detect` maps an existing repository to a preset; a new repository gets the preset the user chose. Both paths
   produce the same plan. A repository that matches no preset becomes `custom`: the fields come from `--set`,
   and `validate` reports the missing ones. The first presets: `python-uv`, `node-pnpm`, `go`, `php-composer`.

4. **Setup-created projects get secure defaults; turning one off is explicit and visible.** `init --target`
   writes the sandbox (`FABRIKANT_SANDBOX=1`), the egress proxy with the preset's allowlist, `human_gate` before
   merge and, for a non-loopback bind, authentication. Turning one off needs `--allow-insecure <feature>`, and
   every plan and apply output ends with a **security summary** (on / off / why) that the setup guide tells the
   agent to show the user. Allowlist entries beyond the preset are listed one by one. If Docker is missing, setup
   fails with the fix instead of falling back to the host. The engine defaults (e.g. `FABRIKANT_SANDBOX` off for
   `fabrikant init` without a target and existing installations) do not change.

5. **A `bootstrap` loop template builds the foundation of a new or bare repository.** It runs in the sandbox,
   writes the preset's skeleton (decision 3) and opens a PR; a human merges it (no automatic merge). The first PR
   proves the whole chain — sandbox, egress, identities, push, PR — before any feature work. After the merge,
   `doctor` reports a CI workflow that branch protection does not require yet, with the command that adds it.

6. **A vendor-neutral setup guide tells agents how to set fabrikant up.** `docs/setup-for-agents.md`, printed by
   `fabrikant setup-guide` and served at `/llms.txt`, is written for any agent. Its rules:
   - use `detect`, `init` and `validate`, never hand-written YAML when a shell is available; show the plan and
     apply only after the user confirmed it;
   - for a new repository ask the user for the stack; if the user leaves it open, propose a preset with the
     reason — the plan carries the choice, so the user confirms it with the rest;
   - never ask for or accept tokens: the user adds credentials themselves (`fabrikant connection add`, the UI);
   - show the security summary; never pass `--allow-insecure` without the user asking for it;
   - an agent without a shell (a chat) writes the spec for the user and has them run `fabrikant validate`.

   A Claude Code plugin with a setup skill may ship on top; it uses the same guide and the same commands.

### Stages

1. Presets, `detect`, `init --target` plan/apply for **adopted** repositories, secure defaults with the security
   summary, `validate`/`doctor --json`, the setup guide.
2. **Create remote:** `CodeHost.create_repository` (GitHub, GitLab), labels, protection, identity access, manual
   steps in the plan; the `bootstrap` template.
3. **Create local** and `project publish`; setup through the HTTP API, MCP and the UI (Helm deployments).
4. The Claude Code plugin.

## Consequences

- (+) The standard pipeline works right after setup, with the safety features on, on GitHub and GitLab.
- (+) One deterministic core serves every way in: an agent with a shell, a chat without one, the UI, MCP. Setup
  is reproducible and testable (golden tests with sample repositories per preset, like `tests/test_templates.py`).
- (+) Presets hold stack knowledge in one place; detection and greenfield cannot drift apart.
- (+) fabrikant can start a project from nothing, which the bootstrap loop turns into a dogfooding showcase.
- (−) Presets are a maintenance surface: toolchain versions, registries and CI templates age.
- (−) Creating repositories and changing protection are outward-facing actions with an extra credential; the
  manual steps differ per host and account type.
- (−) `init` gets a second mode; the scaffold without a target must stay simple.

## Alternatives considered

- **An interactive CLI wizard as the primary interface.** Users already work through an agent that asks better
  questions in plain language. Deferred: a UI form on the same core may follow.
- **Agent-only setup (a skill writes the YAML).** Not reproducible, bound to one vendor, and it would put tokens
  and security switches in the agent's hands. Rejected; agents drive the deterministic core instead.
- **Detection only.** Fails for new repositories, where the stack is a design decision. Presets cover both.

## Open questions

1. GitHub: can setup add a newly created repository to an app installation limited to selected repositories, or
   is that always a manual step? Can org policies forbid creation, and how is that reported?
2. Which presets ship in stage 1, and who maintains their sandbox images?
3. Should the spec live in the repository by default once the repository exists?
4. Does a decision request (ADR 0078) replace the chat confirmation when fabrikant's own chat runs the setup?
