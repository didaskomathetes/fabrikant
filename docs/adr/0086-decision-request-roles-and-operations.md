# ADR 0086: Decision requests declare role, quorum and sources per operation (amends ADR 0078)

**Status:** Accepted (2026-12-15; merge of #538; the open questions below are still undecided); amended 2026-12-25 by ADR 0078:
scoped API tokens may decide some operations
**Relates to:** issue #483; ADR 0030 (roles), ADR 0078 (decision requests), ADR 0079 (project memory); issues #341,
#343, #394, #478 (specs as versions), #484 (egress), #486, #494, #516
**Would amend (on acceptance):** ADR 0078 decisions 2, 5 and 7

## Context

ADR 0078 decision 5 lets any human with the `operator` role decide any request, and the code does exactly that.
Decision 7 keeps policy (which sources may create which kind, `self_approval`) in the server configuration; it is not
implemented (#343). Some changes need more than an operator: a spec with host steps, a wider egress allowlist,
creating or archiving a project, sealing a memory. Follow-up designs also began to add one kind per action
(`memory_delete`, `memory_unseal`), each with its own module and rules.

## Decision

1. **One kind per subject, with operations.** The kind is the thing decided about; the operation is what happens to
   it: `project_change`, `spec_change`, `memory_change`, and `egress_change` for allowlist changes (#484).
   `memory_delete` and `memory_unseal` are not added: they are `memory_change` operations.
2. **Each kind and operation declares four things:** the required role, the quorum, the sources that may create it,
   and the response type. The server enforces them on creation and on response.
3. **Creating is not deciding.** Agents, MCP and the UI can only create requests; a human with the required role
   decides (ADR 0078 decision 5, with "`operator`" replaced by "the role the operation declares"). *(Exception since
   2026-12-25: a token with a `decide` scope, only for the operations that ADR 0078, "Amendment 2026-12-25", lists as
   delegable. Role, quorum and sources of this table still apply; a token never counts towards four eyes.)*
4. **Quorum** is one decider, or four eyes (a second admin). Four eyes is a per-operation option and is not satisfied
   by `self_approval`. `unseal` uses it: the approval is valid for 24 h and one reveal. A single-admin installation
   can opt out; the warning is shown once and stays visible in `doctor`.
5. **Response type** is approve/reject (ADR 0078: a rejection needs a note), or a choice where the operation asks for
   one. `project_change archive` asks what happens to running runs: finish, finish without push, or cancel.
6. **A request with several requirements takes the strictest role.** A spec change whose diff adds, removes or modifies a host
   step (ADR 0085, question 2) needs an admin, whatever the operation.
7. **Only the existing roles (decided 2026-12-15).** The table uses `admin` and `operator` (ADR 0030); `viewer` stays
   read-only. No new role is added; a finer one waits for a concrete need. This ships in 0.4.0 (ADR 0085, question 3).
8. **Wording:** "`operator` role" means the ADR 0030 role; "the operator" means the person who installed fabrikant.

## Operations

"(open)" marks a value the maintainer has not decided; the cell holds the recommendation (see "Open questions").
Sources: "any" = UI, CLI and MCP (and the chat copilot where ADR 0078 already allows it). Roles are those of
ADR 0030: "operator" means `operator` or above.

| kind, operation | role | quorum | sources | response |
|---|---|---|---|---|
| `spec_change` that changes a host step | admin | one | any | approve/reject |
| `spec_change` changing repository binding or credential paths | admin (open) | one | any | approve/reject |
| `spec_change`, other | operator (open) | one | any | approve/reject |
| `project_change create` | admin | one | any | approve/reject |
| `project_change change` | admin (open) | one | any | approve/reject |
| `project_change archive` | admin | one | any | choice: finish / finish without push / cancel |
| `project_change unarchive` | admin (open) | one | any (open) | approve/reject |
| `project_change purge` (later, #486) | admin | one (open) | UI, CLI only; never MCP | approve/reject |
| `memory_change create`, `update`, `expire` | operator (open) | one | any | approve/reject |
| `memory_change seal` | admin | one | UI, CLI; agents (MCP, chat) only if enabled | approve/reject |
| `memory_change unseal` | admin | four eyes | UI, CLI only | approve/reject |
| `memory_change erase` (later, #486) | admin (open) | open | UI, CLI only (open) | approve/reject |
| `egress_change add` | admin | one | any | approve/reject |
| `egress_change remove`, `deactivate`, `reactivate` | admin (open) | one | any (open) | approve/reject |

Unchanged, listed for completeness:

| kind | role | quorum | sources | response |
|---|---|---|---|---|
| `git_push` | operator | one | run, push service | approve/reject |
| `step_run` | operator | one | engine only | approve/reject |
| `human_input` | operator | one | escalation run, API, MCP | answer, or give up |
| `access_grant` (not built) | per ADR 0078 and ADR 0060 | | | grant/reject per entry |

## Consequences

- One place says who may decide what; a new operation is a row, not a mechanism.
- The role check moves from "may this principal respond at all" to "may they respond to this request". The inbox
  shows the required role and offers no controls to a user who lacks it.
- An installation with one admin cannot meet four eyes unless it opts out. One without any admin user cannot decide
  admin requests.
- `FABRIKANT_TOKEN` counts as `admin` for API routes (ADR 0030) but stays a machine principal: it creates and never
  responds.
- Existing `memory_change` subjects already carry an operation. Existing `spec_change` requests gain the role check
  when it ships.
- The design points of #516 about project deletion (replaced by archive, #494) and about agents writing only through
  requests are covered. The others stay with #516 and the reworked project setup ADR (#443).

## Alternatives considered

- **One kind per action** (`memory_delete`, `memory_unseal`, …): a module, renderer and policy per verb, and nothing
  that groups what concerns one subject.
- **A role per kind only:** `memory_change seal` and `create` need different roles.
- **A role per project or loop tier:** ADR 0030 has no per-project roles, and ADR 0078 has no per-tier rule.

## Open questions

Not decided. Each has a recommendation.

1. **Roles not decided** (rows marked "(open)"). Recommendation: admin for `project_change change` and `unarchive`,
   for every `egress_change` operation (`reactivate` widens access) and for `erase` (`unseal` is decided: admin);
   `operator` for
   ordinary `spec_change` and `memory_change` operations.
2. **Which `spec_change` fields need admin** beyond host steps (decided in ADR 0085, question 2)? Recommendation:
   repository binding (`root`, `github`/`hosting`), credential paths (`github_env_file`), creating or removing a
   project's only spec, and credential grants: a change that adds a grant (`github_identity`, `allow_agent_token`,
   a step's `connection`, `push_identity`) or widens its role, since a grant hands a token to code that may be
   untrusted. Open: `done_marker`, which can end a run and skip later gates.
3. **Sources of `seal` and `unseal`. Decided (2026-12-14):** `unseal` from UI and CLI only. `seal` also from agents,
   only if the installation enables it (off by default); details in the sealing ADR (#394).
4. **Sources of `erase`, `unarchive` and egress `remove`/`deactivate`/`reactivate`; quorum of `purge` and `erase`.**
   Recommendation: `erase` as `purge` (UI and CLI, never MCP); four eyes for both, decided in the erasure ADR (#486);
   the others like their kind.
5. **May server configuration change the table?** Recommendation: it may tighten (higher role, four eyes, fewer
   sources), never loosen. A spec never changes it (ADR 0078 decision 7).
6. **Does a human's direct change in UI or CLI (`direct`, decision 7) skip role or quorum?** Recommendation: no.
7. **Archive with "finish" while requests go `stale`:** a running run that needs a push approval cannot finish.
   Recommendation: requests of already-running runs stay decidable; no new runs or requests otherwise.
8. **Local trust without Docker. Decided (2026-12-15):** the table's roles are checks only where steps are sandboxed
   and `auth` is `local` or `oidc`; otherwise they record who approved. The conditions and the single-container case
   are in ADR 0085, open question 1. A proven human principal is #341.
9. **May the chat copilot create `project_change` or `egress_change` requests** (#516)? `project_change`: **decided
   yes** (2026-12-14, PR #443); its write tool is renamed or a second one added, and the permission change stated.
   `egress_change` is open; recommendation: not at first.
