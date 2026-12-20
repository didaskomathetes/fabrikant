# ADR 0093: Code-host tokens are minted per step, scoped to the run's repository and the step's permissions, and revoked when the step ends; agents get no write token

**Status:** Proposed (2026-12-16, revised 2026-12-17 after review, revised 2026-12-20: host-agnostic credential
contract and GitLab mapping; part of the credentials design in #477, questions 3 and 5 for code-host tokens)
**Affects:** ADR 0010 (dual identity), ADR 0050 (agent env allowlist), ADR 0054 (sandbox; amendment 2026-12-02
`allow_agent_token`), ADR 0071 (agent results are data), ADR 0076 (code-host port), ADR 0078 (push identity,
protected paths), ADR 0091 (observability), ADR 0095 (gateway and run tokens; accepted 2026-12-17, server side
implemented in #629, amendment #632 pending). None of them is edited here; see "Follow-up amendments".

## Context

fabrikant acts on GitHub as GitHub App identities (ADR 0010: `dev`, `reviewer`, plus the on-demand `push_identity`
of ADR 0078). The everyday identities work like this today:

- **One shared token per role.** A periodic job (`scripts/gh-token-refresh.py`, run by the deployment's cron) mints
  an installation token for `dev` and `reviewer` every 30 minutes and writes it into the token file
  (`GITHUB_TOKEN`, `GITHUB_REVIEWER_TOKEN`). Every run and every step of the instance uses the same token until the
  next refresh.
- **Full scope.** The tokens are minted without a request body, so without `repositories` or `permissions`: each
  one carries every permission the app was granted, on every repository of the installation.
- **Steps in the server process read the token file per call.** `git` (push), `pr`, `pr_review`, `pr_merge`,
  `issue` (and `escalation`, `human_gate`, `notify` alert issues) build a `GitHubProvider(role)` through
  `get_provider`. The provider holds no credential: `GitHubProvider._token()` calls `gitops._gh_token(role)` on
  every request, which reads the role's token from the environment or the token file. No process environment is
  involved. `pr_review` builds two providers, `dev` for reading the diff and `reviewer` for posting.
- **Host `shell` steps** with `github_identity` get the role token in their process environment (`github_env(role)`
  in `steps/shell.py`).
- **Tokens in the sandbox.** An agent step or a sandboxed `shell` step with `github_identity` and
  `allow_agent_token: true` (ADR 0054, amendment 2026-12-02; validation in `specs.py`) gets the role token inside the
  sandbox. A `gh` wrapper first in `PATH` re-reads a role-only token file that the host keeps fresh in a read-only
  mount (`DOCKER_GH_DIR`, see the comment in `sandbox.py` citing #573), so runs longer than one hour outlive their
  installation token (#534, #573).

Only the signed push of ADR 0078 already mints on demand: `GitHubProvider.scoped_push_credential` calls
`ghapp.mint_installation_token` for `push_identity`, scoped to one repository (`repositories=[name]`) and to the
permissions returned by `push_permissions(workflows)` (`hosting/github.py`): `PUSH_PERMISSIONS = {"contents":
"write", "workflows": "write", "metadata": "read"}` when the patch changes a path under `.github/workflows/`,
`PUSH_PERMISSIONS_NO_WORKFLOWS = {"contents": "write", "metadata": "read"}` otherwise. It returns a
`PushCredential` (identity, repository, token) that `push_commit` checks against the target repository. Today it
is called in exactly one place, the effect of an approved `git_push` decision request (`decisions/git_push.py`),
which sets `push_permissions_context(workflows=push_needs_workflows(applied.changes))` (`hosting/base.py`); the
push policy only lets that identity push a patch that touches a `decide` path (`pushpolicy.py`). The everyday `dev`
identity is expected not to have the `workflows` permission at all (an app configuration, not checked by code).

**GitLab** has no minting today: one static token (`FABRIKANT_GITLAB_TOKEN`, or the file named by
`FABRIKANT_GITLAB_TOKEN_FILE`, default `~/.config/gitlab/token`) serves every role; the dual identity collapses to
one token (`hosting/gitlab.py`, `pr_review`).

What goes wrong with the shared token:

- **Blast radius in space.** A token leaked by one step (a prompt-injected agent, a test that prints the env, a
  log line that escaped redaction) can write to every repository of the installation, with every permission of
  the app.
- **Blast radius in time.** It stays valid for up to an hour after the step that leaked it ended, and the same
  value is in use by every other run.
- **Side effects twice.** An agent that holds a write token acts on GitHub itself. When its result is rejected
  and the session restarts, it posts and pushes again (#595, #598). ADR 0071 already decided that agents
  return data and the engine performs side effects; the token in the sandbox is what still lets them bypass it.

GitHub supports what is needed: `POST /app/installations/{id}/access_tokens` accepts `repositories` (or
`repository_ids`) and `permissions` (a subset of what the installation was granted), and
`DELETE /installation/token` revokes the token it is called with. Installation tokens expire after one hour
regardless and cannot be listed.

Scoping limits where and how long a token works, not what it can do inside its scope: GitHub permissions cannot
be narrowed to one branch, one pull request or one issue. A `contents: write` token can push to any branch of the
repository. Scoping therefore complements ADR 0071 and the push policy of ADR 0078, it does not replace them.

## Decision

### 1. One credential per step attempt, minted by the engine

The engine provides a code-host credential for every step attempt that needs one, according to the provider's
declared credential policy (section 6): a fresh credential per attempt under `per_attempt_mint`, a run- or
project-scoped credential reused across that run's attempts under `per_run_or_project_mint`, and a static token
under `static`. Under `per_attempt_mint` on GitHub the engine mints at the start of every step attempt through the
code-host port (ADR 0076; `ghapp.mint_installation_token`), as the step's identity:

- **Repository:** only the run's repository (`repositories: [<name>]`). A step that works on a second
  repository (a stacked target, a relay task) names it explicitly; nothing defaults to "all repositories".
- **Capabilities:** the capability set of the step (section 2), mapped by the provider onto its native
  permissions. Nothing defaults to "everything the app has".
- **A credential object, held in memory.** The port returns a `StepCredential` (identity, repository, granted
  capabilities in the host's vocabulary, token, `expires_at`, revoker handle; section 6), the generalisation of
  today's `PushCredential`. How it reaches the step depends on where the step runs:
  - **Steps in the server process** (`git`, `pr`, `pr_review`, `pr_merge`, `issue`, and the other steps that
    build a provider): the provider is bound to the attempt's credential through a new `Provider` method
    `with_credential(credential) -> Provider` (a credential-bound view), and `GitHubProvider._token()` returns
    the credential's token instead of reading the role token file. This is explicitly not a `ProviderFactory`
    signature change: the registry factory `(repo, spec, role) -> Provider` (`hosting/registry.py`) and the
    `fabrikant.hosting_provider` entry-point contract stay untouched for every registered provider, including
    both built-ins. `CompatProvider` forwards `with_credential` to the wrapped adapter. `pr_review` gets two
    credentials (`dev` to read, `reviewer` to post). A provider refuses a credential for another repository, as
    `push_commit` does today.
  - **Host `shell` steps:** the token goes into the step's process environment (where `github_env(role)` puts the
    role token today).
  - **Sandboxed steps:** no credential by default (section 3).

  The token is never written to the token file, the run record, the run log or a checkpoint. Its value is
  registered for redaction like every runtime secret (`register_secret`, as `scoped_push_credential` does).

Under `per_attempt_mint`, a retry is a new attempt and gets a new credential. Long steps refresh it before its
expiry by minting again with the same scope; in-process steps swap the token inside the credential object, host
`shell` steps get it through a token file the step's own wrapper reads (the mechanism of #534/#573, but per
attempt and scoped).

### 2. Capabilities are declared per step, explicitly

Each step type that talks to the code host declares the capabilities it needs, as data in its step definition
(not derived from step names or from what the step happens to call), in one host-agnostic vocabulary. Each
provider maps that vocabulary onto its native permission model and declares the entries it cannot honor:

- `repo.read`, `repo.write`: read or write repository contents (branches, commits, files);
- `pr.read`, `pr.write`: read or write pull or merge requests;
- `checks.read`, `statuses.read`: read check runs and commit statuses;
- `issues.read`, `issues.write`: read or write issues;
- `workflows.write`: write CI workflow files.

The first table recasts the step sets in that vocabulary, with the GitHub mapping as the example; `metadata: read`
is implied by every GitHub installation token. The second table gives the parallel GitLab mapping for a project
access token: scope set and minimum member role for the bot user (grounding below).

| Step | Capabilities | GitHub mapping |
|---|---|---|
| `git` with `push` | `repo.write` | `contents: write` |
| `pr` (open, edit) | `repo.read`, `pr.write` | `contents: read`, `pull_requests: write` |
| `pr` (reused PR, update-branch) | `repo.write`, `pr.write` | `contents: write` on the head repository, `pull_requests: write` |
| `pr_review` (`dev`, reading) | `repo.read`, `pr.read` | `contents: read`, `pull_requests: read` |
| `pr_review` (`reviewer`, posting) | `repo.read`, `pr.write` | `contents: read`, `pull_requests: write` |
| `pr_merge` | `repo.write`, `pr.write`, `checks.read`, `statuses.read`, plus the provider's optional `administration: read` on GitHub (see below) | `contents: write`, `pull_requests: write`, `checks: read`, `statuses: read`; `administration: read` optional |
| `issue` (list) | `issues.read` | `issues: read` |
| `issue` (create, edit, label, block, close) | `issues.write` | `issues: write` |
| push of an approved `git_push` decision (ADR 0078) | `repo.write`; `workflows.write` only when the approved patch changes `.github/workflows/` | `contents: write`; `workflows: write` only then (implemented, see below) |
| `shell` with `github_identity` (host) | `host_permissions:` in the spec — **required**, no default | mapped by the provider |
| `agent`, `shell` with `sandboxed: true` | none by default; see section 3 | none |

| Step | GitLab mapping (project access token scopes @ minimum role) | Notes and flags |
|---|---|---|
| `git` with `push` | `write_repository` + `api` @ Developer (Maintainer if the bound branch is protected) | Two scopes instead of GitHub's one `contents: write`. |
| `pr` (open, edit) | `read_api` + `api` + `read_repository` @ Developer | Degraded narrowing: `api` is all-or-nothing. |
| `pr` (reused PR, update-branch) | `write_repository` + `api` @ Developer | Adapter gap: `update_branch` is `HostingNotSupported` on GitLab (no API equivalent), so the step fails on GitLab regardless of token. |
| `pr_review` (`dev`, reading) | `read_api` + `read_repository` @ Reporter | The one step a read-only token could fully serve. |
| `pr_review` (`reviewer`, posting) | `read_api` + `api` + `read_repository` @ Reporter/Developer | GitLab reviews are notes; approval is `POST .../approve`. |
| `pr_merge` | `write_repository` + `api` @ Maintainer (merge to protected default branch) | `checks.read`/`statuses.read` unhonored: no adapter implementation (`required_checks` is `HostingNotSupported`), so merge gating falls back to GitLab's own `detailed_merge_status`. No GitLab analogue of `administration: read`. |
| `issue` (list) | `read_api` @ Guest/Reporter | — |
| `issue` (create, edit, label, block, close) | `api` @ Reporter+ | "block" (issue dependencies) is `HostingNotSupported` on GitLab. |
| push of an approved `git_push` decision (ADR 0078) | `write_repository` + `api` @ Developer | `workflows.write` degrades to `repo.write` (no distinct GitLab scope; CI config is a repo file) — the ADR 0078 protection must become a patch-path policy for `.gitlab-ci.yml`, not a token permission. |
| `shell` with `github_identity` (host) | Mapped by the provider: GitLab accepts the same scope names (`api`, `read_api`, `read_repository`, `write_repository`) | There is no per-resource vocabulary to map onto. |
| `agent`, `shell` with `sandboxed: true` | None by default — unchanged | Sections 3 and 6's static-token rule already confines GitLab's single token to host steps. |

**GitLab capability grounding.** Two verified GitLab scope facts shape every row:

- `write_repository` — "Uses Git-over-HTTP. Does not support API authentication." Therefore `pr.write` and every
  API mutation map to `api`, never to `write_repository`.
- `api` — "Grants complete read and write access to the API", but for group and project access tokens it does
  **not** include Git-over-HTTP (GitLab `access_token_scopes` footnote 1: only personal access tokens get the
  Git-over-HTTP clause). A project token doing `git push` therefore needs `write_repository` in addition to `api`;
  a working fabrikant project token is `api` + `read_repository`/`write_repository`.
- There is no per-resource scope and no installation-permission subset: the finest distinction GitLab offers is
  `read_api` (GET only), `api` (everything), and `read_repository` + `write_repository` (git transport), with the
  creator's role capping what the token may do (`user/permissions`). Permission narrowing per step is therefore
  impossible on GitLab; the declared capability set can only be recorded for audit, not granted.

GitLab docs: `access_token_scopes`, `project_access_tokens`, `rest/authentication`, `user/permissions`.

`pr` calls `provider.update_branch` (`steps/pr.py`) on the reused-PR path; GitHub requires write access to the head
repository's contents for that call (a GitHub App "must also have permissions to write the contents of the head
repository"), so the open/edit mapping (`contents: read`) would 403 there. The update-branch path therefore
declares `repo.write` (`contents: write` on the head repository) and `pr.write`.

`pr_merge` reads the required checks of the head: the GraphQL `statusCheckRollup` of the PR's last commit (check
runs and commit statuses, hence `checks.read` and `statuses.read`; GitHub `checks: read`, `statuses: read`), and
the configured required contexts of the base branch from its rulesets (branch rules API, readable with
`metadata: read`) and from classic branch protection (`GET /repos/{owner}/{repo}/branches/{branch}/protection`,
which needs `administration: read`, a GitHub-only optional entry outside the vocabulary). The protection read is
best effort today (`_configured_required_checks`: a source the token cannot read contributes nothing). Without
`administration: read`, required checks configured only in classic branch protection are not seen as "required but
missing"; the step then falls back to the rollup and `mergeable_state`, and GitHub itself still refuses a merge
that protection forbids. A project that relies on classic protection adds `administration: read` to its
`pr_merge` steps (narrowing and widening rules below); the default leaves it out, because it also lets the token
read every protection setting of the repository.

The other steps that build a provider (`escalation`, `human_gate`, `notify` alert issues) get rows in the same
table when they are implemented in stage 1; their sets are listed by what they call, not guessed here.

A spec may narrow a step's set (`host_permissions:` with a subset), never widen it beyond the table, except for
the permissions the table marks as optional. `host_permissions:` is the canonical, host-agnostic key;
`github_permissions:` is kept as the GitHub-only spelling of the same narrowing (including the provider-specific
`administration: read`). Whether to keep both spellings or migrate specs to `host_permissions:` alone is a
vetoable spec-key decision for the maintainer: keeping `github_permissions:` avoids breaking existing GitHub
specs, while a single key is cleaner long term.

A host that cannot honor a capability a step requires fails when the spec is loaded, or when the step starts
before it changes anything if the spec does not name its host (ADR 0076 decision 3); one it can only approximate
degrades with a note recorded in validation and the run's audit.

**`workflows.write` (implemented on GitHub).** No step-minted token carries `workflows: write` except the push of
an approved `git_push` decision request (ADR 0078) whose patch changes a path under `.github/workflows/`:
`push_permissions(workflows)` selects `PUSH_PERMISSIONS` or `PUSH_PERMISSIONS_NO_WORKFLOWS`, and the decision
effect sets the flag from `push_needs_workflows(applied.changes)` (`decisions/git_push.py`). The everyday `dev`
identity is expected not to have the `workflows` permission at all (an app configuration, not checked by code).
This keeps the human approval of ADR 0078 as the only way a workflow file is pushed.

**GitLab degradation verdicts.** Applying the rule above:

- `checks.read`, `statuses.read`: GitLab has the API surface (pipelines, commit statuses) but `gitlab.py` implements
  none (`required_checks` → `HostingNotSupported`). A step requiring them therefore fails at load on GitLab unless
  and until the adapter implements a pipelines-based read; today's `pr_merge` runs without them (best effort,
  recorded note) and gates on GitLab's own `detailed_merge_status`.
- `workflows.write`: GitLab has no distinct scope; it degrades to `repo.write` with a recorded note. The ADR 0078
  "only a human approves a workflow push" guarantee must then be re-expressed as a protected-path policy for
  `.gitlab-ci.yml`, since the token cannot be narrowed away from CI files.

### 3. Agents and sandboxed steps get no code-host token by default

Code that runs in the sandbox — an agent, or a shell step with `sandboxed: true` — gets **no write permission**
on the code host. Its side effects go through the engine or a deterministic host step (ADR 0071): it returns
commits in its result bundle and data (a verdict, reply texts, issue drafts) that host steps validate and post.

**Proposed default: no token at all.** Reads go through the engine (pre-fetched context such as `extra_context` and
`pr-status.py reply-context`) or through the tool gateway of ADR 0095 (PR #629), which makes the call with a
credential the sandbox never sees and forwards only the result. This matches ADR 0095, which keeps every
credential out of the sandbox. Whether agents may still get a read-only token where neither covers a lookup is
Open question 1; this ADR does not decide it.

If a read-only token is allowed (Open question 1), it is `repo.read`, `pr.read`, `issues.read` (`contents: read`,
`pull_requests: read`, `issues: read` on GitHub), minted according to the provider's credential policy like any
other, and `github_identity` on such a step means "read as this identity".

`allow_agent_token: true` with write access becomes a validation error (stage 2). Until then it keeps working,
with a per-attempt minted, scoped token instead of the shared role token, and `fabrikant validate` warns.

### 4. Revocation follows the provider's declared credential policy

The engine revokes a credential when the lifetime its provider's declared policy gives it ends, for every outcome:

- **`per_attempt_mint`** (GitHub): every token minted for a step attempt (including refreshed ones) is revoked
  when the attempt ends: success, failure, timeout, cancel, approval pause. On GitHub this is
  `DELETE /installation/token` called with the token itself. The step's process and its sandbox are already gone
  or stopped at that point.
- **`per_run_or_project_mint`** (GitLab once implemented): the run- or project-scoped credential is revoked when
  the run ends (or at the project rotation), not at each attempt end; a step attempt ending makes no revocation
  call because the token is shared across that run's attempts.
- **`static`**: nothing is minted or revoked; the pre-existing token follows its own lifecycle.

Revocation is **best effort** under both minting policies: if the server process dies, nobody revokes, and on
GitHub installation tokens cannot be listed to sweep them later. The one-hour expiry is GitHub's hard bound. A
failed revocation is logged and counted (ADR 0091), never fails the step.

### 5. Audit without token values

Each mint and revocation is an event (ADR 0091) carrying run, step, attempt, identity, repository, the step's
credential policy, the requested capabilities (the step's vocabulary set), the granted capabilities as the host
reports them in its own vocabulary (on GitHub, the installation permissions the API returned), `expires_at`, the
outcome of the revocation, and a short hash of the token for correlation. The run record lists per step which
identity, credential policy and capabilities it used.

### 6. The credential contract: a declared policy and a minting capability

Every provider declares a `credential_policy` in the closed set {`per_attempt_mint`, `per_run_or_project_mint`,
`static`}, and the engine chooses the credential lifetime and revocation point from it:

- `per_attempt_mint` — GitHub: installation tokens with ~1 h expiry and per-token revocation; one credential per
  step attempt, revoked when the attempt ends.
- `per_run_or_project_mint` — GitLab once implemented: project access tokens are date-granular, so per-attempt
  minting would create token sprawl; one token per run or project, revoked at run end (or rotation).
- `static` — every other provider: the fallback of this section, a pre-existing token, host steps only, unscoped.

Minting is a separate optional interface, `StepCredentialMinter`, probed with `isinstance` (mirroring the
`SignedPush` pattern in `base.py`, probed in `select.py` and required by `pushpolicy.py`). It has two operations:
`mint(repo, identity, requested_capabilities) -> StepCredential` and `revoke(credential)`, the latter with the
best-effort semantics of section 4. `StepCredential` generalises `PushCredential`: identity, repo, granted
capabilities in the host's own vocabulary, token, `expires_at`, and a revoker handle the provider needs to revoke
it. `revoke(credential)` is part of the same interface, so a provider that can mint also owns revocation.

**Degradation rule.** A provider that cannot honor the capabilities a step requires or cannot mint (no
`StepCredentialMinter`) falls back to a static token for host steps only: the sandbox gets nothing, and
`fabrikant validate` warns that the token is unscoped. A provider's declared `credential_policy` is `static`
whenever it cannot mint.

**Wrapped legacy adapters.** `CompatProvider` delegates unknown attributes to its adapter via `__getattr__`, so it
must not expose `StepCredentialMinter` accidentally: the capability check is nominal (`isinstance`),
`CompatProvider` does not implement the interface, and wrapped legacy adapters therefore always degrade to
"cannot mint" (their static token, host steps only). `CompatProvider` still forwards `with_credential` (section 1)
to the wrapped adapter.

An identity configured as a static token (a PAT) cannot be scoped per step. Such a token is used only by host
steps, never handed to an agent or a sandboxed step (validation error), and `fabrikant validate` notes that it is
unscoped.

**GitLab in stage 1:** GitLab has one static token today (Context), so all of GitLab falls under the `static`
policy: host steps only, unscoped. Minting for GitLab is Open question 4.

### 7. Threat model: what scoping does not cover

- **The host push step is the write path.** An agent without a token still changes the repository through the
  host push step, and a `contents: write` token can push to any branch. So the push step (in the server process)
  pins the target ref: it pushes only to the run's bound branch (`pushtarget`) and never to a protected branch,
  and the protected-path gate of ADR 0078 (`.github/workflows/` and other `decide` / `block` paths) stays in front
  of it. Today that policy is cooperative for subprocesses (`pushpolicy.py`: "not an enforcement boundary against
  a step that holds a write-capable token"); once no sandboxed step holds a write token, the in-process check is
  the boundary.
- **Reads are an exfiltration path.** A read token plus egress to the code host lets a prompt-injected agent read
  private issues and pull requests of the repository and send them out through any channel it can reach. This is
  why section 3 proposes no token by default and reads through the engine or the ADR 0095 gateway.
- **Host `shell` steps that run repository code.** A host `shell` step with `github_identity` that runs code from
  the repository under test (`uv run python scripts/...`, a build tool, a test runner) is as exposed as an agent:
  that code reads the token from its environment. The spec-directory preference of `steps/shell.py` (a referenced
  script resolves to the trusted spec-directory copy, not the worktree's, when a token is present) covers named
  helper scripts only. `fabrikant validate` warns at least when such a step's command can run worktree code.
- **A leaked token is not bound to a place.** It works from anywhere until it is revoked or expires; GitHub
  installation tokens are not bound to an IP address or a network.

## Relation to ADR 0095

ADR 0095 (accepted 2026-12-17; server side implemented in #629, amendment #632 pending) mints one **run token per
agent session**, revokes it when the session ends and stores only its hash. That token is a fabrikant capability
for the memory gateway, worth nothing without the gateway's own credential; it never reaches the code host. This
ADR mints **code-host tokens per step attempt under `per_attempt_mint`** (section 6), because the unit that holds
a code-host credential is the step (an in-process step or a host `shell` step), and an attempt is what retries,
pauses and ends; under `per_run_or_project_mint` the code-host credential spans the run instead. An agent step
attempt can run several sessions (a restart after a rejected result); none of them holds a code-host token under
section 3.

If the gateway later serves code-host reads (Open question 1), the gateway holds the code-host credential, minted
per the provider's declared credential policy (section 6) — per step attempt on GitHub, per run or project where
that policy applies — and the session's run token of ADR 0095 selects it. The two lifetimes then nest according to
that policy: the gateway credential's lifetime bounds the session's run token, and under `per_attempt_mint` a
session's run token never outlives the attempt's code-host token.

## Stages

1. **Host steps mint and revoke.** `git` push, `pr`, `pr_review`, `pr_merge`, `issue` and the other in-process
   steps, and host `shell` steps, get credentials per their provider's declared policy (per attempt on GitHub)
   with the capability table; revocation at the policy's end; events. The token file stays as the fallback for
   static tokens. On GitLab nothing changes (section 6).
2. **No write tokens in the sandbox.** `allow_agent_token` with write access becomes a validation error; the
   remaining agent-driven GitHub work (the `reply-pr` loop: replies, thread resolution, follow-up issues) moves to
   agent results plus host steps (`pr-status.py post-replies`, `resolve-thread`, `issue`). No shipped loop template
   (`src/fabrikant/templates/`) sets `github_identity` or `allow_agent_token`, so the breakage is in project specs
   that added them. Stage 2 breaks, in any spec:
   - agent steps with `github_identity` and `allow_agent_token: true`, for example a PR review or PR reply agent
     step that posts or pushes itself; they move to results plus host steps;
   - sandboxed `shell` steps with `github_identity` and `allow_agent_token: true`; one that does not talk to the
     code host only has to drop the two keys.
   Host `shell` steps with `github_identity` break already in stage 1 until they declare `host_permissions:`
   (`github_permissions:` is the GitHub-only spelling).
3. **Retire the shared role tokens.** The token-file refresh (`gh-token-refresh.py` and the deployment's cron)
   is removed for app identities; the token file only carries static tokens.

## Consequences

- A leaked token works on one repository, with the permissions of one step, until that step ends — not on every
  repository with every permission for up to an hour.
- (+) A host-agnostic credential contract: steps declare capabilities from one vocabulary, providers map them and
  declare a `credential_policy`, `StepCredentialMinter` is an optional capability probed with `isinstance`, and
  `Provider.with_credential` binds in-process steps without changing `ProviderFactory` or the entry-point
  contract.
- (−) Coarse-scope hosts lose the blast-radius-in-permission reduction: a GitLab project access token is
  project-scoped, so the space reduction still holds, but its scopes are `api` + repository scopes, not separable
  by repository/PR/issue. Permission reduction per step is impossible; the declared capability set can only be
  recorded for audit. Because `api` excludes Git-over-HTTP for project tokens and `write_repository` excludes API
  calls, the minimum working project token is `api` + `read_repository` + `write_repository`.
- (−) GitLab minting adds a Maintainer+ user PAT as a crown jewel: it is a stored secret more powerful than
  anything it mints, so it falls under section 1's never-write-to-file/log/checkpoint discipline and needs its own
  rotation and revocation story (Open question 4).
- A rejected agent result can always restart the session safely: an agent without a write token has no side
  effects to repeat. The restart guard of #598 is only needed for the transition period of section 3.
- Mint and revocation cost is policy-aware: `per_attempt_mint` adds one API call to mint and one to revoke per
  step attempt (plus one per refresh of a long step); `per_run_or_project_mint` mints once per run (or project
  rotation) and revokes once at run end; `static` adds none.
- Steps that relied on the app's full permissions fail with 403 until their capability set is declared. This is
  breaking for specs with host `shell` steps that set `github_identity` (they must add `host_permissions:`;
  `github_permissions:` remains the GitHub-only spelling).
- `pr_merge` without `administration: read` no longer sees required checks configured only in classic branch
  protection as missing (section 2); GitHub still enforces them at merge.
- The app's private keys become a runtime dependency of the server (they already are for `push_identity`). Where
  they are stored stays with #477 question 1.
- GitLab gains nothing in stage 1; its single static token is confined to host steps.

## Follow-up amendments

- ADR 0054: the 2026-12-02 `allow_agent_token` amendment is replaced by section 3 (stage 2).
- ADR 0010: the everyday identities are minted per step; the identities themselves are unchanged.
- ADR 0071: `reply-pr` is the next loop to return data (stage 2).
- ADR 0076: add `StepCredentialMinter` as an optional capability interface next to `SignedPush` (probed with
  `isinstance`; `CompatProvider` degrades wrapped adapters to "cannot mint"), add the `credential_policy`
  declaration (`per_attempt_mint`, `per_run_or_project_mint`, `static`), the host-agnostic capability vocabulary
  of section 2, `StepCredential`, and `Provider.with_credential(credential) -> Provider` (`CompatProvider` forwards
  it). `ProviderFactory` and the `fabrikant.hosting_provider` entry-point contract stay unchanged; the signed-push
  path (`scoped_push_credential` / `PushCredential`) stays unchanged, with no parallel `mint_token` next to it.
- ADR 0078: no change needed — implemented: `push_permissions(workflows)` chooses `PUSH_PERMISSIONS` or
  `PUSH_PERMISSIONS_NO_WORKFLOWS` from `push_needs_workflows(applied.changes)` in the `git_push` decision effect.

## Open questions

1. **Should agents get a read-only code-host token at all?** The proposed default (section 3) is no token, with
   reads through the engine or the ADR 0095 gateway. Is there a lookup that neither pre-fetched context nor the
   gateway can serve, and if so, is a per-attempt read-only token in the sandbox acceptable for it, given the
   exfiltration path of section 7?
2. **Transition length** for `allow_agent_token` with write access: warning in 0.4.x and error in 0.5.0, or error
   right away (no shipped template uses it)?
3. **Per step or per attempt** for steps that pause for approval: revoke at the pause and mint again on resume
   (this ADR), or keep the token across the pause?
4. **GitLab:** which token type gives the same scope and lifetime, and who can mint and revoke it? Project access
   tokens are created with `POST /projects/:id/access_tokens`, which needs a personal access token (a project
   access token cannot create one) of a user who may manage the project's tokens (Maintainer or higher), and the
   new token cannot exceed that user's role. Their `expires_at` is a date (`YYYY-MM-DD`), so the shortest lifetime
   is about a day, not an hour. Because expiry is date-granular, per-attempt minting is wrong for GitLab (up to N
   live tokens per run): the policy is `per_run_or_project_mint`, one token per run or project with revocation at
   run end as the main bound (section 6). The minting PAT is a pre-existing Maintainer+ user PAT — a stored
   secret more powerful than anything it mints — so it becomes a crown jewel under section 1's
   never-write-to-file/log/checkpoint discipline; where it lives and how it is rotated and revoked is a separate
   rotation/revocation question. Project access tokens are project-scoped, so the blast-radius-in-space reduction
   holds, but their scope is coarse (project tokens are `api` + repository scopes, not separable by
   repository/PR/issue), so blast-radius-in-permission degrades to all-or-nothing (a recorded consequence). A token
   can revoke itself
   (`DELETE /personal_access_tokens/self`) or be revoked by id (`DELETE /projects/:id/access_tokens/:token_id`).
   GitLab CI job tokens are correctly excluded: they exist only inside a GitLab CI job, are short-lived and bound
   to that pipeline/project, and cannot be minted or used by fabrikant's host steps outside GitLab CI.
