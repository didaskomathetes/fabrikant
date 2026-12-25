# ADR 0062: Hosting Provider — Port/Adapter for Code Hosting (GitHub, GitLab)

**Status:** Accepted (2026-11-21); proposed 2026-11-20, accepted on merge to main; amendment 2026-12-24
(separate GitLab tokens for builder and reviewer, #928)
**Affects:** ADR 0010 (dual identity/tokens), ADR 0011 (approval context), ADR 0027 (webhook
trigger), ADR 0031 (native issue dependencies), ADR 0057 (port/adapter pattern).

## Context

fabrikant has historically talked to code hosting **directly over the GitHub REST API**: steps and
triggers call `gitops._gh_api` / `_gh_token` / `_gh_diff` / `_gh_dependencies` with raw
`api.github.com` URLs (`pr`, `issue`, `pr_merge`, `human_gate`, `notify`, `scheduler`,
`retry_chains`, `apicommit`, `relay`). That is correct for GitHub, but:

1. **Before this ADR, no self-hosted GitLab.** A self-hosted GitLab (e.g. `gitlab.opencode.de`) could not be used
   as a host: every call site would have had to be rewritten by hand. This ADR changes that: gitlab.com and
   self-hosted instances are both supported.
2. **Provider-specific JSON in the core.** Steps read GitHub fields (`head.sha`, `mergeable`,
   `labels[].name`, …) straight from the API response. That is fragile and not portable.
3. **No shared contract.** There is no single place defining the operations steps/triggers need
   from a host.

The port/adapter pattern (ADR 0057, `RunLauncher`; analogous to `AgentBackend`) is established in
the codebase and is adopted here for the hosting substrate.

## Overview

The port is the union of the operations steps and triggers need; adapters are
structural (duck-typed) and do not have to inherit. Steps never see provider
JSON — only the normalized dataclasses, which keep the raw payload in `.raw`.

```mermaid
classDiagram
    class Provider {
        <<port>>
        issues: create / get / edit, labels, comments, list
        PRs and MRs: create / get / list, merge, update-branch, files, diff, review, compare
        native issue dependencies
        API commits (commit_via: api)
        webhook parsing
    }
    class GitHubProvider {
        thin wrapper around the existing gitops helpers
    }
    class GitLabProvider {
        GitLab REST API v4 (PRIVATE-TOKEN)
        version and capability registration
    }
    class Issue
    class PullRequest
    class Comment
    class FileChange
    class CompareResult
    class WebhookEvent
    class RepoRef

    Provider ..|> GitHubProvider
    Provider ..|> GitLabProvider
    Provider ..> Issue : returns
    Provider ..> PullRequest : returns
    Provider ..> Comment : returns
    Provider ..> FileChange : returns
    Provider ..> CompareResult : returns
    Provider ..> WebhookEvent : returns
    Provider ..> RepoRef : returns
```

## Decision

1. **Port `Provider` (`fabrikant/hosting/base.py`).** The core defines the contract as the union of
   the operations steps and triggers need: issues (create/get/edit, labels, comments, list),
   PRs/MRs (create/get/list, merge, update-branch, files, diff, review, compare), native issue
   dependencies, API commits (`commit_via: api`), and webhook parsing. Structural (duck-typed)
   like `AgentBackend`/`RunLauncher` — adapters do not have to inherit.
2. **Normalized dataclasses as the contract.** `Issue`, `PullRequest`, `Comment`, `FileChange`,
   `CompareResult`, `WebhookEvent`, `RepoRef`. A step never sees provider JSON, only these types.
   Each type keeps the raw provider payload in `.raw` for the rare field with no common name
   (e.g. `mergeable_state`).
3. **Adapters `GitHubProvider` / `GitLabProvider`.**
   - `GitHubProvider` is a thin wrapper around the existing `gitops` helpers — the GitHub path
     stays byte-for-byte the previous one (no behavioural regression).
   - `GitLabProvider` implements the contract over the GitLab REST API v4
     (`https://<host>/api/v4`, or the spec's `gitlab_base_url` for an instance on plain http or under a URL path;
     `PRIVATE-TOKEN`).
4. **Selection + credentials (`fabrikant/hosting/select.py`).** `get_provider(repo, spec, role)`
   picks the adapter: explicit `hosting:` spec field → repo-URL host (`github.com` → GitHub,
   otherwise GitLab) → `github:` field → default GitHub (backwards compatible). GitHub identity
   (dual identity, ADR 0010) via `role`; the GitLab token comes from `FABRIKANT_GITLAB_TOKEN` (env)
   or `~/.config/gitlab/token` (file, `FABRIKANT_GITLAB_TOKEN_FILE`).
5. **Spec binding per run.** The engine binds the active run spec via
   `hosting.spec_context(spec)` (a ContextVar) for the duration of a run — steps resolve the
   provider from it without the spec being threaded through every call (analogous to
   `gitops.project_github`).
6. **`commit_via: api` stays GitHub-only.** `apicommit.ApiPusher` rebuilds local commits as
   GitHub-signed commits via the Git Data API (Blobs → Tree → Commit → Ref); the signing is a
   GitHub property with no GitLab equivalent. `push_branch` now resolves the provider and raises
   `HostingNotSupported` for a non-GitHub host instead of silently assuming GitHub.
7. **Egress allowlist is deployment-scoped for GitLab.** The default-deny egress proxy
   (ADR 0051) ships `github.com` as a builtin. A self-hosted GitLab host is deployment-specific,
   so it is *not* a builtin: a deployment using GitLab adds its host to the egress allowlist
   (`FABRIKANT_EGRESS_ALLOWLIST` / `FABRIKANT_EGRESS_ALLOWLIST_FILE`; template
   `deploy/egress-allowlist.txt`), otherwise the proxy blocks agent access to it.

### Documented gaps (GitLab)

- `update_branch`: no GitLab equivalent → `HostingNotSupported` (merge the target into the source
  via git).
- `post_review`: `APPROVE` → the approve endpoint; `REQUEST_CHANGES` → a note (no distinct state).
- `merge_pr`: ignores `method` (squash/merge/rebase is a branch setting, not a merge parameter).
- Native issue dependencies: GitHub-only → `HostingNotSupported`.
- `edit_issue`: `state_reason`/`duplicate_issue_id` (GitHub close semantics) are ignored.
- `commit_via: api`: GitHub-only (see decision 6) → `HostingNotSupported`.

### Version & capability registration (GitLab)

`GitLabProvider` registers the host's version and capabilities once from `GET /version`
(`GitLabProvider.capabilities()` → `GitLabCapabilities`; the `version` property exposes the raw
string, e.g. `"19.5.8-ee"`). The version is parsed to a comparable tuple (`"19.5.8-ee"` →
`(19, 5, 8)`) and drives endpoint selection:

- **MR diffs.** The modern per-file endpoint (`GET .../merge_requests/:iid/versions` →
  `GET .../merge_request_diffs/:diff_id`) is used when the version supports it (GitLab ≥ 14).
  The diff is computed **asynchronously** after the MR is created, so the provider polls briefly
  (bounded, ~10 s) until it is collected. Restricted instances disable the modern endpoint
  (404/405) even on recent versions, so the provider falls back to the deprecated
  `GET .../merge_requests/:iid/changes` endpoint on 404/405.
- **Issue labels.** The `.../issues/:iid/labels` sub-endpoint is disabled on some instances; the
  provider uses the issue update's `add_labels` / `remove_labels` params (supported and
  idempotent) instead.

The `diff` field GitLab returns is the **hunk only** (no `diff --git` header), so a file's path is
read from `new_path` (exposed via `pr_files`), not from the diff text.

## Consequences

- (+) Self-hosted GitLab becomes usable as a host; `pr`, `issue`, `pr_merge` run over the same
  path on GitHub and GitLab.
- (+) Steps see only normalized types — switching providers touches no step code.
- (+) The GitHub path is unchanged (a wrapper over `gitops`); existing tests stay valid.
- (+) GitLab version/capability registration makes endpoint selection explicit and robust across
  versions and restricted instances (modern diffs endpoint with a deprecated fallback).
- (−) The port is the union of all operations — it grows as steps/triggers need more.
- (−) The GitLab gaps (`update_branch`, dependencies, `commit_via: api`) are real feature
  differences, not bugs; the affected features stay GitHub-only.
- (−) Migrating the remaining direct `gitops` calls (`human_gate`, `notify`, `scheduler`,
  `retry_chains`, `apicommit`, `relay`) onto the provider is incremental; until then both paths
  coexist.

## Amendment 2026-12-24: separate GitLab tokens for builder and reviewer

**Status:** Decided by the maintainer on 2026-12-24. It takes effect with the merge of #929.

**Context.** Decision 4 gives GitLab one token for every role. On GitHub the separate builder and reviewer identities
(ADR 0010) keep the builder from approving its own work. On GitLab both act as the same user. GitLab has no apps, but
project access tokens come close: each belongs to one project, has a role and scopes, and acts as its own bot user.

**Decision.**

1. **Two role tokens.** `FABRIKANT_GITLAB_BUILDER_TOKEN` serves the role `dev`, `FABRIKANT_GITLAB_REVIEWER_TOKEN` the
   role `reviewer`. The names contain `GITLAB`, because `GITHUB_REVIEWER_TOKEN` and `FABRIKANT_TOKEN` (the API token)
   exist next to them. Suggested rights:

   | Token | Role | Scopes |
   |---|---|---|
   | Builder | Developer | `api`, `read_repository`, `write_repository` |
   | Reviewer | Developer | `api`, `read_repository` (cannot push over Git) |

2. **Fallback.** A role without its own token uses `FABRIKANT_GITLAB_TOKEN`, then the token file, as before. Setups
   with one token don't change. If only one of the two role tokens is set, `fabrikant validate` warns, because the
   other role then acts with the general token.
3. **No further roles for now.** Tokens for a pusher or a read-only role are added together with the first code that
   uses them, not reserved in the configuration before.
4. **One place decides the host.** API calls, step identities and the helper scripts use the same function in
   `hosting/select.py`. A step's environment names the host that was chosen, also when it follows from the repository
   URL.
5. **What a step receives on a GitLab project:**

   | Step | GitLab token in its environment |
   |---|---|
   | in-process step (`pr`, `pr_review`, `pr_merge`, `issue`, `git`) | none; the provider uses the token of the role |
   | host `shell` step with `github_identity` | the token of that role, as `FABRIKANT_GITLAB_TOKEN` |
   | `agent` step, or `shell` with `sandboxed: true`, with `github_identity` and `allow_agent_token: true` (ADR 0054) | the token of that role, as `FABRIKANT_GITLAB_TOKEN` |
   | host `shell` step without an identity | never a role token; the general token as before |
   | `agent` or sandboxed step without an identity | none |

   Despite its name, `github_identity` selects the role on both hosts.
6. **No mixing of hosts.** A step of a GitLab project never receives a GitHub token, also not through the token
   delivery of the sandbox runtimes. The expiry check for GitHub tokens does not apply to it.
7. **Masking.** Every GitLab token is registered for masking before use, also one read from the token file.
8. **Merging.** `pr_merge` runs as the builder, which stays a Developer. For a protected target branch the project
   allows Developers to merge (GitLab's "Allowed to merge"); the docs describe this setting. The builder token does not
   get the role Maintainer, because a leaked token could then change the protected branch.
9. **The token in the sandbox is temporary.** The opt-in ends for GitLab at the same time as for GitHub, with stage 2 of
   ADR 0093 (proposed).

**Consequences.**

- Reviews and approvals on GitLab come from another user than the changes.
- The reviewer token can still write: GitLab has only the broad scope `api` for every write through the API, so it
  could also create issues, or change files through the API within its role. Only the Git push is blocked by scope.
- A sandboxed step with the opt-in can leak its token. It is static, so it stays valid until someone rotates it. The
  damage is limited to one project and the token's role.
- With the default protection only Maintainers may merge, so `pr_merge` with a separate builder token fails until the
  project's setting is changed.
