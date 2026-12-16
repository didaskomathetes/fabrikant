# ADR 0093: Code-host tokens are minted per step, scoped to the run's repository and the step's permissions, and revoked when the step ends; agents get no write token

**Status:** Proposed (2026-12-16; part of the credentials design in #477, questions 3 and 5 for code-host tokens)
**Affects:** ADR 0010 (dual identity), ADR 0050 (agent env allowlist), ADR 0054 (sandbox; amendment 2026-12-02
`allow_agent_token`), ADR 0071 (agent results are data), ADR 0076 (code-host port), ADR 0078 (push identity),
ADR 0091 (observability). None of them is edited here; see "Follow-up amendments".

## Context

fabrikant acts on GitHub as GitHub App identities (ADR 0010: `dev`, `reviewer`, plus the on-demand `push_identity`
of ADR 0078). The everyday identities work like this today:

- **One shared token per role.** A periodic job (`scripts/gh-token-refresh.py`, run by the deployment's cron) mints an installation token for `dev` and `reviewer` every 30 minutes and writes it into
  the token file (`GITHUB_TOKEN`, `GITHUB_REVIEWER_TOKEN`). Every run and every step of the instance uses the
  same token until the next refresh.
- **Full scope.** The tokens are minted without `repositories` or `permissions`, so each one carries every
  permission the app was granted, on every repository of the installation.
- **Tokens in the sandbox.** An agent step with `github_identity` and `allow_agent_token: true` (ADR 0054,
  amendment 2026-12-02) gets the role token inside the sandbox; a `gh` wrapper re-reads a token file that the
  runtime keeps fresh (#534, #597).

Only the signed push already does better: `ghapp.mint_installation_token` mints a token for `push_identity` on
demand, scoped to one repository and the permissions the push needs, and keeps it in memory (ADR 0078).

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
regardless.

Scoping limits where and how long a token works, not what it can do inside its scope: GitHub permissions cannot
be narrowed to one branch, one pull request or one issue. A `contents: write` token can push to any branch of the
repository. Scoping therefore complements ADR 0071, it does not replace it.

## Decision

### 1. One token per step attempt, minted by the engine

The engine mints a code-host token at the start of every step attempt that needs one, through the code-host port
(ADR 0076; on GitHub `ghapp.mint_installation_token`), as the step's identity:

- **Repository:** only the run's repository (`repositories: [<name>]`). A step that works on a second
  repository (a stacked target, a relay task) names it explicitly; nothing defaults to "all repositories".
- **Permissions:** the permission set of the step (section 2). Nothing defaults to "everything the app has".
- **Held in memory**, passed to the step's process environment only, never written to the token file, the run
  record, the run log or a checkpoint. Its value is registered for redaction like every runtime secret.

A retry is a new attempt and gets a new token. Long steps refresh it before its expiry by minting again with the
same scope; the refresh replaces the token-file path of #534/#597 for minted identities.

### 2. Permissions are declared per step, explicitly

Each step type that talks to the code host declares the permissions it needs, as data in its step definition
(not derived from step names or from what the step happens to call):

| Step | Permissions |
|---|---|
| `git` with `push`, `pr` | `contents: write`, `pull_requests: write` |
| `pr_review` (posting) | `contents: read`, `pull_requests: write` |
| `pr_merge` | `contents: write`, `pull_requests: write` |
| `issue` (list) | `issues: read` |
| `issue` (create, edit, label, block, close) | `issues: write` |
| `shell` with `github_identity` (host) | `github_permissions:` in the spec — **required**, no default |
| `agent`, `shell` with `sandboxed: true` | see section 3 |

A spec may narrow a step's set (`github_permissions:` with a subset), never widen it beyond the table. Pushes that
change `.github/workflows/` need `workflows: write`, which no step gets by default; the push policy (ADR 0078)
already routes those paths through a decision request.

### 3. Agents and sandboxed steps get no write token

Code that runs in the sandbox — an agent, or a shell step with `sandboxed: true` — gets **no write permission**
on the code host. Its side effects go through the engine or a deterministic host step (ADR 0071): it returns
commits in its result bundle and data (a verdict, reply texts, issue drafts) that host steps validate and post.

It may get a **read-only** token (`contents: read`, `pull_requests: read`, `issues: read`), minted per step like
any other, when it needs live lookups the engine did not supply as context. `github_identity` on such a step then
means "read as this identity".

`allow_agent_token: true` with write access becomes a validation error (stage 2). Until then it keeps working,
with a per-step minted, scoped token instead of the shared role token, and `fabrikant validate` warns.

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

## Stages

1. **Host steps mint and revoke.** `git` push, `pr`, `pr_review`, `pr_merge`, `issue` and host `shell` steps get
   per-attempt tokens with the permission table; revocation at attempt end; events. The token file stays as the
   fallback for static tokens.
2. **No write tokens in the sandbox.** Read-only tokens for agent and sandboxed steps; `allow_agent_token` with
   write access becomes a validation error; the remaining agent-driven GitHub work (the `reply-pr` loop:
   replies, thread resolution, follow-up issues) moves to agent results plus host steps (`pr-status.py
   post-replies`, `resolve-thread`, `issue`). The k3d stack's `review-pr` and `reply-pr` loops are converted
   first: they are the only agent steps with `github_identity` today.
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
- The app's private keys become a runtime dependency of the server (they already are for `push_identity`). Where
  they are stored stays with #477 question 1.

## Follow-up amendments

- ADR 0054: the 2026-12-02 `allow_agent_token` amendment is replaced by section 3 (stage 2).
- ADR 0010: the everyday identities are minted per step; the identities themselves are unchanged.
- ADR 0071: `reply-pr` is the next loop to return data (stage 2).
- ADR 0076: the code-host port gains `mint_token(repository, permissions)` / `revoke_token(token)` and a declared
  capability for hosts that cannot mint.

## Open questions

1. **Read tokens for agents at all?** Pre-fetched context (`extra_context`, `pr-status.py reply-context`) may
   cover every lookup the bundled loops need; then agent steps get no token, and private repositories are read
   only through the engine.
2. **Transition length** for `allow_agent_token` with write access: warning in 0.4.x and error in 0.5.0, or error
   right away (the only users are the k3d dogfood loops)?
3. **Per step or per attempt** for steps that pause for approval: revoke at the pause and mint again on resume
   (this ADR), or keep the token across the pause?
4. **GitLab:** which token type gives the same scope and lifetime (project access tokens with an expiry, or the
   job-token model), and is revocation available to the same identity?
