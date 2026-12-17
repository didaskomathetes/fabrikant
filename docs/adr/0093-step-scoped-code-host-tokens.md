# ADR 0093: Code-host tokens are minted per step, scoped to the run's repository and the step's permissions, and revoked when the step ends; agents get no write token

**Status:** Proposed (2026-12-16, revised 2026-12-17 after review; part of the credentials design in #477, questions
3 and 5 for code-host tokens)
**Affects:** ADR 0010 (dual identity), ADR 0050 (agent env allowlist), ADR 0054 (sandbox; amendment 2026-12-02
`allow_agent_token`), ADR 0071 (agent results are data), ADR 0076 (code-host port), ADR 0078 (push identity,
protected paths), ADR 0091 (observability), ADR 0095 (gateway and run tokens, proposed in PR #629). None of them is
edited here; see "Follow-up amendments".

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
`ghapp.mint_installation_token` for `push_identity`, scoped to one repository (`repositories=[name]`) and
`PUSH_PERMISSIONS = {"contents": "write", "workflows": "write", "metadata": "read"}` (`hosting/github.py`), and
returns a `PushCredential` (identity, repository, token) that `push_commit` checks against the target repository.
Today it is called in exactly one place, the effect of an approved `git_push` decision request
(`decisions/git_push.py`), and the push policy only lets that identity push a patch that touches a `decide` path
(`pushpolicy.py`). Every token it mints carries `workflows: write`, whatever the protected path was. The everyday
`dev` identity is expected not to have the `workflows` permission at all (an app configuration, not checked by
code).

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

The engine mints a code-host credential at the start of every step attempt that needs one, through the code-host
port (ADR 0076; on GitHub `ghapp.mint_installation_token`), as the step's identity:

- **Repository:** only the run's repository (`repositories: [<name>]`). A step that works on a second
  repository (a stacked target, a relay task) names it explicitly; nothing defaults to "all repositories".
- **Permissions:** the permission set of the step (section 2). Nothing defaults to "everything the app has".
- **A credential object, held in memory.** The port returns a per-attempt credential object (identity,
  repository, permissions, token, expiry), the generalisation of today's `PushCredential`. How it reaches the
  step depends on where the step runs:
  - **Steps in the server process** (`git`, `pr`, `pr_review`, `pr_merge`, `issue`, and the other steps that
    build a provider): the provider is built with the attempt's credential instead of a role, and
    `GitHubProvider._token()` returns the credential's token instead of reading the role token file. `pr_review`
    gets two credentials (`dev` to read, `reviewer` to post). A provider refuses a credential for another
    repository, as `push_commit` does today.
  - **Host `shell` steps:** the token goes into the step's process environment (where `github_env(role)` puts the
    role token today).
  - **Sandboxed steps:** no credential by default (section 3).

  The token is never written to the token file, the run record, the run log or a checkpoint. Its value is
  registered for redaction like every runtime secret (`register_secret`, as `scoped_push_credential` does).

A retry is a new attempt and gets a new credential. Long steps refresh it before its expiry by minting again with
the same scope; in-process steps swap the token inside the credential object, host `shell` steps get it through a
token file the step's own wrapper reads (the mechanism of #534/#573, but per attempt and scoped).

### 2. Permissions are declared per step, explicitly

Each step type that talks to the code host declares the permissions it needs, as data in its step definition
(not derived from step names or from what the step happens to call). The table names GitHub permissions;
`metadata: read` is implied by every installation token.

| Step | Permissions |
|---|---|
| `git` with `push` | `contents: write` |
| `pr` (open, update) | `contents: read`, `pull_requests: write` |
| `pr_review` (`dev`, reading) | `contents: read`, `pull_requests: read` |
| `pr_review` (`reviewer`, posting) | `contents: read`, `pull_requests: write` |
| `pr_merge` | `contents: write`, `pull_requests: write`, `checks: read`, `statuses: read`; `administration: read` optional (see below) |
| `issue` (list) | `issues: read` |
| `issue` (create, edit, label, block, close) | `issues: write` |
| push of an approved `git_push` decision (ADR 0078) | `contents: write`; `workflows: write` only as in the proposal below |
| `shell` with `github_identity` (host) | `github_permissions:` in the spec — **required**, no default |
| `agent`, `shell` with `sandboxed: true` | none by default; see section 3 |

`pr_merge` reads the required checks of the head: the GraphQL `statusCheckRollup` of the PR's last commit (check
runs and commit statuses, hence `checks: read` and `statuses: read`), and the configured required contexts of the
base branch from its rulesets (branch rules API, readable with `metadata: read`) and from classic branch protection
(`GET /repos/{owner}/{repo}/branches/{branch}/protection`, which needs `administration: read`). The protection read
is best effort today (`_configured_required_checks`: a source the token cannot read contributes nothing). Without
`administration: read`, required checks configured only in classic branch protection are not seen as "required but
missing"; the step then falls back to the rollup and `mergeable_state`, and GitHub itself still refuses a merge
that protection forbids. A project that relies on classic protection adds `administration: read` to its
`pr_merge` steps (narrowing and widening rules below); the default leaves it out, because it also lets the token
read every protection setting of the repository.

The other steps that build a provider (`escalation`, `human_gate`, `notify` alert issues) get rows in the same
table when they are implemented in stage 1; their sets are listed by what they call, not guessed here.

A spec may narrow a step's set (`github_permissions:` with a subset), never widen it beyond the table, except for
the permissions the table marks as optional.

**`workflows: write` (proposal, needs the maintainer's decision).** Today the only minted token, the push
identity's, always carries `workflows: write` (`PUSH_PERMISSIONS`), also when the approved patch touches a
protected path that is not a workflow file; the everyday `dev` token has whatever the app was granted, which is
expected not to include `workflows`. Proposed: no step-minted token carries `workflows: write`. The push of an
approved `git_push` decision request (ADR 0078) gets `workflows: write` only when the approved patch changes a path
under `.github/workflows/`; otherwise it gets `contents: write` alone. `PUSH_PERMISSIONS` becomes two sets chosen
from the approved patch. This keeps the human approval of ADR 0078 as the only way a workflow file is pushed.

### 3. Agents and sandboxed steps get no code-host token by default

Code that runs in the sandbox — an agent, or a shell step with `sandboxed: true` — gets **no write permission**
on the code host. Its side effects go through the engine or a deterministic host step (ADR 0071): it returns
commits in its result bundle and data (a verdict, reply texts, issue drafts) that host steps validate and post.

**Proposed default: no token at all.** Reads go through the engine (pre-fetched context such as `extra_context` and
`pr-status.py reply-context`) or through the tool gateway of ADR 0095 (PR #629), which makes the call with a
credential the sandbox never sees and forwards only the result. This matches ADR 0095, which keeps every
credential out of the sandbox. Whether agents may still get a read-only token where neither covers a lookup is
Open question 1; this ADR does not decide it.

If a read-only token is allowed (Open question 1), it is `contents: read`, `pull_requests: read`, `issues: read`,
minted per attempt like any other, and `github_identity` on such a step means "read as this identity".

`allow_agent_token: true` with write access becomes a validation error (stage 2). Until then it keeps working,
with a per-attempt minted, scoped token instead of the shared role token, and `fabrikant validate` warns.

### 4. Revoked when the step attempt ends — every outcome

The engine revokes every token it minted for a step attempt (including refreshed ones) when the attempt ends:
success, failure, timeout, cancel, approval pause. On GitHub this is `DELETE /installation/token` called with the
token itself. The step's process and its sandbox are already gone or stopped at that point.

Revocation is **best effort**: if the server process dies, nobody revokes, and installation tokens cannot be
listed to sweep them later. The one-hour expiry is the hard bound. A failed revocation is logged and counted
(ADR 0091), never fails the step.

### 5. Audit without token values

Each mint and revocation is an event (ADR 0091) carrying run, step, attempt, identity, repository, the granted
permissions (as GitHub returned them), `expires_at`, the outcome of the revocation, and a short hash of the token
for correlation. The run record lists per step which identity and permissions it used.

### 6. Identities that cannot be minted

An identity configured as a static token (a PAT, or a code host without a minting API) cannot be scoped per step.
Such a token is used only by host steps, never handed to an agent or a sandboxed step (validation error), and
`fabrikant validate` notes that it is unscoped. The code-host port declares whether it can mint scoped tokens; a
host that cannot declares the gap (ADR 0076).

**GitLab in stage 1:** GitLab has one static token today (Context), so all of GitLab falls under this section:
static, host steps only, unscoped. Minting for GitLab is Open question 4.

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

ADR 0095 (proposed, PR #629) mints one **run token per agent session**, revokes it when the session ends and
stores only its hash. That token is a fabrikant capability for the memory gateway, worth nothing without the
gateway's own credential; it never reaches the code host. This ADR mints **code-host tokens per step attempt**,
because the unit that holds a code-host credential is the step (an in-process step or a host `shell` step), and an
attempt is what retries, pauses and ends. An agent step attempt can run several sessions (a restart after a
rejected result); none of them holds a code-host token under section 3.

If the gateway later serves code-host reads (Open question 1), the gateway holds the code-host credential, minted
per step attempt as here, and the session's run token of ADR 0095 selects it. The two lifetimes then nest: a
session's run token never outlives the attempt's code-host token.

## Stages

1. **Host steps mint and revoke.** `git` push, `pr`, `pr_review`, `pr_merge`, `issue` and the other in-process
   steps, and host `shell` steps, get per-attempt credentials with the permission table; revocation at attempt
   end; events. The token file stays as the fallback for static tokens. On GitLab nothing changes (section 6).
2. **No write tokens in the sandbox.** `allow_agent_token` with write access becomes a validation error; the
   remaining agent-driven GitHub work (the `reply-pr` loop: replies, thread resolution, follow-up issues) moves to
   agent results plus host steps (`pr-status.py post-replies`, `resolve-thread`, `issue`). No repository template
   sets `github_identity`; only the live k3d spec (`fabrikant-k8s`) does. Stage 2 breaks these of its steps:
   - agent steps with `github_identity` and `allow_agent_token: true`: `review-pr` and `review-pr-b` (`review`,
     reviewer), `reply-pr` (`reply`, dev);
   - sandboxed `shell` steps with `github_identity: dev` and `allow_agent_token: true`: `check-adr` in `develop`,
     `develop-sonnet` and `doc-sweeper` (`python3 scripts/check-adr-numbers.py fix && ... check`), which does not
     need a code-host token at all and only has to drop the two keys.
   Host `shell` steps with `github_identity` in the same spec (`posted` in `review-pr` / `review-pr-b`, `existing`
   and `create` in `sonar-main` and `refactor-sweep`) break already in stage 1 until they declare
   `github_permissions:`.
3. **Retire the shared role tokens.** The token-file refresh (`gh-token-refresh.py` and the deployment's cron)
   is removed for app identities; the token file only carries static tokens.

## Consequences

- A leaked token works on one repository, with the permissions of one step, until that step ends — not on every
  repository with every permission for up to an hour.
- A rejected agent result can always restart the session safely: an agent without a write token has no side
  effects to repeat. The restart guard of #598 is only needed for the transition period of section 3.
- One extra API call to mint and one to revoke per step attempt (plus one per refresh of a long step).
- Steps that relied on the app's full permissions fail with 403 until their permission set is declared. This is
  breaking for specs with host `shell` steps that set `github_identity` (they must add `github_permissions:`).
- `pr_merge` without `administration: read` no longer sees required checks configured only in classic branch
  protection as missing (section 2); GitHub still enforces them at merge.
- The app's private keys become a runtime dependency of the server (they already are for `push_identity`). Where
  they are stored stays with #477 question 1.
- GitLab gains nothing in stage 1; its single static token is confined to host steps.

## Follow-up amendments

- ADR 0054: the 2026-12-02 `allow_agent_token` amendment is replaced by section 3 (stage 2).
- ADR 0010: the everyday identities are minted per step; the identities themselves are unchanged.
- ADR 0071: `reply-pr` is the next loop to return data (stage 2).
- ADR 0076: the code-host port generalises `scoped_push_credential` / `PushCredential` into one minting operation
  for any identity and permission set (returning the per-attempt credential of section 1), plus `revoke`, and a
  declared capability for hosts that cannot mint. No parallel `mint_token` next to `scoped_push_credential`.
- ADR 0078: if the `workflows: write` proposal of section 2 is accepted, `PUSH_PERMISSIONS` is chosen from the
  approved patch.

## Open questions

1. **Should agents get a read-only code-host token at all?** The proposed default (section 3) is no token, with
   reads through the engine or the ADR 0095 gateway. Is there a lookup that neither pre-fetched context nor the
   gateway can serve, and if so, is a per-attempt read-only token in the sandbox acceptable for it, given the
   exfiltration path of section 7?
2. **Transition length** for `allow_agent_token` with write access: warning in 0.4.x and error in 0.5.0, or error
   right away (the only users are the k3d dogfood loops)?
3. **Per step or per attempt** for steps that pause for approval: revoke at the pause and mint again on resume
   (this ADR), or keep the token across the pause?
4. **GitLab:** which token type gives the same scope and lifetime, and who can mint and revoke it? Project access
   tokens are created with `POST /projects/:id/access_tokens`, which needs a personal access token (a project
   access token cannot create one) of a user who may manage the project's tokens (Maintainer or higher), and the
   new token cannot exceed that user's role. Their `expires_at` is a date (`YYYY-MM-DD`), so the shortest lifetime
   is about a day, not an hour; revocation at attempt end becomes the main bound, not a backstop. A token can
   revoke itself (`DELETE /personal_access_tokens/self`) or be revoked by id (`DELETE
   /projects/:id/access_tokens/:token_id`). The CI job-token model does not apply to steps outside GitLab CI.
