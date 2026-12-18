# ADR 0104: Retry reuses an approved PR run gate while the reviewed head is unchanged

- Status: Accepted
- Date: 2026-12-18
- Issue: #745 (part of #705)
- Amends: ADR 0036 (decision 5), ADR 0078 (`step_run` gates)

## Context

ADR 0036 sends a retry attempt through every gate again. For a PR-bound run, a
failure after an approved merge gate that resolves by itself (code-host 5xx, an
expired token, a readiness timeout, a moving base) made the retry open a new
`step_run` request for the same PR and the same reviewed content. The operator
had to approve the same PR again on every transient retry.

## Decision

1. A run-gate approval records the reviewed PR head SHA in the `step_run`
   subject (`head_sha`, mirrored on the run's `ApprovalRequest`).
2. A retry attempt (`retry_of` set) of the same loop and canonical trigger key
   reuses the newest settled gate decision before the attempt started when it
   is an approval for the same PR, the same gate identity and the same reviewed
   content. The gate passes without pausing and without a new request; the
   approval's approver and note are applied as on a resume.
3. The own heads of the run's `update-branch` calls are recorded as
   `old>new` edges (`pr_update_branch_edges`) in the run record; a current head
   reachable from the approved head through those edges counts as unchanged
   (the mechanical merge of the base). Any other commit invalidates the
   approval and opens a new gate request.
4. Only an `applied` (approved) decision is reused; a rejection is never a
   pass and keeps steering the next attempt through ADR 0078’s earlier
   rejection. A gate not bound to a PR (no head SHA) keeps ADR 0036 decision 5
   unchanged.

## Consequences

- Transient retries of PR runs no longer ask for the same approval again.
- A moved head still asks again; update-branch does not launder a foreign push.
- Out of scope: superseding a pending gate when the head moves and the general
  head-SHA binding of merge approvals (#620), blocker classification (#744),
  and decision-request kinds other than run gates.
