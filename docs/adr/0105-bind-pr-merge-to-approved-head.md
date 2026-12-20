# ADR 0105: Bind PR merges to the head a run gate approved

- Status: Proposed (pending the maintainer's decision)
- Date: 2026-12-19
- Issue: #620

## Context

A run gate (`approval`, `approval_when`, `human_gate`, tier) approved a PR while the
merge happened later. A push in between (a human, an app or another fabrikant run)
was merged under the old approval: `pr_merge` merged with `sha=None` or with the head
it read when updating the branch. ADR 0104 already records the reviewed head on the
gate (`head_sha`) and reuses it across retries, but the merge itself was not bound to it.

## Decision

1. A gate subject records the approved PR head (`head_sha`, mirrored as
   `approved_head_sha`). On approval the engine binds it to the run as
   `pr_approved_head_sha` together with its PR number in `pr_approved_head_number`
   (also for a reused retry approval, ADR 0104). If the PR head cannot be read
   when the gate opens (a host error or an empty head), the gate fails closed as
   a retryable run failure instead of opening unbound.
2. `pr_merge` binds to that head: the direct merge passes `sha=approved_head`, a
   branch update passes `expected_head_sha=approved_head`, and the merge-queue path
   binds `expected_head_sha` to it in place of the trigger's `pr_head_sha`.
3. The update-branch commit created by the step from the approved head remains
   acceptable, as does the same head reached through the run's own update-branch
   edges. Any other head is an `outcome` failure reported as
   "approval stale (head moved X → Y)", never a generic merge/conflict failure.
4. Out of scope (still proposed, needs the maintainer's decision): creating a
   superseding request instead of ending the run when a pending gate's head moves.

## Consequences

- A push between approval and merge is never merged under the old approval.
- Hosts that support merge-queue/merge APIs with a head guard (GitHub, GitLab)
  enforce the same binding; a host refusal for a moved head is classified stale.
- ADR 0104 remains unchanged; this ADR builds on its recorded gate head.
