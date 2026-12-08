# ADR 0066: Spec-Proposal Review in the Web UI

**Status:** Accepted (2026-11-24; proposed 2026-11-23); superseded in part 2026-12-07 by ADR 0078 "Stage 3:
`spec_change`": proposals are `spec_change` decision requests reviewed in the approvals inbox (whole file diff and
the complete new spec, masking as decided here); the proposal endpoints and modal are gone.
**Relates to:** ADR 0064 (MCP server, spec proposals), ADR 0030 (auth/roles/CSRF), ADR 0055 (UI event handling)

## Context

An MCP agent stores spec-change proposals (`propose_spec_change`, ADR 0064). Today a human can review
them only on the CLI (`fabrikant proposals show|apply|reject`), where `show` prints the raw patch. The
operator already lives in the web UI and sees pending run approvals there; a proposal needs the same
visibility, and a reviewer needs to see *what would change*, not the patch.

## Overview

The reviewer sees what would change, not the raw patch: the server runs the
patch through a dry run and diffs the result against the spec on disk. A stale
proposal (spec moved on) is shown but cannot be applied; a decided proposal
answers `409`.

```mermaid
flowchart TD
    A["MCP agent stores a spec-change proposal"] --> B["server-side dry-run diff<br/>(validated result vs. spec on disk, secrets masked)"]
    B --> C{"stale? (spec hash ≠ proposal base_hash)"}
    C -- "yes" --> D["diff still shown, apply refused"]
    C -- "no" --> E{"reviewer decides"}
    E -- "apply" --> F["apply (CLI code path: atomic write, .bak, lock check)"]
    E -- "reject" --> G["reject"]
    F -- "stale or already decided" --> H["409"]
    G -- "stale or already decided" --> H
    F -- "ok" --> I["proposal moved to decided/ (audit record)"]
    G -- "ok" --> I
```

## Decision

- **Server-side diff.** `fabrikant.proposal_diff` runs the patch through the same dry run as the CLI
  (`save_spec(..., dry_run=True)`) and compares the validated result with the spec on disk: per loop
  added / removed / changed (before/after YAML plus a unified line diff) and changed top-level
  `description` / `max_parallel`. Secret masking is key-name based
  (values of secret-looking keys are replaced, via `secrets.is_secret_key`, shared with the MCP server)
  plus pattern scrubbing of every remaining string (`secrets.redact_text`). The mask carries a salted,
  per-process fingerprint (`***redacted#a1b2c3***`), so a *changed* secret is visible to the reviewer
  without revealing it. A secret never reaches the browser or the diff lines. The proposal's raw `patch` is never sent.
- **Stale detection.** `stale` is true when the current spec hash differs from the proposal's `base_hash`.
  The diff is still shown (against today's spec) but apply is refused.
- **Endpoints** (`/api/spec-proposals`): `GET ?project=&status=` (metadata-only list, default pending: no diff, no `base_hash`),
  `GET /<id>` (with diff), `POST /<id>/apply`, `POST /<id>/reject`. Reads need `viewer`, decisions
  `operator` (the role that may edit specs via `PUT /api/projects/<p>/spec`), with the usual session
  CSRF rules. Apply/reject call `spec_proposals.apply/reject`, i.e. the CLI code path (atomic write,
  `.bak`, lock check); stale or already decided proposals answer `409`. The audit actor is `ui:<user>`.
- **UI.** The project row shows a badge with the number of pending proposals (also in
  `/api/projects` as `pending_proposals`, metadata only), an expandable list, and a modal with the
  summary line, collapsible per-loop red/green diffs, a stale warning that disables Apply, and
  confirmed Apply/Reject buttons. Viewers see the diff without buttons.

## Consequences

- No new write path: the UI cannot apply anything the CLI could not.
- The diff compares the expanded (template-resolved) loops, so a changed template shows up in every loop using it.
- Decided proposals stay on disk as audit records and are no longer diffed. They are moved to a
  `decided/` subdirectory of the proposal store when applied/rejected, so the web UI's frequent
  poll for *pending* proposals never reads the (unbounded) audit history.
- A spec that moves on between a proposal's dry-run check and its final write surfaces as a clean
  "stale" error (`ProposalError`), not a raw `SpecConflict`/500, in both the CLI and the web UI.
