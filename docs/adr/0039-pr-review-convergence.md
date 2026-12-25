# ADR 0039: Converging PR review rounds and fixes by the builder

> Originally written in German; translated to English 2026-11-30 (wording only, content unchanged).

**Status:** Accepted (2026-12-02: implemented in the `pr_review` step, `src/fabrikant/steps/pr_review*.py`; proposed 2026-10-23); references fixed 2026-12-02;
amended 2026-12-25 (model and variant of a fix round on another backend, #1107)
**Amends:** ADR 0010 (dual-identity PR pipeline, fix rounds), ADR 0003 (verdict contract).

## Context

Before this ADR, `develop` runs failed with "still changes_requested after 3 rounds" although every fix round had
resolved the reported findings. Two such runs in October 2026 showed the causes:

- Every review round was a fresh reviewer without knowledge of the previous round. It searched from scratch and
  always found something new on a large diff: not a single finding was reported twice.
- The fix rounds ran with the backend and model of the **reviewer** (`step.backend`/`step.model`), contrary to
  ADR 0010 ("the developer agent fixes"). The cold critic corrected its own findings, and the next cold critic of the
  same model judged the result.

## Overview

From round 2 on, the reviewer first verifies the findings of the previous round. Besides those, only new `high`
findings or regressions of the fixes count. Fix rounds run with the builder, not the reviewer, and `max_rounds`
(default 2) limits them.

```mermaid
flowchart TD
    A["review round (fresh reviewer)"] --> B{"round 2 or later?"}
    B -- "no" --> D["full review of the diff"]
    B -- "yes" --> C["verify the previous findings first; report a new one only if it is high or a regression"]
    D --> E{"verdict?"}
    C --> E
    E -- "approved" --> F["step succeeds"]
    E -- "changes_requested, at most max_findings findings" --> G{"max_rounds fix rounds used up?"}
    G -- "yes" --> I["step fails (max_rounds 0, review only: succeeds with this verdict)"]
    G -- "no" --> H["fix round by the builder (fix_backend / fix_model override)"]
    H -- "fix pushed" --> A
```

## Decision

1. **Previous-round context:** from round 2 on, the review prompt contains the findings of the
   previous round. The reviewer verifies them first; it reports a new finding
   only if it is `high` or a regression of the fixes. If all are fixed and
   there is no such new finding, the verdict is `approved`. These are instructions in the
   prompt: the engine takes the reviewer's verdict as it is, except that an unmet acceptance
   criterion always means `changes_requested` (ADR 0013).
2. **Finding limit:** `max_findings` (default 5) — at most that many findings per
   round, most severe first, no nitpicks. The engine sorts by severity and
   also truncates in case the reviewer ignores the limit.
3. **Suggestions:** a finding may carry an optional field `suggestion` (a short,
   concrete change). It ends up in the posted review (body or inline comment, ADR 0071)
   and in the fix prompt as a hint — the reviewer writes no code itself.
4. **Fixes by the builder:** the fix round uses the backend, model, variant and connection of the last agent step
   (tracked by the engine). `fix_backend`, `fix_model` and `fix_variant` override the first three. Without a builder
   step, `FABRIKANT_AGENT_BACKEND` applies, else the reviewer's backend, and the model comes from the connection or
   `FABRIKANT_AGENT_MODEL`. If `fix_backend` names another backend than the builder's, the builder's model and variant
   do not carry over: without `fix_model`/`fix_variant`, the backend's default connection supplies the model, else the
   server's configuration, and no variant is set. Which connection applies is described in
   [Connection of a fix round](../backends.md#connection-of-a-fix-round).

## Consequences

- (+) Review rounds converge: the finish line no longer moves with every round.
- (+) Fix rounds have the builder's quality, and reviewer and builder stay separate models. A `fix_model` that equals
  the reviewer's model breaks this separation; the engine checks only the builder's model.
- (+) Shorter, prioritized reviews (fewer tokens, less noise on the PR).
- (−) A medium finding overlooked in round 1 is no longer reported from round 2 on (deliberate: round 1 is the full
  review; new `high` findings still count).
- (−) The limit can cut off real findings on very large diffs. Large changes belong in several issues anyway (see
  open points).

## Open points (not part of this decision)

- **Severity gate** (`block_on: [high]`): medium/low in the last round →
  approve + follow-up issue instead of failing the run.
- **Issue splitting in `refine`** for a large scope (backend + frontend + ADR)
  via sub-issues with blocker dependencies (ADR 0031) instead of stacked PRs.
